// The online unsubscribe page (a Cloudflare Worker). Setup steps: docs/Unsubscribe-Page.md
//
// It never sees a name or an email address. A link holds a code that only the
// email sender can match to a person; this page just remembers which codes asked
// to unsubscribe. The codes can't be guessed, and made-up ones are refused.
//
// Settings in Cloudflare (Settings > Bindings / Variables and Secrets):
//   DB           D1 database
//   READ_KEY     secret, from:  python -m email_sender unsubscribe-key
//   SENDER_NAME  text, shown on the page, for example your app's name (optional)

const LINK = /^\/u\/([0-9a-f]{32})([0-9a-f]{16})$/;
const PAGE_SIZE = 1000;
const TABLE = "CREATE TABLE IF NOT EXISTS unsubscribed (code TEXT PRIMARY KEY, at INTEGER NOT NULL)";

export default {
  async fetch(request, env) {
    try {
      return await handle(request, env);
    } catch (err) {
      console.error(err);
      return page(500, "Something went wrong", "Please try again in a few minutes, or reply to the email with “unsubscribe”.");
    }
  },
};

async function handle(request, env) {
  if (!env.DB || !env.READ_KEY) {
    return page(500, "Not set up yet", "This page is missing its DB or READ_KEY setting in Cloudflare.");
  }
  const key = env.READ_KEY.trim();
  const url = new URL(request.url);
  if (url.pathname === "/api/unsubscribed") return list(request, env, key, url);

  const link = LINK.exec(url.pathname);
  if (!link || !same(link[2], (await sign(key, link[1])).slice(0, 16))) {
    return page(404, "This link doesn't work", "It may have been cut off. Open the link from the email again, or reply to the email with “unsubscribe”.");
  }
  // Opening the link changes nothing, because some email programs open every link to check it for viruses.
  if (request.method === "GET" || request.method === "HEAD") {
    const from = (env.SENDER_NAME || "").trim();
    return page(200, "Unsubscribe?", from ? `You won't get any more emails from ${from}.` : "You won't get any more of these emails.", true);
  }
  // Sent by the button on the page, and by the Unsubscribe link that Gmail and others show themselves (RFC 8058).
  if (request.method === "POST") {
    await env.DB.prepare(TABLE).run();
    await env.DB.prepare("INSERT INTO unsubscribed (code, at) VALUES (?1, ?2) ON CONFLICT (code) DO UPDATE SET at = excluded.at")
      .bind(link[1], Date.now()).run();
    return page(200, "You're unsubscribed", "You won't get any more of these emails. You can close this page.");
  }
  return page(405, "This link doesn't work", "Open the link from the email again.", false, { Allow: "GET, HEAD, POST" });
}

// For the email sender only: every code that unsubscribed, in pages.
async function list(request, env, key, url) {
  const given = request.headers.get("Authorization") || "";
  if (request.method !== "GET" || !same(await sign(key, given), await sign(key, `Bearer ${key}`))) {
    return json(401, { error: "wrong key" });
  }
  await env.DB.prepare(TABLE).run();
  const { results } = await env.DB.prepare("SELECT code, at FROM unsubscribed WHERE code > ?1 ORDER BY code LIMIT ?2")
    .bind(url.searchParams.get("after") || "", PAGE_SIZE).all();
  return json(200, { unsubscribed: results, more: results.length === PAGE_SIZE });
}

async function sign(key, text) {
  const bytes = new TextEncoder();
  const imported = await crypto.subtle.importKey("raw", bytes.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const signature = await crypto.subtle.sign("HMAC", imported, bytes.encode(text));
  return [...new Uint8Array(signature)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// Compares without revealing, through timing, how much of it was right.
function same(a, b) {
  let difference = a.length ^ b.length;
  for (let i = 0; i < a.length; i++) difference |= a.charCodeAt(i) ^ (b.charCodeAt(i) || 0);
  return difference === 0;
}

const SAFE = {
  "Cache-Control": "no-store",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex, nofollow",
};

function json(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { ...SAFE, "Content-Type": "application/json; charset=utf-8" } });
}

const escape = (text) => text.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

function page(status, title, message, button = false, headers = {}) {
  const html = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escape(title)}</title>
<style>
  :root { color-scheme: light dark; --bg: #f5f6f8; --card: #fff; --text: #101828; --muted: #667085; --line: #e4e7ec; --accent: #4f46e5; --on: #fff; }
  @media (prefers-color-scheme: dark) { :root { --bg: #0c0e12; --card: #151821; --text: #e7e9ee; --muted: #98a2b3; --line: #262b36; --accent: #8b8cff; --on: #0c0e12; } }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--text); font: 16px/1.5 system-ui, "Segoe UI", Roboto, Arial, sans-serif; }
  main { box-sizing: border-box; width: min(420px, calc(100vw - 32px)); padding: 32px; text-align: center; background: var(--card); border: 1px solid var(--line); border-radius: 14px; }
  h1 { margin: 0 0 8px; font-size: 22px; }
  p { margin: 0; color: var(--muted); overflow-wrap: anywhere; }
  button { margin-top: 24px; width: 100%; padding: 13px; border: 0; border-radius: 9px; background: var(--accent); color: var(--on); font: inherit; font-weight: 600; cursor: pointer; }
  button:focus-visible { outline: 3px solid var(--text); outline-offset: 2px; }
</style>
</head>
<body>
<main>
  <h1>${escape(title)}</h1>
  <p>${escape(message)}</p>
  ${button ? '<form method="post"><button type="submit">Yes, unsubscribe me</button></form>' : ""}
</main>
</body>
</html>`;
  return new Response(html, {
    status,
    headers: {
      ...SAFE,
      ...headers,
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    },
  });
}
