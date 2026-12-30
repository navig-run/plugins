"""The daily review cron job is installed through the live CronService, never a file write."""

from __future__ import annotations

from types import SimpleNamespace

from navig_tasks import schedule


class FakeJob:
    def __init__(self, job_id: str, name: str, schedule: str, command: str) -> None:
        self.id = job_id
        self.name = name
        self.schedule = schedule
        self.command = command
        self.next_run = "2026-10-22T06:30:00.000000Z"


class FakeService:
    def __init__(self) -> None:
        self.jobs: list[FakeJob] = []
        self.removed: list[str] = []

    def list_jobs(self) -> list[FakeJob]:
        return list(self.jobs)

    def add_job(self, name, schedule, command, enabled=True):
        job = FakeJob(f"job_{len(self.jobs) + 1}", name, schedule, command)
        self.jobs.append(job)
        return job

    def remove_job(self, job_id: str) -> bool:
        self.removed.append(job_id)
        self.jobs = [job for job in self.jobs if job.id != job_id]
        return True


def test_installs_the_review_job_once(monkeypatch, automations):
    service = FakeService()
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    report = schedule.ensure_review_schedule(config=automations)
    assert report["scheduled"] is True
    assert report["schedule"] == "30 8 * * *"
    assert report["command"] == "navig tasks review --json"
    assert len(service.jobs) == 1
    again = schedule.ensure_review_schedule(config=automations)
    assert again["scheduled"] is True
    assert again["reason"] == "already installed"
    assert len(service.jobs) == 1


def test_a_changed_review_time_replaces_the_job(monkeypatch, automations):
    service = FakeService()
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    schedule.ensure_review_schedule(config=automations)
    report = schedule.ensure_review_schedule(config=automations, time_text="09:15")
    assert report["scheduled"] is True
    assert report["schedule"] == "15 9 * * *"
    assert report["reason"] == "replaced"
    assert len(service.jobs) == 1


def test_force_replaces_the_job(monkeypatch, automations):
    service = FakeService()
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    schedule.ensure_review_schedule(config=automations)
    report = schedule.ensure_review_schedule(config=automations, force=True)
    assert report["scheduled"] is True
    assert report["reason"] == "replaced"
    assert len(service.jobs) == 1
    assert service.removed


def test_a_disabled_review_is_not_installed(monkeypatch, automations):
    service = FakeService()
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    automations["automations"]["review"]["enabled"] = False
    report = schedule.ensure_review_schedule(config=automations)
    assert report["scheduled"] is False
    assert "false" in report["reason"]
    assert service.jobs == []


def test_the_config_time_is_validated(monkeypatch, automations):
    service = FakeService()
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    report = schedule.ensure_review_schedule(config=automations, time_text="25:99")
    assert report["time"] == "08:30"
    assert report["schedule"] == "30 8 * * *"


def test_a_job_is_recognised_by_its_command(monkeypatch, automations):
    service = FakeService()
    service.jobs.append(
        SimpleNamespace(
            id="job_9",
            name="something else",
            command="navig tasks review --json",
            next_run=None,
        )
    )
    monkeypatch.setattr(schedule, "_live_service", lambda: service)
    report = schedule.ensure_review_schedule(config=automations)
    assert report["job"] == "job_9"
    assert len(service.jobs) == 1
