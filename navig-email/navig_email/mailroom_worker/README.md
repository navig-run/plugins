# NAVIG mailroom Worker

The edge half of the NAVIG mailroom: Cloudflare routes a domain's mail here, the Worker
forwards it to one mailbox you choose, keeps the last 200 message records (metadata only —
never bodies) when a KV namespace is bound, and optionally buzzes Telegram for the aliases
you name.

Everything is yours: your Cloudflare account, your domain, your mailbox. No account id,
database id or worker name from NAVIG is baked in, and nothing phones home.

## Deploy it

```bash
navig mailroom init ./my-mailroom --domain example.com --forward-to me@gmail.com
navig mailroom deploy ./my-mailroom
navig mailroom status https://my-mailroom.<your-subdomain>.workers.dev
navig mailroom rules example.com --to me@gmail.com      # or: --worker my-mailroom
```

`init` copies this template and fills the `__…__` placeholders. `deploy` runs
`npm install` and `wrangler deploy`, so it uses **your** wrangler login (or a
`CLOUDFLARE_API_TOKEN` you exported yourself). `rules` moves the domain's catch-all to the
mailbox, or to the Worker when you want forwarding *and* recording on the same address.

Before mail can flow, Cloudflare requires the destination address to be **verified**: the
first message Cloudflare sends to it is a confirmation link. Verify it, then deploy or
route.

## What it does with a message

1. Parses the raw MIME message with `postal-mime`.
2. Forwards it to `FORWARD_TO` (so your mailbox still receives everything).
3. Writes one metadata row — alias, sender, subject, size, SPF/DKIM/DMARC, forwarded,
   notified — through the `EVENTS` KV binding when one is bound.
4. Pings Telegram when the recipient's local part is listed in `NOTIFY_ALIASES` and both
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` secrets are set.
5. Posts the same metadata to `RECORD_WEBHOOK` when that var is set.

## Endpoints

| Path      | Auth                | Answers |
|-----------|---------------------|---------|
| `/health` | none                | worker label, domain, whether forwarding/records are on, notify aliases |
| `/events` | `Authorization: Bearer <READ_TOKEN>` | the last 200 metadata rows |

## Configuration

| Name | Kind | Meaning |
|---|---|---|
| `DOMAIN` | var | the domain whose mail arrives |
| `FORWARD_TO` | var | the mailbox that receives everything |
| `NOTIFY_ALIASES` | var | comma list of local parts that also ping Telegram |
| `DEFAULT_FROM`, `DEFAULT_FROM_NAME` | var | how the Worker identifies itself when it sends |
| `RECORD_WEBHOOK` | var | optional URL that receives each metadata row |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | secret | the Telegram sink |
| `READ_TOKEN` | secret | guards `/events` |
| `EMAIL` | send_email binding | outbound sending |
| `EVENTS` | KV namespace | optional; enables `/events` |

## Sending from the domain

Bindings only make sending *possible*: add a `send_email` binding to the Worker and call
the Email Workers `send_email` binding from your own code. The Cloudflare docs page
"Send emails from Workers" documents the exact API.

## Remove it

```bash
npx wrangler delete --name my-mailroom      # from the deployment directory
navig mailroom rules example.com --to me@gmail.com   # point the domain back at a mailbox
```
