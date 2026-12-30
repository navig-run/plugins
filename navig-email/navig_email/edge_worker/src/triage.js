// Pure triage helpers for the mailroom edge Worker. No I/O, no bindings — testable with
// `node --test`. Everything the Worker decides about a message is decided here.

/** Keyword tags, mirrored from the space's mailroom/rules.yaml (`echeances`, `facture`, `securite`). */
export const KEYWORD_TAGS = [
  ["echeance", /\b(?:[ée]ch[ée]ance|renouvellement|expiration|date limite|rappel|relance|mise en demeure)\b/i],
  ["facture", /\b(?:facture|invoice|paiement|payment|impay[ée]|reglement|r[èe]glement)\b/i],
  ["securite", /\b(?:vulnerabilit|security|s[ée]curit[ée]|disclosure|bug bounty|pentest)\b/i],
  ["urgent", /\b(?:urgent|asap|imm[ée]diat)\b/i],
];

export const SNIPPET_CHARS = 120;

/** `"Name <a@b.c>"` → `a@b.c` (lowercase). Envelope addresses arrive bare already. */
export function address(value) {
  const s = String(value || "").trim();
  const m = s.match(/<([^>]+)>/);
  return (m ? m[1] : s).trim().toLowerCase();
}

export function displayName(value) {
  const s = String(value || "").trim();
  const m = s.match(/^\s*"?([^"<]+?)"?\s*<[^>]+>/);
  return m ? m[1].trim() : address(s);
}

export function domainOf(value) {
  const a = address(value);
  return a.includes("@") ? a.split("@").pop() : "";
}

/** The alias a message was addressed to: `support` for `support@cybesis.com`. */
export function aliasOf(rcpt) {
  const a = address(rcpt);
  return a.includes("@") ? a.split("@")[0] : a || "unknown";
}

export function escapeHtml(text) {
  return String(text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** One-line snippet of the body's own words: quoted history and signatures dropped. */
export function snippetOf(text, max = SNIPPET_CHARS) {
  const lines = String(text || "")
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith(">"));
  const flat = lines.join(" ").replace(/\s+/g, " ").trim();
  return flat.length > max ? flat.slice(0, max - 1) + "…" : flat;
}

/**
 * Tags for a message: the alias first, then any keyword family the subject or
 * snippet hits. Deterministic; the alias is always present so a tag is never empty.
 */
export function tagsFor({ rcpt, subject, snippet }) {
  const tags = [aliasOf(rcpt)];
  const hay = `${subject || ""} ${snippet || ""}`;
  for (const [tag, re] of KEYWORD_TAGS) {
    if (re.test(hay) && !tags.includes(tag)) tags.push(tag);
  }
  return tags;
}

/** Parse an Authentication-Results header into {spf, dkim, dmarc} verdicts ("" when absent). */
export function authResults(header) {
  const h = String(header || "").toLowerCase();
  const pick = (k) => {
    const m = h.match(new RegExp(`${k}=([a-z]+)`));
    return m ? m[1] : "";
  };
  return { spf: pick("spf"), dkim: pick("dkim"), dmarc: pick("dmarc") };
}

/** The metadata row the Worker records and reports. Never the body. */
export function buildMeta({ envelopeFrom, rcpt, headers, parsed, size }) {
  const fromHeader = (parsed && parsed.from && parsed.from.address) || headers.get("from") || envelopeFrom || "";
  const fromName = (parsed && parsed.from && parsed.from.name) || displayName(headers.get("from") || "");
  const subject = (parsed && parsed.subject) || headers.get("subject") || "";
  const text = (parsed && (parsed.text || stripHtml(parsed.html))) || "";
  const snippet = snippetOf(text);
  const auth = authResults(headers.get("authentication-results"));
  return {
    ts: new Date().toISOString(),
    alias: aliasOf(rcpt),
    rcpt: address(rcpt),
    envelope_from: address(envelopeFrom),
    from_addr: address(fromHeader),
    from_name: fromName || "",
    from_domain: domainOf(fromHeader) || domainOf(envelopeFrom),
    subject: String(subject || "").slice(0, 300),
    snippet,
    tags: tagsFor({ rcpt, subject, snippet }),
    size: Number(size || 0),
    attachments: parsed && Array.isArray(parsed.attachments) ? parsed.attachments.length : 0,
    message_id: headers.get("message-id") || "",
    ...auth,
  };
}

export function stripHtml(html) {
  if (!html) return "";
  return String(html)
    .replace(/<(script|style)\b[\s\S]*?<\/\1>/gi, " ")
    .replace(/<\s*(br|\/p|\/div|\/tr|\/li|\/h[1-6])\s*\/?>/gi, "\n")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/[ \t]+/g, " ");
}

/**
 * Is this message's authentication actually a problem worth a warning?
 *
 * `spf=none` alone is NOT: it only means the sender's domain publishes no SPF record, which
 * is common and says nothing about forgery — and DMARC can pass on the DKIM signature alone
 * (RFC 7489 §4.2: one aligned, passing mechanism is enough). Warning on `none` cried wolf on
 * ordinary authenticated mail, so it is silent now.
 *
 * A warning means: DMARC failed, or DKIM failed, or SPF failed/softfailed with no DKIM pass
 * to carry the message. An unsigned message with no SPF (`none`/`none`) and no DMARC verdict
 * is "unauthenticated", which is reported as a distinct, quieter note.
 */
export function authConcern(meta) {
  const spf = String(meta.spf || "").toLowerCase();
  const dkim = String(meta.dkim || "").toLowerCase();
  const dmarc = String(meta.dmarc || "").toLowerCase();
  if (dmarc === "fail" || dkim === "fail") return "fail";
  if ((spf === "fail" || spf === "softfail") && dkim !== "pass") return "fail";
  if (dmarc === "pass" || dkim === "pass" || spf === "pass") return "";
  return "unauthenticated";
}

/** The Telegram line (HTML parse mode): alias · sender · subject · snippet. No body, no ids. */
export function telegramText(meta) {
  const who = meta.from_name || meta.from_addr || meta.envelope_from || "?";
  const tags = meta.tags.filter((t) => t !== meta.alias);
  const tagStr = tags.length ? ` · ${tags.map((t) => `#${escapeHtml(t)}`).join(" ")}` : "";
  const att = meta.attachments ? ` · 📎${meta.attachments}` : "";
  let text = `📨 <b>${escapeHtml(meta.alias)}@</b> — ${escapeHtml(who)} · ${escapeHtml(meta.subject || "(sans objet)")}${tagStr}${att}`;
  if (meta.snippet) text += `\n<i>${escapeHtml(meta.snippet)}</i>`;
  const verdicts = [meta.spf && `spf:${meta.spf}`, meta.dkim && `dkim:${meta.dkim}`, meta.dmarc && `dmarc:${meta.dmarc}`].filter(Boolean);
  const concern = authConcern(meta);
  if (concern === "fail") text += `\n⚠️ ${escapeHtml(verdicts.join(" "))}`;
  else if (concern === "unauthenticated") text += `\nⓘ ${escapeHtml(verdicts.join(" ") || "no authentication results")}`;
  return text;
}

/** `12345` → `12 KB`. Mail sizes are read for "is this a real letter", not for bytes. */
export function sizeWord(bytes) {
  const n = Number(bytes) || 0;
  if (!n) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * The same arrival as a card (Telegram rich message HTML).
 *
 * The plain line answers "did something arrive"; it cannot answer "from whom, about what,
 * how big, and is it real" without becoming a run-on. That is a table with one fact per
 * row, the preview quote under it, and the authentication verdict on its own line — the
 * three things the operator asked a mail ping to tell him at a glance.
 */
export function telegramCard(meta) {
  const who = meta.from_name || meta.from_addr || meta.envelope_from || "?";
  const addr = meta.from_addr && meta.from_name && meta.from_addr !== meta.from_name ? meta.from_addr : "";
  const rows = [
    ["From", addr ? `${who} · ${addr}` : who],
    ["Subject", meta.subject || "(sans objet)"],
  ];
  const tags = (meta.tags || []).filter((t) => t !== meta.alias);
  if (tags.length) rows.push(["Tags", tags.map((t) => `#${t}`).join(" ")]);
  const extras = [meta.attachments ? `${meta.attachments} attachment${meta.attachments === 1 ? "" : "s"}` : "", sizeWord(meta.size)]
    .filter(Boolean)
    .join(" · ");
  if (extras) rows.push(["Size", extras]);

  const table = rows
    .map(([label, value]) => `<tr><td>${escapeHtml(label)}</td><td>${escapeHtml(value)}</td></tr>`)
    .join("");

  let html = `<h2>📨 ${escapeHtml(meta.alias)}@</h2>`;
  html += `<table>${table}</table>`;
  if (meta.snippet) html += `<blockquote>${escapeHtml(meta.snippet)}</blockquote>`;

  const verdicts = [meta.spf && `spf:${meta.spf}`, meta.dkim && `dkim:${meta.dkim}`, meta.dmarc && `dmarc:${meta.dmarc}`].filter(Boolean);
  const concern = authConcern(meta);
  if (concern === "fail") html += `<p><i>⚠️ ${escapeHtml(verdicts.join(" "))}</i></p>`;
  else if (concern === "unauthenticated") html += `<p><i>ⓘ ${escapeHtml(verdicts.join(" ") || "no authentication results")}</i></p>`;
  return html;
}

/**
 * A way from the card to the letter itself. Gmail's own search accepts a Message-ID, so
 * the button lands on that one message without the Worker holding any mailbox credential.
 */
export function telegramButtons(meta) {
  const id = String(meta.message_id || "").replace(/^<|>$/g, "").trim();
  if (!id) return null;
  const url = `https://mail.google.com/mail/u/0/#search/rfc822msgid:${encodeURIComponent(id)}`;
  return { inline_keyboard: [[{ text: "↗ Open in Gmail", url }]] };
}

/**
 * Should this alias ping the operator? `NOTIFY_ALIASES` is a comma list ("support,billing");
 * "*" means every alias, "none" means no alias (`navig email watch` announces them instead);
 * empty/undefined means the default set. Everything else is still forwarded and recorded —
 * it just does not buzz a phone.
 */
export const DEFAULT_NOTIFY_ALIASES = ["support", "billing", "security", "legal", "privacy", "abuse", "partnerships", "hello", "contact", "info", "press"];

export function notifyAliasList(notifyAliases) {
  const raw = String(notifyAliases || "").trim();
  if (raw === "*") return ["*"];
  if (raw.toLowerCase() === "none") return [];
  return raw ? raw.split(",").map((a) => a.trim().toLowerCase()).filter(Boolean) : DEFAULT_NOTIFY_ALIASES;
}

export function shouldNotify(alias, notifyAliases) {
  const list = notifyAliasList(notifyAliases);
  if (list[0] === "*") return true;
  return list.includes(String(alias || "").toLowerCase());
}

/**
 * The unauthenticated GET /health body. Booleans only for secrets and private
 * routing: the forwarding mailbox is the operator's private address, so the public
 * endpoint says whether one is set, never what it is.
 */
export function healthPayload(env) {
  return {
    ok: true,
    worker: "cybesis-mailroom",
    sending: Boolean(env.EMAIL),
    domain: env.DOMAIN || "",
    forwarding: Boolean(env.FORWARD_TO),
    notify_aliases: notifyAliasList(env.NOTIFY_ALIASES),
    read_token: Boolean(env.EDGE_READ_TOKEN),
  };
}

/** Constant-time-ish bearer comparison (lengths leak, contents do not). */
export function bearerOk(headerValue, expected) {
  const got = String(headerValue || "").replace(/^Bearer\s+/i, "").trim();
  if (!expected || got.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < got.length; i++) diff |= got.charCodeAt(i) ^ expected.charCodeAt(i);
  return diff === 0;
}

/**
 * The /stats window as ISO bounds ``[since, until)``. Explicit ``since``/``until``
 * (a date or an ISO timestamp) win, so a report for a historical range counts the
 * same interval as the caller's own sections; otherwise the last ``days`` days.
 */
export function statsWindow(params, now = Date.now()) {
  const parse = (v) => {
    if (!v) return null;
    const t = Date.parse(String(v));
    return Number.isNaN(t) ? null : t;
  };
  const until = parse(params.get("until")) ?? now;
  let since = parse(params.get("since"));
  if (since === null || since >= until) {
    const days = Math.min(365, Math.max(1, Number(params.get("days") || 7) || 7));
    since = until - days * 86400_000;
  }
  const days = Math.max(1, Math.round((until - since) / 86400_000));
  return { since: new Date(since).toISOString(), until: new Date(until).toISOString(), days };
}

/** Aggregate rows into the /stats shape. Pure so it can be tested without D1. */
export function aggregate(rows, days) {
  const byAlias = {};
  const byTag = {};
  const byDay = {};
  const domains = {};
  let forwarded = 0;
  let notified = 0;
  for (const r of rows) {
    byAlias[r.alias] = (byAlias[r.alias] || 0) + 1;
    for (const t of String(r.tags || "").split(",").filter(Boolean)) byTag[t] = (byTag[t] || 0) + 1;
    const day = String(r.ts || "").slice(0, 10);
    if (day) byDay[day] = (byDay[day] || 0) + 1;
    if (r.from_domain) domains[r.from_domain] = (domains[r.from_domain] || 0) + 1;
    forwarded += r.forwarded ? 1 : 0;
    notified += r.notified ? 1 : 0;
  }
  const top = Object.entries(domains).sort((a, b) => b[1] - a[1]).slice(0, 10);
  return { days, total: rows.length, forwarded, notified, by_alias: byAlias, by_tag: byTag, by_day: byDay, top_domains: top };
}

// ── NAVIG Feed: the arrival as a signed Signals event ─────────────────────────
//
// The brain records every message NAVIG tells the operator in its Feed (NAVIG OS).
// This worker posts to Telegram itself, so without this the alias mail never reached
// the Feed. With NAVIG_INGEST_URL + NAVIG_INGEST_SECRET set, each notified arrival is
// also POSTed to the brain's Signals ingest (`…/ingest/<tenant>/<source>` on the
// lighthouse), HMAC-signed the way navig.notify.signals verifies it. Metadata only —
// never the body; the same words the Telegram card shows.

/** The JSON the brain's source templates read (`{title}` / `{body}`). */
export function navigIngestPayload(meta) {
  const who = meta.from_name || meta.from_addr || meta.envelope_from || "?";
  const subject = meta.subject || "(sans objet)";
  const lines = [`From: ${who}${meta.from_addr && meta.from_addr !== who ? ` <${meta.from_addr}>` : ""}`];
  if (meta.snippet) lines.push(meta.snippet);
  const concern = authConcern(meta);
  if (concern === "fail") lines.push("⚠️ authentication failed");
  return {
    title: `📨 ${meta.alias}@ — ${who} · ${subject}`,
    body: lines.join("\n"),
    alias: meta.alias,
    from: meta.from_addr || "",
    subject,
    tags: meta.tags.join(","),
    message_id: meta.message_id || "",
  };
}

/** `X-Navig-Signature` for *body* at *ts*: sha256=<hex hmac(secret, "<ts>.<body>")>. */
export async function signIngest(secret, ts, body) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign("HMAC", key, enc.encode(`${ts}.${body}`));
  return "sha256=" + [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
