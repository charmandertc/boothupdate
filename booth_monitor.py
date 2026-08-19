# Configuration - do NOT commit your token. Set it via environment or replace locally before running.
DISCORD_BOT_TOKEN = "YOUR_DISCORD_BOT_TOKEN_HERE"
TRACKED_JSON = "tracked.json"
TARGET_USER_ID = 338121245193404416  # ID to DM on alerts (replace)
TEST_GUILD_ID = None  # Set to int guild ID for fast command sync during testing, or None for global

# Single-file Discord bot: Booth.pm & Twitter monitoring with slash commands and DM alerts.
import asyncio
import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from bs4 import BeautifulSoup

# HTTP client: prefer curl_cffi.requests when available
try:
    from curl_cffi import requests as http_requests
    CURL_CFFI = True
except Exception:
    import requests as http_requests
    CURL_CFFI = False

# --- Logging ---
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("booth-monitor")

# --- Discord setup ---
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# In-memory tracked structure; persisted to TRACKED_JSON
# key -> { type: 'booth'|'twitter'|'ad-hoc', url, channel_id, baseline_hash, baseline_links, last_checked }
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


def extract_container_html_and_links(html: str):
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("main") or soup.find(id="content") or soup.body or soup
    container_html = str(container)
    links = set()
    for a in container.find_all("a", href=True):
        links.add(a["href"])
    return container_html, links


async def fetch_html(url: str, timeout: int = 15) -> str:
    """Blocking HTTP fetch off the event loop using chosen client."""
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

async def check_and_alert(url_key: str, info: dict, do_push: bool = False) -> bool:
    """Check a tracked item; return True if change detected and alerts were sent.
    do_push controls whether automated git push is executed on change.
    """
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

    container_html, links = extract_container_html_and_links(html)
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
    reasons = []

    # Twitter-specific detection: only consider new tweet/status links as updates
    if info.get("type") == "twitter":
        def _status_links(hrefs):
            return set(h for h in hrefs if "status" in h)
        new_status_links = _status_links(links)
        baseline_status_links = _status_links(baseline_links)
        added_status = new_status_links - baseline_status_links
        if added_status:
            changed = True
            reasons.append("new_tweet_links")
        else:
            # No new tweets; update last_checked and skip alerting
            async with tracked_lock:
                if url_key in tracked:
                    tracked[url_key]["last_checked"] = now_iso()
            await save_tracked()
            logger.debug(f"No new tweets for {url_key}")
            return False

    # Default detection for non-twitter items
    if new_hash != baseline_hash:
        changed = True
        reasons.append("content_hash_changed")
    if links != baseline_links:
        changed = True
        reasons.append("links_changed")

    if not changed:
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["last_checked"] = now_iso()
        await save_tracked()
        logger.debug(f"No change for {url_key}")
        return False

    # Update baseline and send alerts
    async with tracked_lock:
        if url_key in tracked:
            tracked[url_key]["baseline_hash"] = new_hash
            tracked[url_key]["baseline_links"] = list(links)
            tracked[url_key]["last_checked"] = now_iso()
    await save_tracked()

    ts_unix = int(datetime.now(timezone.utc).timestamp())
    reason_str = ",".join(reasons)

    # Channel alert
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None and channel_id:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            logger.warning(f"Unable to fetch channel {channel_id}: {e}")
            channel = None

    alert_text = f"An update or new item has been detected!\n{fetch_url}\nDetected at <t:{ts_unix}:F>\nReason: {reason_str}"
    if channel:
        try:
            await channel.send(alert_text)
        except Exception:
            logger.exception(f"Failed to send alert to channel {channel_id}")
    else:
        logger.info(f"No channel to send alert for {url_key}; will DM owner")

    # DM owner/target
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            await user.send(alert_text)
    except Exception:
        logger.exception(f"Failed to DM TARGET_USER_ID {TARGET_USER_ID}")

    # Optional: automated git push (kept optional due to past push-protection issues)
    if do_push:
        await asyncio.to_thread(run_git_push, f"Automated commit: update detected for {fetch_url} at {now_iso()}")

    return True


# --- Monitoring loop ---
@tasks.loop(seconds=300.0)
async def monitor_loop():
    async with tracked_lock:
        items = list(tracked.items())
    if not items:
        logger.debug("No tracked items")
        return
    logger.info(f"Checking {len(items)} tracked items...")
    for key, info in items:
        try:
            await asyncio.wait_for(check_and_alert(key, info, do_push=True), timeout=60)
        except asyncio.TimeoutError:
            logger.warning(f"Timeout checking {key}")
        except Exception:
            logger.exception(f"Error checking {key}")


@monitor_loop.before_loop
async def before_monitor():
    await bot.wait_until_ready()
    logger.info("Monitor loop waiting for bot ready")


# --- Git push helper (optional) ---

def run_git_push(commit_message: str) -> bool:
    try:
        # minimal: add tracked.json and commit
        subprocess.run(["git", "add", TRACKED_JSON], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "commit", "-m", commit_message], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "push"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        logger.exception("Automated git push failed")
        return False


# --- Slash commands ---

@bot.tree.command(name="track", description="Track a Booth URL or a Twitter handle")
@app_commands.choices(platform=[
    app_commands.Choice(name="Booth", value="booth"),
    app_commands.Choice(name="Twitter", value="twitter"),
])
@app_commands.describe(platform="Which platform to track", value="Booth URL or Twitter handle/profile URL")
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

    # DM owner to confirm and kick off an immediate baseline check (no git push)
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            await user.send(f"Tracking started for {value} in channel <#{interaction.channel_id}>. Added at <t:{ts_unix}:F>")
    except Exception:
        logger.exception("Failed to DM owner on track add")

    # schedule immediate baseline check (non-blocking)
    async with tracked_lock:
        info = tracked.get(key)
    if info:
        asyncio.create_task(check_and_alert(key, info, do_push=False))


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
@app_commands.describe(key="The URL, handle, or stored key to stop tracking")
async def untrack(interaction: discord.Interaction, key: str):
    await interaction.response.defer(thinking=False)
    k = key.strip()
    candidates = []
    candidates.append(k)
    # Twitter handle forms
    if k.startswith("@"): candidates.append(f"twitter:{k.lstrip('@')}")
    # URL forms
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


@bot.tree.command(name="test", description="Run immediate checks (won't push)")
@app_commands.describe(key="Optional URL or handle to test immediately")
async def test(interaction: discord.Interaction, key: str = None):
    await interaction.response.defer(thinking=False)
    results = []
    if key:
        async with tracked_lock:
            if key in tracked:
                info = tracked[key]
                changed = await check_and_alert(key, info, do_push=False)
                results.append((key, changed))
            else:
                # try twitter form
                candidate = key.lstrip("@")
                tkey = f"twitter:{candidate}"
                if tkey in tracked:
                    info = tracked[tkey]
                    changed = await check_and_alert(tkey, info, do_push=False)
                    results.append((tkey, changed))
                else:
                    temp = {"type": "ad-hoc", "url": key, "channel_id": interaction.channel_id}
                    changed = await check_and_alert(key, temp, do_push=False)
                    results.append((key, changed))
    else:
        async with tracked_lock:
            items = list(tracked.items())
        for k, info in items:
            try:
                changed = await asyncio.wait_for(check_and_alert(k, info, do_push=False), timeout=30)
            except asyncio.TimeoutError:
                logger.warning(f"Timeout during /test for {k}")
                changed = False
            results.append((k, changed))

    changed_items = [k for k, v in results if v]
    if changed_items:
        summary = f"Test completed. Changes for: {', '.join(changed_items)}"
    else:
        summary = "Test completed. No changes detected."
    await interaction.followup.send(summary, ephemeral=True)

    # DM summary to owner
    try:
        if TARGET_USER_ID:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            dm = f"{summary}\nTest completed at <t:{ts_unix}:F>\n\nDetails:\n" + "\n".join([f"{k}: {'changed' if v else 'no change'}" for k, v in results])
            await user.send(dm)
    except Exception:
        logger.exception("Failed to DM owner with /test summary")


@bot.tree.command(name="invite", description="Get OAuth2 invite link (Admin perms)")
async def invite(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    client_id = bot.application_id or (bot.user.id if bot.user else None)
    if not client_id:
        await interaction.followup.send("Unable to determine client ID; try later.", ephemeral=True)
        return
    url = f"https://discord.com/oauth2/authorize?client_id={client_id}&scope=bot%20applications.commands&permissions=8"
    await interaction.followup.send(f"Invite link: {url}", ephemeral=True)


@bot.tree.command(name="sync", description="Sync slash commands to this guild (admin only)")
async def sync_commands(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    # require admin or owner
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


# Register cog at startup
try:
    bot.add_cog(Owner(bot))
except Exception:
    async def _add_owner():
        await bot.wait_until_ready()
        bot.add_cog(Owner(bot))
    asyncio.create_task(_add_owner())


# --- Startup checks & on_ready ---
async def check_bot_permissions():
    if not intents.message_content:
        logger.warning("Message content intent disabled locally; mention-based sync needs it.")
    required = ("send_messages", "embed_links", "read_message_history")
    for g in bot.guilds:
        try:
            me = g.get_member(bot.user.id) or await g.fetch_member(bot.user.id)
            if getattr(me.guild_permissions, "administrator", False):
                logger.info(f"Guild {g.id}: bot has Administrator")
            else:
                missing = [p for p in required if not getattr(me.guild_permissions, p, False)]
                if missing:
                    logger.warning(f"Guild {g.id}: missing perms: {', '.join(missing)}")
                else:
                    logger.info(f"Guild {g.id}: required perms OK")
        except Exception:
            logger.exception(f"Failed permission check for guild {getattr(g, 'id', None)}")


@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} (id: {bot.user.id})")
    load_tracked()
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
    try:
        await check_bot_permissions()
    except Exception:
        logger.exception("Permission check failed")
    if not monitor_loop.is_running():
        monitor_loop.start()
    logger.info("Monitor loop started")


if __name__ == '__main__':
    if DISCORD_BOT_TOKEN == "YOUR_DISCORD_BOT_TOKEN_HERE":
        print("Set DISCORD_BOT_TOKEN in file or (better) as environment variable before running. Exiting.")
    else:
        bot.run(DISCORD_BOT_TOKEN)

TRACKED_JSON = "tracked.json"  # file used for persistence
TARGET_USER_ID = 338121245193404416  # user to DM on updates
# Set this to a guild ID (int) to quickly register slash commands in that guild for testing.
# Global command sync can take up to an hour; setting TEST_GUILD_ID speeds registration to seconds.
TEST_GUILD_ID = 642523468390465536  # e.g. 123456789012345678

# Single-file Discord bot that monitors Booth.pm pages for changes.
# Uses discord.py v2 (CommandTree slash commands), requests, and BeautifulSoup.
# HTML comparison logic:
# - Fetch the page and try to select the main container (soup.find('main') or soup.body).
# - Use the container's HTML (str(container)) as the snapshot; compute SHA256 over normalized HTML.
# - Also track the set of link hrefs inside that container.
# - On first monitoring pass for a URL baseline is None -> set baseline silently.
# - Later, any change in hash OR changed href set triggers an alert and baseline update.

import discord
from discord import app_commands
from discord.ext import commands, tasks
# Use curl_cffi if available for better TLS/browser emulation to bypass Cloudflare; fall back to requests
try:
    from curl_cffi import requests as http_requests
    curl_cffi_available = True
except Exception:
    import requests as http_requests
    curl_cffi_available = False

from bs4 import BeautifulSoup
import hashlib
import json
import asyncio
import logging
import os
from datetime import datetime, timezone
import subprocess
import sys

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("booth-monitor")
# Log which HTTP client will be used (curl_cffi provides better TLS/browser emulation)
try:
    if curl_cffi_available:
        logger.info("Using curl_cffi for HTTP requests (better TLS/browser emulation).")
    else:
        logger.warning("curl_cffi not installed; falling back to requests. Install curl-cffi for better Cloudflare handling.")
except NameError:
    # Fallback if curl_cffi_available isn't defined for some reason
    logger.warning("HTTP client availability unknown; ensure curl_cffi is installed for better Cloudflare handling.")

intents = discord.Intents.default()
intents.message_content = True  # enable privileged message content intent (privilege value: 8)
bot = commands.Bot(command_prefix="!", intents=intents)
# In-memory dictionary of tracked URLs.
# Structure:
# {
#   "<url>": {
#       "channel_id": 1234567890,
#       "baseline_hash": "<sha256 or None>",
#       "baseline_links": ["https://...","..."],
#       "last_checked": "ISO8601 timestamp or None"
#   },
#   ...
# }
tracked = {}
tracked_lock = asyncio.Lock()  # to avoid concurrent writes


def run_git_push(commit_message: str) -> bool:
    """Stage, commit (if changes), and push to origin/main using local git credentials.
    Run as a blocking subprocess; caller should execute in a thread (asyncio.to_thread) to avoid blocking the event loop.
    Timeouts are added to avoid hanging.
    """
    try:
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True, timeout=15)
        if not status.stdout.strip():
            # No local changes; attempt to push any remote updates
            try:
                push = subprocess.run(["git", "push", "--set-upstream", "origin", "main"], capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired:
                logger.warning("git push timed out")
                return False
            if push.returncode != 0:
                logger.warning(f"git push failed: {push.stderr}")
                return False
            return True

        # There are changes; add, commit, and push
        try:
            add = subprocess.run(["git", "add", "-A"], capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            logger.warning("git add timed out")
            return False
        if add.returncode != 0:
            logger.warning(f"git add failed: {add.stderr}")
            return False
        try:
            commit = subprocess.run(["git", "commit", "-m", commit_message], capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            logger.info("git commit timed out; attempting to push anyway")
            commit = None
        if commit and commit.returncode != 0:
            logger.info(f"git commit exited with code {commit.returncode}; output: {commit.stderr}")
            # proceed to push anyway
        try:
            push = subprocess.run(["git", "push", "--set-upstream", "origin", "main"], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            logger.warning("git push timed out")
            return False
        if push.returncode != 0:
            logger.warning(f"git push failed: {push.stderr}")
            return False
        return True
    except subprocess.TimeoutExpired:
        logger.warning("git status timed out")
        return False
    except Exception as e:
        logger.exception(f"Exception during automated git push: {e}")
        return False


def load_tracked():
    global tracked
    if os.path.exists(TRACKED_JSON):
        try:
            with open(TRACKED_JSON, "r", encoding="utf-8") as f:
                tracked = json.load(f)
                logger.info(f"Loaded {len(tracked)} tracked URLs from {TRACKED_JSON}")
        except Exception as e:
            logger.exception("Failed to load tracked JSON, starting with empty dict")
            tracked = {}
    else:
        tracked = {}


async def save_tracked():
    # run file IO off the event loop
    async with tracked_lock:
        data = tracked.copy()
    def _write():
        with open(TRACKED_JSON, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    await asyncio.to_thread(_write)


def compute_hash(text: str) -> str:
    # Normalize whitespace to reduce false positives from formatting.
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_container_html_and_links(html: str):
    soup = BeautifulSoup(html, "html.parser")
    # Try to find a main content container; fallback to body if not found.
    container = soup.find("main") or soup.find(id="content") or soup.body or soup
    container_html = str(container)
    # Collect absolute/relative hrefs as they appear (string).
    links = set()
    for a in container.find_all("a", href=True):
        links.add(a["href"])
    return container_html, links


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/116.0.5845.188 Safari/537.36"
)
# Include additional common browser headers to better emulate a real browser and avoid simple bot blocks
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://booth.pm/",
    "Connection": "keep-alive",
}


async def check_bot_permissions():
    """Log whether the bot has required guild-level permissions in each guild and warn about message content intent."""
    # Inform about message content intent setting
    try:
        if not intents.message_content:
            logger.warning("Message Content Intent is disabled locally. The mention-based sync listener requires Message Content Intent to read message text.")
    except Exception:
        pass

    required_perms = ("send_messages", "embed_links", "read_message_history")
    for g in bot.guilds:
        try:
            # Prefer cached member; fall back to fetch
            me = g.get_member(bot.user.id) or await g.fetch_member(bot.user.id)
            missing = [p for p in required_perms if not getattr(me.guild_permissions, p, False)]
            if getattr(me.guild_permissions, "administrator", False):
                logger.info(f"Guild {g.name} ({g.id}): bot has Administrator.")
            elif missing:
                logger.warning(f"Guild {g.name} ({g.id}): missing guild perms: {', '.join(missing)}")
            else:
                logger.info(f"Guild {g.name} ({g.id}): has required guild permissions.")
        except Exception as e:
            logger.exception(f"Failed to check permissions for guild {getattr(g, 'id', 'unknown')}: {e}")


@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} (id: {bot.user.id})")
    # load tracked entries from disk
    load_tracked()
    try:
        # register slash commands with Discord (guild-scoped for fast testing if TEST_GUILD_ID is set)
        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            await bot.tree.sync(guild=guild)
            logger.info(f"Synced application commands to guild {TEST_GUILD_ID}.")
        else:
            await bot.tree.sync()
            logger.info("Synced global application commands.")
    except Exception as e:
        logger.warning(f"Failed to sync commands: {e}")

    # Check bot permissions and intent configuration
    try:
        await check_bot_permissions()
    except Exception as e:
        logger.exception(f"Permission check failed: {e}")

    if not monitor_loop.is_running():
        monitor_loop.start()
    logger.info("Monitor loop started.")


@bot.tree.command(name="track", description="Track a Booth URL or a Twitter handle")
@app_commands.choices(platform=[
    app_commands.Choice(name="Booth", value="booth"),
    app_commands.Choice(name="Twitter", value="twitter"),
])
@app_commands.describe(platform="Which platform to track", value="Booth URL or Twitter handle/profile URL")
async def track(interaction: discord.Interaction, platform: app_commands.Choice[str], value: str):
    await interaction.response.defer(thinking=False)
    plat = platform.value.lower()
    if plat == "booth":
        url = value.strip()
        if "booth.pm" not in url:
            await interaction.followup.send("Please provide a valid Booth.pm URL for platform 'booth'.", ephemeral=True)
            return
        async with tracked_lock:
            if url in tracked and tracked[url].get("type") == "booth":
                await interaction.followup.send(f"That Booth URL is already being tracked (channel <#{tracked[url]['channel_id']}>).", ephemeral=True)
                return
            tracked[url] = {
                "type": "booth",
                "channel_id": interaction.channel_id,
                "baseline_hash": None,
                "baseline_links": [],
                "last_checked": None,
            }
        await save_tracked()
        await interaction.followup.send(f"Started tracking Booth URL: {url} in this channel. The first baseline will be established on the next check.", ephemeral=False)
        # DM the configured user to confirm tracking was added
        try:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            await user.send(f"Tracking started for Booth URL: {url} in channel <#{interaction.channel_id}>. Added at <t:{ts_unix}:F>")
        except Exception as e:
            logger.exception(f"Failed to DM user {TARGET_USER_ID} after adding Booth URL: {e}")
        # Kick off an immediate baseline check (no git push)
        async with tracked_lock:
            info = tracked.get(url)
        if info:
            asyncio.create_task(check_and_alert(url, info, do_push=False))
        return

    if plat == "twitter":
        handle = value.strip()
        if handle.startswith("https://") or handle.startswith("http://"):
            try:
                handle = handle.rstrip("/").split("/")[-1]
            except Exception:
                pass
        if handle.startswith("@"):
            handle = handle[1:]
        if not handle:
            await interaction.followup.send("Please provide a valid Twitter handle or profile URL.", ephemeral=True)
            return
        key = f"twitter:{handle}"
        async with tracked_lock:
            if key in tracked and tracked[key].get("type") == "twitter":
                await interaction.followup.send(f"That Twitter handle is already being tracked (channel <#{tracked[key]['channel_id']}>).", ephemeral=True)
                return
            tracked[key] = {
                "type": "twitter",
                "handle": handle,
                "url": f"https://twitter.com/{handle}",
                "channel_id": interaction.channel_id,
                "baseline_hash": None,
                "baseline_links": [],
                "last_checked": None,
            }
        await save_tracked()
        await interaction.followup.send(f"Started tracking Twitter account: @{handle} in this channel. The first baseline will be established on the next check.", ephemeral=False)
        # DM the configured user to confirm tracking was added
        try:
            user = await bot.fetch_user(TARGET_USER_ID)
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            await user.send(f"Tracking started for Twitter account: @{handle} (https://twitter.com/{handle}) in channel <#{interaction.channel_id}>. Added at <t:{ts_unix}:F>")
        except Exception as e:
            logger.exception(f"Failed to DM user {TARGET_USER_ID} after adding Twitter handle: {e}")
        # Kick off an immediate baseline check (no git push)
        async with tracked_lock:
            info = tracked.get(key)
        if info:
            asyncio.create_task(check_and_alert(key, info, do_push=False))
        return

    await interaction.followup.send("Unknown platform. Choose 'booth' or 'twitter'.", ephemeral=True)
@bot.tree.command(name="list", description="List all tracked Booth.pm URLs")
async def list_tracked(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    async with tracked_lock:
        if not tracked:
            await interaction.followup.send("No URLs are currently being tracked.", ephemeral=True)
            return
        lines = []
        for url, info in tracked.items():
            last = info.get("last_checked") or "never"
            lines.append(f"{url} — channel <#{info['channel_id']}> — last checked: {last}")
        msg = "\n".join(lines)
    # If too long, send as a file; otherwise send as message
    if len(msg) > 1900:
        await interaction.followup.send("Tracked URLs (as file):", files=[discord.File(fp=bytes(msg, "utf-8"), filename="tracked.txt")])
    else:
        await interaction.followup.send(f"Tracked URLs:\n{msg}", ephemeral=True)


@bot.tree.command(name="untrack", description="Stop tracking a Booth.pm URL")
@app_commands.describe(url="Booth.pm URL to stop tracking")
async def untrack(interaction: discord.Interaction, url: str):
    await interaction.response.defer(thinking=False)
    async with tracked_lock:
        if url not in tracked:
            await interaction.followup.send("That URL is not being tracked.", ephemeral=True)
            return
        del tracked[url]
    await save_tracked()
    await interaction.followup.send(f"Stopped tracking {url}.", ephemeral=False)


@bot.tree.command(name="invite", description="Get an OAuth2 invite link to add the bot with Administrator permissions")
async def invite(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    # Use application_id when available, otherwise fall back to bot user id
    client_id = bot.application_id or (bot.user.id if bot.user else None)
    if not client_id:
        await interaction.followup.send("Unable to determine bot client ID right now; try again after the bot is ready.", ephemeral=True)
        return
    invite_url = f"https://discord.com/oauth2/authorize?client_id={client_id}&permissions=8&scope=bot%20applications.commands"
    await interaction.followup.send(f"Invite link (Admin perms): {invite_url}", ephemeral=True)


# Admin-only helper: sync application commands to THIS guild immediately.
@bot.tree.command(name="sync", description="Sync slash commands to this guild (admin only)")
async def sync_commands(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    # Allow guild administrators or configured TARGET_USER_ID to run this
    try:
        is_admin = False
        if interaction.guild and interaction.user:
            member = interaction.guild.get_member(interaction.user.id)
            if member:
                is_admin = member.guild_permissions.administrator
    except Exception:
        is_admin = False
    if not is_admin and interaction.user.id != TARGET_USER_ID:
        await interaction.followup.send("You must be a server administrator (or the configured owner) to run this.", ephemeral=True)
        return
    if not interaction.guild:
        await interaction.followup.send("This command must be run in a guild channel.", ephemeral=True)
        return
    try:
        await bot.tree.sync(guild=interaction.guild)
        await interaction.followup.send(f"Synced commands to guild {interaction.guild.id}.", ephemeral=True)
    except Exception as e:
        logger.exception(f"Failed to sync commands to guild {interaction.guild.id}: {e}")
        await interaction.followup.send(f"Failed to sync commands: {e}", ephemeral=True)


# Owner Cog: listen for a mention + "sync" message and run bot.tree.sync()
class Owner(commands.Cog, name="Owner"):
    def __init__(self, bot_instance) -> None:
        self.bot = bot_instance

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Ignore bots
        if message.author.bot:
            return
        # Only allow the configured owner or server admins to invoke this
        # Determine admin status from the author object directly (avoid relying on guild member cache)
        is_admin = False
        if message.guild and isinstance(message.author, discord.Member):
            try:
                is_admin = message.author.guild_permissions.administrator
            except Exception:
                is_admin = False
        if not (message.author.id == TARGET_USER_ID or is_admin):
            return
        # Check for mention + 'sync' (case-insensitive)
        if self.bot.user and self.bot.user.mentioned_in(message) and message.content.strip().lower().endswith('sync'):
            try:
                # Run guild sync if in guild, else global
                if message.guild:
                    synced = await self.bot.tree.sync(guild=message.guild)
                else:
                    synced = await self.bot.tree.sync()
                await message.channel.send(f"Successfully synced {len(synced)} command(s).")
            except Exception as e:
                logger.exception(f"Owner sync failed: {e}")
                await message.channel.send(f"Sync failed: {e}")


# Register the cog
try:
    bot.add_cog(Owner(bot))
except Exception:
    # If add_cog fails during import time, defer adding until on_ready
    async def _add_owner_cog_on_ready():
        await bot.wait_until_ready()
        bot.add_cog(Owner(bot))
    asyncio.create_task(_add_owner_cog_on_ready())



@bot.tree.command(name="test", description="Trigger a test: run immediate checks for all tracked items")
@app_commands.describe(url="Optional URL or handle to check immediately (overrides tracked list)")
async def test(interaction: discord.Interaction, url: str = None):
    await interaction.response.defer(thinking=False)

    results = []
    # If a url/handle provided, perform a single check for that value (try to map to tracked key)
    if url:
        # try exact match first
        async with tracked_lock:
            if url in tracked:
                info = tracked[url]
                changed = await check_and_alert(url, info, do_push=False)
                results.append((url, changed))
            else:
                # try twitter key form
                candidate = url
                if candidate.startswith("@"):
                    candidate = candidate[1:]
                tkey = f"twitter:{candidate}"
                if tkey in tracked:
                    info = tracked[tkey]
                    changed = await check_and_alert(tkey, info, do_push=False)
                    results.append((tkey, changed))
                else:
                    # treat as raw URL and perform an on-the-fly fetch/compare against no baseline (will set baseline)
                    # We'll create a temp info dict and run check_and_alert which will establish baseline and not alert.
                    temp_info = {"type": "ad-hoc", "channel_id": interaction.channel_id}
                    # allow check_and_alert to set baseline in tracked if desired? we'll just run without storing.
                    changed = await check_and_alert(url, temp_info, do_push=False)
                    results.append((url, changed))
    else:
        # Run checks for all tracked items
        async with tracked_lock:
            items = list(tracked.items())
        for key, info in items:
            try:
                changed = await asyncio.wait_for(check_and_alert(key, info, do_push=False), timeout=30)
            except asyncio.TimeoutError:
                logger.warning(f"Timed out checking {key} during /test")
                changed = False
            results.append((key, changed))

    # Summarize results
    changed_items = [k for k, v in results if v]
    if changed_items:
        summary_msg = f"Test completed. Changes detected for: {', '.join(changed_items)}"
        await interaction.followup.send(summary_msg, ephemeral=True)
    else:
        summary_msg = "Test completed. No changes detected."
        await interaction.followup.send(summary_msg, ephemeral=True)

    # Also DM the configured user with the test summary and a Discord-formatted timestamp
    try:
        user = await bot.fetch_user(TARGET_USER_ID)
        ts_unix = int(datetime.now(timezone.utc).timestamp())
        dm_text = f"{summary_msg}\nTest run completed at <t:{ts_unix}:F>"
        # Include list of checked items and their results (brief)
        if results:
            lines = [f"{k}: {'changed' if v else 'no change'}" for k, v in results]
            dm_text += "\n\nDetails:\n" + "\n".join(lines)
        await user.send(dm_text)
    except Exception as e:
        logger.exception(f"Failed to DM user {TARGET_USER_ID} with /test summary: {e}")


async def check_and_alert(url_key: str, info: dict, do_push: bool = True) -> bool:
    """Check a single tracked item (url_key is the dict key). Returns True if change detected and alert sent.
    do_push: if True, run automated git push when change detected. Set False for /test or dry runs.
    """
    # Determine fetch URL: for twitter entries we store info['url'], otherwise url_key is the URL
    fetch_url = info.get("url") or url_key
    channel_id = info.get("channel_id")

    # Fetch page off the event loop to avoid blocking (http_requests is blocking)
    try:
        def _get():
            return http_requests.get(fetch_url, headers=REQUEST_HEADERS, timeout=15, allow_redirects=True)
        resp = await asyncio.to_thread(_get)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        logger.warning(f"Failed to fetch {fetch_url}: {e}")
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["last_checked"] = datetime.now(timezone.utc).isoformat()
        await save_tracked()
        return False

    container_html, links = extract_container_html_and_links(html)
    new_hash = compute_hash(container_html)

    changed = False
    reason = None

    baseline_hash = info.get("baseline_hash")
    baseline_links = set(info.get("baseline_links", []))

    if baseline_hash is None:
        # establish baseline silently
        logger.info(f"Establishing baseline for {url_key} (fetch {fetch_url})")
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["baseline_hash"] = new_hash
                tracked[url_key]["baseline_links"] = list(links)
                tracked[url_key]["last_checked"] = datetime.now(timezone.utc).isoformat()
        await save_tracked()
        return False

    if new_hash != baseline_hash:
        changed = True
        reason = "content_hash_changed"
    if links != baseline_links:
        changed = True
        reason = (reason + "+links_changed") if reason else "links_changed"

    if not changed:
        async with tracked_lock:
            if url_key in tracked:
                tracked[url_key]["last_checked"] = datetime.now(timezone.utc).isoformat()
        await save_tracked()
        logger.debug(f"No change for {url_key}")
        return False

    # Update baseline and notify
    logger.info(f"Change detected for {url_key} (reason: {reason}). Sending alert to channel {channel_id}.")
    async with tracked_lock:
        if url_key in tracked:
            tracked[url_key]["baseline_hash"] = new_hash
            tracked[url_key]["baseline_links"] = list(links)
            tracked[url_key]["last_checked"] = datetime.now(timezone.utc).isoformat()
    await save_tracked()

    # Send alert to channel
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            logger.warning(f"Unable to fetch channel {channel_id} to send alert: {e}")
            channel = None

    # Send alert to channel if available, include Discord-formatted timestamp
    ts_unix = int(datetime.now(timezone.utc).timestamp())
    if channel is not None:
        try:
            await channel.send(f"An update or new item has been detected!\n{fetch_url}\nDetected at <t:{ts_unix}:F>")
        except Exception as e:
            logger.exception(f"Failed to send channel alert for {fetch_url}: {e}")
    else:
        logger.warning(f"No channel available to send alert for {fetch_url}; continuing to DM owner.")

    # Always attempt to DM the configured user with the update and Discord-formatted timestamp
    try:
        user = await bot.fetch_user(TARGET_USER_ID)
        dm_text = f"An update or new item has been detected!\n{fetch_url}\nDetected at <t:{ts_unix}:F>\nReason: {reason}"
        await user.send(dm_text)
    except Exception as e:
        logger.exception(f"Failed to send DM to user {TARGET_USER_ID}: {e}")

    # Automated git push (only if allowed)
    commit_msg = f"Automated commit: update detected for {fetch_url} at {datetime.now(timezone.utc).isoformat()}"
    if do_push:
        try:
            push_ok = await asyncio.to_thread(run_git_push, commit_msg)
            if push_ok:
                logger.info("Automated git push succeeded.")
            else:
                logger.warning("Automated git push failed.")
        except Exception as e:
            logger.exception(f"Exception while running automated git push: {e}")
    else:
        logger.info("Skipping automated git push (do_push=False)")

    return True


@tasks.loop(seconds=30.0)
async def monitor_loop():
    async with tracked_lock:
        items = list(tracked.items())
    if not items:
        logger.debug("No URLs to monitor.")
        return
    logger.info(f"Checking {len(items)} tracked URLs...")
    for url_key, info in items:
        try:
            # enforce per-check timeout so a single slow site doesn't block the loop
            try:
                await asyncio.wait_for(check_and_alert(url_key, info, do_push=True), timeout=30)
            except asyncio.TimeoutError:
                logger.warning(f"Timed out checking {url_key}")
        except Exception as e:
            logger.exception(f"Error while checking {url_key}: {e}")


@monitor_loop.before_loop
async def before_monitor():
    await bot.wait_until_ready()
    logger.info("Monitor loop waiting until bot ready.")


if __name__ == "__main__":
    if DISCORD_BOT_TOKEN == "YOUR_DISCORD_BOT_TOKEN_HERE":
        print("Please set DISCORD_BOT_TOKEN at the top of this file and restart.")
    else:
        bot.run(DISCORD_BOT_TOKEN)

