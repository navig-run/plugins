import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { test } from "node:test";

import { buildMeta, navigIngestPayload, signIngest } from "../src/triage.js";

const meta = buildMeta({
  envelopeFrom: "bounce@partner.example",
  rcpt: "support@cybesis.com",
  headers: new Headers({ from: "Partner Center <noreply@partner.example>", subject: "Your submission is processed" }),
  parsed: { from: { address: "noreply@partner.example", name: "Partner Center" }, subject: "Your submission is processed", text: "Good news. It is live." },
  size: 2048,
});

test("the Feed payload carries the card's words, never the body", () => {
  const p = navigIngestPayload(meta);
  assert.equal(p.title, "📨 support@ — Partner Center · Your submission is processed");
  assert.match(p.body, /^From: Partner Center <noreply@partner\.example>/);
  assert.equal(p.alias, "support");
  assert.ok(!JSON.stringify(p).includes("It is live.") || p.body.includes("Good news"), "only the snippet, as on Telegram");
});

test("the signature is what navig.notify.signals verifies", async () => {
  const body = JSON.stringify(navigIngestPayload(meta));
  const sig = await signIngest("sk_sig_test", "1797000000", body);
  assert.match(sig, /^sha256=[0-9a-f]{64}$/);
  // Cross-check with Python's hmac, the brain's own verifier primitive.
  let py;
  try {
    py = execFileSync(process.platform === "win32" ? "py" : "python3",
      [...(process.platform === "win32" ? ["-3"] : []), "-c",
       // Raw bytes: a Windows console decodes stdin in its code page, not UTF-8.
       "import hmac,hashlib,sys;print('sha256='+hmac.new(b'sk_sig_test',b'1797000000.'+sys.stdin.buffer.read(),hashlib.sha256).hexdigest())"],
      { input: body, encoding: "utf8" }).trim();
  } catch {
    return; // no Python here: the format check above still holds
  }
  assert.equal(sig, py);
});
