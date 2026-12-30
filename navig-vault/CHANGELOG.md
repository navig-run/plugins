# Changelog — navig-vault

## 0.14.8 — 2026-12-30

### Fixed
- **Saving a secret waits its turn when another process is writing.** It failed at once with "database is
  locked", so `navig social upload` could crash while it saved a refreshed login.
- **The Open button of the offline opener is readable in dark mode.** It had white text on pale blue.

## 0.14.7 — 2026-12-28

### Fixed
- **`vault list` names keys outside the vault when the vault is empty too**, which is when it helps
  most. It also finds a GitHub token, and no longer reports a Gemini key as missing when it is
  stored under `google`.
- **`vault set telegram_bot_token <token>` stores the Telegram token.** NAVIG used to print that
  name, but the token was filed under a provider nothing reads.
- **`vault set --stdin` stores the whole secret.** It kept only the first line, so a private key
  or any other multi-line secret was cut to its header while the command reported success. Secrets
  stored this way before this version should be stored again.

### Changed
- **The breach check has a plain name.** `vault breach status` points to
  `navig connector connect breach`, and its credentials live under `breach/` in the vault.

## 0.14.6 — 2026-12-24

### Fixed
- **`vault remove` exits 1 when the credential could not be deleted.** It printed the failure and
  exited 0, so a script went on as if the secret was gone.

## 0.14.5 — 2026-12-22

### Fixed
- **An unreadable breach state is reported, not shown as "no findings".** The breach commands
  now stop with an error and a pointer to `navig vault status` when the stored findings exist
  but cannot be read.
- **The Telegram validator redacts the bot token**, dotted paths stay inside their profile, and `vault set openai/api-key` updates the provider credential.

## 0.14.4 — 2026-12-20

### Fixed
- **A placeholder written into a value is not a secret.** `sk_test_...`,
  `whsec_your_webhook_secret`, `replace_with_a_long_random_string`, `dev-change-me-now`,
  `tok_XXXXXXXX` and a wholly templated value (`{{ $randomString() }}`, `<%= ENV[...] %>`) are
  ordinary. A known token format still wins, a URL keeps its password check, and a sentence is
  left to the text rule. On a real project this halved the plaintext findings (370 → 161): every
  checked-out copy of a tracked `.env.example` had counted its placeholders as leaks.
- **A Supabase anon key is public**, like a publishable key: `*_ANON_KEY` ships in the browser
  bundle by design. A service-role key stays a secret.

## 0.14.3 — 2026-12-19

### Fixed
- **UI copy with numbers, punctuation or placeholders is text too.** "At least 8 characters",
  "Secret / API key *", bullet lists and `{{min}}` labels still counted as plaintext secrets.
  Two or more letter-only words, with only numbers, punctuation and placeholders between them,
  read as text; one token mixing letters with digits or symbols keeps a value a secret.

## 0.14.2 — 2026-12-19

### Fixed
- **A UI label under a secret-sounding key is no longer a plaintext secret.** `hidePassword:
  "Hide password"` in a locale file was reported as a leaked secret — and, being in every locale
  copy, as one secret pasted in 57 places. A secret-named value that reads like words is now
  `possible` (shown, never adopted); a spaced value with digits or symbols stays `likely`.
- **A duplicated secret's finding names three places and counts the rest.** Each of N places
  listed all N, so the report grew as N² (3.4 MB of text in the NAVIG OS Vault screen).

## 0.14.1 — 2026-12-13

### Fixed
- **`vault set`, `vault add` and `config set` refuse to overwrite an unreadable credential**, and
  `vault set` reports a refused update as a failure.
- **The provider fallback keeps non-active siblings**, probes the decode and reads once.
- **A legacy non-string JSON scalar secret reads back as its stored text**, and
  `resolve_json_str` unwraps the `SecretStr` from its fallback.
- **`totp_now` rejects an unsupported algorithm** with a `ValueError`.
- **Login domain matching works without navig-browser** (it uses tldextract directly).
- **The standalone atomic write mirrors core's nested retry envelope.**

## 0.14.0 — 2026-10-25

### Added
- **Secret Resolution — `vault://` references in ordinary config files.** One engine
  (`navig_vault.resolution`) resolves a whole-value `vault://…` or embedded `${VAULT:…}`
  against this vault, then the enrolled authority, with stable failure codes
  (`UNRESOLVED`, `ACCESS_DENIED`, `VAULT_LOCKED`, `AUTHORITY_UNAVAILABLE`, `CACHE_EXPIRED`, …)
  and per-operation dedupe. New verbs: `vault run --env-file` (repeatable, `--no-override`),
  `vault resolve` (metadata only), `vault doctor` (read-only, `--json`/`--strict`),
  `vault adopt` (vault first, then byte-exact atomic rewrites; idempotent) and
  `vault inject` (JSON/YAML/TOML/INI/.env templates; every output re-parsed and compared).
  `FederationClient.resolve_detail()` reports where an answer came from.

### Fixed
- **`vault run` started the command in the active space, not where you stood** — `main.py`
  chdir's into the space first, so `navig vault run -- npm run dev` ran in the wrong
  directory. The child now runs in the invocation directory.
- **`vault run -- npm …` failed on Windows**: `npm` is `npm.cmd`, which a bare
  CreateProcess never finds. The command is now looked up on the child's PATH with PATHEXT.

### Added (earlier in this release)
- **`deepseek_search` provider shortcut** — `navig vault add deepseek_search` /
  `navig vault set deepseek_search/api_key …` stores the DeepSeek Search API key
  under the search namespace with a proper label. Deliberately NOT aliased from
  bare `deepseek`: that name is the LLM key namespace (`vault.get_api_key("deepseek")`).
  The deck vault allow-list accepts `deepseek_search` too, so the OS Vault app
  can manage it.

- **`navig-vault --version` tells the truth again.** The module attribute stayed at
  0.11.0 through the 0.12 and 0.13 packaging releases, so the CLI and
  `verify_install` reported a version PyPI had never shipped. A test now pins it to
  pyproject, where the release number actually lives.

## 0.13.0 — 2026-10-19

### Fixed
- **Renaming an item could wipe its secret.** `Vault.update()` with only a label or
  metadata decrypted the payload, ran `json.loads` on it, and on a raw secret (every value
  stored by `vault set <path>` — API keys, tokens) fell back to `{}` and wrote `b"{}"` back.
  `vault edit --label` therefore destroyed the value it was meant to rename. Label/metadata
  updates now patch metadata in place and never touch the encrypted DEK or blob; a field
  merge into a non-JSON secret is refused instead of replacing it with only the new fields.
  (A read-only scan of a live 98-item vault found no item already wiped.)

### Added
- **`navig_vault.classify`** — issuer, website and category for an item from its value's
  *shape* (`EAA…` → Meta Graph, `ya29.` → Google OAuth, `gho_` → GitHub, `\d+:AA…` →
  Telegram bot, Discord bot tokens, Stripe live/test, Cloudflare, PyPI, …) and its storage
  path; unique `"<Product> — <field>"` names for unnamed items; `duplicate-of:<label>` tags
  for byte-identical values (compared by digest). Logins, sessions, host passwords and
  personal items are classified by path only and never read. Values never leave the
  module; `hint()` exposes at most 4 characters of values 16+ long.

## 0.11.0 — 2026-10-16

### Added
- **Authority rate limits.** 120 requests/min per device, 20 failed signatures/min per claimed
  device, 10 enrollments/min per source (`Authority.handle(..., source=)`); 429 + `retry_after`,
  and the client keeps its cache.

### Fixed
- **Unreadable items are named, not fatal** (moved here: 0.10.0 was published before it).
  `Vault.unreadable_items()`; `write_backup` leaves them out (`skipped_unreadable`) so the backup
  stays restorable; `rotate()` refuses by label.

## 0.10.0 — 2026-10-15

### Added
- **Keyslots, recovery, backups, federation.** A random Vault Master Key wrapped per
  keyslot (`dpapi` via ctypes, `keyfile`, the legacy `fingerprint`, `passphrase`, and an
  X25519 `recovery` slot whose private key is shown once) — `keyslots.py`. Legacy vaults keep
  working until `Vault.migrate_to_keyslots()`, which re-encrypts nothing. `rotate()` is now one
  transaction (every DEK, history DEK, slot and the canary) and aborts on any unopenable item
  instead of skipping it. `put(expected_version=)` is compare-and-swap with sealed history
  (`VaultConflict`); audit rows carry the actor (`acting_as()`), deletes are audited. An
  expired passphrase session raises `VaultLocked` instead of falling back to the fingerprint
  key. `backup.py`: recipient-key backups + verified restore into an empty dir. `refs.py`:
  the `vault://<path>[#field][?v=N]` grammar. `federation/`: the vault authority (devices,
  grants, per-request HMAC signing, values sealed to the device) and its client (offline
  cache only per grant TTL).

## 0.9.0 — 2026-10-15

### Added
- **SSO-linked website logins (`navig vault login capture`).** `WebLogin` gained
  `auth_method` / `idp` / `idp_subject` / `session_ref` — legacy payloads default to
  `password`, so existing records are untouched — plus `add_sso_login()` (refuses to
  replace a stored password with an empty SSO record, and keeps the account label
  identical to the session label so autofill's restore always finds the session) and
  `infer_idp()` (best-effort IdP hint from captured cookie hosts/names — never an auth
  decision). `auth_method` and `idp` live in the plaintext metadata, so listing logins
  still never decrypts a payload.
- **`api_ref` — a login links the stored API credential for its site.** `detect_api_ref()`
  matches the host's brand prefix against vault providers with an enabled credential
  (`notion.so` → `notion`) and returns the provider id — never a token — which the login
  record carries (payload + plaintext metadata) so automation can outlive the cookie
  session. Legacy payloads read `None`; a miss is the normal case and costs an absent
  hint.

### Changed
- **Reading a secret no longer re-derives the master key every time.** In machine-fingerprint
  mode (no passphrase) the master key is a deterministic function of the vault salt and the
  machine identity, yet every read ran Argon2id again — about 350 ms each. Listing AI
  connections reads one secret per configured provider, so every NAVIG agent turn paid 1–2 s
  here before the model was even called. The derived key is now kept for the life of the
  process, keyed by (salt, machine identity), so a rotated salt, another vault, or a changed
  machine derives afresh. Passphrase-derived keys are not cached: their lifetime stays the
  explicit, TTL-bound unlock session. Measured: listing connections 804 ms → 23 ms.

## 0.8.0 — 2026-10-10

### Added
- **Export to SVG: back up the vault, or hand someone a password.**
  - `nv export --svg <labels…> | --all [--each]` seals secrets into an ordinary SVG picture:
    AES-256-GCM, a PBKDF2-SHA256 (600k) key, and the info block bound in as AAD.
  - The passphrase is generated (~125 bits, shown once) unless you choose one (14+
    characters, via prompt or `NAVIG_VAULT_SVG_PASSPHRASE`, never argv).
  - `--each` gives every secret its own file and passphrase.
  - File names are random and the file reveals no labels.
  - `nv open` shows what an export holds (masked; `--reveal`). `nv import` adds it to this
    vault and never overwrites a secret already there.
  - `nv opener` writes `open-vault-svg.html`, which opens an export in any browser, offline,
    with WebCrypto.
  - This is the dormant *SVG Vault* project's technique, now always encrypted. Its old plain
    files still open (`nv open old.svg --save <folder>`).
  - New modules: `navig_vault.svg` (format), `transfer` (vault ↔ entries; the same shape
    navig-cabinet's backups carry), `svg_export` (what both CLIs call).
  - `svg_export.seal_texts()` is the same export held in memory, for a caller that saves the
    file itself. The NAVIG OS Vault app's Export button uses it, so the daemon writes no file.

### Fixed
- **A person whose account is named `navig` is no longer treated as a system install.**
  Only a system account (uid < 1000, or a home outside /home) or an explicit
  `NAVIG_SYSTEM_SERVICE=1` means /etc/navig — the same rule as navig core, which this
  mirrors.

## 0.1.0 — 2026-09-01

First changelog entry. This package existed before this file did, so earlier
history lives in the monorepo's git log rather than being reconstructed here —
an invented history would be worse than an honest starting point.

### Packaging
- Declares its dependency on `navig` (or deliberately does not, if it runs
  standalone) and ships the full licence text in the wheel.
