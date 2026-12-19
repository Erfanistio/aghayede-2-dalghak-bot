# ارشاد و اکبر: YouTube to Telegram

Watches the [ارشاد و اکبر playlist](https://www.youtube.com/playlist?list=PLloxaHk5Fltl8mNp0drcYwd3X9CBAdTlY) on Pasha Majlesi's channel for new episodes. For each new episode it posts to your Telegram channel:

- 🎧 The full-episode MP3
- 📺 A single compressed full-episode MP4 (< 49 MB, inline streamable on Telegram)
- 🎞️ The original 720p video split losslessly into < 49 MB parts (inline streamable)
- ⬇️ (Plan A) The original 720p MP4 + MP3 uploaded to a GitHub Release, with a GitHub Pages online player link

It costs nothing to run:

- A **Cloudflare Worker** (`worker/`) reads the YouTube playlist feed every 10 minutes. When there's an unposted episode, it starts the GitHub workflow.
- **GitHub Actions** does the heavy work: download, convert, upload, and update the web player. A slower 3-hour schedule acts as a backup.

## How it gets past the 50 MB bot limit

The normal Telegram Bot HTTP API caps uploads at 50 MB. This project stays under that limit by default:

- MP3 is encoded to fit under 49 MB.
- Plan C makes one compressed full-episode MP4 under 49 MB.
- Plan B splits the original 720p MP4 into < 49 MB parts (lossless, `ffmpeg -c copy`).
- Plan A uploads the full-quality files to GitHub Releases and publishes a small web player in `docs/`.

Optional: if you also provide `TG_API_ID` + `TG_API_HASH` and set `UPLOAD_MODE=mtproto`, the bot can upload a single full 720p video via MTProto (up to 2 GB) instead of the split/compressed bot-api outputs.

## Setup

### 1. Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the **bot token**.
2. Add the bot to your channel as an **admin** with permission to post messages.
3. For a private channel, set `TG_CHANNEL` to the channel ID (like `-1001234567890`). You can get it by forwarding a post to [@userinfobot](https://t.me/userinfobot). For a public channel, `@channelname` works too.

### 2. GitHub

1. Create a new repository and upload this folder.
2. In **Settings -> Secrets and variables -> Actions -> Secrets**, add:
   - `TG_BOT_TOKEN`
   - `TG_CHANNEL`
   - `YT_COOKIES` (only if YouTube blocks GitHub Actions)
3. (Optional) In **Variables**, add:
   - `YT_CHANNEL` (playlist/channel URL; default is already the podcast playlist)
   - `TITLE_FILTER`
   - `UPLOAD_MODE` (`auto`, `bot_api`, or `mtproto`)
   - `MAX_PER_RUN` (default `2`)
   - `BACKFILL` (default `1`)
   - `PAGES_BASE_URL` (if you want a custom player base URL)
4. Enable **GitHub Pages**: **Settings -> Pages -> Deploy from a branch -> `main` / `docs`**.
5. Go to **Actions -> Repost new episodes -> Run workflow** to test it.

On the first run it posts only the **newest** episode and marks older ones as seen. Increase `BACKFILL` to post more.

The bot commits state back to the repo automatically:
- `state/posted.json` — which episodes/steps were posted
- `docs/episodes.json` — data for the GitHub Pages player

### 3. Cloudflare Worker (fast trigger)

1. Create a GitHub **fine-grained token** at https://github.com/settings/personal-access-tokens/new:
   - Repository access: only this repo
   - Permissions: **Actions: Read and write**, **Contents: Read-only**
2. Deploy:

```sh
cd worker
npx wrangler login
npx wrangler secret put GITHUB_TOKEN   # paste the token
npx wrangler deploy
```

Open the `*.workers.dev` URL that `deploy` prints to run a check by hand.

## If YouTube blocks GitHub ("Sign in to confirm you're not a bot")

1. Install "Get cookies.txt LOCALLY" in a browser.
2. Open youtube.com in a private window, log in with a **throwaway** account, and export cookies in Netscape format.
3. Paste the whole file into a repository secret named `YT_COOKIES`.

## Running locally

You need Python 3.10+ and ffmpeg on your PATH.

```sh
pip install -r requirements.txt
copy .env.example .env
python bot.py
```

Set `DRY_RUN=1` to see which episodes would be posted without downloading anything.

## Settings

| Name | Default | Meaning |
|---|---|---|
| `YT_CHANNEL` | podcast playlist URL | Playlist/channel URL (or playlist ID) to watch |
| `CHECK_LATEST` | 15 | How many recent videos to inspect |
| `TITLE_FILTER` | (empty) | Only post videos whose title contains this text |
| `BACKFILL` | 1 | How many recent episodes to post on the very first run |
| `MAX_PER_RUN` | 2 | Maximum episodes processed per run |
| `UPLOAD_MODE` | `auto` | `auto`, `bot_api`, or `mtproto` |
| `AUDIO_BITRATE` | 128k | MP3 bitrate used for MTProto mode; bot-api mode picks a safe bitrate automatically |
| `GITHUB_TOKEN` / `GH_TOKEN` | (empty) | Enables Plan A GitHub Release upload + web player data |
| `GITHUB_REPO` | (empty) | `owner/repo` for releases/pages (Actions provides this automatically) |
| `PAGES_BASE_URL` | (empty) | Override player base URL; defaults to GitHub Pages URL |
| `DRY_RUN` | 0 | Detect only; do not download/upload |

## Notes

- Shorts and live/upcoming streams are ignored.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. If that happens, click **Enable workflow** on the Actions tab.
- Make sure the podcast's creators are OK with you reposting their episodes.
