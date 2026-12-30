"""Wi-Fi survey VM config/lifecycle/capture and the CLI surface."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_home import paths
from navig_home import wifi_survey as ws
from navig_home.commands.home import app
from navig_home.errors import NotConfigured, UsageError
from navig_home.providers.base import ProviderError

from test_wifi_survey import CAPTURE  # pytest imports test modules top-level

runner = CliRunner()
README = Path(__file__).resolve().parents[1] / "README.md"
VMX = r"C:\VMs\kali\kali.vmx"


def _proc(**kwargs):
    defaults = {"returncode": 0, "stdout": "", "stderr": ""}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class FakeVmrun:
    """A scripted ``vmrun``: guest copyFile writes the result, run exits as told."""

    def __init__(self, vmx=VMX, running=True, result=CAPTURE,
                 fail_result=False, run_code=0, list_output=None):
        self.vmx = vmx
        self.running = running
        self.result = result
        self.fail_result = fail_result
        self.run_code = run_code
        self.list_output = list_output
        self.calls: list[list[str]] = []

    def __call__(self, command, timeout=None, input=None):
        self.calls.append(list(command))
        joined = " ".join(command)
        if command[-1] == "list":
            output = self.list_output
            if output is None:
                output = f"Total running VMs: {1 if self.running else 0}\n"
                if self.running:
                    output += self.vmx + "\n"
            return _proc(stdout=output)
        if "copyFileFromHostToGuest" in joined:
            return _proc()
        if "copyFileFromGuestToHost" in joined:
            guest, host = command[-2], command[-1]
            target = Path(host)
            if guest.endswith("result.csv"):
                if self.fail_result:
                    return _proc(returncode=1, stderr="The file was not found")
                target.write_text(self.result, encoding="utf-8")
                return _proc()
            if guest.endswith("run.out"):
                target.write_text("NO_MONITOR iface=wlan0\n", encoding="utf-8")
                return _proc()
            return _proc(returncode=1, stderr="not found")
        if "runProgramInGuest" in joined:
            return _proc(returncode=self.run_code)
        if "listDirectoryInGuest" in joined or "deleteFileInGuest" in joined:
            return _proc()
        if "createDirectoryInGuest" in joined:
            return _proc()
        if "start" in command or "stop" in command:
            return _proc()
        return _proc()


@pytest.fixture
def vm_env(monkeypatch, tmp_path):
    monkeypatch.setenv(ws.VM_PASSWORD_ENV, "kali")
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("config", encoding="utf-8")
    return str(vmx)


# ── config store ────────────────────────────────────────────────────────


def test_vm_config_roundtrip(tmp_path):
    target = tmp_path / "wifi-vm.yaml"
    config = ws.VmConfig(vmx=VMX, user="kali", iface="wlan0")
    written = ws.write_vm_config(config, target)
    assert written == target
    loaded = ws.read_vm_config(target)
    assert loaded == config
    data = config.as_dict()
    assert data == {"vmx": VMX, "user": "kali", "iface": "wlan0"}
    assert "password" not in json.dumps(data)


def test_vm_config_defaults_and_missing(tmp_path):
    target = tmp_path / "wifi-vm.yaml"
    assert ws.read_vm_config(target) is None
    target.write_text("vmx: kali.vmx\n", encoding="utf-8")
    loaded = ws.read_vm_config(target)
    assert loaded.user == "kali"
    assert loaded.iface == "wlan0"


def test_vm_config_rejects_non_vmx_path(tmp_path):
    with pytest.raises(UsageError):
        ws.write_vm_config(ws.VmConfig(vmx="/tmp/kali.ova"), tmp_path / "x.yaml")


def test_vm_config_rejects_broken_yaml(tmp_path):
    target = tmp_path / "wifi-vm.yaml"
    target.write_text("vmx: [unclosed\n", encoding="utf-8")
    with pytest.raises(Exception):
        ws.read_vm_config(target)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_vm_config_is_owner_only(tmp_path):
    target = tmp_path / "wifi-vm.yaml"
    ws.write_vm_config(ws.VmConfig(vmx=VMX), target)
    assert stat_mode(target) == 0o600


def stat_mode(target: Path) -> int:
    import stat

    return stat.S_IMODE(target.stat().st_mode)


# ── password / vmrun discovery ─────────────────────────────────────────


def test_vm_password_is_required(monkeypatch):
    monkeypatch.delenv(ws.VM_PASSWORD_ENV, raising=False)
    with pytest.raises(NotConfigured) as excinfo:
        ws.vm_password()
    assert ws.VM_PASSWORD_ENV in excinfo.value.hint
    assert ws.password_configured() is False


def test_vm_password_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(ws.VM_PASSWORD_ENV, "kali")
    assert ws.vm_password() == "kali"
    assert ws.password_configured() is True


def test_vmrun_override_must_exist(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_VMRUN", str(tmp_path / "missing.exe"))
    with pytest.raises(NotConfigured):
        ws.vmrun_path()


def test_vmrun_override_and_which(monkeypatch, tmp_path):
    fake = tmp_path / "vmrun.exe"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv("NAVIG_VMRUN", str(fake))
    assert ws.vmrun_path() == str(fake)
    monkeypatch.delenv("NAVIG_VMRUN")
    monkeypatch.setattr(ws, "_VMRUN_CANDIDATES", ())
    monkeypatch.setattr(ws.shutil, "which", lambda name: "/usr/bin/vmrun")
    assert ws.vmrun_path() == "/usr/bin/vmrun"


# ── status / start / stop ──────────────────────────────────────────────


def test_vm_status_reports_running(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    config = ws.VmConfig(vmx=str(vmx))
    fake = FakeVmrun(vmx=str(vmx), running=True)
    monkeypatch.setenv(ws.VM_PASSWORD_ENV, "kali")
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    payload = ws.vm_status(config, runner=fake)
    assert payload["running"] is True
    assert payload["password_set"] is True
    assert payload["vmx_exists"] is True


def test_vm_status_requires_configuration(monkeypatch):
    monkeypatch.setattr(ws, "read_vm_config", lambda path=None: None)
    with pytest.raises(NotConfigured) as excinfo:
        ws.vm_status()
    assert "vm config" in excinfo.value.hint


def test_vm_start_already_running(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    config = ws.VmConfig(vmx=str(vmx))
    fake = FakeVmrun(vmx=str(vmx), running=True)
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    payload = ws.vm_start(config, runner=fake)
    assert payload["started"] is False


def test_vm_start_runs_vmrun(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    config = ws.VmConfig(vmx=str(vmx))
    fake = FakeVmrun(vmx=str(vmx), running=False)
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    payload = ws.vm_start(config, runner=fake)
    assert payload["started"] is True
    assert any("start" in call for call in fake.calls)


def test_vm_start_failure(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    config = ws.VmConfig(vmx=str(vmx))

    class Fail(FakeVmrun):
        def __call__(self, command, timeout=None, input=None):
            self.calls.append(list(command))
            if command[-1] == "list":
                return _proc(stdout="Total running VMs: 0\n")
            return _proc(returncode=1, stderr="cannot start")

    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    with pytest.raises(ProviderError):
        ws.vm_start(config, runner=Fail(vmx=str(vmx)))


def test_vm_stop_when_not_running(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    fake = FakeVmrun(vmx=str(vmx), running=False)
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    assert ws.vm_stop(ws.VmConfig(vmx=str(vmx)), runner=fake)["stopped"] is False


def test_vm_stop_runs_soft_stop(monkeypatch, tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    fake = FakeVmrun(vmx=str(vmx), running=True)
    monkeypatch.setattr(ws, "vmrun_path", lambda: "vmrun")
    payload = ws.vm_stop(ws.VmConfig(vmx=str(vmx)), runner=fake)
    assert payload["stopped"] is True
    assert any("stop" in call for call in fake.calls)


# ── guest capture ──────────────────────────────────────────────────────


def test_vm_capture_returns_csv_and_cleans_up(vm_env, monkeypatch):
    fake = FakeVmrun(vmx=vm_env)
    text = ws.vm_capture_csv(ws.VmConfig(vmx=vm_env), seconds=5, band="abg",
                             runner=fake)
    assert "BSSID" in text
    assert len(ws.parse_access_points(text)) == 4
    joined = [" ".join(call) for call in fake.calls]
    assert any("copyFileFromHostToGuest" in call for call in joined)
    assert any("runProgramInGuest" in call for call in joined)
    assert any("copyFileFromGuestToHost" in call for call in joined)
    assert any("deleteFileInGuest" in call for call in joined)
    # The password is passed to vmrun as an argument (vmrun's own requirement), but it
    # is never part of the returned data or the generated script.
    assert "kali" not in text


def test_vm_capture_not_running(vm_env, monkeypatch):
    fake = FakeVmrun(vmx=vm_env, running=False)
    with pytest.raises(NotConfigured) as excinfo:
        ws.vm_capture_csv(ws.VmConfig(vmx=vm_env), seconds=5, runner=fake)
    assert "not running" in str(excinfo.value)


def test_vm_capture_requires_the_password(vm_env, monkeypatch):
    monkeypatch.delenv(ws.VM_PASSWORD_ENV, raising=False)
    fake = FakeVmrun(vmx=vm_env)
    with pytest.raises(NotConfigured) as excinfo:
        ws.vm_capture_csv(ws.VmConfig(vmx=vm_env), seconds=5, runner=fake)
    assert ws.VM_PASSWORD_ENV in excinfo.value.hint


def test_vm_capture_missing_result_explains_the_script_log(vm_env):
    fake = FakeVmrun(vmx=vm_env, fail_result=True, run_code=4)
    with pytest.raises(ProviderError) as excinfo:
        ws.vm_capture_csv(ws.VmConfig(vmx=vm_env), seconds=5, runner=fake)
    assert "script exit 4" in str(excinfo.value)
    assert "NO_MONITOR" in str(excinfo.value)


# ── local capture ──────────────────────────────────────────────────────


def test_local_capture_requires_linux_and_tools(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: True)
    with pytest.raises(NotConfigured):
        ws.local_capture_csv(seconds=5)


def test_local_capture_needs_passwordless_sudo(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: False)
    monkeypatch.setattr(ws.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(ws, "_local_sudo_available", lambda runner: False)
    with pytest.raises(NotConfigured) as excinfo:
        ws.local_capture_csv(seconds=5, runner=lambda *a, **k: _proc())
    assert "passwordless sudo" in str(excinfo.value)


def test_local_capture_runs_the_script_and_reads_result(monkeypatch):
    monkeypatch.setattr(ws, "on_windows", lambda: False)
    monkeypatch.setattr(ws.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(ws, "_local_sudo_available", lambda runner: True)

    def fake_runner(command, **kwargs):
        script = Path(command[-1])
        (script.parent / "result.csv").write_text(CAPTURE, encoding="utf-8")
        return _proc()

    text = ws.local_capture_csv(seconds=5, runner=fake_runner)
    assert "BSSID" in text


# ── survey / monitor payload privacy ───────────────────────────────────


def test_survey_payload_redacts_by_default(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    payload = ws.survey(seconds=5, band="abg", backend="local")
    assert payload["identifiers"] == "redacted"
    assert payload["probes"] is False
    assert payload["safety"]["passive_only"] is True
    assert payload["safety"]["identifiers"] == "redacted"
    station = payload["stations"][0]
    assert station["mac"] != "AA:BB:CC:DD:EE:01"
    assert station["probed_ssids"] == []
    assert station["probed_count"] == 1
    assert payload["aps"][0]["bssid"]  # APs stay visible


def test_survey_payload_full_identifiers_and_probes(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "vm"))
    payload = ws.survey(seconds=5, band="abg", backend="vm", identifiers=True,
                        probes=True)
    assert payload["identifiers"] == "full"
    assert payload["probes"] is True
    station = payload["stations"][0]
    assert station["mac"] == "AA:BB:CC:DD:EE:01"
    assert station["probed_ssids"] == ["HomeNet"]


def test_monitor_payload_redaction_is_stable_within_one_run(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    payload = ws.monitor(seconds=5, band="abg", backend="local")
    macs = [station["mac"] for station in payload["stations"]]
    assert len(set(macs)) == len(macs)
    again = ws.monitor(seconds=5, band="abg", backend="local")
    assert [station["mac"] for station in again["stations"]] != macs


# ── CLI ─────────────────────────────────────────────────────────────────


def test_survey_commands_are_registered():
    result = runner.invoke(app, ["wifi", "--help"])
    assert result.exit_code == 0
    for verb in ("adapters", "survey", "monitor", "vm"):
        assert verb in result.output
    vm_help = runner.invoke(app, ["wifi", "vm", "--help"])
    for verb in ("config", "status", "start", "stop"):
        assert verb in vm_help.output


def test_adapters_cli_json(monkeypatch):
    monkeypatch.setattr(ws, "adapters", lambda: [{
        "name": "Wi-Fi 2", "description": "802.11ac Wireless LAN Card",
        "wireless": True, "vid_pid": "0E8D:7610", "driver": "1.2",
        "monitor": "unknown on Windows — monitor mode needs the Kali VM", "alfa": True,
    }])
    result = runner.invoke(app, ["wifi", "adapters", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["adapters"][0]["alfa"] is True
    text = runner.invoke(app, ["wifi", "adapters"])
    assert "Wi-Fi 2" in text.output
    assert "Alfa" in text.output


def test_survey_cli_json_marks_privacy(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    result = runner.invoke(app, ["wifi", "survey", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["identifiers"] == "redacted"
    assert payload["probes"] is False
    assert payload["safety"]["passive_only"] is True


def test_survey_cli_text_notice_and_table(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    result = runner.invoke(app, ["wifi", "survey"])
    assert result.exit_code == 0, result.output
    assert "station identifiers redacted" in result.output
    assert "probed SSIDs hidden" in result.output
    assert "HomeNet" in result.output
    assert "BSSID" in result.output


def test_survey_cli_identifiers_and_probes_flags(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    result = runner.invoke(app, ["wifi", "survey", "--identifiers", "--probes"])
    assert result.exit_code == 0, result.output
    assert "identifiers visible" in result.output
    assert "probed SSIDs visible" in result.output
    payload = json.loads(runner.invoke(
        app, ["wifi", "survey", "--identifiers", "--probes", "--json"]).output)
    assert payload["identifiers"] == "full"


def test_survey_cli_invalid_seconds_and_backend(monkeypatch):
    result = runner.invoke(app, ["wifi", "survey", "--seconds", "1"])
    assert result.exit_code == 2
    assert "--seconds" in result.output
    result = runner.invoke(app, ["wifi", "survey", "--backend", "cloud"])
    assert result.exit_code == 2


def test_survey_cli_no_backend_is_exit_2(monkeypatch):
    def boundary(*args, **kwargs):
        raise NotConfigured("Windows cannot run this survey", ws.VM_BOUNDARY)

    monkeypatch.setattr(ws, "survey", boundary)
    result = runner.invoke(app, ["wifi", "survey"])
    assert result.exit_code == 2
    assert "Kali VM" in result.output


def test_monitor_cli_hides_probes_by_default(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    result = runner.invoke(app, ["wifi", "monitor"])
    assert result.exit_code == 0, result.output
    assert "probed SSIDs hidden" in result.output
    assert "AA:BB:CC:DD:EE:01" not in result.output
    assert "probed (hidden)" in result.output


def test_monitor_cli_shows_identifiers_and_probes_with_flags(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    result = runner.invoke(app, ["wifi", "monitor", "--identifiers", "--probes"])
    assert result.exit_code == 0, result.output
    assert "AA:BB:CC:DD:EE:01" in result.output
    assert "HomeNet" in result.output


def test_monitor_cli_announces(monkeypatch):
    monkeypatch.setattr(ws, "capture_csv", lambda *a, **k: (CAPTURE, "local"))
    spoken: list[str] = []
    monkeypatch.setattr("navig_home.commands.wifi.speech.speak",
                        lambda line, **kwargs: spoken.append(line))
    result = runner.invoke(app, ["wifi", "monitor", "--announce"])
    assert result.exit_code == 0, result.output
    assert spoken and "client device" in spoken[0]


def test_vm_config_cli_writes_yaml_without_secrets(tmp_path):
    vmx = tmp_path / "kali.vmx"
    vmx.write_text("x", encoding="utf-8")
    result = runner.invoke(app, ["wifi", "vm", "config", "--vmx", str(vmx),
                                 "--user", "kali", "--iface", "wlan0"])
    assert result.exit_code == 0, result.output
    target = paths.wifi_vm_path()
    assert target.exists()
    body = target.read_text(encoding="utf-8")
    assert "vmx:" in body
    assert "password" not in body.lower()
    assert "NAVIG_VM_PASSWORD" in result.output


def test_vm_config_cli_requires_a_vmx():
    result = runner.invoke(app, ["wifi", "vm", "config"])
    assert result.exit_code == 2
    assert "--vmx" in result.output


def test_vm_status_cli_json(monkeypatch):
    monkeypatch.setattr(ws, "vm_status", lambda config=None, runner=None: {
        "ok": True, "vmx": VMX, "vmx_exists": True, "user": "kali",
        "iface": "wlan0", "running": True, "vmrun": "vmrun", "password_set": True})
    result = runner.invoke(app, ["wifi", "vm", "status", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["running"] is True
    text = runner.invoke(app, ["wifi", "vm", "status"])
    assert "yes" in text.output


def test_vm_start_stop_cli(monkeypatch):
    monkeypatch.setattr(ws, "vm_start", lambda config=None, runner=None: {
        "ok": True, "started": True, "running": True, "vmx": VMX})
    monkeypatch.setattr(ws, "vm_stop", lambda config=None, runner=None: {
        "ok": True, "stopped": True, "running": False, "vmx": VMX})
    start = runner.invoke(app, ["wifi", "vm", "start"])
    assert start.exit_code == 0 and "started" in start.output
    stop = runner.invoke(app, ["wifi", "vm", "stop"])
    assert stop.exit_code == 0 and "stopped" in stop.output


# ── README contract ────────────────────────────────────────────────────


def test_readme_documents_the_wifi_survey():
    text = README.read_text(encoding="utf-8")
    assert "## Wi-Fi survey (Alfa + Kali warroom)" in text
    assert "navig home wifi adapters" in text
    assert "navig home wifi survey" in text
    assert "navig home wifi monitor" in text
    assert "navig home wifi vm config" in text
    assert 'usb.autoConnect.device0 = "path:1/2/3/1"' in text
    assert "wlan0mon" in text
    assert "passive" in text.lower()
    assert "deauth" in text.lower()
    assert "--identifiers" in text
    assert "--probes" in text
    assert "NAVIG_VM_PASSWORD" in text


def test_readme_has_no_owner_addresses_or_macs():
    text = README.read_text(encoding="utf-8")
    for value in ("192.168.", "192.168.144.", "D8:E3:5E", "B8:16:5F",
                  "30:C9:22", "5C:E7:53"):
        assert value not in text
    assert "aa:bb:cc:" in text
