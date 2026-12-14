"""hubctl as a packaged entry point, and `hubctl upgrade` / `hubctl version`.

Nothing here touches the network, the service manager or a real venv: downloads go through an
injected fetcher, subprocess is replaced, and units are looked up in a temporary directory.
Synthetic names only.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

import agentco.hubctl as hubctl

REPO = Path(__file__).resolve().parents[1]
BASE = "https://github.com/agentic-co/agentic-co-hub/releases/download"


# --------------------------------------------------------------------------- the entry-point move

def test_pyproject_declares_the_hubctl_console_script():
    scripts = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["hubctl"] == "agentco.hubctl:main"
    assert callable(hubctl.main)


def test_shim_forwards_to_the_package():
    shim = REPO / "tools" / "deploy" / "hubctl"
    done = subprocess.run([sys.executable, str(shim), "version"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and done.stdout.startswith("agentco ")


def test_module_runs_as_python_dash_m():
    done = subprocess.run([sys.executable, "-m", "agentco.hubctl", "version"], capture_output=True, text=True,
                          cwd=REPO, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == f"agentco {hubctl.installed_version()}"


def test_rendered_services_do_not_point_into_a_repo(tmp_path):
    root = tmp_path / "hubs"
    (root / "one").mkdir(parents=True)
    (root / "one" / "hub.env").write_text("HUBCTL_PORT=47001\n")
    inst = hubctl.Instance(root, "one")
    _, plist = hubctl.render_service(inst, "launchd")
    assert f"<string>{sys.executable}</string>" in plist
    assert "<string>agentco.hubctl</string>" in plist
    assert "tools/deploy" not in plist
    _, unit = hubctl.render_service(inst, "systemd")
    assert "tools/deploy" not in unit and f"ExecStart={sys.executable} -m agentco serve" in unit


# --------------------------------------------------------------------------- planning pieces

def test_normalize_tag():
    assert hubctl.normalize_tag("1.2.3") == "v1.2.3"
    assert hubctl.normalize_tag("v1.2.3") == "v1.2.3"
    assert hubctl.normalize_tag("v1.2.3rc1") == "v1.2.3rc1"
    for bad in ("latest", "v1", "v1.2.3/../x", "main"):
        with pytest.raises(hubctl.Fail):
            hubctl.normalize_tag(bad)


def test_parse_sums_and_wheel_name():
    text = "ab12  agentco-1.2.3-py3-none-any.whl\ncd34 *install.sh\n\nnot a line\n"
    assert hubctl.parse_sums(text) == {"agentco-1.2.3-py3-none-any.whl": "ab12", "install.sh": "cd34"}
    assert hubctl.wheel_name("v1.2.3") == "agentco-1.2.3-py3-none-any.whl"


def test_latest_tag_reads_the_api_body():
    seen = []

    def fetch(url):
        seen.append(url)
        return b'{"tag_name": "v9.8.7"}'

    assert hubctl.latest_tag("o/r", fetch) == "v9.8.7"
    assert seen == ["https://api.github.com/repos/o/r/releases/latest"]
    with pytest.raises(hubctl.Fail):
        hubctl.latest_tag("o/r", lambda url: b"{}")


def test_install_command_prefers_uv_and_keeps_extras():
    assert hubctl.install_command("/t/a.whl", ["server", "postgres"], True) == [
        "uv", "pip", "install", "--python", sys.executable, "/t/a.whl[server,postgres]"]
    assert hubctl.install_command("/t/a.whl", [], False) == [
        sys.executable, "-m", "pip", "install", "--upgrade", "/t/a.whl"]


def test_installed_extras_detects_what_is_importable(monkeypatch):
    import importlib.util as iu

    real = iu.find_spec
    monkeypatch.setattr(iu, "find_spec", lambda name, *a, **k: object() if name == "psycopg_pool" else (
        None if name in ("fastapi", "mcp", "cryptography") else real(name, *a, **k)))
    assert hubctl.installed_extras() == ["postgres"]


def test_restart_commands():
    assert hubctl.restart_command("one", "launchd", 501) == [
        "launchctl", "kickstart", "-k", "gui/501/com.agentco.hub.one"]
    assert hubctl.restart_command("one", "systemd", 501) == [
        "systemctl", "--user", "restart", "agentco-hub-one.service"]


def test_wait_healthy_treats_401_as_up_and_gives_up_on_silence():
    answers = iter([None, None, 401])
    clock = iter(range(0, 1000))
    inst = SimpleNamespace(url="http://127.0.0.1:1")
    assert hubctl.wait_healthy(inst, wait=30, probe=lambda url: next(answers), sleep=lambda s: None)
    assert not hubctl.wait_healthy(inst, wait=0, probe=lambda url: None, sleep=lambda s: None)
    assert not hubctl.wait_healthy(inst, wait=0, probe=lambda url: 500, sleep=lambda s: None)
    del clock


# --------------------------------------------------------------------------- the upgrade command

@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Two hubs; only `managed` has a service definition installed. Returns (root, calls)."""
    root = tmp_path / "hubs"
    for name, port in (("managed", 47101), ("manual", 47102)):
        (root / name).mkdir(parents=True)
        (root / name / "hub.env").write_text(f"HUBCTL_PORT={port}\n")
    units = tmp_path / "units"
    units.mkdir()
    (units / "agentco-hub-managed.service").write_text("[Unit]\n")
    monkeypatch.setattr(hubctl, "default_unit_dir", lambda platform: units)
    monkeypatch.setattr(hubctl, "installed_version", lambda: "1.0.0")
    monkeypatch.setattr(hubctl, "installed_extras", lambda: ["server", "postgres"])
    monkeypatch.setattr(hubctl.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    calls = []
    monkeypatch.setattr(hubctl.os, "getuid", lambda: 501)
    return root, calls


def run_upgrade(root, *extra):
    return hubctl.main(["upgrade", "--root", str(root), "--platform", "systemd", *extra])


def test_dry_run_prints_the_plan_and_does_nothing(fleet, capsys, monkeypatch):
    root, _ = fleet
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("dry run touched the network"))
    monkeypatch.setattr(hubctl.subprocess, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    assert run_upgrade(root, "--version", "v1.1.0", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "installed: 1.0.0   target: v1.1.0   extras: server,postgres" in out
    assert f"{BASE}/v1.1.0/agentco-1.1.0-py3-none-any.whl" in out
    assert "<wheel>[server,postgres]" in out
    assert "restart:   managed: systemctl --user restart agentco-hub-managed.service" in out
    assert "skip:      manual:" in out
    assert "nothing was downloaded" in out


def _stub_release(monkeypatch, wheel_bytes=b"WHEEL", listed_hash=None):
    good = hashlib.sha256(wheel_bytes).hexdigest()
    name = "agentco-1.1.0-py3-none-any.whl"

    def fetch(url, timeout=60.0):
        if url.endswith("SHA256SUMS"):
            return f"{listed_hash or good}  {name}\n".encode()
        assert url.endswith(name)
        return wheel_bytes

    monkeypatch.setattr(hubctl, "http_get", fetch)


def _record_subprocess(monkeypatch, restart_rc=0):
    ran = []

    def fake_run(cmd, **kwargs):
        ran.append(cmd)
        rc = restart_rc if cmd[:2] == ["systemctl", "--user"] else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="boom" if rc else "")

    monkeypatch.setattr(hubctl.subprocess, "run", fake_run)
    return ran


def test_upgrade_installs_then_restarts_managed_hubs_only(fleet, capsys, monkeypatch):
    root, _ = fleet
    _stub_release(monkeypatch)
    ran = _record_subprocess(monkeypatch)
    monkeypatch.setattr(hubctl, "wait_healthy", lambda inst, **k: True)
    assert run_upgrade(root, "--version", "1.1.0") == 0
    assert ran[0][:4] == ["uv", "pip", "install", "--python"] and ran[0][-1].endswith(".whl[server,postgres]")
    assert ran[1:] == [["systemctl", "--user", "restart", "agentco-hub-managed.service"]]
    out = capsys.readouterr().out
    assert "managed: restarted, up on port 47101" in out and "manual: skipped" in out


def test_checksum_mismatch_installs_nothing(fleet, monkeypatch, capsys):
    root, _ = fleet
    _stub_release(monkeypatch, listed_hash="0" * 64)
    ran = _record_subprocess(monkeypatch)
    assert run_upgrade(root, "--version", "v1.1.0") == 1
    assert ran == []
    assert "checksum mismatch" in capsys.readouterr().err


def test_a_hub_that_does_not_come_back_makes_the_exit_nonzero(fleet, monkeypatch, capsys):
    root, _ = fleet
    _stub_release(monkeypatch)
    _record_subprocess(monkeypatch)
    monkeypatch.setattr(hubctl, "wait_healthy", lambda inst, **k: False)
    assert run_upgrade(root, "--version", "v1.1.0") == 1
    assert "managed: FAILED" in capsys.readouterr().out


def test_a_failed_restart_command_is_reported_and_fails(fleet, monkeypatch, capsys):
    root, _ = fleet
    _stub_release(monkeypatch)
    _record_subprocess(monkeypatch, restart_rc=1)
    assert run_upgrade(root, "--version", "v1.1.0") == 1
    assert "FAILED to restart" in capsys.readouterr().out


def test_same_version_is_a_noop_without_force(fleet, monkeypatch, capsys):
    root, _ = fleet
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("fetched although already current"))
    assert run_upgrade(root, "--version", "v1.0.0") == 0
    assert "already at 1.0.0" in capsys.readouterr().out
