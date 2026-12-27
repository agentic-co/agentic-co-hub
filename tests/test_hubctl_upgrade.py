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


# --------------------------------------------------------------------------- --with-runtime

RUNTIME = "/opt/example/bin/agentic-co"


class Runs(list):
    """The recorded commands, plus the environment each child was given (None: inherited)."""

    def __init__(self):
        super().__init__()
        self.envs = []


def _with_runtime(monkeypatch, *, found=True, runtime_rc=0, restart_rc=0):
    """Put a fake `agentic-co` on PATH and record every command with its keyword arguments."""
    paths = {"uv": "/usr/bin/uv", "agentic-co": RUNTIME if found else None}
    monkeypatch.setattr(hubctl.shutil, "which", paths.get)
    monkeypatch.delenv("AGENTIC_CO_CONFIG", raising=False)
    ran = Runs()

    def fake_run(cmd, **kwargs):
        ran.envs.append(kwargs.get("env"))
        cwd = kwargs.get("cwd")
        ran.append((cmd, cwd, Path(cwd).is_dir() if cwd else None))
        rc = runtime_rc if cmd[0] == RUNTIME else restart_rc if cmd[0] == "systemctl" else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    monkeypatch.setattr(hubctl.subprocess, "run", fake_run)
    monkeypatch.setattr(hubctl, "wait_healthy", lambda inst, **k: True)
    return ran


def _runtime_runs(ran):
    return [cmd for cmd, _, _ in ran if cmd[0] == RUNTIME]


def test_dry_run_with_runtime_shows_both_plans_and_changes_nothing(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("dry run touched the network"))
    assert run_upgrade(root, "--version", "v1.1.0", "--dry-run", "--with-runtime") == 0
    assert [cmd for cmd, _, _ in ran] == [[RUNTIME, "upgrade", "--dry-run"]]
    out = capsys.readouterr().out
    assert "restart:   managed:" in out
    assert f"runtime:   {RUNTIME} upgrade\n" in out
    assert "nothing was downloaded" in out


def test_runtime_is_upgraded_after_the_hub_from_a_neutral_directory(fleet, capsys, monkeypatch):
    root, _ = fleet
    _stub_release(monkeypatch)
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.1.0", "--with-runtime") == 0
    cmd, cwd, existed = ran[-1]
    assert cmd == [RUNTIME, "upgrade"] and existed
    assert not Path(cwd).is_relative_to(root)
    assert [c[0] for c, _, _ in ran] == ["uv", "systemctl", RUNTIME]
    out = capsys.readouterr().out
    assert "hub: upgraded to v1.1.0\n" in out and "runtime: upgraded\n" in out


def test_hub_already_current_still_upgrades_the_runtime(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("fetched although already current"))
    assert run_upgrade(root, "--version", "v1.0.0", "--with-runtime") == 0
    assert [cmd for cmd, _, _ in ran] == [[RUNTIME, "upgrade"]]
    out = capsys.readouterr().out
    assert "hub: already at 1.0.0\n" in out and "runtime: upgraded\n" in out


def test_missing_runtime_still_upgrades_the_hub_then_fails(fleet, capsys, monkeypatch):
    root, _ = fleet
    _stub_release(monkeypatch)
    ran = _with_runtime(monkeypatch, found=False)
    assert run_upgrade(root, "--version", "v1.1.0", "--with-runtime") == 1
    assert [cmd[0] for cmd, _, _ in ran] == ["uv", "systemctl"]
    out = capsys.readouterr().out
    assert "hub: upgraded to v1.1.0\n" in out and "runtime: FAILED (agentic-co not found" in out


def test_missing_runtime_in_a_dry_run_is_only_reported(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch, found=False)
    assert run_upgrade(root, "--version", "v1.1.0", "--dry-run", "--with-runtime") == 0
    assert ran == []
    assert "runtime:   agentic-co not found" in capsys.readouterr().out


def test_a_runtime_upgrade_that_fails_makes_the_exit_nonzero(fleet, capsys, monkeypatch):
    root, _ = fleet
    _with_runtime(monkeypatch, runtime_rc=2)
    assert run_upgrade(root, "--version", "v1.0.0", "--with-runtime") == 1
    assert "runtime: FAILED (exit 2) (no node config; re-run with --runtime-config)\n" in capsys.readouterr().out


def test_a_failed_hub_restart_still_runs_the_runtime_and_fails(fleet, capsys, monkeypatch):
    root, _ = fleet
    _stub_release(monkeypatch)
    ran = _with_runtime(monkeypatch, restart_rc=1)
    assert run_upgrade(root, "--version", "v1.1.0", "--with-runtime") == 1
    assert _runtime_runs(ran) == [[RUNTIME, "upgrade"]]
    out = capsys.readouterr().out
    assert "hub: FAILED (installed v1.1.0, 1 hub(s) did not come back)\n" in out
    assert "runtime: upgraded\n" in out


def test_runtime_version_is_passed_through_and_implies_with_runtime(fleet, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.0.0", "--runtime-version", "2.3.4rc1") == 0
    assert _runtime_runs(ran) == [[RUNTIME, "upgrade", "--version", "v2.3.4rc1"]]


def test_a_bad_runtime_version_is_refused_before_anything_changes(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("fetched despite a bad argument"))
    assert run_upgrade(root, "--version", "v1.1.0", "--runtime-version", "main") == 1
    assert ran == []
    assert "not a release version" in capsys.readouterr().err


def test_runtime_bin_chooses_the_command(fleet, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setattr(hubctl.shutil, "which", lambda name: name if name == "/srv/rt/agentic-co" else None)
    assert run_upgrade(root, "--version", "v1.0.0", "--with-runtime", "--runtime-bin", "/srv/rt/agentic-co") == 0
    assert [cmd for cmd, _, _ in ran] == [["/srv/rt/agentic-co", "upgrade"]]


def test_without_the_flag_the_runtime_is_left_alone(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.0.0") == 0
    assert ran == []
    assert "runtime" not in capsys.readouterr().out


@pytest.fixture
def node_config(tmp_path):
    path = tmp_path / "example node" / "config.yaml"
    path.parent.mkdir()
    path.write_text("name: example\n")
    return path


def test_runtime_config_sets_the_env_var_and_working_directory(fleet, capsys, monkeypatch, node_config):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.0.0", "--runtime-config", str(node_config)) == 0
    cmd, cwd, _ = ran[-1]
    assert cmd == [RUNTIME, "upgrade"] and Path(cwd) == node_config.parent
    assert ran.envs[-1]["AGENTIC_CO_CONFIG"] == str(node_config)
    out = capsys.readouterr().out
    assert f"AGENTIC_CO_CONFIG='{node_config}' {RUNTIME} upgrade\n" in out
    assert "no node config" not in out


def test_a_relative_runtime_config_is_made_absolute(fleet, monkeypatch, node_config):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.chdir(node_config.parent)
    assert run_upgrade(root, "--version", "v1.0.0", "--runtime-config", "config.yaml") == 0
    assert ran.envs[-1]["AGENTIC_CO_CONFIG"] == str(Path.cwd() / "config.yaml")


def test_an_inherited_node_config_is_passed_on(fleet, capsys, monkeypatch, node_config):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setenv("AGENTIC_CO_CONFIG", str(node_config))
    assert run_upgrade(root, "--version", "v1.0.0", "--with-runtime") == 0
    assert ran.envs[-1]["AGENTIC_CO_CONFIG"] == str(node_config)
    assert Path(ran[-1][1]) != node_config.parent
    assert "no node config" not in capsys.readouterr().out


def test_dry_run_shows_the_runtime_config(fleet, capsys, monkeypatch, node_config):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.1.0", "--dry-run", "--runtime-config", str(node_config)) == 0
    assert [cmd for cmd, _, _ in ran] == [[RUNTIME, "upgrade", "--dry-run"]]
    assert ran.envs[-1]["AGENTIC_CO_CONFIG"] == str(node_config)
    assert f"runtime:   AGENTIC_CO_CONFIG='{node_config}' {RUNTIME} upgrade\n" in capsys.readouterr().out


def test_a_missing_runtime_config_is_refused_before_anything_changes(fleet, capsys, monkeypatch, tmp_path):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    monkeypatch.setattr(hubctl, "http_get", lambda *a, **k: pytest.fail("fetched despite a bad argument"))
    assert run_upgrade(root, "--version", "v1.1.0", "--runtime-config", str(tmp_path / "absent.yaml")) == 1
    assert ran == []
    assert "--runtime-config" in capsys.readouterr().err


def test_no_node_config_is_said_before_the_runtime_runs(fleet, capsys, monkeypatch):
    root, _ = fleet
    ran = _with_runtime(monkeypatch)
    assert run_upgrade(root, "--version", "v1.0.0", "--with-runtime") == 0
    assert ran.envs[-1] is None
    out = capsys.readouterr().out
    assert out.index("note: no node config given") < out.index("runtime: upgraded")
