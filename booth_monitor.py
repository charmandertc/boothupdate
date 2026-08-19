# Configuration - do NOT commit your token. Set via environment at runtime.
DISCORD_BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"
TRACKED_JSON = "tracked.json"
TARGET_USER_ID = 338121245193404416
TEST_GUILD_ID = None

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as http_requests
except Exception:
    import requests as http_requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("booth-monitor")

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

tracked = {}
tracked_lock = asyncio.Lock()

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/116.0.5845.188 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://booth.pm/",
}


# --- Persistence ---

def load_tracked():
    global tracked
    if os.path.exists(TRACKED_JSON):
        try:
            with open(TRACKED_JSON, "r", encoding="utf-8") as f:
                tracked = json.load(f)
                logger.info(f"Loaded {len(tracked)} tracked entries from {TRACKED_JSON}")
        except Exception:
            logger.exception("Failed to load tracked JSON, starting empty")
            tracked = {}
    else:
        tracked = {}


async def save_tracked():
    async with tracked_lock:
        data = tracked.copy()
    def _write():
        with open(TRACKED_JSON, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    await asyncio.to_thread(_write)


# --- Helpers: scraping & hashing ---

def compute_hash(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


from urllib.parse import urljoin

def extract_container_html_and_links(html: str, base_url: str):
    """Return container HTML and a set of normalized absolute hrefs.
    Normalizing ensures relative links compare correctly to baselines.
    """
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("main") or soup.find(id="content") or soup.body or soup
    container_html = str(container)
    links = set()
    for a in container.find_all("a", href=True):
        href = a["href"].strip()
        # Normalize to absolute URL using base_url; keeps comparisons consistent
        try:
            abs_url = urljoin(base_url, href)
        except Exception:
            abs_url = href
        links.add(abs_url)
    return container_html, links


async def fetch_html(url: str, timeout: int = 15) -> str:
    def _get():
        return http_requests.get(url, headers=REQUEST_HEADERS, timeout=timeout, allow_redirects=True)
    resp = await asyncio.to_thread(_get)
    resp.raise_for_status()
    return resp.text


# --- Timestamp utilities ---

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso_to_unix(ts_iso) -> int:
    if ts_iso is None:
        return None
    if isinstance(ts_iso, (int, float)):
        return int(ts_iso)
    try:
        return int(datetime.fromisoformat(ts_iso).timestamp())
    except Exception:
        return None


# --- Core check & alert ---

async def check_and_alert(url_key: str, info: dict) -> bool:
    """Check a tracked item; return True if change detected and alert sent."""
    fetch_url = info.get("url") or url_key
    channel_id = info.get("channel_id")

    try:
        html = await asyncio.wait_for(fetch_html(fetch_url), timeout=30)
    except Exception as e:
        logger.warning(f"Failed fetch {fetch_url}: {e}")
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["last_checked"] = now_iso()
        await save_tracked()
        return False

    container_html, links = extract_container_html_and_links(html, fetch_url)
    new_hash = compute_hash(container_html)
    baseline_hash = info.get("baseline_hash")
    baseline_links = set(info.get("baseline_links", []))

    if baseline_hash is None:
        logger.info(f"Establishing baseline for {url_key}")
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["baseline_hash"] = new_hash
                tracked[url_key]["baseline_links"] = list(links)
                tracked[url_key]["last_checked"] = now_iso()
        await save_tracked()
        return False

    changed = False

    # Normalize baseline links relative to the fetched URL to avoid mismatches
    normalized_baseline_links = set()
    for href in baseline_links:
        try:
            normalized_baseline_links.add(urljoin(fetch_url, href))
        except Exception:
            normalized_baseline_links.add(href)

    # Compute added links
    added_links = links - normalized_baseline_links

    # Twitter-specific: detect new tweet/status links
    added_status = set()
    if info.get("type") == "twitter":
        def _status_links(hrefs):
            return set(h for h in hrefs if "/status/" in h and "twitter.com" in h)
        new_status_links = _status_links(links)
        baseline_status_links = _status_links(normalized_baseline_links)
        added_status = new_status_links - baseline_status_links
        if not added_status:
            # No new tweets; update last_checked and exit
            async with tracked_lock:
                if url_key in tracked:
                    tracked[url_key]["last_checked"] = now_iso()
            await save_tracked()
            return False
        changed = True

    # For Booth/other content: consider added links or hash changes as updates
    if added_links:
        changed = True
    elif new_hash != baseline_hash:
        changed = True

    if not changed:
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["last_checked"] = now_iso()
        await save_tracked()
        return False

    # Update baseline
    async with tracked_lock:
        if url_key in tracked:
            tracked[url_key]["baseline_hash"] = new_hash
            tracked[url_key]["baseline_links"] = list(links)
            tracked[url_key]["last_checked"] = now_iso()
    await save_tracked()

    ts_unix = int(datetime.now(timezone.utc).timestamp())

    # Build concise alert: label + new links if available
    if added_status:
        label = "New Tweet"
        items = sorted(added_status)
    elif added_links:
        label = "New Content"
        items = sorted(added_links)
    else:
        label = "Updated Content"
        items = []

    if items:
        items_text = "\n".join(items)
        alert_text = f"{label}: {fetch_url}\nDetected at <t:{ts_unix}:F>\n{items_text}"
    else:
        alert_text = f"{label}: {fetch_url}\nDetected at <t:{ts_unix}:F>"

    # Channel alert
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None and channel_id:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            logger.warning(f"Unable to fetch channel {channel_id}: {e}")
            channel = None

    if channel:
        try:
            await channel.send(alert_text)
        except Exception:
            logger.exception(f"Failed to send alert to channel {channel_id}")

    # DM owner
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            await user.send(alert_text)
    except Exception:
        logger.exception(f"Failed to DM TARGET_USER_ID {TARGET_USER_ID}")

    return True


# --- Safe wrapper for background tasks ---

async def _safe_check_and_alert(key: str, info: dict):
    try:
        await check_and_alert(key, info)
    except Exception as e:
        logger.exception(f"Exception in background check_and_alert for {key}: {e}")


# --- Monitoring loop ---

@tasks.loop(seconds=10.0)
async def monitor_loop():
    async with tracked_lock:
        items = list(tracked.items())
    if not items:
        logger.debug("No tracked items")
        return
    logger.info(f"Checking {len(items)} tracked items...")
    for key, info in items:
        try:
            await asyncio.wait_for(check_and_alert(key, info), timeout=60)
        except asyncio.TimeoutError:
            logger.warning(f"Timeout checking {key}")
        except Exception:
            logger.exception(f"Error checking {key}")


@monitor_loop.before_loop
async def before_monitor():
    await bot.wait_until_ready()
    logger.info("Monitor loop waiting for bot ready")


# Watchdog to keep monitor_loop running
@tasks.loop(seconds=60.0)
async def monitor_watchdog():
    if not monitor_loop.is_running():
        try:
            monitor_loop.start()
            logger.info("Monitor loop restarted by watchdog.")
        except Exception as e:
            logger.exception(f"Watchdog failed to restart monitor_loop: {e}")


# --- Slash commands ---

@bot.tree.command(name="track", description="Track a Booth URL or Twitter handle")
@app_commands.choices(platform=[
    app_commands.Choice(name="Booth", value="booth"),
    app_commands.Choice(name="Twitter", value="twitter"),
])
@app_commands.describe(platform="Platform to track", value="Booth URL or Twitter handle")
async def track(interaction: discord.Interaction, platform: app_commands.Choice[str], value: str):
    await interaction.response.defer(thinking=False)
    plat = platform.value.lower()

    if plat == "booth":
        url = value.strip()
        if "booth.pm" not in url:
            await interaction.followup.send("Please provide a valid Booth.pm URL.", ephemeral=True)
            return
        key = url
        async with tracked_lock:
            if key in tracked and tracked[key].get("type") == "booth":
                await interaction.followup.send("That Booth URL is already tracked.", ephemeral=True)
                return
            tracked[key] = {
                "type": "booth",
                "url": url,
                "channel_id": interaction.channel_id,
                "baseline_hash": None,
                "baseline_links": [],
                "last_checked": None,
            }
        await save_tracked()
        await interaction.followup.send(f"Started tracking Booth URL: {url}", ephemeral=False)

    elif plat == "twitter":
        handle = value.strip()
        if handle.startswith("http"):
            handle = handle.rstrip("/").split("/")[-1]
        if handle.startswith("@"):
            handle = handle[1:]
        if not handle:
            await interaction.followup.send("Please provide a valid Twitter handle.", ephemeral=True)
            return
        key = f"twitter:{handle}"
        async with tracked_lock:
            if key in tracked and tracked[key].get("type") == "twitter":
                await interaction.followup.send("That Twitter handle is already tracked.", ephemeral=True)
                return
            tracked[key] = {
                "type": "twitter",
                "url": f"https://twitter.com/{handle}",
                "handle": handle,
                "channel_id": interaction.channel_id,
                "baseline_hash": None,
                "baseline_links": [],
                "last_checked": None,
            }
        await save_tracked()
        await interaction.followup.send(f"Started tracking Twitter: @{handle}", ephemeral=False)
    else:
        await interaction.followup.send("Unknown platform.", ephemeral=True)
        return

    # DM owner
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            await user.send(f"Tracking started for {value} in channel <#{interaction.channel_id}>. Added at <t:{ts_unix}:F>")
    except Exception:
        logger.exception("Failed to DM owner on track add")

    # Schedule immediate baseline check and ensure monitor is running
    async with tracked_lock:
        info = tracked.get(key)
    if info:
        asyncio.create_task(_safe_check_and_alert(key, info))
        if not monitor_loop.is_running():
            try:
                monitor_loop.start()
                logger.info("Monitor loop started after adding a new tracked item.")
            except RuntimeError:
                pass


@bot.tree.command(name="list", description="List tracked items")
async def list_tracked(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    async with tracked_lock:
        if not tracked:
            await interaction.followup.send("No items tracked.", ephemeral=True)
            return
        lines = []
        for k, info in tracked.items():
            last = info.get("last_checked")
            if not last:
                last_str = "never"
            else:
                ts = iso_to_unix(last) or None
                last_str = f"<t:{ts}:F>" if ts else str(last)
            lines.append(f"{k} — channel <#{info.get('channel_id')}> — last checked: {last_str}")
        msg = "\n".join(lines)
    if len(msg) > 1900:
        await interaction.followup.send("Tracked items:", files=[discord.File(fp=bytes(msg, "utf-8"), filename="tracked.txt")])
    else:
        await interaction.followup.send(f"Tracked items:\n{msg}", ephemeral=True)


@bot.tree.command(name="untrack", description="Stop tracking a URL or handle")
@app_commands.describe(key="URL, handle, or stored key to stop tracking")
async def untrack(interaction: discord.Interaction, key: str):
    await interaction.response.defer(thinking=False)
    k = key.strip()
    candidates = [k]
    
    if k.startswith("@"):
        candidates.append(f"twitter:{k.lstrip('@')}")
    if k.startswith("http://") or k.startswith("https://"):
        if "twitter.com" in k:
            handle = k.rstrip("/").split("/")[-1]
            candidates.append(f"twitter:{handle}")
        if "booth.pm" in k:
            candidates.append(k.rstrip("/"))
    else:
        candidates.append(f"twitter:{k.lstrip('@')}")
        candidates.append(k.rstrip("/"))

    found = None
    async with tracked_lock:
        for c in candidates:
            if c in tracked:
                found = c
                break
        if not found:
            await interaction.followup.send("That item is not tracked.", ephemeral=True)
            return
        del tracked[found]
    
    await save_tracked()
    await interaction.followup.send(f"Stopped tracking {found}.", ephemeral=False)


@bot.tree.command(name="test", description="Run immediate checks (no git push)")
@app_commands.describe(key="Optional URL or handle to test")
async def test(interaction: discord.Interaction, key: str = None):
    await interaction.response.defer(thinking=False)
    results = []
    
    if key:
        async with tracked_lock:
            if key in tracked:
                info = tracked[key]
                changed = await check_and_alert(key, info)
                results.append((key, changed))
            else:
                candidate = key.lstrip("@")
                tkey = f"twitter:{candidate}"
                if tkey in tracked:
                    info = tracked[tkey]
                    changed = await check_and_alert(tkey, info)
                    results.append((tkey, changed))
                else:
                    temp = {"type": "ad-hoc", "url": key, "channel_id": interaction.channel_id}
                    changed = await check_and_alert(key, temp)
                    results.append((key, changed))
    else:
        async with tracked_lock:
            items = list(tracked.items())
        for k, info in items:
            try:
                changed = await asyncio.wait_for(check_and_alert(k, info), timeout=30)
            except asyncio.TimeoutError:
                logger.warning(f"Timeout during /test for {k}")
                changed = False
            results.append((k, changed))

    changed_items = [k for k, v in results if v]
    summary = f"Test completed. Changes for: {', '.join(changed_items)}" if changed_items else "Test completed. No changes detected."
    await interaction.followup.send(summary, ephemeral=True)

    # DM summary
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            dm = f"{summary}\nTest completed at <t:{ts_unix}:F>\n\nDetails:\n" + "\n".join([f"{k}: {'changed' if v else 'no change'}" for k, v in results])
            await user.send(dm)
    except Exception:
        logger.exception("Failed to DM owner with /test summary")


@bot.tree.command(name="invite", description="Get OAuth2 invite link")
async def invite(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    client_id = bot.application_id or (bot.user.id if bot.user else None)
    if not client_id:
        await interaction.followup.send("Unable to determine client ID; try later.", ephemeral=True)
        return
    url = f"https://discord.com/oauth2/authorize?client_id={client_id}&scope=bot%20applications.commands&permissions=8"
    await interaction.followup.send(f"Invite link: {url}", ephemeral=True)


@bot.tree.command(name="sync", description="Sync commands to this guild (admin only)")
async def sync_commands(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    if interaction.guild:
        member = interaction.guild.get_member(interaction.user.id)
        is_admin = member.guild_permissions.administrator if member else False
    else:
        is_admin = False
    
    if not (is_admin or interaction.user.id == TARGET_USER_ID):
        await interaction.followup.send("Admin required.", ephemeral=True)
        return
    
    try:
        await bot.tree.sync(guild=interaction.guild)
        await interaction.followup.send(f"Synced commands to guild {interaction.guild.id}", ephemeral=True)
    except Exception as e:
        logger.exception("Failed to sync commands")
        await interaction.followup.send(f"Sync failed: {e}", ephemeral=True)


# Owner mention-based sync Cog
class Owner(commands.Cog, name="Owner"):
    def __init__(self, bot_instance):
        self.bot = bot_instance

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        is_admin = False
        if message.guild and isinstance(message.author, discord.Member):
            is_admin = message.author.guild_permissions.administrator
        if not (is_admin or message.author.id == TARGET_USER_ID):
            return
        if self.bot.user and self.bot.user.mentioned_in(message) and message.content.strip().lower().endswith("sync"):
            try:
                if message.guild:
                    synced = await self.bot.tree.sync(guild=message.guild)
                else:
                    synced = await self.bot.tree.sync()
                await message.channel.send(f"Successfully synced {len(synced)} commands.")
            except Exception as e:
                logger.exception("Owner sync failed")
                await message.channel.send(f"Sync failed: {e}")


# --- Bot startup ---

@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} (id: {bot.user.id})")
    load_tracked()
    
    # Add Owner cog for mention-based sync
    try:
        await bot.add_cog(Owner(bot))
        logger.info("Owner cog registered")
    except Exception:
        logger.exception("Failed to add Owner cog")
    
    try:
        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            await bot.tree.sync(guild=guild)
            logger.info(f"Synced commands to guild {TEST_GUILD_ID}")
        else:
            await bot.tree.sync()
            logger.info("Synced global commands")
    except Exception:
        logger.exception("Failed to sync commands on_ready")
    
    if not monitor_loop.is_running():
        try:
            monitor_loop.start()
            logger.info("Monitor loop started")
        except RuntimeError:
            pass
    
    if not monitor_watchdog.is_running():
        try:
            monitor_watchdog.start()
            logger.info("Monitor watchdog started")
        except RuntimeError:
            pass


if __name__ == "__main__":
    token = os.getenv("DISCORD_BOT_TOKEN") or DISCORD_BOT_TOKEN
    if token == "YOUR_BOT_TOKEN_HERE":
        print("Please set DISCORD_BOT_TOKEN environment variable or update the file.")
        exit(1)
    bot.run(token)
