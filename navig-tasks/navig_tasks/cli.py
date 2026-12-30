"""``navig-tasks`` standalone script entry — the same app as ``navig tasks``."""

from __future__ import annotations


def main() -> None:
    from navig_tasks.commands.tasks import tasks_app

    tasks_app()


if __name__ == "__main__":  # pragma: no cover
    main()
