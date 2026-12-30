// NAVIG mailroom — the edge half of the navig mailroom.
//
// One Worker, one job: take the mail Cloudflare routes to it, forward it to the mailbox
// the operator named, record metadata (never bodies) when a KV namespace is bound, and
// buzz Telegram for the aliases that asked for it. No domain, account or id is baked in:
// every value comes from vars/secrets so anyone can deploy this on their own Cloudflare.
//
//   vars     DOMAIN, FORWARD_TO, NOTIFY_ALIASES, WORKER_LABEL, RECORD_WEBHOOK
//   secrets  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, READ_TOKEN
//   bindings send_email EMAIL (optional), kv EVENTS (optional)

import PostalMime from "postal-mime";

import { buildMeta, notifyAliasList, shouldNotify, telegramText } from "./triage.js";

const JSON_HEADERS = { "content-type": "application/json; charset=utf-8" };
const MAX_EVENTS = 200;

const json = (body, status = 200) =>
  new Response(JSON.stringify(body, null, 2), { status, headers: JSON_HEADERS });

/** True when the request carries the configured read key. The key is never echoed. */
function authorized(header, key) {
  const value = String(header || "");
  const supplied = value.toLowerCase().startsWith("bearer ") ? value.slice(7).trim() : "";
  if (!key || supplied.length !== String(key).length) return false;
  return supplied === String(key);
}

async function notify(env, meta) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return false;
  const endpoint = ["https://api.telegram.org", "bot" + env.TELEGRAM_BOT_TOKEN, "sendMessage"];
  const response = await fetch(endpoint.join("/"), {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      chat_id: env.TELEGRAM_CHAT_ID,
      text: telegramText(meta),
      parse_mode: "HTML",
      disable_web_page_preview: true,
    }),
  });
  return response.ok;
}

/** Keep the most recent events in KV so /events can answer without a database. */
async function record(env, meta, forwarded, notified) {
  if (!env.EVENTS) return false;
  const row = {
    ts: new Date().toISOString(),
    alias: meta.alias,
    rcpt: meta.rcpt,
    from: meta.from_addr,
    subject: meta.subject,
    tags: meta.tags,
    size: meta.size,
    forwarded,
    notified,
    spf: meta.spf,
    dkim: meta.dkim,
    dmarc: meta.dmarc,
  };
  const suffix = Math.random().toString(36).slice(2, 8);
  await env.EVENTS.put(`event:${Date.now()}:${suffix}`, JSON.stringify(row), {
    expirationTtl: 60 * 60 * 24 * 30,
  });
  const list = await env.EVENTS.get("recent", "json");
  const recent = Array.isArray(list) ? list : [];
  recent.unshift(row);
  await env.EVENTS.put("recent", JSON.stringify(recent.slice(0, MAX_EVENTS)));
  return true;
}

async function postWebhook(env, meta, forwarded) {
  if (!env.RECORD_WEBHOOK) return false;
  try {
    const response = await fetch(env.RECORD_WEBHOOK, {
      method: "POST",
      headers: { ...JSON_HEADERS, "x-navig-mailroom": "1" },
      body: JSON.stringify({ ...meta, forwarded }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

export default {
  async email(message, env, ctx) {
    const parsed = await PostalMime.parse(new Response(message.raw));
    const meta = buildMeta({
      envelopeFrom: message.from,
      rcpt: message.to,
      headers: message.headers,
      parsed,
      size: message.rawSize,
    });

    let forwarded = false;
    const target = String(env.FORWARD_TO || "").trim();
    if (target) {
      await message.forward(target);
      forwarded = true;
    }

    const aliases = notifyAliasList(env.NOTIFY_ALIASES);
    const notified = shouldNotify(meta.alias, aliases) ? await notify(env, meta) : false;
    ctx.waitUntil(record(env, meta, forwarded, notified));
    if (env.RECORD_WEBHOOK) ctx.waitUntil(postWebhook(env, meta, forwarded));
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health" || url.pathname === "/") {
      return json({
        ok: true,
        worker: env.WORKER_LABEL || "navig-mailroom",
        domain: env.DOMAIN || "",
        forwarding: Boolean(String(env.FORWARD_TO || "").trim()),
        records: Boolean(env.EVENTS),
        notify_aliases: notifyAliasList(env.NOTIFY_ALIASES),
      });
    }
    if (url.pathname === "/events") {
      if (!authorized(request.headers.get("authorization"), env.READ_TOKEN)) {
        return json({ ok: false, error: "unauthorized" }, 401);
      }
      if (!env.EVENTS) return json({ ok: true, events: [], note: "no EVENTS namespace bound" });
      const recent = (await env.EVENTS.get("recent", "json")) || [];
      return json({ ok: true, events: recent });
    }
    return json({ ok: false, error: "not found" }, 404);
  },
};
