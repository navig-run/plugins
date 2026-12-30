# Changelog

## 0.4.1 — 2026-12-07

### Fixed
- **Reading a space that has no contact book no longer creates an empty one.** Every command
  but `import` and `add` now stops with "No contact book in space …" (exit 1) when
  `<space>/contacts.db` does not exist. Before, even `stats` left an empty `contacts.db`
  behind, which could pass for the real book after the book had moved to another machine.
  The global book is still created on demand.

## 0.4.0 — 2026-12-02

### Added
- **A read-only deck API for browsing contact books** under `/api/deck/contacts/`:
  `books` (the global book plus every space that has one, with counts), `stats`,
  `people?book=&tier=&q=&offset=&limit=` (paged, tier-filtered, searched the way
  `contacts search` matches) and `people/{alias}` (identifiers with their source file,
  name variants, routes with liveness, sources, and this contact's merge history; a
  merged-away alias answers with the survivor). Gated on the `contacts` module. Each
  request opens its book read-only, so a missing book is never created and two books
  can be read at once. The plugin now has a `navig.plugins` entry point to mount it:
  an editable install needs reinstalling for the gateway to see it.

## 0.3.0 — 2026-10-15

### Added
- **`contacts resolve`** asks Telegram which handles still reach a person and emits
  `{"handle": ..., "state": ...}` JSONL for `contacts flag --from-file`, or records the
  verdicts with `--write`. A handle that could not be judged (flood-wait, timeout) comes back
  `unchecked` and is never written down as dead. Needs navig >= 3.27.0 with the telegram
  extra (`pip install 'navig[telegram]'`); an older navig gets a one-line upgrade message.

## 0.2.0 — 2026-09-29

### Added
- **Runs on its own.** `pip install navig-contacts` gives a `navig-contacts` command with no
  navig installed: the same app navig mounts as `navig contacts`. The contact store moved here
  from core (`navig.store.contacts` is now an alias of `navig_contacts.store`: the same module,
  the same `contacts.db`, the same schema), and `Contact`/`Route` come from navig-sdk, so a
  contact read standalone is the object navig's message routing resolves.
- `--space` and importing a Telegram export need navig and say so in one line instead of a
  traceback. Hints name the command you actually typed (`navig-contacts …` on its own).

## 0.1.0 — 2026-09-07

`navig contacts` becomes one command over one store.

Core carried an alias→route table for message dispatch; nothing carried the
people themselves. Both halves now live here, on the schema core defines in
`navig.store.contacts`, because they were always the same question at two
depths: a route is a transport, an identifier is the address itself, and an
address belongs to exactly one person.

- Absorbs core's `list / add / show / remove / route / import`; core no longer
  registers the `contacts` verb and hard-depends on this package instead, so the
  command cannot go missing.
- `import` detects its input: a .vcf file, a folder of them, or a Telegram
  contacts.json / export ZIP.
- Merges on hard identifiers (phone, email, skype, telegram, facebook, vk).
  Names are never a merge key.
- Four reachability tiers; only `verified` means a phone number validated.
- **An imported identifier also becomes a route**, so `navig dispatch send`
  reaches everyone the import found.
- `merge` / `merges` / `undo` / `split` — every one logged and reversible.
- `--space` reads a space's own book; the default stays the global one.
- `migrate` brings a pre-merge space book onto the shared schema.
- Reports: merges, suspicious merges, rejected phones, assumed regions,
  interests, and everything dropped.
