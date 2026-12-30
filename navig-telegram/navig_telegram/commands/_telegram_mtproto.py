"""MTProto user-account manager commands — the "Telegram Manager" engine CLI.

Registered onto the existing ``telegram_app`` by ``commands/telegram.py`` via
``register(telegram_app)``. Full-account power: login, list/organize chats,
backfill history, search, move/forward across topics & groups, dedupe, links.
All driven by the OWNER's own account (navig.telegram engine).
"""

from __future__ import annotations

import json

import typer
from navig import console_helper as ch


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def _ids(spec: str) -> list[int]:
    return [int(x) for x in str(spec).replace(" ", "").split(",") if x]


def _own_target_label(target: str | None) -> str:
    """Name the own-account alert destination (unset = the navig bot DM)."""
    t = str(target or "").strip()
    if not t:
        return "navig bot (your DM)"
    if t.lower() == "me":
        return "Saved Messages (me)"
    return t


def register(telegram_app: typer.Typer) -> None:
    _ACCOUNT_HELP = "account name from the distribution registry (default: the vault account)"
    _SESSION_HELP = "explicit Telethon .session file (a different account, own catalog)"
    """Attach all MTProto manager commands to the given telegram Typer app."""

    history_app = typer.Typer(help="Backfill full Telegram history into the searchable catalog")
    telegram_app.add_typer(history_app, name="history")

    folders_app = typer.Typer(help="Chat folders (dialog filters): list / export / apply a layout")
    telegram_app.add_typer(folders_app, name="folders")

    contacts_app = typer.Typer(
        help="Your Telegram contact list: inspect it, and file a group's members into it")
    telegram_app.add_typer(contacts_app, name="contacts")

    @telegram_app.command("setup")
    def tg_setup(
        api_id: int = typer.Option(..., "--api-id", prompt="Telegram api_id (my.telegram.org)"),
        api_hash: str = typer.Option(..., "--api-hash", prompt="Telegram api_hash", hide_input=True),
    ) -> None:
        """Store your Telegram api_id/api_hash (from my.telegram.org) in the vault."""
        from navig.telegram import config as tgcfg
        tgcfg.set_api_credentials(api_id, api_hash)
        ch.success("Saved api_id/api_hash to the vault.")
        ch.info("Next: navig telegram login <+phone>")

    @telegram_app.command("login")
    def tg_login(
        phone: str = typer.Argument(None, help="Your phone, e.g. +33123456789 (asked for when omitted)"),
        session_file: str = typer.Option(
            None, "--session-file",
            help="Log a SECOND identity into this Telethon session file; the vault's main account is untouched"),
    ) -> None:
        """Step 1 - send a login code to your Telegram app."""
        import sys

        from navig.telegram import auth
        from navig.telegram import config as tgcfg
        # The phone used to be a required argument, so it landed in shell history
        # and in every transcript. Ask for it when it is omitted.
        if not phone:
            if not sys.stdin.isatty():
                ch.error("No terminal to ask on. Pass the phone: navig telegram login +33612345678")
                raise typer.Exit(2)
            phone = str(typer.prompt("Phone (e.g. +33612345678)")).strip()
        if not phone:
            ch.error("No phone given.")
            raise typer.Exit(2)
        if not tgcfg.have_api_credentials():
            # A missing vault engine is not missing credentials: re-running setup
            # would ask you to overwrite secrets that are there, just unreadable.
            reason = tgcfg.vault_unavailable_reason()
            if reason:
                ch.error(f"Telegram credentials could not be read: {reason}")
                ch.info("Your credentials are probably intact — install the vault engine "
                        "rather than re-running `navig telegram setup`.")
                raise typer.Exit(1)
            ch.error("No api_id/api_hash yet. Run: navig telegram setup")
            raise typer.Exit(1)
        try:
            status = _run(auth.request_code(phone, session_file=session_file))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if status == "already_authorized":
            ch.success("Already logged in.")
        else:
            extra = f' --session-file "{session_file}"' if session_file else ""
            ch.info(f"Code sent. Complete with: navig telegram confirm{extra} [--password <2fa>]")

    @telegram_app.command("confirm")
    def tg_confirm(
        code: str = typer.Argument(None, help="The login code Telegram sent you (asked for, hidden, when omitted)"),
        password: str = typer.Option(None, "--password", hide_input=True, help="2FA password if enabled"),
        session_file: str = typer.Option(
            None, "--session-file", help="The same path given to `login --session-file`"),
    ) -> None:
        """Step 2 - complete login with the code (+ 2FA password if asked)."""
        import sys

        from navig.telegram import auth
        # A login code is a one-time secret: never require it on the command line.
        if not code:
            if not sys.stdin.isatty():
                ch.error("No terminal to ask on. Pass the code: navig telegram confirm <code>")
                raise typer.Exit(2)
            code = str(typer.prompt("Login code from Telegram", hide_input=True)).strip()
        try:
            res = _run(auth.confirm_code(code, password, session_file=session_file))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if res.get("status") == "need_2fa":
            ch.info("2FA enabled - re-run: navig telegram confirm <code> --password <2fa>")
        else:
            ch.success(f"Logged in as {res.get('username')} (id {res.get('id')})")
            if session_file:
                ch.info(f"Session written to {auth.normalize_session_file(session_file)} "
                        "- register it with: navig distribution telegram accounts --add <name> "
                        "--session-path <that file>")

    @telegram_app.command("logout")
    def tg_logout() -> None:
        """Forget the stored Telegram user session."""
        from navig.telegram import auth
        auth.logout()
        ch.success("Logged out - session cleared from the vault.")


    @telegram_app.command("dialogs")
    def tg_dialogs(
        kind: str = typer.Option(None, "--kind", help="channel|supergroup|group|user"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """List all your chats / channels / groups."""
        from navig.telegram import dialogs
        try:
            rows = _run(dialogs.list_dialogs(kinds=[kind] if kind else None))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        for r in rows:
            flag = " [forum]" if r.get("is_forum") else ""
            ch.console.print(f"  {r['chat_id']:>14}  \\[{r['kind']:<10}] {r['title']}{flag}")
        ch.dim(f"\n{len(rows)} dialogs")

    @telegram_app.command("topics")
    def tg_topics(
        chat: str = typer.Argument(..., help="forum chat id / @username"),
        limit: int = typer.Option(None, "--limit", help="stop after N topics"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """List forum topics in a forum supergroup (pages through all of them)."""
        from navig.telegram import dialogs
        rows = _run(dialogs.list_topics(chat, limit=limit))
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        for t in rows:
            flags = "".join(("📌" if t.get("pinned") else "", "🔒" if t.get("closed") else ""))
            ch.console.print(f"  {t['topic_id']:>10}  {t['title']} {flags}".rstrip())
        ch.dim(f"\n{len(rows)} topics")

    @history_app.command("sync")
    def tg_history_sync(
        chat: str = typer.Option(None, "--chat", help="chat id / @username (one chat)"),
        all_: bool = typer.Option(False, "--all", help="backfill EVERY dialog"),
        limit: int = typer.Option(None, "--limit", help="max messages per chat"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
    ) -> None:
        """Backfill history into the catalog so search covers everything.

        A named account (or an explicit --session) backfills into ITS OWN catalog:
        chat and message ids are peer-local, so one database cannot hold two
        accounts without corrupting every reference.
        """
        from navig.telegram import accounts, history
        if not chat and not all_:
            ch.error("Pass --chat <id|@user> or --all")
            raise typer.Exit(1)
        try:
            acct = accounts.resolve(account, session=session)
            if acct.source == "vault" and session is None:
                if all_:
                    res = _run(history.sync_all(limit_per_chat=limit))
                    ch.success(f"Synced {res['chats']} chats - {res['messages']} messages, {res['media']} media")
                else:
                    res = _run(history.sync_chat(chat, limit=limit))
                    ch.success(f"Synced '{res['title']}' - {res['messages']} messages, "
                               f"{res['media']} media, {res['links']} links")
                return
            store = accounts.catalog(acct)

            async def _go():
                async with accounts.open_account(acct) as client:
                    if all_:
                        return await history.sync_all(limit_per_chat=limit, client=client, store=store)
                    return await history.sync_chat(chat, limit=limit, client=client, store=store)

            res = _run(_go())
            if all_:
                ch.success(f"Synced {res['chats']} chats - {res['messages']} messages, {res['media']} media "
                           f"[dim]({acct.name})[/dim]")
            else:
                ch.success(f"Synced '{res['title']}' - {res['messages']} messages, "
                           f"{res['media']} media, {res['links']} links [dim]({acct.name})[/dim]")
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc

    @telegram_app.command("search")
    def tg_search(
        query: str = typer.Argument(...),
        chat: int = typer.Option(None, "--chat", help="restrict to one chat id"),
        live: bool = typer.Option(False, "--live", help="search live in --chat (not the catalog)"),
        limit: int = typer.Option(30, "--limit"),
    ) -> None:
        """Search all backfilled conversations + media (or --live in one chat)."""
        from navig.telegram import search
        try:
            if live:
                if not chat:
                    ch.error("--live needs --chat <id>")
                    raise typer.Exit(1)
                rows = _run(search.search_live(chat, query, limit=limit))
            else:
                rows = search.search(query, chat_id=chat, limit=limit)
        except typer.Exit:
            raise  # deliberate exit; the catch-all below would rewrite its code
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        for r in rows:
            snippet = (r.get("text") or r.get("snippet") or "")[:90].replace("\n", " ")
            ch.console.print(f"  {r.get('chat_id')}/{r.get('message_id')}  {snippet}")
        ch.dim(f"\n{len(rows)} hits")

    @telegram_app.command("forward")
    def tg_forward(
        from_chat: str = typer.Argument(...),
        ids: str = typer.Argument(..., help="message id(s), comma-separated"),
        to_chat: str = typer.Argument(...),
        copy: bool = typer.Option(False, "--copy", help="drop the forwarded-from header"),
    ) -> None:
        """Forward (or --copy) messages to another chat/channel."""
        from navig.telegram import organize
        res = _run(organize.forward(from_chat, _ids(ids), to_chat, drop_author=copy))
        ch.success(f"Forwarded {res['forwarded']} message(s) -> {res['to']}")

    @telegram_app.command("story")
    def tg_story(
        file: str = typer.Argument(..., help="a vertical video (<= 60 s) or a photo"),
        caption: str = typer.Option("", "--caption", "-c", help="story caption"),
        to: str = typer.Option("me", "--to", help="'me' (your profile) or a channel you administer (@name / id)"),
        period: int = typer.Option(24, "--period", help="hours it stays up: 6, 12, 24, 48 (not 24 needs Premium)"),
        privacy: str = typer.Option("public", "--privacy", help="public, contacts, close-friends"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        confirm: bool = typer.Option(False, "--confirm", help="actually post (default: show the plan, send nothing)"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        """Post a story as a person (MTProto) — the bot API cannot. Dry-run unless --confirm."""
        from navig_telegram.stories import StoryError, plan_story, send_story

        try:
            plan = plan_story(file, caption=caption, peer=to, period_h=period, privacy=privacy)
        except StoryError as exc:
            ch.error(str(exc))
            raise typer.Exit(2) from exc
        if not confirm:
            if as_json:
                ch.raw_print(json.dumps({"dry_run": True, **plan.to_dict()}, ensure_ascii=False))
                return
            length = f", {plan.duration:.1f} s" if plan.duration else ""
            ch.info(f"DRY-RUN: would post a {plan.kind} story{length} to {plan.peer} as account "
                    f"'{account if session is None else session}' — {plan.period_h} h, {plan.privacy}")
            for n in plan.notes:
                ch.warning(n)
            ch.dim("Re-run with --confirm to post it.")
            return
        from navig.telegram import accounts

        async def _go():
            acct = accounts.resolve(account, session=session)
            async with accounts.open_account(acct) as client:
                return await send_story(client, plan)

        try:
            res = _run(_go())
        except Exception as exc:  # noqa: BLE001 - Telegram RPC errors carry the reason
            ch.error("Story not posted", str(exc))
            raise typer.Exit(1) from exc
        if as_json:
            ch.raw_print(json.dumps({"dry_run": False, **res}, ensure_ascii=False))
            return
        ch.success(f"Story posted to {res['peer']}" + (f" (id {res['id']})" if res.get("id") else ""))

    @telegram_app.command("move")
    def tg_move(
        from_chat: str = typer.Argument(...),
        ids: str = typer.Argument(..., help="message id(s), comma-separated"),
        to_chat: str = typer.Argument(...),
        confirm: bool = typer.Option(False, "--confirm", help="actually move (copy then delete)"),
    ) -> None:
        """Move messages to another chat/group (copy + delete). Dry-run unless --confirm."""
        from navig.telegram import organize
        res = _run(organize.move(from_chat, _ids(ids), to_chat, confirm=confirm))
        if res.get("dry_run"):
            ch.info(f"DRY-RUN: would move {res['would_move']} message(s). Re-run with --confirm.")
        else:
            ch.success(f"Moved {res['moved']}, deleted {res['deleted']} from origin")
            if res.get("skipped"):
                ch.warning(
                    f"{res['skipped']} message(s) could not be forwarded — "
                    "left in place (not deleted)"
                )

    @telegram_app.command("rename")
    def tg_rename(
        chat: str = typer.Argument(...),
        title: str = typer.Argument(...),
        confirm: bool = typer.Option(False, "--confirm"),
    ) -> None:
        """Rename a chat/channel title (needs admin). Dry-run unless --confirm."""
        from navig.telegram import organize
        res = _run(organize.rename(chat, title, confirm=confirm))
        if res.get("dry_run"):
            ch.info(f"DRY-RUN: would rename -> '{title}'. Re-run with --confirm.")
        else:
            ch.success(f"Renamed -> '{title}'")

    @folders_app.command("list")
    def tg_folders_list(json_out: bool = typer.Option(False, "--json")) -> None:
        """List your chat folders with their members."""
        from navig.telegram import folders
        rows = _run(folders.list_folders())
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
            return
        for f in rows:
            emo = (f.get("emoticon") or "").strip()
            ch.console.print(f"  \\[{f['id']:>3}] {emo} {f['title']}  "
                             f"(include {len(f['include'])}, exclude {len(f['exclude'])})")
        ch.dim(f"\n{len(rows)} folders")

    @folders_app.command("export")
    def tg_folders_export(path: str = typer.Argument(..., help="write current folders to this JSON file")) -> None:
        """Dump current folders to an editable plan file (ids + raw peer ids)."""
        from navig.telegram import folders
        rows = _run(folders.list_folders())
        plan = [{
            "id": f["id"], "title": f["title"], "emoticon": f.get("emoticon") or "",
            "flags": f.get("flags") or {},
            "include": [p["id"] for p in f["include"]],
            "exclude": [p["id"] for p in f["exclude"]],
        } for f in rows]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, ensure_ascii=False, indent=2)
        ch.success(f"Exported {len(plan)} folders -> {path}")

    @folders_app.command("apply")
    def tg_folders_apply(
        path: str = typer.Argument(..., help="folder plan JSON (list of folder specs)"),
        confirm: bool = typer.Option(False, "--confirm", help="actually write the folders"),
        prune: bool = typer.Option(False, "--prune", help="delete existing folders not in the plan"),
    ) -> None:
        """Apply a folder layout from a plan file. Dry-run unless --confirm."""
        from navig.telegram import folders
        with open(path, encoding="utf-8") as fh:
            plan = json.load(fh)
        res = _run(folders.apply_plan(plan, confirm=confirm, prune=prune))
        for a in res["actions"]:
            miss = f"  ⚠ {len(a['unresolved'])} unresolved" if a["unresolved"] else ""
            ch.console.print(f"  {a['op']:<6} \\[{a['id']:>3}] {a['title']}  "
                             f"(+{a['include']}/-{a['exclude']}){miss}")
        if res["deletes"]:
            ch.console.print(f"  delete folders: {res['deletes']}")
        if res["dry_run"]:
            ch.info(f"DRY-RUN: {res['creates']} create, {res['updates']} update, "
                    f"{len(res['deletes'])} delete. Re-run with --confirm.")
        else:
            ch.success(f"Applied: {res['creates']} created, {res['updates']} updated, "
                       f"{len(res['deletes'])} deleted.")

    @folders_app.command("rename")
    def tg_folders_rename(
        path: str = typer.Argument(..., help="JSON list of {id, title, emoticon?} folder renames"),
        confirm: bool = typer.Option(False, "--confirm", help="actually rename the folders"),
    ) -> None:
        """Rename folders (label only, membership untouched). Dry-run unless --confirm."""
        from navig.telegram import folders
        with open(path, encoding="utf-8") as fh:
            renames = json.load(fh)
        res = _run(folders.rename_folders(renames, confirm=confirm))
        for ch_ in res["changes"]:
            emo = (ch_.get("emoticon") or "").strip()
            ch.console.print(f"  \\[{ch_['id']:>3}] {emo} '{ch_['from']}'  ->  '{ch_['to']}'")
        if res["dry_run"]:
            ch.info(f"DRY-RUN: {res['renamed']} folder(s) would be renamed. Re-run with --confirm.")
        else:
            ch.success(f"Renamed {res['renamed']} folder(s).")

    @telegram_app.command("rename-bulk")
    def tg_rename_bulk(
        path: str = typer.Argument(..., help="JSON list of {chat, title} rename specs"),
        confirm: bool = typer.Option(False, "--confirm", help="actually rename"),
        delay: float = typer.Option(2.0, "--delay", help="seconds between renames (flood-safe)"),
    ) -> None:
        """Rename many chats from a plan file, flood-safe (one session, throttled,
        auto-handles FloodWait). Dry-run unless --confirm. Chats you can't rename
        (no admin/change_info) are reported as errors and skipped."""
        from navig.telegram import organize
        with open(path, encoding="utf-8") as fh:
            specs = json.load(fh)
        results = _run(organize.rename_many(specs, confirm=confirm, delay=delay))
        renamed = skipped = 0
        for r in results:
            st = r["status"]
            if st == "dry_run":
                ch.console.print(f"  would rename  {r['chat']}  -> '{r['title']}'")
            elif st == "renamed":
                renamed += 1
                ch.console.print(f"  renamed       {r['chat']}  -> '{r['title']}'")
            else:
                skipped += 1
                ch.console.print(f"  skip          {r['chat']}  -> '{r['title']}'  ({r.get('error','')})")
        if not confirm:
            ch.info(f"DRY-RUN: {len(results)} rename(s) planned. Re-run with --confirm (--delay {delay}s).")
        else:
            ch.success(f"Renamed {renamed}, skipped {skipped}.")

    @telegram_app.command("delete")
    def tg_delete(
        chat: str = typer.Argument(...),
        ids: str = typer.Argument(..., help="message id(s), comma-separated"),
        confirm: bool = typer.Option(False, "--confirm"),
    ) -> None:
        """Delete messages (revoke for all). Dry-run unless --confirm."""
        from navig.telegram import organize
        res = _run(organize.delete_messages(chat, _ids(ids), confirm=confirm))
        if res.get("dry_run"):
            ch.info(f"DRY-RUN: would delete {res['would_delete']} message(s). Re-run with --confirm.")
        else:
            ch.success(f"Deleted {res['deleted']} message(s)")

    @telegram_app.command("delete-chat")
    def tg_delete_chat(
        chat: str = typer.Argument(..., help="chat id / @username to DELETE entirely"),
        confirm: bool = typer.Option(False, "--confirm", help="actually delete it"),
        expect_title: str = typer.Option(
            None, "--expect-title",
            help="refuse unless the resolved chat has exactly this title (script fuse)"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Delete a whole chat/group/channel for everyone. Dry-run unless --confirm.

        This is not `delete` (which removes messages) — it removes the chat itself, with
        no undo. The dry run prints the resolved title and member count so you confirm
        against a name, not an id.
        """
        from navig.telegram import organize
        res = _run(organize.delete_chat(chat, confirm=confirm, expect_title=expect_title))
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        who = f"{res['title']!r} (id {res['id']}, {res.get('members') or '?'} members)"
        if res.get("dry_run"):
            ch.warning(f"DRY-RUN: would DELETE {who} for everyone. Re-run with --confirm.")
        else:
            ch.success(f"Deleted {who}")

    @telegram_app.command("download-media")
    def tg_download_media(
        chat: str = typer.Argument(..., help="channel/chat id or @username"),
        out: str = typer.Option(..., "-o", "--out", help="staging folder (ChatExport-shaped)"),
        from_sender: str = typer.Option(None, "--from", help="only this sender's media (id/@username)"),
        ids: str = typer.Option(None, "--ids", help="only these message id(s), comma-separated"),
        limit: int = typer.Option(None, "--limit", help="max messages to scan"),
        since_id: int = typer.Option(0, "--since-id", help="skip messages with id <= this"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Download a channel's media BYTES into a ChatExport-shaped staging folder
        (photos/ video_files/ files/ + _catalog/manifest.jsonl). Read-only on Telegram."""
        from navig.telegram import media
        res = _run(media.download_channel_media(
            chat, dest=out, from_sender=from_sender,
            ids=_ids(ids) if ids else None, limit=limit, since_id=since_id or None))
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        kinds = ", ".join(f"{k}:{v}" for k, v in res["by_kind"].items()) or "none"
        ch.success(f"Downloaded {res['media']} media ({kinds}) -> {res['dest']}")
        if res["skipped"]:
            ch.dim(f"{len(res['skipped'])} skipped (failed download)")

    @telegram_app.command("links")
    def tg_links(
        chat: str = typer.Argument(...),
        limit: int = typer.Option(500, "--limit"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Extract & classify links (tiktok/youtube/url) from a chat's recent messages."""
        from navig.telegram import organize
        res = _run(organize.links(chat, limit=limit))
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        ch.success(f"{res['total']} links - " + ", ".join(f"{k}:{v}" for k, v in res["by_provider"].items()))

    # ── members & contacts ───────────────────────────────────────────────────

    def _report_unpersisted(res: dict) -> None:
        """Writes Telegram accepted that did not produce a contact.

        addContact can return success without the contact sticking (observed for
        someone who had blocked the owner), so "sent" is not "filed".
        """
        gone = res.get("not_persisted") or []
        if not gone:
            return
        ch.warning(f"  {len(gone)} write(s) accepted but the contact did not stick:")
        for r in gone[:10]:
            ch.console.print(f"    · @{r.get('username') or r.get('handle') or r['user_id']}")
        if len(gone) > 10:
            ch.dim(f"    … and {len(gone) - 10} more")
        ch.dim("    Usually means they have blocked you. Not counted as filed.")

    def _filed(res: dict) -> int:
        """Rows that actually filed a contact — written minus the ones that did not stick."""
        if "persisted" in res:
            return int(res["persisted"])
        gone = {r.get("user_id") for r in res.get("not_persisted") or []}
        return sum(1 for r in res["written"] if r.get("user_id") not in gone)

    def _who(row: dict) -> str:
        name = " ".join(x for x in (row.get("first_name"), row.get("last_name")) if x)
        handle = f"@{row['username']}" if row.get("username") else f"id:{row['user_id']}"
        return f"{handle:<24} {name}".rstrip()

    @telegram_app.command("members")
    def tg_members(
        chat: str = typer.Argument(..., help="group id / @username / t.me link"),
        limit: int = typer.Option(None, "--limit", help="stop after N members"),
        bots: bool = typer.Option(False, "--bots", help="include bots"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """List the members of a group you can see."""
        from navig.telegram import contacts as tgc
        try:
            info = _run(tgc.chat_info(chat))
            rows = _run(tgc.list_members(chat, limit=limit))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if not bots:
            rows = [r for r in rows if not r["is_bot"]]
        if json_out:
            ch.raw_print(json.dumps({"chat": info, "members": rows}, indent=2, default=str))
            return
        ch.header(info["title"] or str(chat),
                  f"{info['kind']} · {info.get('members') or len(rows)} members")
        for r in rows:
            mark = "✓" if r["is_contact"] else " "
            ch.console.print(f"  {mark} {_who(r)}")
        contacts_n = sum(1 for r in rows if r["is_contact"])
        ch.dim(f"\n{len(rows)} listed · {contacts_n} already in your contacts")

    @contacts_app.command("list")
    def tg_contacts_list(
        tag: str = typer.Option(None, "--tag", help="only contacts carrying this marker"),
        notes: bool = typer.Option(
            False, "--notes", help="also read each private note (one request per contact)"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """List your saved Telegram contacts (optionally only tagged ones)."""
        from navig.telegram import contacts as tgc
        try:
            rows = _run(tgc.list_contacts(tag=tag, with_notes=notes))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        for r in rows:
            suffix = f"   -- {r['note']}" if r.get("note") else ""
            ch.console.print(f"  {_who(r)}{suffix}")
        ch.dim(f"\n{len(rows)} contacts" + (f" tagged '{tag}'" if tag else ""))
        if tag and not notes:
            ch.dim("Markers written as notes are invisible here - add --notes to include them.")

    @contacts_app.command("tag")
    def tg_contacts_tag(
        chat: str = typer.Argument(..., help="group id / @username / t.me link"),
        tag: str = typer.Option("MTP", "--tag", help="the marker word"),
        mark: str = typer.Option(
            "both", "--mark", help="where the marker goes: both | surname | note"),
        note_template: str = typer.Option(
            "{tag} · {group} · {date}", "--note-template",
            help="note text; placeholders {tag} {group} {date}"),
        confirm: bool = typer.Option(False, "--confirm", help="actually write (default: dry run)"),
        limit: int = typer.Option(None, "--limit", help="cap how many contacts are written"),
        delay: float = typer.Option(5.0, "--delay", help="seconds between writes"),
        update_existing: bool = typer.Option(
            False, "--update-existing", help="also mark people already in your contacts"),
        include_bots: bool = typer.Option(False, "--include-bots"),
        include_removed: bool = typer.Option(
            False, "--include-removed",
            help="also re-add people filed before and since removed (skipped by default)"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """File a group's members into your contacts, marked (dry-run by default).

        By default the marker goes in BOTH the saved surname and Telegram's
        private per-contact note. The surname is what contact search can find --
        search indexes names, never notes -- and the note carries the source
        group and date. Run it in pieces with --limit: people written by one
        batch are contacts by the next, so they drop out of the plan on their own.
        """
        from navig.telegram import contacts as tgc

        if mark not in tgc.MARKS:
            ch.error(f"--mark must be one of: {', '.join(tgc.MARKS)}")
            raise typer.Exit(1)

        def _progress(ev: dict) -> None:
            shown = ev.get("new_note") or f"{ev['new_first']} {ev['new_last']}"
            ch.dim(f"  \\[{ev['done']}/{ev['total']}] {ev.get('username') or ev['user_id']} "
                   f"→ {shown}")

        try:
            res = _run(tgc.tag_members(
                chat, tag=tag, mark=mark, note_template=note_template,
                confirm=confirm, limit=limit, delay=delay,
                update_existing=update_existing, include_bots=include_bots,
                include_removed=include_removed,
                progress=None if json_out else _progress,
            ))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc

        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            if res.get("aborted"):
                raise typer.Exit(1)
            return

        c = res["counts"]
        ch.info(f"Plan for {res['chat']} (mark '{mark}')")
        if mark in ("note", "both"):
            ch.dim(f"  note: {res['note']}")
        for key, label in (("add", "new contacts to add"),
                           ("update", "existing contacts to mark"),
                           ("already-tagged", "already marked - skipped"),
                           ("existing-untagged", "already a contact, unmarked - skipped"),
                           ("bot", "bots - skipped"),
                           ("deleted", "deleted accounts - skipped"),
                           ("previously-removed",
                            "filed before, since removed - skipped (--include-removed)"),
                           ("self", "you - skipped")):
            if c.get(key):
                ch.console.print(f"  {c[key]:>5}  {label}")

        if res["dry_run"]:
            todo = res["todo"]
            for row in todo[:10]:
                shown = row.get("new_note") or f"{row['new_first']} {row['new_last']}"
                ch.console.print(f"    · {row.get('username') or row['user_id']} → {shown}")
            if len(todo) > 10:
                ch.dim(f"    … and {len(todo) - 10} more")
            mins = (len(todo) * delay) / 60 if todo else 0
            ch.dim(f"\nDry run - nothing written. {len(todo)} writes would take "
                   f"~{mins:.0f} min at --delay {delay}.")
            if c.get("existing-untagged") and not update_existing:
                ch.dim("Add --update-existing to also mark people already in your contacts.")
            ch.dim("Add --confirm to write. Start with --limit 5.")
            return

        ch.success(f"{_filed(res)} contacts written · run {res['run_id']}")
        for f in res["failed"]:
            ch.warning(f"  failed {f.get('username') or f['user_id']}: {f['error']}")
        _report_unpersisted(res)
        if res.get("aborted"):
            ch.error(res["aborted"])
            raise typer.Exit(1)
        ch.dim(f"Undo with: navig telegram contacts undo {res['run_id']} --confirm")

    @contacts_app.command("tag-list")
    def tg_contacts_tag_list(
        path: str = typer.Argument(..., help="JSONL file: {\"handle\":\"@x\",\"note\":\"…\"} per line"),
        tag: str = typer.Option("MTP", "--tag", help="the marker word"),
        mark: str = typer.Option("both", "--mark", help="both | surname | note"),
        confirm: bool = typer.Option(False, "--confirm", help="actually write (default: dry run)"),
        limit: int = typer.Option(None, "--limit", help="cap how many are written"),
        delay: float = typer.Option(5.0, "--delay", help="seconds between writes"),
        resolve_delay: float = typer.Option(
            1.0, "--resolve-delay", help="seconds between username lookups"),
        label: str = typer.Option("handles", "--label", help="name for this run in the journal"),
        include_removed: bool = typer.Option(
            False, "--include-removed",
            help="also re-add people filed before and since removed (skipped by default)"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Mark an explicit list of @handles (dry-run by default).

        Same marking rules as `contacts tag`, but driven by a file instead of a
        group — for a cohort that does not share one chat. Each line may carry
        its own "note", which is how per-person facts travel.
        """
        import pathlib

        from navig.telegram import contacts as tgc

        if mark not in tgc.MARKS:
            ch.error(f"--mark must be one of: {', '.join(tgc.MARKS)}")
            raise typer.Exit(1)
        p = pathlib.Path(path)
        if not p.exists():
            ch.error(f"no such file: {p}")
            raise typer.Exit(1)
        entries = []
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                ch.error(f"{p}:{n} is not valid JSON")
                raise typer.Exit(1) from None
        if not entries:
            ch.error("file has no entries")
            raise typer.Exit(1)

        def _progress(ev: dict) -> None:
            shown = ev.get("new_note") or f"{ev['new_first']} {ev['new_last']}"
            ch.dim(f"  \\[{ev['done']}/{ev['total']}] @{ev.get('handle')} → {shown}")

        try:
            res = _run(tgc.tag_handles(
                entries, tag=tag, mark=mark, confirm=confirm, limit=limit,
                delay=delay, resolve_delay=resolve_delay, label=label,
                include_removed=include_removed,
                progress=None if json_out else _progress,
            ))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc

        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            if res.get("aborted"):
                raise typer.Exit(1)
            return

        ch.info(f"{len(entries)} handles · mark '{mark}' · tag '{tag}'")
        if res.get("previously_removed"):
            ch.dim(f"  {len(res['previously_removed'])} filed before and since removed - "
                   f"skipped (--include-removed to re-add them)")
        if res["unresolved"]:
            ch.warning(f"  {len(res['unresolved'])} could not be resolved:")
            for u in res["unresolved"][:10]:
                ch.console.print(f"    · @{u['handle']} — {u['error']}")
            if len(res["unresolved"]) > 10:
                ch.dim(f"    … and {len(res['unresolved']) - 10} more")

        if res["dry_run"]:
            todo = res["todo"]
            for row in todo[:10]:
                shown = row.get("new_note") or f"{row['new_first']} {row['new_last']}"
                ch.console.print(f"    · @{row['handle']} → {shown}")
            if len(todo) > 10:
                ch.dim(f"    … and {len(todo) - 10} more")
            ch.dim(f"\nDry run - nothing written. {len(todo)} would be marked.")
            if res.get("aborted"):
                ch.error(res["aborted"])
                raise typer.Exit(1)
            ch.dim("Add --confirm to write. Start with --limit 5.")
            return

        ch.success(f"{_filed(res)} marked · run {res['run_id']}")
        for f in res["failed"]:
            ch.warning(f"  failed @{f.get('handle')}: {f['error']}")
        _report_unpersisted(res)
        if res.get("aborted"):
            ch.error(res["aborted"])
            raise typer.Exit(1)
        ch.dim(f"Undo with: navig telegram contacts undo {res['run_id']} --confirm")

    @contacts_app.command("prune")
    def tg_contacts_prune(
        status: str = typer.Option(
            "gone", "--status",
            help="last-seen bucket to remove: gone | last-month | last-week"),
        tag: str = typer.Option(None, "--tag", help="only contacts carrying this marker"),
        confirm: bool = typer.Option(False, "--confirm", help="actually remove (default: dry run)"),
        limit: int = typer.Option(None, "--limit", help="cap how many are removed"),
        delay: float = typer.Option(1.5, "--delay", help="seconds between removals"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Remove contacts by last-seen bucket (dry-run by default).

        --status gone means "last seen a long time ago". That is what Telegram
        shows when someone BLOCKS you -- and equally what it shows when someone
        sets last-seen privacy to Nobody and has been away. The API cannot tell
        them apart, so treat this as a heuristic, not a blocked-list. Scope it
        with --tag so an imported cohort cannot take your own contacts with it.
        """
        from navig.telegram import contacts as tgc

        if status not in tgc.PRUNE_STATUSES:
            ch.error(f"--status must be one of: {', '.join(tgc.PRUNE_STATUSES)}")
            raise typer.Exit(1)

        def _progress(ev: dict) -> None:
            nm = " ".join(x for x in (ev.get("removed_first"), ev.get("removed_last")) if x)
            ch.dim(f"  \\[{ev['done']}/{ev['total']}] removed @{ev.get('username') or ev['user_id']} {nm}")

        try:
            res = _run(tgc.prune_contacts(
                status=status, tag=tag, confirm=confirm, limit=limit, delay=delay,
                progress=None if json_out else _progress,
            ))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc

        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return

        scope = f" tagged '{tag}'" if tag else ""
        if res["dry_run"]:
            todo = res["todo"]
            ch.info(f"{len(todo)} contacts{scope} in bucket '{status}'")
            for row in todo[:15]:
                nm = " ".join(x for x in (row.get("removed_first"), row.get("removed_last")) if x)
                ch.console.print(f"    · @{row.get('username') or row['user_id']}  {nm}")
            if len(todo) > 15:
                ch.dim(f"    … and {len(todo) - 15} more")
            if status == "gone":
                ch.dim("\n'gone' also contains people who merely hid their last-seen - "
                       "it is not a blocked-list.")
            ch.dim("Dry run - nothing removed. Add --confirm to remove.")
            return

        ch.success(f"{len(res['removed'])} removed · run {res['run_id']}")
        for f in res["failed"]:
            ch.warning(f"  failed @{f.get('username') or f['user_id']}: {f['error']}")
        if res["removed"]:
            ch.dim(f"Undo with: navig telegram contacts undo {res['run_id']} --confirm")

    @contacts_app.command("missing")
    def tg_contacts_missing(
        tag: str = typer.Option(None, "--tag", help="only contacts filed with this marker"),
        show: int = typer.Option(15, "--show", help="how many rows to list per verdict"),
        resolve: bool = typer.Option(
            False, "--resolve",
            help="for rows journalled without an access hash, look up the old username "
                 "(spends the daily lookup budget)"),
        resolve_limit: int = typer.Option(85, "--resolve-limit", help="cap on username lookups"),
        resolve_delay: float = typer.Option(2.5, "--resolve-delay", help="seconds between lookups"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Who you filed that has since left your contact list — and why.

        Read-only. Blocking you does NOT remove someone from your list, so a
        contact that vanished was either a deleted account or removed on one of
        your own devices. Telegram is asked which, by id: no username lookups,
        so this costs none of the daily lookup budget.
        """
        from navig.telegram import contacts as tgc
        try:
            res = _run(tgc.missing_contacts(
                tag=tag, resolve=resolve, resolve_limit=resolve_limit,
                resolve_delay=resolve_delay))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        scope = f" carrying {tag}" if tag else ""
        ch.info(f"{res['present']} of {res['expected']} filed contacts{scope} are still in your list")
        if not res["missing"]:
            ch.success("Nobody has left.")
            return
        for verdict, n in sorted(res["counts"].items(), key=lambda kv: -kv[1]):
            ch.console.print(f"\n  {n:>4}  {tgc.MISSING_VERDICTS.get(verdict, verdict)}")
            rows = [r for r in res["missing"] if r["verdict"] == verdict]
            for r in rows[:show]:
                when = str(r.get("filed_at") or "")[:10]
                ch.dim(f"        @{r.get('handle') or r['user_id']}  ({r.get('tag')}, filed {when})")
            if len(rows) > show:
                ch.dim(f"        … and {len(rows) - show} more (--show, or --json for all)")
        if res.get("resolved"):
            ch.dim(f"\n{res['resolved']} username lookup(s) spent")
        if res.get("aborted"):
            ch.warning(res["aborted"])

    @contacts_app.command("exclude")
    def tg_contacts_exclude(
        handles: list[str] = typer.Argument(None, help="@handles never to add again"),
        user_id: list[int] = typer.Option(None, "--user-id", help="a Telegram user id (repeatable)"),
        from_file: str = typer.Option(
            None, "--from-file",
            help='JSON list of {"user_id": …, "handle"|"username": …, "name": …}'),
        reason: str = typer.Option("", "--reason", help="why, kept with the record"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Put people on the never-add-again list (writes nothing to Telegram).

        `contacts tag` and `contacts tag-list` already skip everyone they filed
        who has since left your list. This covers the rest: people you added by
        hand and removed, or anyone you name. Undo it only with --include-removed
        on a run.
        """
        import pathlib

        from navig.telegram import contacts as tgc

        entries: list[dict] = [{"handle": h} for h in (handles or [])]
        entries += [{"user_id": u} for u in (user_id or [])]
        if from_file:
            fp = pathlib.Path(from_file)
            if not fp.is_file():
                ch.error(f"no such file: {fp}")
                raise typer.Exit(1)
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except ValueError as exc:
                ch.error(f"{fp} is not valid JSON: {exc}")
                raise typer.Exit(1) from exc
            entries += list(data if isinstance(data, list) else [data])
        if not entries:
            ch.error("name at least one @handle, --user-id or --from-file")
            raise typer.Exit(1)
        res = tgc.exclude_contacts(entries, reason=reason)
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        ch.success(f"{len(res['added'])} added to the never-add-again list")
        already = [s for s in res["skipped"] if s.get("why") == "already excluded"]
        if already:
            ch.dim(f"  {len(already)} were already on it")
        bad = [s for s in res["skipped"] if s.get("why") != "already excluded"]
        for s in bad:
            ch.warning(f"  skipped {s}: {s.get('why')}")

    @contacts_app.command("runs")
    def tg_contacts_runs(json_out: bool = typer.Option(False, "--json")) -> None:
        """List past tagging runs (what undo can reverse)."""
        from navig.telegram import contacts as tgc
        runs = tgc.list_runs()
        if json_out:
            ch.raw_print(json.dumps(runs, indent=2, default=str))
            return
        for r in runs:
            ch.console.print(f"  {r['run_id']:<40} {r['written']:>4} written, "
                             f"{r.get('pruned', 0):>4} pruned, "
                             f"{r['undone']:>4} undone  ({r.get('chat')})")
        ch.dim(f"\n{len(runs)} runs")

    @contacts_app.command("undo")
    def tg_contacts_undo(
        run_id: str = typer.Argument(None, help="run id (default: the most recent run)"),
        confirm: bool = typer.Option(False, "--confirm", help="actually revert"),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Reverse a tagging run: created contacts deleted, renamed ones restored."""
        from navig.telegram import contacts as tgc
        try:
            res = _run(tgc.undo_run(run_id, confirm=confirm))
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(res, indent=2, default=str))
            return
        if res["dry_run"]:
            todo = res.get("todo", [])
            ch.info(f"Would revert {len(todo)} contacts from run {res['run_id']}")
            for row in todo[:10]:
                verb = "delete" if row.get("action") == "add" else "restore name"
                ch.console.print(f"    · {verb}: {row.get('username') or row['user_id']}")
            if len(todo) > 10:
                ch.dim(f"    … and {len(todo) - 10} more")
            ch.dim("\nDry run - add --confirm to revert.")
            return
        ch.success(f"{len(res['reverted'])} reverted from run {res['run_id']}")
        for f in res["failed"]:
            ch.warning(f"  failed {f.get('username') or f['user_id']}: {f['error']}")
        if res.get("aborted"):
            ch.error(res["aborted"])
            raise typer.Exit(1)

    @telegram_app.command("dedupe")
    def tg_dedupe(
        chat: str = typer.Argument(..., help="chat id / @username to scan for duplicate media"),
        limit: int = typer.Option(None, "--limit"),
        confirm: bool = typer.Option(False, "--confirm", help="delete the SAFE duplicate set"),
    ) -> None:
        """Find duplicate media (live scan). Lists SAFE (exact/inbox) + REVIEW groups.
        --confirm deletes only the SAFE set; never CONFLICT/NEAR."""
        from navig.telegram import dedupe, history, organize
        records = _run(history.collect_dedupe_records(chat, limit=limit))
        result = dedupe.find_duplicates(records)
        s = result["summary"]
        ch.info(f"Scanned {len(records)} media - {s['groups']} dup groups, "
                f"{s['safe_delete']} safe-deletable, {s['review']} need review")
        for g in result["review"][:20]:
            ch.console.print(f"  \\[{g['tier']:<8}] {g['key']}  topics={g['topics']}")
        if not confirm:
            if result["safe_delete"]:
                ch.info(f"Re-run with --confirm to delete {len(result['safe_delete'])} safe duplicate(s).")
            return
        by_chat: dict = {}
        for d in result["safe_delete"]:
            by_chat.setdefault(d["chat_id"], []).append(d["message_id"])
        deleted = 0
        for cid, mids in by_chat.items():
            r = _run(organize.delete_messages(cid, mids, confirm=True))
            deleted += r.get("deleted", 0)
        ch.success(f"Deleted {deleted} safe duplicate(s).")

    # ── Business conversation catcher + per-tool AI rights ────────────────────
    business_app = typer.Typer(help="Business-conversation catcher + AI tool rights")
    telegram_app.add_typer(business_app, name="business")

    @business_app.command("status")
    def tg_biz_status() -> None:
        """Show the business layer state + per-tool rights."""
        from navig.telegram import business as biz
        from navig.telegram import permissions as perm
        ch.info(f"business layer   : {'ON' if perm.business_enabled() else 'off'}")
        ch.info(f"deletion alert   : {'ON' if biz.deletion_alert_enabled() else 'off'}")
        blocked = perm.arming_blocked_reason()
        if blocked:
            ch.error(f"owner gate       : NOT SAFE — {blocked}")
        else:
            ch.success("owner gate       : enforced (require_auth on, allowed_users set)")
        ch.info("tool rights (who may trigger each AI tool):")
        for tool, who in perm.all_policies().items():
            ch.console.print(f"    {tool:<11} {who}")
        ch.dim("\nwho:  owner = only me  |  both = me + the other person  |  off = disabled")
        if blocked and not perm.business_enabled():
            ch.dim("The layer is off, so nothing is exposed. Fix the gate before enabling it.")
        elif blocked:
            # Raised at the END so the operator still sees the full rights table, while a
            # script gating on this command can finally detect an unenforced owner gate —
            # the whole point of the check. Exit 0 made "NOT SAFE" invisible to automation.
            raise typer.Exit(1)

    @business_app.command("enable")
    def tg_biz_enable() -> None:
        """Enable catching your business-profile conversations (owner-gated)."""
        from navig.telegram import permissions as perm
        blocked = perm.arming_blocked_reason()
        if blocked:
            ch.error(f"Refusing to enable — {blocked}")
            raise typer.Exit(1)
        perm.set_business_enabled(True)
        ch.success("Business layer enabled.")

    @business_app.command("disable")
    def tg_biz_disable() -> None:
        """Disable the business layer."""
        from navig.telegram import permissions as perm
        perm.set_business_enabled(False)
        ch.success("Business layer disabled.")

    @business_app.command("rights")
    def tg_biz_rights(
        tool: str = typer.Argument(None, help="tool to change (omit to list all)"),
        who: str = typer.Argument(None, help="owner | both | off"),
    ) -> None:
        """List or change per-tool rights, e.g. `navig telegram business rights translate both`."""
        from navig.telegram import permissions as perm
        if not tool:
            for t, w in perm.all_policies().items():
                ch.console.print(f"  {t:<11} {w}")
            ch.dim("\nwho: owner (only me) | both (me + counterparty) | off (disabled)")
            return
        if not who:
            ch.info(f"{tool}: {perm.tool_policy(tool)}")
            return
        try:
            perm.set_tool_policy(tool, who)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"{tool} -> {who}")

    @business_app.command("alerts")
    def tg_biz_alerts(state: str = typer.Argument(..., help="on | off")) -> None:
        """Turn deletion alerts on or off (on = digest, unless you chose instant).

        Shorthand for `deletions mode`. Deletions are still recorded either way —
        to stop recording, use `deletions record off`.
        """
        from navig.core.coerce import coerce_bool
        from navig.telegram import business as biz
        from navig.telegram import deletions as dl

        on = coerce_bool(state, default=True)
        if on != coerce_bool(state, default=False):
            # An unrecognised token (a typo like `of`) falls to the default — and
            # the default must never quietly switch alerts ON.
            ch.error(f"state must be on or off, got {state!r} — nothing changed")
            raise typer.Exit(2)
        biz.set_deletion_alert(on)
        ch.success(f"Deletion alerts: {dl.mode()}")

    deletions_app = typer.Typer(
        help="Deletion watching: record it or not, how loudly, and where")
    business_app.add_typer(deletions_app, name="deletions")

    @deletions_app.command("status")
    def tg_del_status(
        as_json: bool = typer.Option(False, "--json", help="raw settings for scripts"),
    ) -> None:
        """Show every deletion switch: record · mode · window · target · muted."""
        from navig.telegram import deletions as dl

        st = dl.status()
        if as_json:
            ch.console.print_json(json.dumps(st))
            return
        from navig.console_helper import Table

        mode_help = {
            "digest": "one card per window, with a Show button",
            "instant": "a report per deletion (can flood a busy account)",
            "off": "recorded silently — nothing is sent",
        }
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Setting", no_wrap=True)
        table.add_column("Value", no_wrap=True)
        table.add_column("Meaning")   # the one wrappable column
        table.add_row(
            "record",
            "[green]● on[/green]" if st["record"] else "[red]○ off[/red]",
            "deletions are written to the catalog" if st["record"]
            else "nothing is written down — no trace of deleted messages",
        )
        table.add_row("mode", st["mode"], mode_help.get(st["mode"], "—"))
        table.add_row("window", f"{st['window_sec']}s",
                      "how long a digest batches before it is sent")
        table.add_row("target", st["target"] or "[dim]your DM[/dim]",
                      "a separate log chat, or your own DM")
        table.add_row("muted", str(len(st["muted_chats"])) or "0",
                      ", ".join(str(c) for c in st["muted_chats"]) or "no chats muted")
        for key, name, what in (
            ("quiet_expired", "quiet expired", "auto-delete timer expiries"),
            ("quiet_wipes", "quiet wipes", "whole-chat clears"),
        ):
            table.add_row(
                name,
                "[green]● on[/green]" if st[key] else "[dim]○ off[/dim]",
                f"{what}: recorded, never announced" if st[key]
                else f"{what} are announced like any deletion",
            )
        ch.console.print(table)
        if not st["record"]:
            ch.dim("\nnothing is being recorded · turn it on with"
                   "  navig telegram business deletions record on")
        else:
            ch.dim(f"\nmode {st['mode']} · see the record with"
                   "  navig telegram business deleted")

    @deletions_app.command("mode")
    def tg_del_mode(
        value: str = typer.Argument(None, help="digest | instant | off (omit to show)"),
    ) -> None:
        """How you hear about deletions.

        `digest` (default) sends one "N deleted · Show" card per window instead of a
        message per deletion. `off` keeps recording and says nothing.
        """
        from navig.telegram import deletions as dl

        if not value:
            ch.info(f"mode: {dl.mode()}")
            ch.dim("digest (one card per window) | instant (per deletion) | off (silent)")
            return
        try:
            dl.set_mode(value)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"Deletion alerts: {dl.mode()}")

    @deletions_app.command("record")
    def tg_del_record(state: str = typer.Argument(..., help="on | off")) -> None:
        """Whether deletions are tracked at all.

        OFF means no trace: the catalog keeps no record that the message existed, so
        nothing can show it to you later. To stay quiet but keep the record, use
        `deletions mode off` instead.
        """
        from navig.core.coerce import coerce_bool
        from navig.telegram import deletions as dl

        on = coerce_bool(state, default=True)
        dl.set_record_enabled(on)
        if on:
            ch.success("Deletion tracking ON — deletions are recorded.")
        else:
            ch.warning("Deletion tracking OFF — deletions leave no trace at all.")
            ch.dim("To keep the record but stop the pings:"
                   "  navig telegram business deletions mode off")

    @deletions_app.command("window")
    def tg_del_window(
        seconds: int = typer.Argument(None, help="digest batching window (omit to show)"),
    ) -> None:
        """How long a digest collects before it is sent (default 900s / 15 min)."""
        from navig.telegram import deletions as dl

        if seconds is None:
            ch.info(f"window: {dl.window_sec()}s")
            return
        try:
            dl.set_window_sec(seconds)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"Digest window: {dl.window_sec()}s")

    # ignore_unknown_options: every Telegram group/channel id is NEGATIVE, and Click
    # reads a leading "-" as an option — `deletions target -1001234567890` failed with
    # "No such option: -1", i.e. the flag was unusable for the only ids it accepts.
    @deletions_app.command("target", context_settings={"ignore_unknown_options": True})
    def tg_del_target(
        chat: str = typer.Argument(None, help="chat id for a log chat, or 'dm' to reset"),
    ) -> None:
        """Send deletion reports to a separate log chat instead of your DM.

        Use a private channel: create one, add your bot as an admin, and pass its id
        (e.g. -1001234567890). A second BOT is not needed and would not work — a bot
        only receives deletions for the business account IT is connected to, so a
        "log bot" could never see them. A separate chat gives the same separation.
        """
        from navig.telegram import deletions as dl

        if chat is None:
            ch.info(f"target: {dl.target_chat() or 'your DM'}")
            return
        if chat.lower() in ("dm", "none", "off", "clear"):
            dl.set_target_chat(None)
            ch.success("Deletion reports go to your DM.")
            return
        try:
            int(chat)
        except ValueError:
            ch.error("target must be a numeric chat id (or 'dm')")
            raise typer.Exit(1) from None
        dl.set_target_chat(chat)
        ch.success(f"Deletion reports go to {chat}.")
        ch.dim("Make sure the bot is a member/admin there, or sends will be rejected.")

    @deletions_app.command("mute", context_settings={"ignore_unknown_options": True})
    def tg_del_mute(
        chat: str = typer.Argument(..., help="chat id to silence"),
        off: bool = typer.Option(False, "--off", help="unmute instead"),
    ) -> None:
        """Stop announcing deletions from ONE chat (still recorded)."""
        from navig.telegram import deletions as dl

        try:
            dl.set_muted(chat, not off)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"{chat} {'unmuted' if off else 'muted'} · "
                   f"{len(dl.muted_chats())} chat(s) muted")

    @deletions_app.command("quiet")
    def tg_del_quiet(
        reason: str = typer.Argument(None, help="expired | wipes (omit to show)"),
        state: str = typer.Argument("on", help="on | off"),
    ) -> None:
        """Keep timer expiries and whole-chat wipes out of the alerts (still recorded).

        `expired` = a message removed by the chat's auto-delete timer (it vanished a
        whole number of days after it was sent). `wipes` = one deletion that cleared
        the conversation. Both default ON; see them any time with
        `navig telegram business deleted`.
        """
        from navig.core.coerce import coerce_bool
        from navig.telegram import deletions as dl

        if not reason:
            quiet = dl.quiet_reasons()
            ch.info("quiet: " + (", ".join(sorted(quiet)) or "nothing — every deletion is announced"))
            ch.dim("navig telegram business deletions quiet expired|wipes on|off")
            return
        key = {"expired": dl.REASON_EXPIRED, "expiry": dl.REASON_EXPIRED,
               "wipes": dl.REASON_WIPED, "wipe": dl.REASON_WIPED,
               "wiped": dl.REASON_WIPED}.get(reason.strip().lower())
        if key is None:
            ch.error("reason must be: expired | wipes")
            raise typer.Exit(1)
        on = coerce_bool(state, default=True)
        dl.set_quiet(key, on)
        what = "Auto-delete expiries" if key == dl.REASON_EXPIRED else "Whole-chat wipes"
        if on:
            ch.success(f"{what}: recorded, not announced.")
        else:
            ch.success(f"{what}: announced like any deletion.")

    @deletions_app.command("flush")
    def tg_del_flush() -> None:
        """Send the pending digest now, instead of waiting for the window."""
        from navig.telegram import deletions as dl

        bot = dl.DirectBotChannel.resolve()
        if bot is None:
            ch.error("No Telegram bot token configured — nothing to send with.")
            ch.dim("Set one with  navig config set telegram.bot_token <token>")
            raise typer.Exit(1)
        res = _run(dl.flush_digest(bot, force=True))
        if res.get("sent"):
            ch.success(f"Digest sent — {res['count']} deletion(s) in {res['chats']} chat(s).")
        elif res.get("reason") == "nothing_pending":
            ch.info("Nothing pending since the last digest.")
        else:
            ch.error(f"Not sent: {res.get('reason', 'unknown')}")
            raise typer.Exit(1)

    @business_app.command("deleted")
    def tg_biz_deleted(
        chat: str = typer.Option(None, "--chat", "-c", help="only this chat id"),
        limit: int = typer.Option(30, "--limit", "-n", help="how many to show"),
        as_json: bool = typer.Option(False, "--json", help="raw rows for scripts"),
    ) -> None:
        """What was deleted in your business chats — the DM alert, browsable.

        A deletion alert is a push you can miss or mute; this is the pull. Rows
        marked "not kept" predate the media fix or are a type NAVIG cannot re-send.
        """
        from navig.store.telegram_catalog import TelegramCatalogStore
        from navig.telegram import business as biz

        try:
            chat_id = int(chat) if chat else None
        except ValueError:
            ch.error("--chat must be a numeric chat id")
            raise typer.Exit(1) from None

        # Business rows only — the deck's own delete route marks catalog rows
        # deleted too, and a message YOU deleted in a group is not a business
        # deletion. Muted chats stay: mute stops the announcing, not the record.
        rows = TelegramCatalogStore().list_deleted(
            chat_id=chat_id, limit=limit, kind="business")
        if as_json:
            ch.console.print_json(json.dumps(rows, default=str))
            return
        if not rows:
            ch.info("No deleted messages recorded yet.")
            ch.dim("Deletions are recorded from the moment the business catcher is on:"
                   "  navig telegram business status")
            return

        from navig.console_helper import Table

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("When", no_wrap=True)
        table.add_column("Chat", no_wrap=True)
        table.add_column("From", no_wrap=True)
        table.add_column("What")   # the one wrappable column
        for r in rows:
            media = r.get("media") or {}
            kind = media.get("kind")
            text = (r.get("text") or "").replace("\n", " ⏎ ")
            # media first, then non-file content (a poll, a location) — the same
            # order and the same words the deletion DM uses.
            label = biz.media_label(kind) if kind else biz.content_label(r.get("content"))
            if label:
                what = f"{label} — {text}" if text else label
            elif text:
                what = text
            else:
                what = "[dim]not kept[/dim]"
            # Say why a row vanished (timer or wipe), so a quiet row is not a mystery.
            tag = {"expired": "⏱ auto-delete", "wiped": "🧹 chat cleared"}.get(
                r.get("deleted_reason") or "")
            if tag:
                what = f"[dim]{tag}[/dim] {what}"
            table.add_row(
                biz.format_when(r.get("date")) or "[dim]—[/dim]",
                (r.get("room_title") or str(r.get("chat_id")))[:22],
                (r.get("sender_name") or "—")[:16],
                what[:160],
            )
        ch.console.print(table)
        kept = sum(1 for r in rows if (r.get("text") or r.get("media")))
        # Only reasons that are quiet right now went unannounced: `deletions quiet
        # expired off` keeps the reason on the row but announces it normally.
        from navig.telegram import deletions as dl
        quiet_now = dl.quiet_reasons()
        quiet = sum(1 for r in rows if r.get("deleted_reason") in quiet_now)
        ch.dim(f"\n{len(rows)} deleted · {kept} with content kept"
               + (f" · {quiet} auto-deleted/cleared (not announced)" if quiet else "")
               + " · re-sent to you as a DM when it happens")

    @business_app.command("emoji")
    def tg_biz_emoji(
        emoji: str = typer.Argument(None, help="reaction emoji (omit to list all)"),
        tool: str = typer.Argument(None, help="tool to map to, or 'off' to disable"),
    ) -> None:
        """List or remap reaction emojis, e.g. `navig telegram business emoji 🎯 tiktok`.

        Tools: translate | summarize | context | explain | tiktok | download.
        Use 'off' (or omit) to clear an emoji's override / disable it.
        """
        from navig.telegram import ai_actions as ai
        if not emoji:
            for e, t in ai.effective_emoji_map().items():
                ch.console.print(f"  {e}  {t}")
            ch.dim("\nremap:  navig telegram business emoji <emoji> <tool|off>")
            return
        try:
            ai.set_emoji_override(emoji, None if (not tool or tool.lower() == "off") else tool)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"{emoji} -> {tool or 'off'}")

    @business_app.command("ping")
    def tg_biz_ping(
        who: str = typer.Argument(None, help="owner | both | off (omit to show current)"),
    ) -> None:
        """Who gets a `/ping` status reply in business chats (default owner).

        e.g. `navig telegram business ping both` lets a counterparty ping too.
        """
        from navig.telegram import business as biz
        if not who:
            ch.info(f"ping: {biz.ping_policy()}")
            ch.dim("owner (only you) | both (you + counterparty) | off")
            return
        try:
            biz.set_ping_policy(who.lower())
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"ping -> {who.lower()}")

    # ── Deletions on your own account (MTProto) ──────────────────────────────
    deletions_app = typer.Typer(
        help="Deleted messages on your own account: keep the record, or hear about it",
    )
    telegram_app.add_typer(deletions_app, name="deletions")

    @deletions_app.command("status")
    def tg_own_status(
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """What is watched, how loudly, and how much has been recorded."""
        from navig.telegram import accounts
        from navig.telegram import user_deletions as ud
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)
            st = ud.status()
            rooms = store.list_rooms() or []
            live = sum(store.live_message_count(int(r["chat_id"])) for r in rooms)
            gone = store.count_deleted()
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.console.print_json(json.dumps({
                **st, "account": acct.name, "source": acct.source,
                "database": str(acct.db_path), "chats": len(rooms),
                "live_rows": live, "deleted_rows": gone,
            }, default=str))
            return
        from navig.console_helper import Table
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Setting", no_wrap=True)
        table.add_column("Value", no_wrap=True)
        table.add_column("Meaning")
        on, off = "[green]● on[/green]", "[red]○ off[/red]"
        table.add_row("account", f"{acct.name} [dim]({acct.source})[/dim]",
                      "the account whose catalog is read")
        table.add_row("database", f"[dim]{acct.db_path}[/dim]", "where the record lives")
        table.add_row("mode", st["mode"],
                      "instant · digest (one per sweep) · record (silent) · off")
        table.add_row("record", on if st["record"] else off, "write deletions into the catalog")
        table.add_row("window", f"{st['days']} days", "how far back a sweep looks")
        table.add_row("per chat", str(st["per_chat"]), "ids asked per chat, per sweep")
        table.add_row("alert target", _own_target_label(st["target"]),
                      "where an alert is sent")
        table.add_row("quiet", ", ".join(n for n, q in (("expired", st["quiet_expired"]),
                                                        ("wipes", st["quiet_wipes"])) if q)
                      or "[dim]nothing[/dim]", "reasons recorded but never announced")
        table.add_row("recorded", f"{live} live · {gone} deleted",
                      f"across {len(rooms)} chats in the catalog")
        ch.console.print(table)
        ch.dim("\nNext: navig telegram deletions scan   ·   navig telegram deletions watch"
               "   ·   navig telegram deletions accounts")

    @deletions_app.command("accounts")
    def tg_own_accounts(json_out: bool = typer.Option(False, "--json")) -> None:
        """Which accounts can be watched, and which catalog each one uses."""
        from navig.telegram import accounts
        rows = [{"name": accounts.DEFAULT_ACCOUNT, "session": "vault", "enabled": True,
                 "catalog": str(accounts.catalog_db_path(accounts.DEFAULT_ACCOUNT))}]
        for row in accounts.registered_accounts():
            rows.append({"name": row.get("name"), "session": row.get("session_path") or "vault",
                         "enabled": bool(row.get("enabled", True)),
                         "catalog": str(accounts.catalog_db_path(str(row.get("name"))))})
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        from navig.console_helper import Table
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Account", no_wrap=True)
        table.add_column("Session", no_wrap=True)
        table.add_column("Catalog")
        for row in rows:
            table.add_row(str(row["name"]), str(row["session"]),
                          f"[dim]{row['catalog']}[/dim]")
        ch.console.print(table)
        ch.dim("\nNext: navig telegram deletions scan --account <name>")

    @deletions_app.command("mode")
    def tg_own_mode(
        mode: str = typer.Argument(None, help="instant|digest|record|off (omit to show)"),
    ) -> None:
        """How loudly a deletion is reported."""
        from navig.telegram import user_deletions as ud
        if not mode:
            ch.info(f"mode: {ud.mode()}")
            ch.dim("instant (per event) · digest (one per sweep) · record (silent) · off")
            return
        try:
            ud.set_mode(mode)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"mode -> {ud.mode()}")

    @deletions_app.command("record")
    def tg_own_record(state: str = typer.Argument(None, help="on|off (omit to show)")) -> None:
        """Keep the record at all (mode=off turns detection off entirely)."""
        from navig.core.coerce import coerce_bool
        from navig.telegram import user_deletions as ud
        if not state:
            ch.info(f"record: {'on' if ud.record_enabled() else 'off'}")
            return
        value = coerce_bool(state, default=None)
        if value is None:
            ch.error(f"not on/off: {state}")
            raise typer.Exit(1)
        ud.set_record_enabled(bool(value))
        ch.success(f"record -> {'on' if value else 'off'}")

    @deletions_app.command("days")
    def tg_own_days(
        value: int = typer.Argument(None, help="look-back window, 1..365 days"),
    ) -> None:
        """How far back a sweep asks about messages."""
        from navig.telegram import user_deletions as ud
        if value is None:
            ch.info(f"window: {ud.days()} days")
            return
        try:
            ud.set_days(value)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"window -> {ud.days()} days")

    @deletions_app.command("per-chat")
    def tg_own_per_chat(
        value: int = typer.Argument(None, help="ids asked per chat, per sweep (10..5000)"),
    ) -> None:
        """The cost bound of one sweep, per chat."""
        from navig.telegram import user_deletions as ud
        if value is None:
            ch.info(f"per chat: {ud.per_chat()}")
            return
        try:
            ud.set_per_chat(value)
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"per chat -> {ud.per_chat()}")

    @deletions_app.command("target", context_settings={"ignore_unknown_options": True})
    def tg_own_target(
        chat: str = typer.Argument(
            None, help="'bot' (default: the navig bot DMs you), 'me' (Saved Messages), or a chat id"),
    ) -> None:
        """Where a deletion alert is sent (default: the navig bot, in your DM)."""
        from navig.telegram import user_deletions as ud
        if not chat:
            ch.info(f"target: {_own_target_label(ud.target_chat())}")
            ch.dim("navig telegram deletions target bot   ·   navig telegram deletions target me"
                   "   ·   navig telegram deletions target <chat id>")
            return
        try:
            # A bot word is stored as "unset" here too, so an older core (whose unset
            # meant Saved Messages) is never handed a literal "bot" to send to.
            word = chat.strip().lower()
            ud.set_target_chat(None if word in ("bot", "dm", "default", "clear", "none", "off")
                               else ("me" if word in ("me", "saved", "self") else chat))
        except ValueError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"target -> {_own_target_label(ud.target_chat())}")

    @deletions_app.command("quiet")
    def tg_own_quiet(
        reason: str = typer.Argument(None, help="expired|wipes"),
        state: str = typer.Argument(None, help="on|off (omit to show)"),
    ) -> None:
        """Which reasons are recorded but never announced."""
        from navig.core.coerce import coerce_bool
        from navig.telegram import user_deletions as ud
        from navig.telegram.deletions import REASON_EXPIRED, REASON_WIPED
        known = {"expired": REASON_EXPIRED, "timer": REASON_EXPIRED, "timers": REASON_EXPIRED,
                 "wipes": REASON_WIPED, "wiped": REASON_WIPED, "cleared": REASON_WIPED}
        def _word(value: str) -> str:
            return "wipes" if value == REASON_WIPED else value
        if not reason:
            quiet = ud.quiet_reasons()
            ch.info(f"quiet: {', '.join(_word(r) for r in sorted(quiet)) or 'nothing'}")
            ch.dim("expired = auto-delete timers · wipes = a chat cleared in one go")
            return
        key = known.get(reason.lower())
        if key is None:
            ch.error(f"unknown reason {reason!r} (expired|wipes)")
            raise typer.Exit(1)
        if not state:
            ch.info(f"{_word(key)}: {'quiet' if key in ud.quiet_reasons() else 'announced'}")
            return
        value = coerce_bool(state, default=None)
        if value is None:
            ch.error(f"not on/off: {state}")
            raise typer.Exit(1)
        ud.set_quiet(key, bool(value))
        ch.success(f"{_word(key)} -> {'quiet' if value else 'announced'}")

    @deletions_app.command("scan")
    def tg_own_scan(
        chat: list[str] = typer.Option(None, "--chat", help="only these chats; repeatable"),
        days: int = typer.Option(None, "--days", help="look back N days (default 14)"),
        limit_chats: int = typer.Option(None, "--limit-chats", help="stop after N chats"),
        dry_run: bool = typer.Option(False, "--dry-run", help="report only; write nothing"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Ask the server which recorded messages are gone (safe to run from cron)."""
        from navig.telegram import accounts
        from navig.telegram import user_deletions as ud
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)

            async def _go():
                async with accounts.open_account(acct) as client:
                    return await ud.sweep(client, store, chats=list(chat or []),
                                          days=days, limit_chats=limit_chats or ud.DEFAULT_LIMIT_CHATS,
                                          dry_run=dry_run)

            report = _run(_go())
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(report, indent=2, default=str))
            return
        from navig.console_helper import Table
        if report["rows"]:
            table = Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Chat", no_wrap=True)
            table.add_column("Checked", justify="right", no_wrap=True)
            table.add_column("Gone", justify="right", no_wrap=True)
            table.add_column("Why")
            for row in report["rows"]:
                if row.get("error"):
                    table.add_row(str(row.get("title") or row.get("chat_id")), "—", "—",
                                  f"[red]✗ {row['error']}[/red]")
                    continue
                why = []
                if row.get("expired"):
                    why.append(f"{row['expired']} expired")
                if row.get("wiped"):
                    why.append(f"{row['wiped']} cleared")
                table.add_row(str(row.get("title") or row.get("chat_id")),
                              str(row.get("checked") or 0), str(row.get("deleted") or 0),
                              ", ".join(why) or "deleted")
            ch.console.print(table)
        ch.info(f"{report['checked']} rows checked in {report['chats']} chats · "
                f"{report['deleted']} gone ({report['expired']} expired, {report['wiped']} cleared)")
        if report.get("unresolved"):
            ch.dim(f"{report['unresolved']} chats skipped: this account cannot resolve them "
                   "(nothing is marked deleted for a chat it cannot ask about)")
        if dry_run:
            ch.warning("dry run — nothing written")
        if report.get("flood_wait"):
            ch.warning(f"stopped by FLOOD_WAIT {report['flood_wait']}s — re-run later")
        note = report.get("notify") or {}
        # A failed alert used to print nothing, so cron's "success" hid a broken bot.
        outcome = getattr(ud, "notify_outcome", None)
        line = outcome(note) if outcome is not None else (
            ("success", "digest sent") if note.get("sent") else None)
        if line is not None:
            {"success": ch.success, "info": ch.info}.get(line[0], ch.warning)(line[1])
        if note.get("sent") and note.get("fallback"):
            ch.warning(f"bot delivery unavailable ({note['fallback']}) — sent to Saved Messages")
        ch.dim("\nNext: navig telegram deletions deleted   ·   navig telegram deletions watch")

    @deletions_app.command("watch")
    def tg_own_watch(
        chat: list[str] = typer.Option(None, "--chat", help="only these chats; repeatable"),
        interval: int = typer.Option(None, "--interval", help="reconcile every N seconds (default 300)"),
        seconds: float = typer.Option(None, "--seconds", help="stop after N seconds (default: run until Ctrl-C)"),
        limit_chats: int = typer.Option(None, "--limit-chats", help="stop after N chats"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Listen live and reconcile on a timer (foreground; Ctrl-C stops it)."""
        from navig.telegram import accounts
        from navig.telegram import user_deletions as ud
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)

            async def _go():
                async with accounts.open_account(acct) as client:
                    return await ud.watch(client, store, chats=list(chat or []),
                                          interval=interval or ud.DEFAULT_INTERVAL_SEC,
                                          seconds=seconds,
                                          limit_chats=limit_chats or ud.DEFAULT_LIMIT_CHATS)

            ch.info(f"watching as {acct.name} — Ctrl-C to stop")
            stats = _run(_go())
        except KeyboardInterrupt:
            ch.info("stopped")
            return
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(stats, indent=2, default=str))
            return
        ch.info(f"{stats['events']} live events · {stats['marked']} marked live · "
                f"{stats['sweeps']} sweeps · {stats['deleted']} gone in sweeps")
        if stats.get("unattributed"):
            ch.dim(f"{stats['unattributed']} ids had no peer and no single owner — "
                   "the next sweep attributes them")
        ch.dim("\nContinuous: keep this under systemd or `nohup`; cron "
               "`navig telegram deletions scan` covers the rest")

    @deletions_app.command("deleted")
    def tg_own_deleted(
        chat: str = typer.Option(None, "--chat", help="chat id (omit for every chat)"),
        limit: int = typer.Option(30, "--limit"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """What was deleted, when, and what it said (when the text is known)."""
        from navig.telegram import accounts
        from navig.telegram import user_deletions as ud
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)
            cid = None
            if chat:
                if not chat.lstrip("-").isdigit():
                    raise ValueError(f"--chat wants a numeric chat id, got {chat!r}")
                cid = int(chat)
            rows = ud.deleted_rows(store, chat_id=cid, limit=limit)
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        if not rows:
            ch.info("nothing recorded yet")
            ch.dim("Next: navig telegram deletions scan")
            return
        from navig.console_helper import Table
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("When", no_wrap=True)
        table.add_column("Chat", no_wrap=True)
        table.add_column("From", no_wrap=True)
        table.add_column("What")
        tags = {"expired": "⏱ auto-delete", "wiped": "🧹 chat cleared"}
        # Local time ("today 20:00"); a core older than the formatted list has no
        # helper, so fall back to the stored UTC stamp rather than fail.
        when = getattr(ud, "_when", None) or (lambda stamp: "")
        for row in rows:
            text = str(row.get("text") or "").strip()
            what = text[:80] if text else "[dim]not kept[/dim]"
            media = row.get("media") or {}
            if media.get("kind"):
                what = f"[dim]media: {media['kind']}[/dim] {what}".strip()
            reason = tags.get(str(row.get("deleted_reason") or ""), "")
            table.add_row(when(row.get("deleted_at")) or str(row.get("deleted_at") or "")[:16],
                          str(row.get("room_title") or row.get("chat_id")),
                          str(row.get("sender_name") or "—"),
                          f"{what} {reason}".strip())
        ch.console.print(table)
        kept = sum(1 for r in rows if str(r.get("text") or "").strip())
        ch.dim(f"\n{len(rows)} deleted · {kept} with text kept · account {acct.name}")

    # ── Who blocked you: evidence, never a verdict ───────────────────────────
    blocked_app = typer.Typer(
        help="Who may have blocked you: passive evidence and confidence, never a verdict",
    )
    telegram_app.add_typer(blocked_app, name="blocked")

    _CONF_STYLE = {
        "likely": "[red]● likely[/red]",
        "possible": "[yellow]● possible[/yellow]",
        "weak": "[dim]● weak[/dim]",
        "not supported": "[green]○ not supported[/green]",
        "n/a": "[dim]○ n/a[/dim]",
    }

    def _row_confidence(row: dict) -> str:
        label = str(row.get("confidence") or "n/a")
        return _CONF_STYLE.get(label, f"[dim]○ {label}[/dim]")

    @blocked_app.command("check")
    def tg_blocked_check(
        chat: str = typer.Argument(..., help="chat id / @username"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Look at one private chat now: what is visible, and how much it suggests."""
        from navig.telegram import accounts
        from navig.telegram import blocked as blk
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)

            async def _go():
                async with accounts.open_account(acct) as client:
                    if chat.lstrip("-").isdigit():
                        cid = int(chat)
                    else:
                        ent = await client.get_entity(chat)
                        cid = int(getattr(ent, "id", 0) or 0)
                        if not cid:
                            raise ValueError(f"cannot resolve {chat!r} to a chat id")
                        if not store.get_room(cid):
                            title = getattr(ent, "title", None) or getattr(ent, "first_name", None)
                            store.upsert_room(cid, type="group" if getattr(ent, "title", None) else "user",
                                              title=title or str(cid))
                    return await blk.scan_chat(client, store, cid)

            row = _run(_go())
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(row, indent=2, default=str))
            return
        from navig.console_helper import Table
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Signal", no_wrap=True)
        table.add_column("What was seen")
        for name in row.get("signals") or []:
            table.add_row(blk.SIGNALS.get(name, name), "")
        if not row.get("signals"):
            table.add_row("[dim]nothing[/dim]", "[dim]no passive observation available[/dim]")
        ch.console.print(table)
        ch.info(f"{row.get('title') or row.get('chat_id')}: {_row_confidence(row)}"
                f" [dim](score {row.get('score')})[/dim]")
        ch.dim(blk.basis(row.get("signals") or []))
        ch.dim("\nconfidence, not proof — MTProto does not say who blocked you. "
               "A block and 'last seen: nobody' look identical here.")

    @blocked_app.command("scan")
    def tg_blocked_scan(
        chat: list[str] = typer.Option(None, "--chat", help="only these chats; repeatable"),
        limit: int = typer.Option(200, "--limit", help="stop after N private chats"),
        catalog_only: bool = typer.Option(
            False, "--catalog-only", help="only chats the catalog already knows"
        ),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Observe the people you talk to and keep the evidence (never a verdict)."""
        from navig.telegram import accounts
        from navig.telegram import blocked as blk
        try:
            acct = accounts.resolve(account, session=session)
            store = accounts.catalog(acct)

            async def _go():
                async with accounts.open_account(acct) as client:
                    return await blk.scan(
                        client,
                        store,
                        chats=list(chat or []),
                        limit=limit,
                        from_dialogs=not catalog_only,
                    )

            report = _run(_go())
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(report, indent=2, default=str))
            return
        from navig.console_helper import Table
        if report["rows"]:
            table = Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Chat", no_wrap=True)
            table.add_column("Confidence", no_wrap=True)
            table.add_column("Basis")
            for row in report["rows"]:
                table.add_row(str(row.get("title") or row.get("chat_id")),
                              _row_confidence(row), blk.basis(row.get("signals") or []))
            ch.console.print(table)
        ch.info(f"{report['checked']} chats observed · "
                f"{report['with_evidence']} with evidence")
        if report.get("errors"):
            ch.warning(f"{len(report['errors'])} chats could not be observed")
        ch.dim("\nNext: navig telegram blocked ledger")

    @blocked_app.command("ledger")
    def tg_blocked_ledger(
        limit: int = typer.Option(200, "--limit", help="max peers"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
        json_out: bool = typer.Option(False, "--json"),
    ) -> None:
        """Everything the ledger holds, scored — local read, no Telegram calls."""
        from navig.telegram import accounts
        from navig.telegram import blocked as blk
        try:
            store = accounts.catalog(accounts.resolve(account, session=session))
            rows = blk.ledger(store, limit=limit)
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        if json_out:
            ch.raw_print(json.dumps(rows, indent=2, default=str))
            return
        if not rows:
            ch.info("no evidence recorded yet")
            ch.dim("Next: navig telegram blocked scan")
            return
        from navig.console_helper import Table
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Chat", no_wrap=True)
        table.add_column("Confidence", no_wrap=True)
        table.add_column("Since", no_wrap=True)
        table.add_column("Basis")
        for row in rows:
            table.add_row(str(row.get("title") or row.get("chat_id")), _row_confidence(row),
                          str(row.get("since") or "")[:10] or "—",
                          str(row.get("basis") or ""))
        ch.console.print(table)
        stale = sum(1 for r in rows if r.get("stale"))
        # "with evidence" is a claim about the score, not about the row count: a peer
        # whose reads and last-seen are both visible has evidence of the opposite.
        strong = sum(1 for r in rows if r.get("confidence") in ("likely", "possible", "weak"))
        cleared = len(rows) - strong
        ch.dim(f"\n{strong} peers with evidence"
               + (f" · {cleared} observed, nothing found" if cleared else "")
               + (f" · {stale} not re-confirmed in {blk.FRESH_DAYS} days" if stale else "")
               + " · confidence, not proof")

    @blocked_app.command("forget")
    def tg_blocked_forget(
        chat: str = typer.Argument(None, help="chat id (omit to clear everything)"),
        yes: bool = typer.Option(False, "--yes", help="confirm the removal"),
        account: str = typer.Option("default", "--account", "-a", help=_ACCOUNT_HELP),
        session: str = typer.Option(None, "--session", help=_SESSION_HELP),
    ) -> None:
        """Drop recorded evidence for one peer, or for all of them."""
        from navig.telegram import accounts
        from navig.telegram import blocked as blk
        if not yes:
            ch.error("this removes evidence — re-run with --yes")
            raise typer.Exit(1)
        try:
            cid = int(chat) if chat and chat.lstrip("-").isdigit() else None
            if chat and cid is None:
                raise ValueError(f"chat wants a numeric id, got {chat!r}")
            store = accounts.catalog(accounts.resolve(account, session=session))
            removed = blk.forget(store, cid)
        except Exception as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.success(f"removed {removed} signal row{'s' if removed != 1 else ''}")

    @blocked_app.command("explain")
    def tg_blocked_explain() -> None:
        """What each signal means — and why none of them is proof."""
        from navig.console_helper import Table
        from navig.telegram import blocked as blk
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Signal", no_wrap=True)
        table.add_column("Weight", no_wrap=True)
        table.add_column("What it actually means")
        meanings = {
            "last_seen_gone": "a block shows this — and so does last-seen privacy 'Nobody'",
            "last_seen_ok": "a real status came back: argues against a block",
            "read_receipts_restricted": "read times refused — a block does this, privacy does too",
            "read_receipts_ok": "a read date came back: this peer is not hiding reads",
            "account_deleted": "the account is gone; not a block",
            "chat_unresolvable": "the conversation is gone; not a block",
        }
        for name, label in blk.SIGNALS.items():
            weight = blk.WEIGHTS.get(name, 0)
            table.add_row(label, f"{weight:+d}" if weight else "—",
                          meanings.get(name, ""))
        ch.console.print(table)
        ch.dim("\nMTProto has no 'who blocked me' field: userFull.blocked means YOU blocked "
               "them, updatePeerBlocked reports YOUR blocklist. Two fresh signals score "
               f"\"likely\" (>=3); counter-evidence subtracts. Evidence older than "
               f"{blk.FRESH_DAYS} days is not counted as current.")
