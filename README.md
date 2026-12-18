# عقاید دو دلقک: YouTube to Telegram

Watches [Pasha Majlesi's YouTube channel](https://www.youtube.com/@PashaMajlesi) for new episodes whose title contains **عقاید دو دلقک**. For each new episode it posts two messages to your Telegram channel:

1. The video (up to 720p, streams inline, under 2 GB)
2. An MP3 of the audio

Both captions include the episode title and a link to the YouTube video.

It costs nothing to run:

- A **Cloudflare Worker** (`worker/`) reads the channel's YouTube RSS feed every 10 minutes. When there's an unposted episode, it starts the GitHub workflow.
- **GitHub Actions** does the heavy work: download, convert, and upload to Telegram. A slower 3-hour schedule acts as a backup in case the Worker is down.

## How it gets past the 50 MB bot limit

Bots like @megasaverbot don't use the normal HTTP Bot API, which caps uploads at 50 MB. They use Telegram's own MTProto protocol, where a bot can upload files up to 2 GB. This project does the same thing with Telethon. You still create a regular bot with @BotFather. The bot just also needs an `api_id`/`api_hash`.

## Setup (about 10 minutes)

### 1. Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the **bot token**.
2. Add the bot to your channel as an **admin** with permission to post messages.
3. Go to https://my.telegram.org, then **API development tools**, create an app, and copy the **api_id** and **api_hash**.
4. Get the channel ID. A public channel uses `@channelname`. For a private channel, forward a post from it to [@userinfobot](https://t.me/userinfobot) to get an ID like `-1001234567890`.

### 2. GitHub

1. Create a new repository. **Public** gives you unlimited free Actions minutes. A private repo gets 2,000 minutes a month, which is enough for hourly checks plus a few episodes.
2. Upload the files in this folder.
3. Go to **Settings → Secrets and variables → Actions → Secrets** and add `TG_API_ID`, `TG_API_HASH`, `TG_BOT_TOKEN`, and `TG_CHANNEL`.
   The YouTube channel and title filter are already built in. To change them, add the `YT_CHANNEL` and `TITLE_FILTER` variables.
4. Go to **Actions → Repost new episodes → Run workflow** to test it.

On the first run it posts only the **newest** episode and marks the older ones as already seen. To post more on the first run, set the `BACKFILL` env in the workflow.

The list of posted episodes lives in `state/posted.json` and is committed back to the repo automatically.

### 3. Cloudflare Worker (fast trigger)

1. Create a GitHub **fine-grained token** at https://github.com/settings/personal-access-tokens/new:
   - Repository access: only this repo
   - Permissions: **Actions: Read and write**, **Contents: Read-only**
2. Deploy:

```
cd worker
npx wrangler login
npx wrangler secret put GITHUB_TOKEN   # paste the token
npx wrangler deploy
```

Open the `*.workers.dev` URL that `deploy` prints to run a check by hand and see the result.

## If YouTube blocks GitHub ("Sign in to confirm you're not a bot")

YouTube sometimes blocks data-center IPs. If a run fails with that message:

1. On a PC, install the "Get cookies.txt LOCALLY" browser extension.
2. Open youtube.com in a private window, log in with a **throwaway** Google account, and export the cookies in Netscape format.
3. Paste the whole file into a new repository secret named `YT_COOKIES`.

## Running locally instead

You need Python 3.10+, ffmpeg, and Deno on your PATH. In Iran you also need a VPN for YouTube and Telegram.

```
pip install -r requirements.txt
copy .env.example .env      # then fill it in
python bot.py
```

Set `DRY_RUN=1` to see which episodes it would post, without downloading anything.

## Settings

| Name | Default | Meaning |
|---|---|---|
| `CHECK_LATEST` | 15 | How many of the channel's latest videos to look at |
| `TITLE_FILTER` | عقاید دو دلقک | Only videos whose title contains this text are posted |
| `BACKFILL` | 1 | How many recent episodes to post on the very first run |
| `MAX_PER_RUN` | 3 | Maximum number of episodes posted per run |
| `AUDIO_BITRATE` | 128k | MP3 bitrate |

## Notes

- Shorts and live streams are ignored, and premieres are posted once they've finished.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. If that happens, click **Enable workflow** on the Actions tab.
- Make sure the podcast's creators are OK with you reposting their episodes.
