// ACE Studio — public, rate-limited support collector (Cloudflare Worker).
// Only Telegram credentials live as Worker secrets. No shared bearer secret is shipped in ACE.
// The desktop backend redacts and previews the exact payload before submitting it here.

const buckets = new Map();
const WINDOW_MS = 10 * 60 * 1000;
const MAX_REPORTS = 6;

function allowed(ip) {
  const now = Date.now();
  const key = String(ip || "unknown");
  let row = buckets.get(key);
  if (!row || now - row.started > WINDOW_MS) row = { started: now, count: 0 };
  row.count += 1;
  buckets.set(key, row);
  // Best-effort per-isolate limiter. Cloudflare account-level rate limiting can be layered on top.
  return row.count <= MAX_REPORTS;
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("ace-support: ok", { status: 200 });
    }

    const ip = request.headers.get("cf-connecting-ip") || "unknown";
    if (!allowed(ip)) {
      return new Response("rate limited", { status: 429, headers: { "retry-after": "600" } });
    }

    const length = Number(request.headers.get("content-length") || 0);
    if (length > 16000) return new Response("payload too large", { status: 413 });

    let body;
    try { body = await request.json(); } catch { return new Response("bad json", { status: 400 }); }
    const {
      category = "?", message = "", email = "",
      app = "ACE Studio", version = "?", os = "?", python = "?", logs = "",
    } = body || {};
    if (!String(message).trim()) return new Response("empty message", { status: 400 });

    let text =
      `🛎 ${String(app).slice(0, 80)} — ${String(category).slice(0, 40)}\n` +
      `v${String(version).slice(0, 40)} · ${String(os).slice(0, 120)} · py${String(python).slice(0, 40)}\n` +
      (email ? `reply-to: ${String(email).slice(0, 240)}\n` : "") +
      `\n${String(message).trim().slice(0, 3000)}` +
      (logs ? `\n\n— redacted logs (tail) —\n${String(logs).slice(-2000)}` : "");
    if (text.length > 4000) text = text.slice(0, 3990) + "\n…(truncated)";

    if (!env.TG_TOKEN || !env.TG_CHAT) return new Response("collector not configured", { status: 503 });
    const tg = await fetch(`https://api.telegram.org/bot${env.TG_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ chat_id: env.TG_CHAT, text, disable_web_page_preview: true }),
    });
    if (!tg.ok) return new Response("upstream error", { status: 502 });
    return new Response(JSON.stringify({ ok: true }), {
      status: 200, headers: { "content-type": "application/json", "cache-control": "no-store" },
    });
  },
};
