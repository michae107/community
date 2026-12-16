import io
import json
from functools import cache
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP
from PIL import Image

CONFIG_DIR = Path.home() / ".config" / "discord-mcp"
WEBHOOK_FILE = CONFIG_DIR / "webhook_url"
BOT_TOKEN_FILE = CONFIG_DIR / "bot_token"
API = "https://discord.com/api/v10"
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES_PER_MESSAGE = 10
MAX_TEXT = 2000

mcp = FastMCP("discord")
client = httpx.Client(timeout=120)


def read_secret(path: Path, what: str) -> str:
    if not path.exists() or not path.read_text().strip():
        raise RuntimeError(f"No {what} configured. Put it in {path}.")
    return path.read_text().strip()


def webhook_url() -> str:
    return read_secret(WEBHOOK_FILE, "webhook URL")


def bot_headers() -> dict:
    token = read_secret(BOT_TOKEN_FILE, "bot token")
    return {"Authorization": f"Bot {token}"}


@cache
def home_channel() -> dict:
    response = client.get(webhook_url())
    response.raise_for_status()
    return response.json()


def bot_get(path: str, params: dict | None = None):
    response = client.get(API + path, headers=bot_headers(), params=params)
    if response.status_code >= 300:
        raise RuntimeError(f"Discord returned {response.status_code}: {response.text[:500]}")
    return response.json()


def fit_under_limit(path: Path) -> tuple[str, bytes]:
    data = path.read_bytes()
    if len(data) <= MAX_FILE_BYTES:
        return path.name, data
    image = Image.open(io.BytesIO(data)).convert("RGB")
    for quality in (92, 85, 75):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality)
        if buffer.tell() <= MAX_FILE_BYTES:
            return path.stem + ".jpg", buffer.getvalue()
    image.thumbnail((2560, 2560))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=85)
    return path.stem + ".jpg", buffer.getvalue()


def chunk_text(text: str) -> list[str]:
    chunks = []
    while len(text) > MAX_TEXT:
        cut = text.rfind("\n", 0, MAX_TEXT)
        if cut <= 0:
            cut = MAX_TEXT
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def send(payload: dict, files: dict, channel_id: str, thread_id: str) -> None:
    form = {"payload_json": json.dumps(payload)}
    if channel_id:
        target = thread_id or channel_id
        response = client.post(
            f"{API}/channels/{target}/messages", headers=bot_headers(), data=form, files=files or None
        )
    else:
        params = {"wait": "true"}
        if thread_id:
            params["thread_id"] = thread_id
        response = client.post(webhook_url(), params=params, data=form, files=files or None)
    if response.status_code >= 300:
        raise RuntimeError(f"Discord returned {response.status_code}: {response.text[:500]}")


@mcp.tool()
def post_images(paths: list[str], message: str = "", channel_id: str = "", thread_id: str = "") -> str:
    """Post local image files (renders, screenshots, contact sheets) to the team's Discord.

    paths: absolute paths to image files; more than 10 are split across several messages.
    message: optional text shown above the images (Discord markdown, up to 2000 characters).
    channel_id: optional channel to post in as the bot; empty posts to the default channel through the webhook.
    thread_id: optional thread ID to post into.
    Images over 10 MB are re-encoded as JPEG so Discord accepts them.
    """
    files = [Path(p).expanduser() for p in paths]
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        return "Not found: " + ", ".join(missing)
    if not files:
        return "No paths given."
    batches = [files[i : i + MAX_FILES_PER_MESSAGE] for i in range(0, len(files), MAX_FILES_PER_MESSAGE)]
    for index, batch in enumerate(batches):
        multipart = {}
        attachments = []
        for slot, path in enumerate(batch):
            name, data = fit_under_limit(path)
            multipart[f"files[{slot}]"] = (name, data)
            attachments.append({"id": slot, "filename": name})
        payload = {"content": message[:MAX_TEXT] if index == 0 else "", "attachments": attachments}
        send(payload, multipart, channel_id, thread_id)
    return f"Posted {len(files)} image(s) in {len(batches)} message(s)."


@mcp.tool()
def send_message(text: str, channel_id: str = "", thread_id: str = "") -> str:
    """Send a text message to the team's Discord. Long text is split into several messages.

    channel_id: optional channel to post in as the bot; empty posts to the default channel through the webhook.
    thread_id: optional thread ID to post into.
    """
    chunks = chunk_text(text)
    for chunk in chunks:
        send({"content": chunk}, {}, channel_id, thread_id)
    return f"Sent {len(chunks)} message(s)."


@mcp.tool()
def read_messages(channel_id: str = "", limit: int = 20, before: str = "") -> str:
    """Read recent messages from a Discord channel or thread, oldest first. Needs the bot token.

    channel_id: channel or thread ID; empty reads the default (webhook) channel.
    limit: how many messages, 1 to 100.
    before: optional message ID to page back from.
    Each line gives the message ID, time, author, text, and any attachment URLs.
    """
    target = channel_id or home_channel()["channel_id"]
    params = {"limit": max(1, min(limit, 100))}
    if before:
        params["before"] = before
    messages = bot_get(f"/channels/{target}/messages", params)
    lines = []
    for message in reversed(messages):
        author = message["author"].get("global_name") or message["author"]["username"]
        text = message.get("content", "")
        urls = " ".join(a["url"] for a in message.get("attachments", []))
        line = f"[{message['id']}] {message['timestamp'][:16]} {author}: {text}"
        if urls:
            line += f" (attachments: {urls})"
        lines.append(line)
    return "\n".join(lines) or "No messages."


@mcp.tool()
def list_channels() -> str:
    """List the server's text channels and active threads with their IDs. Needs the bot token."""
    guild_id = home_channel()["guild_id"]
    channels = bot_get(f"/guilds/{guild_id}/channels")
    categories = {c["id"]: c["name"] for c in channels if c["type"] == 4}
    lines = [
        f"{c['id']}  #{c['name']}" + (f"  ({categories[c['parent_id']]})" if c.get("parent_id") in categories else "")
        for c in sorted(channels, key=lambda c: c.get("position", 0))
        if c["type"] in (0, 5, 15)
    ]
    threads = bot_get(f"/guilds/{guild_id}/threads/active").get("threads", [])
    lines += [f"{t['id']}  thread: {t['name']}" for t in threads]
    default = home_channel()["channel_id"]
    return f"Default channel: {default}\n" + "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
