"""
Watches the podcast's YouTube playlist/channel and reposts every new episode to
a Telegram channel.

Supports two upload modes:
1. Bot-token-only mode (default when TG_API_ID / TG_API_HASH are not set):
   Uses the standard Telegram HTTP Bot API (50 MB per file limit) and posts:
   - Plan A: Full 720p MP4 + MP3 uploaded to GitHub Releases, plus updates
             docs/episodes.json for the GitHub Pages online player
   - Full-episode MP3 audio (< 49 MB)
   - Plan C: Single full-episode compressed MP4 (< 49 MB, inline streamable)
   - Plan B: Lossless 720p MP4 split into < 49 MB parts (inline streamable)
2. MTProto mode (optional, if TG_API_ID + TG_API_HASH are added and
   UPLOAD_MODE=mtproto): uploads the single full 720p MP4 (up to 2 GB) + MP3.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import requests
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
EPISODES_FILE = ROOT / "docs" / "episodes.json"
WORK_DIR = ROOT / "downloads"
COOKIES_FILE = ROOT / "cookies.txt"

# Telegram's HTTP Bot API caps uploads at 50 MB. Keep every file strictly under
# 49,000,000 decimal bytes (~46.7 MiB) so multipart uploads never hit 413.
BOT_API_MAX_BYTES = 49_000_000
SEGMENT_TARGET_BYTES = 38_000_000  # headroom for VBR bitrate spikes
MTPROTO_MAX_BYTES = 1950 * 1024 * 1024
HEIGHTS = [720, 480, 360]


def env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        value = default
    if required and not value:
        sys.exit(f"Missing required setting: {name}")
    return value or ""


YT_CHANNEL = env(
    "YT_CHANNEL",
    "https://www.youtube.com/playlist?list=PLloxaHk5Fltl8mNp0drcYwd3X9CBAdTlY",
    required=True,
)
CHECK_LATEST = int(env("CHECK_LATEST", "15"))
TITLE_FILTER = env("TITLE_FILTER", "").strip()
BACKFILL = int(env("BACKFILL", "1"))
MAX_PER_RUN = int(env("MAX_PER_RUN", "2"))
DRY_RUN = env("DRY_RUN", "0") == "1"
UPLOAD_MODE = env("UPLOAD_MODE", "auto").lower()  # auto | bot_api | mtproto

GITHUB_TOKEN = env("GITHUB_TOKEN") or env("GH_TOKEN")
GITHUB_REPO = env("GITHUB_REPO") or env("GITHUB_REPOSITORY")
PAGES_BASE_URL = env("PAGES_BASE_URL").rstrip("/")


def use_mtproto() -> bool:
    has_creds = bool(env("TG_API_ID") and env("TG_API_HASH"))
    if UPLOAD_MODE == "mtproto":
        if not has_creds:
            sys.exit("UPLOAD_MODE=mtproto requires TG_API_ID and TG_API_HASH")
        return True
    if UPLOAD_MODE == "bot_api":
        return False
    return has_creds


def required_steps() -> set[str]:
    if use_mtproto():
        return {"audio", "video_full"}
    return {"audio", "video_low", "video_parts"}


# ---------- state & episodes catalog ----------

def load_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def load_episodes() -> list[dict]:
    if not EPISODES_FILE.exists():
        return []
    try:
        data = json.loads(EPISODES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_episode_entry(entry: dict) -> None:
    episodes = [e for e in load_episodes() if e.get("id") != entry["id"]]
    episodes.insert(0, entry)
    episodes.sort(key=lambda e: (e.get("published") or "", e.get("added_at") or ""), reverse=True)
    EPISODES_FILE.parent.mkdir(parents=True, exist_ok=True)
    EPISODES_FILE.write_text(json.dumps(episodes, ensure_ascii=False, indent=2), encoding="utf-8")


def pages_player_url(video_id: str) -> str | None:
    base = PAGES_BASE_URL
    if not base and GITHUB_REPO and "/" in GITHUB_REPO:
        owner, repo = GITHUB_REPO.split("/", 1)
        base = f"https://{owner.lower()}.github.io/{repo}"
    if not base:
        return None
    return f"{base}/?v={quote(video_id)}"


# ---------- YouTube ----------

def channel_videos_url(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"PL[\w-]+", value):
        return f"https://www.youtube.com/playlist?list={value}"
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
        # Prefer H.264 + AAC so the video streams inline on every browser & Telegram client.
        fmt = (
            f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/b"
        )
        opts = ydl_base() | {
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": str(workdir / f"{video_id}_{height}p_raw.%(ext)s"),
            "writethumbnail": True,
            "postprocessors": [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}],
            "retries": 10,
            "fragment_retries": 10,
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        raw_path = Path(info["requested_downloads"][0]["filepath"])
        size = raw_path.stat().st_size
        log.info("Downloaded %s at <=%sp: %.1f MB", video_id, height, size / 2**20)
        if size <= MTPROTO_MAX_BYTES:
            fast_path = workdir / f"{video_id}_{height}p.mp4"
            ffmpeg("-i", str(raw_path), "-c", "copy", "-movflags", "+faststart", str(fast_path))
            raw_path.unlink(missing_ok=True)
            return fast_path, info
        log.info("Over 1.95 GB, retrying at a lower resolution")
        raw_path.unlink(missing_ok=True)
    raise RuntimeError(f"{video_id}: even the lowest resolution is over 2 GB")


# ---------- ffmpeg & media processing ----------

def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def probe_media(path: Path) -> dict:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(res.stdout or "{}")
    duration = float((data.get("format") or {}).get("duration") or 0)
    width = height = 0
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and not width:
            width = int(s.get("width") or 0)
            height = int(s.get("height") or 0)
    return {"duration": duration, "width": width, "height": height}


def choose_mp3_bitrate(duration_sec: float, fit_bot_api: bool) -> str:
    if not fit_bot_api:
        return env("AUDIO_BITRATE", "128k")
    # Leave safety margin under 49,000,000 decimal bytes.
    budget_bits = 46_500_000 * 8
    max_kbps = int((budget_bits / max(duration_sec, 1.0)) / 1000) - 3
    for br in (128, 112, 96, 80, 64, 56, 48, 32):
        if br <= max_kbps:
            return f"{br}k"
    return "24k"


def extract_audio(video: Path, out: Path, info: dict, fit_bot_api: bool) -> Path:
    duration = float(info.get("duration") or probe_media(video)["duration"] or 3600)
    bitrate = choose_mp3_bitrate(duration, fit_bot_api)
    log.info("Encoding MP3 at %s (duration %.0fs)", bitrate, duration)
    ffmpeg(
        "-i",
        str(video),
        "-vn",
        "-ac",
        "2" if int(bitrate[:-1]) >= 80 else "1",
        "-ar",
        "44100",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate,
        "-metadata",
        f"title={info.get('title', '')}",
        "-metadata",
        f"artist={info.get('uploader', '')}",
        str(out),
    )
    if fit_bot_api and out.stat().st_size > BOT_API_MAX_BYTES:
        # Fallback re-encode at lower bitrate if longer than reported duration.
        real_dur = probe_media(out)["duration"] or duration * 1.25
        lower = choose_mp3_bitrate(real_dur * 1.15, True)
        log.warning("MP3 exceeded 49 MB, re-encoding at %s", lower)
        ffmpeg("-i", str(video), "-vn", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", lower, str(out))
    return out


def encode_compressed_video(video: Path, out: Path, duration_sec: float) -> Path:
    """Plan C: Two-pass H.264 + AAC single-file video guaranteed < 49,000,000 bytes."""
    if video.stat().st_size <= BOT_API_MAX_BYTES:
        shutil.copy2(video, out)
        return out

    dur = max(duration_sec, 60.0)
    target_bytes = 45_500_000  # ~43.4 MiB, safely under 49,000,000 bytes
    for attempt in range(2):
        total_kbps = int((target_bytes * 8) / dur / 1000)
        audio_kbps = 48 if total_kbps >= 180 else 32
        video_kbps = max(32, total_kbps - audio_kbps - 5)

        if video_kbps >= 150:
            scale, fps = "scale=640:-2", "24"
        elif video_kbps >= 80:
            scale, fps = "scale=480:-2", "20"
        else:
            scale, fps = "scale=426:-2", "18"

        passlog = str(out.parent / "x264_pass")
        null_sink = "NUL" if os.name == "nt" else "/dev/null"
        log.info(
            "Encoding single-file compressed video: %dk video + %dk audio (%s @ %sfps)",
            video_kbps,
            audio_kbps,
            scale,
            fps,
        )
        common = [
            "-vf",
            scale,
            "-r",
            fps,
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-profile:v",
            "main",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            f"{video_kbps}k",
            "-maxrate",
            f"{int(video_kbps * 1.35)}k",
            "-bufsize",
            f"{video_kbps * 3}k",
        ]
        ffmpeg("-i", str(video), *common, "-pass", "1", "-passlogfile", passlog, "-an", "-f", "mp4", null_sink)
        ffmpeg(
            "-i",
            str(video),
            *common,
            "-pass",
            "2",
            "-passlogfile",
            passlog,
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_kbps}k",
            "-ac",
            "1",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            str(out),
        )
        for p in out.parent.glob("x264_pass*"):
            p.unlink(missing_ok=True)

        size = out.stat().st_size
        log.info("Compressed single video size: %.1f MB", size / 1_000_000)
        if size <= BOT_API_MAX_BYTES:
            return out
        target_bytes = int(target_bytes * (BOT_API_MAX_BYTES / size) * 0.92)
        log.warning("Compressed video slightly over limit, tightening target to %.1f MB", target_bytes / 1_000_000)

    raise RuntimeError("Could not fit single compressed video under 49 MB")


def split_video_lossless(video: Path, workdir: Path, duration_sec: float) -> list[Path]:
    """Plan B: Losslessly split 720p MP4 into < 49,000,000-byte inline-streamable parts."""
    total_size = video.stat().st_size
    if total_size <= BOT_API_MAX_BYTES:
        return [video]

    parts_dir = workdir / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    seg_time = max(60, int(duration_sec * (SEGMENT_TARGET_BYTES / total_size)))
    log.info("Splitting 720p video (%.1f MB) into ~%ds lossless segments", total_size / 1_000_000, seg_time)

    ffmpeg(
        "-i",
        str(video),
        "-c",
        "copy",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-f",
        "segment",
        "-segment_time",
        str(seg_time),
        "-reset_timestamps",
        "1",
        "-segment_format_options",
        "movflags=+faststart",
        str(parts_dir / "raw_%03d.mp4"),
    )

    queue = sorted(parts_dir.glob("raw_*.mp4"))
    final_parts: list[Path] = []
    sub_idx = 0
    while queue:
        seg = queue.pop(0)
        size = seg.stat().st_size
        if size <= BOT_API_MAX_BYTES:
            final_parts.append(seg)
            continue
        # Rare VBR spike: split oversized segment in half losslessly.
        seg_dur = probe_media(seg)["duration"]
        if seg_dur < 10:
            raise RuntimeError(f"Segment {seg.name} is {size} bytes even at {seg_dur:.1f}s")
        half = seg_dur / 2.0
        sub_idx += 1
        left = parts_dir / f"sub_{sub_idx}_a.mp4"
        right = parts_dir / f"sub_{sub_idx}_b.mp4"
        log.info("Segment %s is %.1f MB (>49 MB); splitting in half", seg.name, size / 1_000_000)
        ffmpeg("-i", str(seg), "-t", f"{half:.2f}", "-c", "copy", "-movflags", "+faststart", str(left))
        ffmpeg("-ss", f"{half:.2f}", "-i", str(seg), "-c", "copy", "-movflags", "+faststart", str(right))
        seg.unlink(missing_ok=True)
        queue = [left, right, *queue]

    log.info("Prepared %d lossless 720p part(s)", len(final_parts))
    return final_parts


def find_source_jpg(workdir: Path, video_id: str) -> Path | None:
    candidates = [
        p for p in sorted(workdir.glob(f"{video_id}_*.jpg")) if not p.name.endswith("_thumb_tg.jpg")
    ]
    return candidates[0] if candidates else None


def make_thumb(workdir: Path, video_id: str) -> Path | None:
    """Telegram wants a JPEG no wider than 320px and under 200 KB."""
    source = find_source_jpg(workdir, video_id)
    if not source:
        return None
    out = workdir / f"{video_id}_thumb_tg.jpg"
    ffmpeg("-i", str(source), "-vf", "scale=320:-2", "-q:v", "4", str(out))
    return out


def safe_name(text: str, limit: int = 80) -> str:
    text = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", text).strip()
    return text[:limit].strip() or "episode"


# ---------- GitHub Releases (Plan A + Web Player) ----------

def gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def publish_github_release(
    video_id: str,
    info: dict,
    video_path: Path,
    audio_path: Path,
    jpg_path: Path | None,
) -> dict[str, str]:
    """Uploads 720p MP4, MP3, and cover JPEG to a GitHub Release and updates docs/episodes.json."""
    if not (GITHUB_TOKEN and GITHUB_REPO):
        log.info("GITHUB_TOKEN or GITHUB_REPO not set; skipping GitHub Release upload")
        return {}

    tag = f"ep-{video_id}"
    api_base = f"https://api.github.com/repos/{GITHUB_REPO}"
    title = info.get("title") or video_id
    yt_url = f"https://www.youtube.com/watch?v={video_id}"

    res = requests.get(f"{api_base}/releases/tags/{tag}", headers=gh_headers(), timeout=30)
    if res.status_code == 404:
        body = f"**{title}**\n\nYouTube: {yt_url}"
        player = pages_player_url(video_id)
        if player:
            body += f"\nOnline Player: {player}"
        res = requests.post(
            f"{api_base}/releases",
            headers=gh_headers(),
            json={"tag_name": tag, "name": title[:240], "body": body, "draft": False, "prerelease": False},
            timeout=30,
        )
    res.raise_for_status()
    release = res.json()
    upload_url = release["upload_url"].split("{", 1)[0]
    existing = {a["name"]: a["browser_download_url"] for a in release.get("assets") or []}

    def ensure_asset(path: Path, asset_name: str, content_type: str) -> str:
        if asset_name in existing:
            log.info("Release asset %s already uploaded", asset_name)
            return existing[asset_name]
        log.info("Uploading %s (%.1f MB) to GitHub Release %s", asset_name, path.stat().st_size / 2**20, tag)
        headers = gh_headers() | {
            "Content-Type": content_type,
            "Content-Length": str(path.stat().st_size),
        }
        with path.open("rb") as fh:
            up = requests.post(
                upload_url,
                headers=headers,
                params={"name": asset_name},
                data=fh,
                timeout=900,
            )
        up.raise_for_status()
        return up.json()["browser_download_url"]

    video_url = ensure_asset(video_path, f"{video_id}_720p.mp4", "video/mp4")
    audio_url = ensure_asset(audio_path, f"{video_id}.mp3", "audio/mpeg")
    thumb_url = (
        ensure_asset(jpg_path, f"{video_id}.jpg", "image/jpeg")
        if jpg_path and jpg_path.exists()
        else (info.get("thumbnail") or "")
    )

    upload_date = info.get("upload_date") or ""
    published = (
        f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
        if len(upload_date) == 8
        else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )
    meta = probe_media(video_path)
    save_episode_entry(
        {
            "id": video_id,
            "title": title,
            "published": published,
            "added_at": datetime.now(timezone.utc).isoformat(),
            "duration": int(info.get("duration") or meta["duration"] or 0),
            "width": int(meta["width"] or info.get("width") or 1280),
            "height": int(meta["height"] or info.get("height") or 720),
            "size_mb": round(video_path.stat().st_size / 1_000_000, 1),
            "audio_size_mb": round(audio_path.stat().st_size / 1_000_000, 1),
            "youtube_url": yt_url,
            "video_url": video_url,
            "audio_url": audio_url,
            "thumb_url": thumb_url,
            "release_url": release.get("html_url") or "",
        }
    )
    urls = {"video_url": video_url, "audio_url": audio_url}
    player = pages_player_url(video_id)
    if player:
        urls["player_url"] = player
    return urls


# ---------- Telegram (HTTP Bot API) ----------

class TelegramBotAPI:
    def __init__(self, token: str) -> None:
        self.token = token.strip()
        self.base = f"https://api.telegram.org/bot{self.token}"
        self.chat_id: str | int | None = None

    def _call(self, method: str, data: dict | None = None, files: dict | None = None, timeout: int = 600) -> dict:
        url = f"{self.base}/{method}"
        for attempt in range(4):
            res = requests.post(url, data=data or {}, files=files, timeout=timeout)
            if res.status_code == 429:
                wait = int((res.json().get("parameters") or {}).get("retry_after", 10)) + 1
                log.warning("Telegram rate limit (429), sleeping %ds", wait)
                time.sleep(wait)
                continue
            payload = res.json() if res.headers.get("content-type", "").startswith("application/json") else {}
            if not res.ok or not payload.get("ok"):
                desc = payload.get("description") or res.text
                raise RuntimeError(f"Telegram {method} failed ({res.status_code}): {desc}")
            return payload["result"]
        raise RuntimeError(f"Telegram {method} exceeded retry limit")

    def resolve_channel(self, state: dict) -> str | int:
        if self.chat_id is not None:
            return self.chat_id

        raw = env("TG_CHANNEL").strip()
        candidate: str | int | None = None
        if raw and not raw.startswith("http") and not raw.startswith("+"):
            candidate = int(raw) if re.fullmatch(r"-?\d+", raw) else raw
        elif state.get("channel_id"):
            candidate = state["channel_id"]

        if candidate is None:
            updates = self._call(
                "getUpdates",
                data={"allowed_updates": json.dumps(["my_chat_member", "channel_post", "edited_channel_post", "message"])},
                timeout=30,
            )
            for upd in reversed(updates or []):
                for key in ("my_chat_member", "channel_post", "edited_channel_post", "message"):
                    obj = upd.get(key) or {}
                    chat = obj.get("chat") or {}
                    if chat.get("type") == "channel" and chat.get("id"):
                        candidate = chat["id"]
                        break
                if candidate is not None:
                    break

        if candidate is None:
            me = self._call("getMe", timeout=30)
            bot_user = me.get("username", "your_bot")
            sys.exit(
                f"Cannot resolve private channel ID yet. Open your Telegram channel -> Administrators -> "
                f"Add Admin -> @{bot_user} (with 'Post Messages' enabled), or post any message in the channel "
                f"if @{bot_user} is already an admin, or set TG_CHANNEL to the -100... channel ID."
            )

        chat = self._call("getChat", data={"chat_id": candidate}, timeout=30)
        self.chat_id = chat["id"]
        if state.get("channel_id") != self.chat_id:
            state["channel_id"] = self.chat_id
            if not DRY_RUN:
                save_state(state)
        log.info("Connected to Telegram channel: %s (%s)", chat.get("title", self.chat_id), self.chat_id)
        return self.chat_id

    def send_audio(self, path: Path, info: dict, caption: str, thumb: Path | None) -> None:
        meta = probe_media(path)
        data = {
            "chat_id": self.chat_id,
            "caption": caption,
            "parse_mode": "HTML",
            "duration": int(meta["duration"] or info.get("duration") or 0),
            "title": (info.get("title") or path.stem)[:120],
            "performer": (info.get("uploader") or "ارشاد و اکبر")[:80],
        }
        with path.open("rb") as audio_fh:
            files: dict = {"audio": (path.name, audio_fh, "audio/mpeg")}
            if thumb and thumb.exists():
                with thumb.open("rb") as thumb_fh:
                    files["thumbnail"] = (thumb.name, thumb_fh, "image/jpeg")
                    self._call("sendAudio", data=data, files=files)
            else:
                self._call("sendAudio", data=data, files=files)

    def send_video(self, path: Path, caption: str, thumb: Path | None) -> None:
        meta = probe_media(path)
        data = {
            "chat_id": self.chat_id,
            "caption": caption,
            "parse_mode": "HTML",
            "duration": int(round(meta["duration"])),
            "width": int(meta["width"] or 640),
            "height": int(meta["height"] or 360),
            "supports_streaming": "true",
        }
        with path.open("rb") as video_fh:
            files: dict = {"video": (path.name, video_fh, "video/mp4")}
            if thumb and thumb.exists():
                with thumb.open("rb") as thumb_fh:
                    files["thumbnail"] = (thumb.name, thumb_fh, "image/jpeg")
                    self._call("sendVideo", data=data, files=files)
            else:
                self._call("sendVideo", data=data, files=files)


# ---------- Telegram (optional MTProto for <=2 GB single video) ----------

class TelegramMTProto:
    def __init__(self) -> None:
        self.client = None
        self.entity = None

    async def connect(self, fallback_chat_id: str | int | None = None):
        if self.client:
            return
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        self.client = TelegramClient(StringSession(), int(env("TG_API_ID", required=True)), env("TG_API_HASH", required=True))
        await self.client.start(bot_token=env("TG_BOT_TOKEN", required=True))
        target: str | int = fallback_chat_id or env("TG_CHANNEL", required=True).strip()
        if isinstance(target, str) and re.fullmatch(r"-?\d+", target):
            target = int(target)
        self.entity = await self.client.get_entity(target)
        log.info("Connected to Telegram via MTProto, posting to %s", getattr(self.entity, "title", target))

    async def close(self):
        if self.client:
            await self.client.disconnect()

    async def send_video(self, path: Path, info: dict, caption: str, thumb: Path | None):
        from telethon.tl.types import DocumentAttributeVideo

        meta = probe_media(path)
        await self.client.send_file(
            self.entity,
            str(path),
            caption=caption,
            parse_mode="html",
            thumb=str(thumb) if thumb else None,
            supports_streaming=True,
            attributes=[
                DocumentAttributeVideo(
                    duration=int(meta["duration"] or info.get("duration") or 0),
                    w=int(meta["width"] or info.get("width") or 1280),
                    h=int(meta["height"] or info.get("height") or 720),
                    supports_streaming=True,
                )
            ],
        )

    async def send_audio(self, path: Path, info: dict, caption: str, thumb: Path | None):
        from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

        meta = probe_media(path)
        await self.client.send_file(
            self.entity,
            str(path),
            caption=caption,
            parse_mode="html",
            thumb=str(thumb) if thumb else None,
            attributes=[
                DocumentAttributeAudio(
                    duration=int(meta["duration"] or info.get("duration") or 0),
                    title=info.get("title"),
                    performer=info.get("uploader"),
                ),
                DocumentAttributeFilename(path.name),
            ],
        )


def build_caption(info: dict, label: str, release_urls: dict[str, str]) -> str:
    title = html.escape(info.get("title") or "")
    yt_url = f"https://www.youtube.com/watch?v={info['id']}"
    links: list[str] = []
    if release_urls.get("player_url"):
        links.append(f'<a href="{html.escape(release_urls["player_url"])}">▶️ پخش آنلاین 720p</a>')
    if release_urls.get("video_url"):
        links.append(f'<a href="{html.escape(release_urls["video_url"])}">⬇️ دانلود مستقیم 720p</a>')
    links.append(f'<a href="{yt_url}">📺 یوتیوب</a>')
    links_line = "  |  ".join(links)
    return f"<b>{title}</b>\n{html.escape(label)}\n\n{links_line}"


# ---------- main pipeline ----------

async def process_episode(
    video_id: str,
    state: dict,
    bot_api: TelegramBotAPI,
    mtproto: TelegramMTProto | None,
) -> None:
    done = set(state["posted"].get(video_id, []))
    # Normalize legacy ["video", "audio"] entries.
    if "video" in done:
        done.update({"video_full", "video_low", "video_parts"})

    workdir = WORK_DIR / video_id
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        video_path, info = download_video(video_id, workdir)
        duration = float(probe_media(video_path)["duration"] or info.get("duration") or 3600)
        thumb = make_thumb(workdir, video_id)
        source_jpg = find_source_jpg(workdir, video_id)

        mp3_path = extract_audio(
            video_path,
            workdir / f"{safe_name(info.get('title', video_id))}.mp3",
            info,
            fit_bot_api=not use_mtproto(),
        )

        # Plan A + Web Player: upload full 720p MP4 & MP3 to GitHub Releases.
        release_urls = state.setdefault("releases", {}).get(video_id) or {}
        if GITHUB_TOKEN and GITHUB_REPO and not release_urls.get("video_url"):
            release_urls = publish_github_release(video_id, info, video_path, mp3_path, source_jpg)
            state["releases"][video_id] = release_urls
            save_state(state)

        if use_mtproto() and mtproto is not None:
            await mtproto.connect(fallback_chat_id=bot_api.chat_id)
            if "video_full" not in done:
                cap = build_caption(info, "🎬 ویدیو کامل (720p)", release_urls)
                await mtproto.send_video(video_path, info, cap, thumb)
                done.add("video_full")
                state["posted"][video_id] = sorted(done)
                save_state(state)
            if "audio" not in done:
                cap = build_caption(info, "🎧 نسخه صوتی (کامل)", release_urls)
                await mtproto.send_audio(mp3_path, info, cap, thumb)
                done.add("audio")
                state["posted"][video_id] = sorted(done)
                save_state(state)
            return

        # 1. Full MP3 audio
        if "audio" not in done:
            log.info("Uploading MP3 audio (%.1f MB) to Telegram", mp3_path.stat().st_size / 1_000_000)
            cap = build_caption(info, "🎧 نسخه صوتی (کامل)", release_urls)
            bot_api.send_audio(mp3_path, info, cap, thumb)
            done.add("audio")
            state["posted"][video_id] = sorted(done)
            save_state(state)
            time.sleep(2)

        # 2. Plan C: Single full-episode compressed video (< 49 MB)
        if "video_low" not in done:
            low_path = encode_compressed_video(video_path, workdir / f"{video_id}_compact.mp4", duration)
            log.info("Uploading single compressed video (%.1f MB) to Telegram", low_path.stat().st_size / 1_000_000)
            cap = build_caption(info, "📱 ویدیو کامل (نسخه کم‌حجم یک‌تکه)", release_urls)
            bot_api.send_video(low_path, cap, thumb)
            low_path.unlink(missing_ok=True)
            done.add("video_low")
            state["posted"][video_id] = sorted(done)
            save_state(state)
            time.sleep(2)

        # 3. Plan B: Lossless 720p split parts (< 49 MB each)
        if "video_parts" not in done:
            parts = split_video_lossless(video_path, workdir, duration)
            total = len(parts)
            for idx, part_path in enumerate(parts, start=1):
                part_key = f"part_{idx}_of_{total}"
                if part_key in done:
                    continue
                label = (
                    "🎬 ویدیو کیفیت اصلی (720p)"
                    if total == 1
                    else f"🎬 ویدیو کیفیت اصلی (720p) — بخش {idx} از {total}"
                )
                log.info(
                    "Uploading 720p part %d/%d (%.1f MB)",
                    idx,
                    total,
                    part_path.stat().st_size / 1_000_000,
                )
                cap = build_caption(info, label, release_urls)
                bot_api.send_video(part_path, cap, thumb)
                done.add(part_key)
                state["posted"][video_id] = sorted(done)
                save_state(state)
                time.sleep(2)

            done.add("video_parts")
            state["posted"][video_id] = sorted(done)
            save_state(state)

        log.info("Finished posting %s: %s", video_id, info.get("title"))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def is_episode_complete(steps: list[str]) -> bool:
    s = set(steps)
    if "video" in s and "audio" in s:
        return True
    return required_steps().issubset(s)


async def main() -> int:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        sys.exit("ffmpeg and ffprobe must be installed and on PATH")

    cookies = os.environ.get("YT_COOKIES")
    if cookies and not COOKIES_FILE.exists():
        COOKIES_FILE.write_text(cookies, encoding="utf-8")

    state = load_state()
    first_run = state is None
    if state is None:
        state = {"posted": {}, "releases": {}}

    bot_api = TelegramBotAPI(env("TG_BOT_TOKEN", required=True))
    if not DRY_RUN:
        # Fail fast before downloading 400+ MB if the bot isn't an admin of the channel yet.
        bot_api.resolve_channel(state)

    entries = list_latest()
    log.info("Found %d recent episode(s) in source", len(entries))

    if first_run:
        done_marker = sorted(required_steps())
        for e in entries[BACKFILL:]:
            state["posted"][e["id"]] = done_marker
        log.info("First run: posting the newest %d episode(s), marking %d older as seen", BACKFILL, max(0, len(entries) - BACKFILL))
        if not DRY_RUN:
            save_state(state)

    pending = [
        e
        for e in reversed(entries)
        if not is_episode_complete(state["posted"].get(e["id"], []))
        and e.get("live_status") not in ("is_upcoming", "is_live")
    ][:MAX_PER_RUN]

    if not pending:
        log.info("No new episodes")
        return 0

    for e in pending:
        log.info("Pending episode: %s  %s", e["id"], e.get("title"))
    if DRY_RUN:
        log.info("DRY_RUN=1, stopping before download")
        return 0

    mtproto = TelegramMTProto() if use_mtproto() else None
    failures = 0
    try:
        for e in pending:
            try:
                info = fetch_info(e["id"])
                if info.get("live_status") in ("is_upcoming", "is_live", "post_live"):
                    log.info("Skipping %s for now (live status: %s)", e["id"], info["live_status"])
                    continue
                await process_episode(e["id"], state, bot_api, mtproto)
            except Exception:
                failures += 1
                log.exception("Failed to process %s, will retry next run", e["id"])
    finally:
        if mtproto:
            await mtproto.close()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
