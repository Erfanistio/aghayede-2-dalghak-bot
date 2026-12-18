"""
Watches a YouTube channel and reposts every new episode to a Telegram channel
as a streamable video plus a separate MP3, each with a link to the original.

Uploads go through MTProto (Telethon) with a bot token, so files up to 2 GB
work, unlike the 50 MB limit of the HTTP Bot API.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from yt_dlp import YoutubeDL

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

log = logging.getLogger("podcast-bot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "posted.json"
WORK_DIR = ROOT / "downloads"
COOKIES_FILE = ROOT / "cookies.txt"

TG_LIMIT = 1950 * 1024 * 1024  # stay safely under Telegram's 2 GB cap
HEIGHTS = [720, 480, 360]  # resolutions to try, best first, until the file fits


def env(name: str, default: str | None = None, required: bool = True) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"Missing required setting: {name}")
    return value or ""


YT_CHANNEL = env("YT_CHANNEL")
CHECK_LATEST = int(env("CHECK_LATEST", "15"))
# Only videos whose title contains this text count as episodes (empty = all videos).
TITLE_FILTER = env("TITLE_FILTER", "", required=False).strip()
BACKFILL = int(env("BACKFILL", "1"))  # on first run, how many recent episodes to post
MAX_PER_RUN = int(env("MAX_PER_RUN", "3"))
AUDIO_BITRATE = env("AUDIO_BITRATE", "128k")
DRY_RUN = env("DRY_RUN", "0", required=False) == "1"


# ---------- state ----------

def load_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- YouTube ----------

def channel_videos_url(value: str) -> str:
    value = value.strip()
    if value.startswith("@"):
        return f"https://www.youtube.com/{value}/videos"
    if value.startswith("UC") and "/" not in value:
        return f"https://www.youtube.com/channel/{value}/videos"
    value = value.rstrip("/")
    if re.search(r"/(videos|streams|shorts|playlist\?.*)$", value) or "list=" in value:
        return value
    return value + "/videos"


def ydl_base() -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True}
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts


def list_latest() -> list[dict]:
    """Newest first."""
    opts = ydl_base() | {"extract_flat": "in_playlist", "playlistend": CHECK_LATEST}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(channel_videos_url(YT_CHANNEL), download=False)
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    if TITLE_FILTER:
        entries = [e for e in entries if TITLE_FILTER in (e.get("title") or "")]
    return entries


def fetch_info(video_id: str) -> dict:
    with YoutubeDL(ydl_base()) as ydl:
        return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)


def download_video(video_id: str, workdir: Path) -> tuple[Path, dict]:
    url = f"https://www.youtube.com/watch?v={video_id}"
    for height in HEIGHTS:
        # Prefer H.264 + AAC so the video streams inline on every Telegram client.
        fmt = (
            f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/b"
        )
        opts = ydl_base() | {
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": str(workdir / f"{video_id}_{height}p.%(ext)s"),
            "writethumbnail": True,
            "postprocessors": [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}],
            "retries": 10,
            "fragment_retries": 10,
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        path = Path(info["requested_downloads"][0]["filepath"])
        size = path.stat().st_size
        log.info("Downloaded %s at <=%sp: %.1f MB", video_id, height, size / 2**20)
        if size <= TG_LIMIT:
            return path, info
        log.info("Too large for Telegram, retrying at a lower resolution")
        path.unlink()
    raise RuntimeError(f"{video_id}: even the lowest resolution is over 2 GB")


# ---------- ffmpeg ----------

def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def extract_audio(video: Path, out: Path, info: dict) -> Path:
    ffmpeg(
        "-i", str(video), "-vn", "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE,
        "-metadata", f"title={info.get('title', '')}",
        "-metadata", f"artist={info.get('uploader', '')}",
        str(out),
    )
    return out


def make_thumb(workdir: Path, video_id: str) -> Path | None:
    """Telegram wants a JPEG no wider than 320px and under 200 KB."""
    source = next(iter(sorted(workdir.glob(f"{video_id}_*.jpg"))), None)
    if not source:
        return None
    out = workdir / f"{video_id}_thumb_tg.jpg"
    ffmpeg("-i", str(source), "-vf", "scale=320:-2", "-q:v", "4", str(out))
    return out


def safe_name(text: str, limit: int = 80) -> str:
    text = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", text).strip()
    return text[:limit].strip() or "episode"


# ---------- Telegram ----------

class Telegram:
    def __init__(self) -> None:
        self.client = None
        self.entity = None

    async def connect(self):
        if self.client:
            return
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        self.client = TelegramClient(StringSession(), int(env("TG_API_ID")), env("TG_API_HASH"))
        await self.client.start(bot_token=env("TG_BOT_TOKEN"))
        target = env("TG_CHANNEL").strip()
        if re.fullmatch(r"-?\d+", target):
            target = int(target)
        self.entity = await self.client.get_entity(target)
        log.info("Connected to Telegram, posting to %s", getattr(self.entity, "title", target))

    async def close(self):
        if self.client:
            await self.client.disconnect()

    @staticmethod
    def progress(label: str):
        last = {"pct": -10}

        def cb(sent: int, total: int):
            pct = int(sent * 100 / total) if total else 100
            if pct >= last["pct"] + 10:
                last["pct"] = pct
                log.info("Uploading %s: %d%%", label, pct)

        return cb

    async def send_video(self, path: Path, info: dict, caption: str, thumb: Path | None):
        from telethon.tl.types import DocumentAttributeVideo

        await self.client.send_file(
            self.entity,
            str(path),
            caption=caption,
            parse_mode="html",
            thumb=str(thumb) if thumb else None,
            supports_streaming=True,
            attributes=[DocumentAttributeVideo(
                duration=int(info.get("duration") or 0),
                w=int(info.get("width") or 0),
                h=int(info.get("height") or 0),
                supports_streaming=True,
            )],
            progress_callback=self.progress("video"),
        )

    async def send_audio(self, path: Path, info: dict, caption: str, thumb: Path | None):
        from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

        await self.client.send_file(
            self.entity,
            str(path),
            caption=caption,
            parse_mode="html",
            thumb=str(thumb) if thumb else None,
            attributes=[
                DocumentAttributeAudio(
                    duration=int(info.get("duration") or 0),
                    title=info.get("title"),
                    performer=info.get("uploader"),
                ),
                DocumentAttributeFilename(path.name),
            ],
            progress_callback=self.progress("audio"),
        )


def build_caption(info: dict) -> str:
    title = html.escape(info.get("title") or "")
    url = f"https://www.youtube.com/watch?v={info['id']}"
    return f"<b>{title}</b>\n\n<a href=\"{url}\">YouTube</a>"


# ---------- main ----------

async def process(video_id: str, state: dict, tg: Telegram) -> None:
    done = set(state["posted"].get(video_id, []))
    workdir = WORK_DIR / video_id
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        video_path, info = download_video(video_id, workdir)
        caption = build_caption(info)
        thumb = make_thumb(workdir, video_id)
        await tg.connect()

        if "video" not in done:
            await tg.send_video(video_path, info, caption, thumb)
            done.add("video")
            state["posted"][video_id] = sorted(done)
            save_state(state)

        if "audio" not in done:
            mp3 = extract_audio(video_path, workdir / f"{safe_name(info.get('title', video_id))}.mp3", info)
            await tg.send_audio(mp3, info, caption, thumb)
            done.add("audio")
            state["posted"][video_id] = sorted(done)
            save_state(state)

        log.info("Posted %s: %s", video_id, info.get("title"))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def main() -> int:
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is not installed or not on PATH")

    cookies = os.environ.get("YT_COOKIES")
    if cookies and not COOKIES_FILE.exists():
        COOKIES_FILE.write_text(cookies, encoding="utf-8")

    entries = list_latest()
    log.info("Found %d recent videos on the channel", len(entries))

    state = load_state()
    if state is None:
        # First run: mark the back catalogue as seen and post only the newest BACKFILL.
        state = {"posted": {}}
        for e in entries[BACKFILL:]:
            state["posted"][e["id"]] = ["video", "audio"]
        log.info("First run: posting the newest %d episode(s), skipping the rest", BACKFILL)
        if not DRY_RUN:
            save_state(state)

    pending = [
        e for e in reversed(entries)  # oldest first, so the channel stays in order
        if set(state["posted"].get(e["id"], [])) != {"video", "audio"}
        and e.get("live_status") not in ("is_upcoming", "is_live")
    ][:MAX_PER_RUN]

    if not pending:
        log.info("No new episodes")
        return 0

    for e in pending:
        log.info("New episode: %s  %s", e["id"], e.get("title"))
    if DRY_RUN:
        log.info("DRY_RUN=1, not downloading or posting")
        return 0

    tg = Telegram()
    failures = 0
    try:
        for e in pending:
            try:
                info = fetch_info(e["id"])
                if info.get("live_status") in ("is_upcoming", "is_live", "post_live"):
                    log.info("Skipping %s for now (live status: %s)", e["id"], info["live_status"])
                    continue
                await process(e["id"], state, tg)
            except Exception:
                failures += 1
                log.exception("Failed to process %s, will retry next run", e["id"])
    finally:
        await tg.close()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
