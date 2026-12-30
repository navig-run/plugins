"""A scripted stand-in for the CDP driver.

The engine is the part worth testing without an app: routing, thread resolution, verification
ordering, payload shape, leases. This fake records what was asked of it and can be told to fail
at a specific step, which is how "the model did not stick" becomes a test instead of a mystery.
"""

from __future__ import annotations

from typing import Any

#: The account's menu, shaped like the live one.
MODELS: list[dict[str, Any]] = [
    {"label": "Best", "detail": "Selects the best available model", "current": False, "gated": False},
    {"label": "GPT-6.1 Sol", "detail": "", "current": True, "gated": False},
    {"label": "Gemini 3.8 Flash", "detail": "", "current": False, "gated": False},
    {"label": "Claude Sonnet 5.5", "detail": "", "current": False, "gated": False},
    {"label": "Kimi K3 Thinking", "detail": "", "current": False, "gated": False},
    {"label": "Grok 4.7", "detail": "", "current": False, "gated": False},
]
GATED = ["GPT-6 Astra Max", "Claude Opus 5.5 Max"]


class FakeDriver:
    """Records calls; `fail_at` makes one step raise DriverError."""

    instances: list[FakeDriver] = []
    answer_text: str = "the finished work"
    sources: list[str] = ["https://example.com/source"]
    fail_at: str | None = None
    #: What the app will report as the model after submitting (defaults to what was set).
    reported_model: str | None = None
    #: The app's own history, titled by each conversation's first prompt.
    sidebar_titles: list[str] = []
    #: Image URLs the answer "embeds", for --media.
    media_urls: list[str] = []
    #: Connector toggles the fake app exposes, and their state.
    connectors_state: dict[str, bool] = {"Web": True, "Academic": False, "Figma": False}
    #: What the fake probe reports as the tools-menu items.
    tools_items: list[dict[str, Any]] = [
        {"role": "menuitemradio", "text": "Search", "checked": "true", "disabled": False},
        {"role": "menuitemradio", "text": "Deep research", "checked": "false", "disabled": False},
        {"role": "menuitemradio", "text": "Learn step by step", "checked": "false", "disabled": False},
        {"role": "menuitem", "text": "Model council Max", "checked": None, "disabled": False},
    ]

    def __init__(self, port: int | None = None, *, timeout: float = 180.0, settle: float = 1.2) -> None:
        from navig_perplexity.driver import DriverError

        self.DriverError = DriverError
        self.port = port or 9224
        self.timeout = timeout
        self.calls: list[tuple] = []
        self._model = next(m["label"] for m in MODELS if m["current"])
        self._mode = "search"
        self._thread = ""
        FakeDriver.instances.append(self)

    # ── plumbing ────────────────────────────────────────────────────

    def __enter__(self) -> FakeDriver:
        if self.fail_at == "attach":
            raise self.DriverError("could not attach", "is the app open?")
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def _step(self, name: str) -> None:
        self.calls.append((name,))
        if self.fail_at == name:
            raise self.DriverError(f"{name} failed on purpose", "test hint")

    # ── reads ───────────────────────────────────────────────────────

    def models(self) -> dict[str, Any]:
        self._step("models")
        from navig_perplexity import registry

        caps = registry.build([*MODELS, *({"label": g, "gated": True} for g in GATED)])
        return {
            "ok": True,
            "current": self._model,
            "models": [m for m in MODELS if not m["gated"]],
            "gated": GATED,
            "capabilities": [c.as_dict() for c in caps],
            "error": "",
        }

    def status(self) -> dict[str, Any]:
        self._step("status")
        return {
            "ok": True,
            "ready": True,
            "port": self.port,
            "url": f"http://perplexity.localhost/search/{self._thread}",
            "thread": self._thread,
            # The app reports what is actually selected — `reported_model` simulates a switch
            # that did not stick, which the engine must surface rather than paper over.
            "model": FakeDriver.reported_model or self._model,
            "questions": 1,
            "answers": 1,
            "busy": False,
            "composer_chars": 0,
        }

    def mode(self) -> str:
        return self._mode

    # ── actions ─────────────────────────────────────────────────────

    def new_thread(self) -> dict[str, Any]:
        self._step("new_thread")
        self._thread = "11111111-2222-3333-4444-555555555555"
        return {"ok": True, "thread": self._thread, "via": "button"}

    def goto_thread(self, remote_id: str, *, wait_s: float = 15.0) -> dict[str, Any]:
        self.calls.append(("goto_thread", remote_id))
        if self.fail_at == "goto_thread":
            raise self.DriverError("thread is gone", "check the app")
        self._thread = remote_id
        return {"ok": True, "thread": remote_id, "url": f"http://x/search/{remote_id}"}

    def set_mode(self, mode: str) -> dict[str, Any]:
        self.calls.append(("set_mode", mode))
        if self.fail_at == "set_mode":
            raise self.DriverError("mode did not stick", "test hint")
        if mode == "computer" and self._model:
            # The live composer has no model picker in Computer mode.
            self._model = ""
        self._mode = mode
        return {"ok": True, "mode": mode, "changed": True}

    thinking_on: bool = False
    thinking_supported: bool = True
    thinking_calls: list = []

    def thinking(self) -> dict:
        self._step("thinking")
        return {"supported": FakeDriver.thinking_supported, "on": FakeDriver.thinking_on}

    def set_thinking(self, on: bool) -> dict:
        self._step(f"set_thinking:{on}")
        FakeDriver.thinking_calls.append(bool(on))
        FakeDriver.thinking_on = bool(on)
        return {"ok": FakeDriver.thinking_supported, "supported": FakeDriver.thinking_supported,
                "changed": True, "on": bool(on)}

    def set_model(self, name: str) -> dict[str, Any]:
        self.calls.append(("set_model", name))
        if self.fail_at == "set_model":
            raise self.DriverError(f"{name} is not selectable", "pick another")
        self._model = name
        return {"ok": True, "model": name, "previous": ""}

    def verify_target(self, *, model: str | None = None, mode: str | None = None,
                      thread: str | None = None) -> dict[str, Any]:
        self.calls.append(("verify_target", model, mode, thread))
        if self.fail_at == "verify_target":
            raise self.DriverError(
                f"model is {self._model!r}, expected {model!r}", "the switch did not stick"
            )
        return {"model": self._model, "mode": self._mode, "thread": self._thread, "ready": True}

    def ask(self, question: str, *, model: str | None = None, new: bool = False,
            timeout: float | None = None) -> dict[str, Any]:
        self.calls.append(("ask", question))
        if self.fail_at == "ask":
            raise self.DriverError("no answer appeared", "the app is stuck")
        if not self._thread:
            self._thread = "11111111-2222-3333-4444-555555555555"
        from navig_perplexity.extract import answer_payload

        payload = answer_payload(
            question=question,
            answer=FakeDriver.answer_text,
            sources=FakeDriver.sources,
            model=FakeDriver.reported_model or self._model,
            thread=self._thread,
            elapsed=1.5,
        )
        return payload

    # ── the tools menu: modes, connectors, attachments ─────────────

    def tools_menu_items(self) -> list[dict[str, Any]]:
        self._step("tools_menu_items")
        items = [dict(item) for item in FakeDriver.tools_items]
        items.append({"role": "menuitemcheckbox", "text": "Web",
                      "checked": "true" if FakeDriver.connectors_state.get("Web") else "false",
                      "disabled": False})
        for name, on in FakeDriver.connectors_state.items():
            if name == "Web":
                continue
            items.append({"role": "menuitemcheckbox", "text": name,
                          "checked": "true" if on else "false", "disabled": False})
        items.append({"role": "menuitem", "text": "Upload files or images", "checked": None,
                      "disabled": False})
        return items

    def connectors(self) -> list[dict[str, Any]]:
        return [i for i in self.tools_menu_items() if i.get("role") == "menuitemcheckbox"]

    def set_connectors(self, names: list[str]) -> dict[str, Any]:
        self.calls.append(("set_connectors", tuple(names)))
        if self.fail_at == "set_connectors":
            raise self.DriverError("the app does not report the connector active", "test hint")
        previous = {}
        for name in names:
            if name not in FakeDriver.connectors_state:
                raise self.DriverError(f"no connector named {name!r}",
                                       "available: " + ", ".join(FakeDriver.connectors_state))
            previous[name] = FakeDriver.connectors_state[name]
            FakeDriver.connectors_state[name] = True
        return {"ok": True, "applied": list(names), "previous": previous}

    def restore_connectors(self, previous: dict[str, bool]) -> None:
        self.calls.append(("restore_connectors", tuple(sorted(previous))))
        for name, was_on in (previous or {}).items():
            if name in FakeDriver.connectors_state:
                FakeDriver.connectors_state[name] = was_on

    def attach_files(self, paths: list[str]) -> dict[str, Any]:
        self.calls.append(("attach_files", tuple(paths)))
        if self.fail_at == "attach_files":
            raise self.DriverError("the composer does not show them attached", "test hint")
        return {"ok": True, "files": [p.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for p in paths]}

    def capability_probe(self, *, home: bool = True) -> dict[str, Any]:
        self.calls.append(("capability_probe",))
        return {
            "modes": [i for i in self.tools_menu_items() if i.get("role") == "menuitemradio"],
            "connectors": self.connectors(),
            "file_input": {"found": True, "multiple": True, "accept": ".pdf,.png"},
            "computer_button": True,
            "tools_menu_items": [str(i.get("text")) for i in self.tools_menu_items()],
        }

    # ── the app's history (cleanup) ─────────────────────────────────

    def sidebar_rows(self, *, limit: int = 40) -> list[dict[str, Any]]:
        self._step("sidebar_rows")
        return [{"index": i, "title": title, "active": False}
                for i, title in enumerate(list(FakeDriver.sidebar_titles)[:limit])]

    def screenshot(self, path: str, *, full_page: bool = False) -> dict[str, Any]:
        from pathlib import Path as _Path

        target = _Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake-png")
        self.calls.append(("screenshot", str(target), full_page))
        return {"ok": True, "path": str(target), "bytes": target.stat().st_size}

    @property
    def page(self):
        return _FakePage(self)

    # ── Computer surfaces (artifacts / skills / automations) ──────────────
    surface_cards: dict = {}
    surface_text: dict = {}
    installed: list = []

    def open_route(self, route: str, wait_s: float = 20.0) -> dict:
        self._step("open_route")
        return {"text": FakeDriver.surface_text.get(route, "surface"), "url": route}

    def surface(self, kind: str) -> dict:
        self._step("surface")
        return {"cards": list(FakeDriver.surface_cards.get(kind, [])), "empty": False,
                "text": FakeDriver.surface_text.get(kind, "")}

    dismissed: list = []

    def dismiss_onboarding(self, rounds: int = 4) -> list:
        self._step("dismiss_onboarding")
        return []

    def search_skills(self, query: str, wait_s: float = 6.0) -> dict:
        self._step(f"search_skills:{query}")
        return {"ok": True}

    def click_label(self, label: str) -> bool:
        self._step(f"click:{label}")
        return label.lower() in [str(key).lower() for key in FakeDriver.surface_cards.get("buttons", [])]             or label.lower() == "create"

    def install_skill(self, name: str) -> dict:
        self._step(f"install:{name}")
        FakeDriver.installed.append(name)
        return {"ok": True, "state": {"text": FakeDriver.surface_text.get("installed", "installed")}}

    def answer_image_urls(self) -> list[str]:
        self.calls.append(("answer_image_urls",))
        return list(FakeDriver.media_urls)

    def first_question(self) -> str:
        return FakeDriver.sidebar_titles[0] if FakeDriver.sidebar_titles else ""

    def find_row(self, title: str) -> dict[str, Any]:
        self.calls.append(("find_row", title))
        if self.fail_at == "find_row":
            raise self.DriverError("no such conversation in the app's history", "test hint")
        for existing in FakeDriver.sidebar_titles:
            if existing[:40].lower() == title[:40].lower():
                return {"ok": True, "title": existing}
        raise self.DriverError(f"no sidebar row starts with {title[:40]!r}", "test hint")

    def resume_by_title(self, title: str, *, wait_s: float = 15.0) -> dict[str, Any]:
        self.calls.append(("resume_by_title", title))
        if self.fail_at == "resume_by_title":
            raise self.DriverError("opened it but the app shows no conversation", "test hint")
        self._thread = "99999999-8888-7777-6666-555555555555"
        return {"ok": True, "thread": self._thread, "url": "", "title": title}

    def delete_thread(self, title: str, *, expect: str = "",
                     prefer_active: bool = False) -> dict[str, Any]:
        self.calls.append(("delete_thread", title))
        if self.fail_at == "delete_thread":
            raise self.DriverError("confirmed the delete but it is still listed", "test hint")
        matched = [t for t in FakeDriver.sidebar_titles if t[:40].lower() == title[:40].lower()]
        if not matched:
            raise self.DriverError(f"no sidebar row starts with {title[:40]!r}", "test hint")
        FakeDriver.sidebar_titles.remove(matched[0])
        return {"ok": True, "deleted": True, "title": matched[0]}

    # ── convenience for assertions ──────────────────────────────────

    def call_names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def find(self, name: str) -> tuple | None:
        return next((c for c in self.calls if c[0] == name), None)


class _FakePage:
    """Just enough of a Playwright page for the Computer-surface commands."""

    def __init__(self, driver: "FakeDriver") -> None:
        self._driver = driver

    def evaluate(self, program: str, *args: object) -> object:
        text = FakeDriver.surface_text.get("page") or FakeDriver.surface_text.get("automations") or ""
        return {"text": text, "body": text, "url": "http://perplexity.localhost/", "title": "Perplexity"}

    def screenshot(self, path: str, **kwargs: object) -> None:
        from pathlib import Path

        Path(path).write_bytes(b"png")

    def click(self, selector: str, **kwargs: object) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None
