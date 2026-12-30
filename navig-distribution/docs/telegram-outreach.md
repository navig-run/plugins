# Telegram outreach

Post a project's message into Telegram groups and channels — with a draft queue,
an approval the owner gives from Telegram itself, and a journal that says whether
the post is still live. `review` sends each draft as an **interactive card** to the
operator's bot DM (Open / Approve / Reject / Back / Close, edited in place); the
**owner's own Telegram user session** posts the approved words, because a bot
cannot post into a group it was not added to. No bot account is created and no
second account store is added: the session and api credentials come from
`navig telegram` (the vault) unless an account names its own session file.

Everything here is offline-testable: Telethon is imported only at call time,
`tests/test_telegram_outreach.py` drives the whole queue with a fake session, and
`tests/test_telegram_cards.py` drives the cards with a fake Bot API.

## The model, in one line

    target → draft → review card → approve → gate → post → journal

The same `target` / `draft` / `gate` / `post` model covers non-Telegram
destinations. A `website` target passes the queue and the approval exactly like
a group, but the final step is manual: `post` returns a package to submit, then
records the public URL the operator supplies.

## Commands

```powershell
navig distribution telegram accounts --add owner          # registry + today's quota
navig distribution telegram target-add --project schema --target @schema_chat `
    --kind telegram_group --title "Schema chat" --language ru
navig distribution telegram draft --project schema --target <target-id> --body "…"
navig distribution telegram review                         # sends the review cards
navig distribution telegram approve <draft-id> --note "ok"
navig distribution telegram post <draft-id>                # gate → send → journal
navig distribution telegram verify                          # were any posts deleted?
navig distribution telegram status
navig distribution telegram log --project schema
```

Every command accepts `--json`. `post --dry-run` runs the full gate and prints
what would be sent without sending or writing anything. `review --dry-run`
renders the cards (text and buttons) instead of sending them.

The approval flow is intentionally two-step:

1. `draft` queues the words.
2. `review` sends each draft as a card to the operator's **bot DM** (a button
   carries only `cd:dist:<action>:<draft-id>`; the draft stays in `telegram.json`).
   The summary shows target, state and a preview; **Open** expands the exact
   rendered words, **Approve** / **Reject** sit on that detail card, and **Close**
   collapses it.
3. **Approve** records the yes, then runs `post_approved` — the fail-closed gate —
   and edits the same card into the result: the posted link, or the gate's
   blockers verbatim. **Reject** asks for a one-line reason in the card and
   records it; a slash command cancels that prompt. The CLI (`approve`, `reject`,
   `post`) and the deck remain equivalent paths.
4. `post <id>` runs the gate, sends through the owner's session, and writes a
   journal row with the chat, message id and canonical link.
5. `verify` asks Telegram for each journalled message id and marks the rows whose
   message no longer exists as `deleted`.

## Configuration

Default location: `<NAVIG data dir>/distribution/telegram.json` (override the
whole path with `NAVIG_DISTRIBUTION_TELEGRAM_CONFIG`, or pass `path=` in code).
The file is created with sane defaults on first use. A corrupt file is reported,
never replaced — a failed read must not become a destructive write. Writes are
atomic (temporary file + replace), but this is operator state, not a
multi-writer database: one person's serial CLI/deck actions, not parallel
automation.

```jsonc
{
  "version": 1,
  "review_chat": "me",          // where review went: "me" = Saved Messages, or the bot DM that got the card
  "dry_run": false,
  "accounts": [
    {
      "name": "owner",
      "session_path": "",       // "" = reuse the vault StringSession
      "api_id": null,           // null = vault, then NAVIG_TG_API_ID
      "api_hash": null,         // null = vault, then NAVIG_TG_API_HASH
      "daily_limit": 5,
      "spacing_min_minutes": 5,
      "spacing_max_minutes": 10,
      "warmup": true,           // first 3 calendar days: max 2 posts/day
      "enabled": true,
      "created_at": "2026-10-20T10:00:00Z"
    }
  ],
  "targets": [
    {
      "id": "target-a1b2c3d4e5", // stable: sha256(project + normalised chat)
      "project_id": "schema",
      "target": "@schema_chat",  // @username or negative numeric id
      "kind": "telegram_group",  // telegram_group | telegram_channel | website
      "title": "Schema chat",
      "language": "ru",          // ru | en
      "rules_note": "only on Fridays",
      "daily_limit": null,       // overrides the account cap when set
      "cooldown_days": 30,
      "enabled": true,
      "last_error": null
    }
  ],
  "drafts": [
    {
      "id": "draft-1a2b3c4d5e",
      "project_id": "schema",
      "target_id": "target-a1b2c3d4e5",
      "body": "{project} is live: {url}",
      "variant_key": "",
      "state": "draft",          // draft | sent_for_review | approved | rejected | posted | failed
      "content_hash": "…",
      "approved_hash": null,     // bound at approval; an edit breaks the approval
      "review_chat": null,
      "review_message_id": null, // the review message/card id, when one was sent
      "reviewer_note": null,
      "created_at": "…",
      "updated_at": "…"
    }
  ],
  "posts": [
    {
      "id": "post-…",
      "draft_id": "draft-1a2b3c4d5e",
      "target_id": "target-a1b2c3d4e5",
      "project_id": "schema",
      "account": "owner",
      "chat_id": -1001234567890,
      "chat": "@schema_chat",
      "message_id": 42,
      "message_url": "https://t.me/schema_chat/42",
      "canonical_url": "https://schema.cx/",
      "content_hash": "…",
      "posted_at": "2026-10-20T12:00:00Z",
      "status": "posted",        // posted | deleted | error
      "error": null
    }
  ]
}
```

Targets are normalised on the way in: `https://t.me/MyGroup`, `t.me/mygroup` and
`mygroup` all become `@mygroup`; a numeric id stays as-is. The target id is
derived from project + normalised chat, so re-running `target-add` updates the
row instead of creating a second one.

Credentials are resolved in this order: the account's own `api_id`/`api_hash`
(only if you set them), then the NAVIG vault written by `navig telegram setup`,
then `NAVIG_TG_API_ID` / `NAVIG_TG_API_HASH`. Leaving both fields `null` keeps
the secret in the vault or the environment — a value written into this JSON file
is plaintext on disk. An account with a `session_path` uses that Telethon session
file instead of the vault `StringSession`; `session_path` itself is a credential,
so protect that file.

## Safety rules (the gate)

`post` fails closed, with `blockers` and `warnings` shaped like `navig
distribution`'s publication gate:

| Check | Rule |
|---|---|
| `target_enabled` | the target is enabled |
| `account_enabled` | the account is enabled |
| `destination` | groups and channels only — a positive numeric id (a user) or a `*bot` username is refused; a website is the manual transport |
| `approval` | the draft's state is `approved`, and its body still matches `approved_hash` |
| `daily_limit` | today's posts for the account and for the target are both below the effective limit; a warmup account is capped at 2/day |
| `spacing` | enough time since the last post to the **same chat**; the window is randomised inside `spacing_min_minutes..spacing_max_minutes`, seeded by the draft id so a test is stable |
| `duplicate` | neither the rendered content hash nor the canonical promoted URL was posted to this chat inside `cooldown_days` |
| `duplicate_recent` | no other account posted into this chat in the last hour |
| `length` | a message over Telegram's 4096-character cap warns |
| `dry_run` | a dry run says so and bypasses the network and every write |

The canonical URL is the first `http(s)` link in the rendered body, normalised
with `navig_distribution.urls.canonical_key` (tracking parameters removed). It
falls back to the Telegram message link when the body carries no link.

`deleted` posts still count toward the daily limit and the duplicate cooldown: a
post that a moderator removed is not permission to post it again.

## Variants

`select_variant(variants, key)` uses SHA-256 of the key, so the same draft always
renders the same wording while different drafts spread across the variants.
`render(body, project, target)` replaces `{project}`, `{url}` and `{group_link}`;
unknown placeholders are left literal rather than silently blanked.

## Website targets

Register a site exactly like a group:

```powershell
navig distribution telegram target-add --project schema --target https://schema.cx/submit `
    --kind website --title "Schema submit form"
```

The queue, approval and safety checks are shared. `post` returns
`package.body` and instructions instead of sending, because a website has no
send API. After submitting it yourself, record the public URL:

```powershell
navig distribution telegram post <draft-id> --url https://schema.cx/live/schema
```

That writes the same journal row (account `manual`) that a Telegram post writes,
so `log`, `status` and duplicate protection treat both transports the same way.

## Wiring the NAVIG OS deck

The deck calls the same library functions over HTTP; it never re-implements the
rules in TypeScript:

- `GET/POST /api/deck/distribution/telegram/accounts`
- `GET/POST /api/deck/distribution/telegram/targets`
- `GET/POST /api/deck/distribution/telegram/drafts`
- `POST …/telegram/review`, `…/approve`, `…/reject`, `…/post`, `…/verify`
- `GET …/telegram/status`

Every route is gated on the `distribution` module (403 `module_disabled` when it
is off). `POST …/telegram/post` runs the CLI's gate; a refused draft answers
`409 gate_blocked` with the full gate report in `details.gate` and the draft in
`details.draft`, and the UI renders those blockers instead of sending. The
`Telegram` section of the Distribution app shows accounts with today's quota,
targets, the draft queue with its gate state, and the
review/approve/reject/post/verify actions. **Post stays disabled until the draft
is approved**, and a dry run neither sends nor writes.

Remaining follow-ups:

- `npm run regen` for the plugin catalog card and README command table;
- land through `npm run land` (the branch gate runs once there);
- a visual pass on the deck surface (no pixel baseline was updated here).

No deck change was needed for the website path: it is a target kind, not a
second queue.
