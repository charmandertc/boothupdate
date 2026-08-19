"""
send_and_push.py

Quick helper script:
- Sends a DM message to a specific Discord user ID and then sends a follow-up "update" DM.
- After sending messages, optionally stages/commits changes and pushes to GitHub.

Usage:
  Set DISCORD_BOT_TOKEN environment variable or edit the placeholder in this file.
  python send_and_push.py --message "Hello" --commit "Automated commit message"

Note: This script uses a placeholder token by default; do NOT commit real tokens.
"""

import argparse
import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone

import discord

# Replace with your token or set the DISCORD_BOT_TOKEN env var before running
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "YOUR_DISCORD_BOT_TOKEN_HERE")
TARGET_USER_ID = 338121245193404416  # user to DM

# Configure intents (message_content not strictly required for DMs but set for completeness)
intents = discord.Intents.default()
intents.message_content = True


def run_git_push(commit_message: str):
    """Stage, commit (if changes), and push to origin/main using local git credentials.
    This uses the system git executable; ensure git/gh are configured for non-interactive auth.
    """
    try:
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True)
        if not status.stdout.strip():
            print("No changes to commit. Attempting to push any remote updates (if needed).")
            push = subprocess.run(["git", "push", "--set-upstream", "origin", "main"], capture_output=True, text=True)
            print(push.stdout)
            if push.returncode != 0:
                print("git push failed:", push.stderr, file=sys.stderr)
                return False
            return True

        # There are changes; add, commit, and push
        add = subprocess.run(["git", "add", "-A"], capture_output=True, text=True)
        if add.returncode != 0:
            print("git add failed:", add.stderr, file=sys.stderr)
            return False
        commit = subprocess.run(["git", "commit", "-m", commit_message], capture_output=True, text=True)
        # commit may fail if nothing to commit (race) but check return code
        if commit.returncode != 0:
            print("git commit failed or nothing to commit:", commit.stderr)
            # continue to push anyway
        push = subprocess.run(["git", "push", "--set-upstream", "origin", "main"], capture_output=True, text=True)
        print(push.stdout)
        if push.returncode != 0:
            print("git push failed:", push.stderr, file=sys.stderr)
            return False
        return True
    except Exception as e:
        print("Exception while running git commands:", e, file=sys.stderr)
        return False


async def send_and_notify(token: str, user_id: int, message: str):
    """Create a short-lived discord client to send a DM and an update DM."""
    if token == "YOUR_DISCORD_BOT_TOKEN_HERE":
        print("Please set DISCORD_BOT_TOKEN environment variable or edit the placeholder in this file.")
        return False

    client = discord.Client(intents=intents)

    send_result = {"ok": False, "error": None}

    @client.event
    async def on_ready():
        try:
            print(f"Logged in as {client.user} (id: {client.user.id}). Sending DM to {user_id}...")
            user = await client.fetch_user(user_id)
            # Primary message
            await user.send(message)
            # Follow-up update message
            ts_unix = int(datetime.now(timezone.utc).timestamp())
            await user.send(f"Update: message delivered at <t:{ts_unix}:F>")
            send_result['ok'] = True
        except Exception as e:
            send_result['error'] = str(e)
            print("Error sending DM:", e, file=sys.stderr)
        finally:
            # Logout after a short delay to ensure messages are dispatched
            await asyncio.sleep(1)
            await client.close()

    try:
        await client.start(token)
    except Exception as e:
        print("Failed to start Discord client:", e, file=sys.stderr)
        return False

    return send_result['ok']


def main():
    parser = argparse.ArgumentParser(description="Send DM to a user and optionally push git changes.")
    parser.add_argument("--message", "-m", required=True, help="Message to send to the user")
    parser.add_argument("--commit", "-c", default=None, help="Commit message for automated git commit")
    args = parser.parse_args()

    token = DISCORD_BOT_TOKEN
    if token == "YOUR_DISCORD_BOT_TOKEN_HERE":
        env_token = os.getenv("DISCORD_BOT_TOKEN")
        if env_token:
            token = env_token

    loop = asyncio.get_event_loop()
    ok = loop.run_until_complete(send_and_notify(token, TARGET_USER_ID, args.message))

    if not ok:
        print("Failed to send message via Discord.")
        sys.exit(1)

    print("Messages sent successfully.")

    if args.commit:
        commit_msg = args.commit
    else:
        commit_msg = f"Automated commit: DM sent to {TARGET_USER_ID} at {datetime.now(timezone.utc).isoformat()}"

    pushed = run_git_push(commit_msg)
    if pushed:
        print("Git push completed successfully.")
    else:
        print("Git push failed. See output above.")


if __name__ == "__main__":
    main()
