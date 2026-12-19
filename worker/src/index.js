/**
 * Cloudflare Worker that checks the podcast's YouTube feed every 10 minutes
 * and starts the GitHub Actions workflow when there is an unposted episode.
 * It keeps no state of its own: it reads state/posted.json from the repo and
 * looks at recent workflow runs to avoid starting duplicates.
 */

const GH_API = "https://api.github.com";
const THROTTLE_MINUTES = 45; // don't start a new run if one started this recently

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(check(env).then((msg) => console.log(msg)));
  },

  // Visiting the worker URL runs a check by hand and shows what happened.
  async fetch(_request, env) {
    try {
      return new Response(await check(env) + "\n");
    } catch (err) {
      return new Response(`Error: ${err.message}\n`, { status: 500 });
    }
  },
};

function isEpisodeComplete(parts) {
  const s = new Set(parts || []);
  if (s.has("audio") && s.has("video")) return true; // legacy
  if (s.has("audio") && s.has("video_full")) return true; // mtproto mode
  if (s.has("audio") && s.has("video_low")) return true; // bot-api mode
  return false;
}

async function check(env) {
  const videos = await feedVideos(env.YT_SOURCE, env.TITLE_FILTER);
  if (!videos.length) return "Feed is empty";

  const posted = await postedEpisodes(env);
  const pending = posted
    ? videos.filter((v) => !isEpisodeComplete(posted[v.id] || []))
    : videos;

  if (!pending.length) {
    const latest = videos[0];
    return `Up to date (latest: ${latest.id} "${latest.title}")`;
  }

  if (await recentRunExists(env)) {
    return `Backlog pending (${pending.length} in feed), but a workflow run is already active or recent`;
  }

  await dispatch(env);
  const next = pending[pending.length - 1]; // oldest pending first matches bot behavior
  return `Started workflow for backlog (${pending.length} pending in feed). Next likely: ${next.id} "${next.title}"`;
}

async function feedVideos(source, titleFilter = "") {
  // Accepts a playlist ID (PL...) or a channel ID (UC...). For a channel, use its
  // UULF... long-form uploads playlist: no Shorts, no live streams.
  let playlist = (source || "").trim();
  if (/^UC[\w-]{22}$/.test(playlist)) playlist = "UULF" + playlist.slice(2);
  if (!/^(PL|UU|OL)[\w-]+$/.test(playlist)) {
    throw new Error("YT_SOURCE must be a playlist ID (PL...) or channel ID (UC...)");
  }
  const res = await fetch(`https://www.youtube.com/feeds/videos.xml?playlist_id=${playlist}`, {
    cf: { cacheTtl: 0 },
  });
  if (!res.ok) throw new Error(`YouTube feed returned ${res.status}`);
  const xml = await res.text();
  return xml
    .split("<entry>")
    .slice(1)
    .map((entry) => ({
      id: entry.match(/<yt:videoId>([^<]+)<\/yt:videoId>/)?.[1],
      title: decodeXml(entry.match(/<title>([^<]*)<\/title>/)?.[1] ?? ""),
    }))
    .filter((e) => e.id && e.title.includes(titleFilter));
}

function decodeXml(s) {
  return s
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'").replace(/&amp;/g, "&");
}

function gh(env, path, init = {}) {
  return fetch(`${GH_API}/repos/${env.GITHUB_REPO}${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "podcast-bot-trigger",
      "X-GitHub-Api-Version": "2022-11-28",
      ...init.headers,
    },
  });
}

async function postedEpisodes(env) {
  const res = await gh(env, `/contents/state/posted.json?ref=${env.GITHUB_BRANCH}`, {
    headers: { Accept: "application/vnd.github.raw+json" },
  });
  if (res.status === 404) return null; // bot hasn't run yet
  if (!res.ok) throw new Error(`Reading posted.json failed: ${res.status}`);
  return (await res.json()).posted ?? {};
}

async function recentRunExists(env) {
  const since = new Date(Date.now() - THROTTLE_MINUTES * 60_000).toISOString();
  const res = await gh(env, `/actions/workflows/${env.GITHUB_WORKFLOW}/runs?per_page=5`);
  if (!res.ok) throw new Error(`Listing workflow runs failed: ${res.status}`);
  const { workflow_runs: runs = [] } = await res.json();
  return runs.some(
    (r) => r.status === "queued" || r.status === "in_progress" || r.created_at > since,
  );
}

async function dispatch(env) {
  const res = await gh(env, `/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`, {
    method: "POST",
    body: JSON.stringify({ ref: env.GITHUB_BRANCH }),
  });
  if (res.status !== 204) {
    throw new Error(`Starting the workflow failed: ${res.status} ${await res.text()}`);
  }
}
