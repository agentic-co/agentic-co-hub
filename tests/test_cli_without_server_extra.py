"""The CLI imports and prints `--help` without the `server` extra (issue #114).

`agentco/cli.py` imported `agentco.app` at the top, and `agentco.app` imports FastAPI
eagerly, so on an install without the `server` extra the new `agentco` console script died
with `ModuleNotFoundError: fastapi` before argparse ran. Only `serve` needs the server, so
only `serve` may import it.

The check runs in a fresh interpreter with FastAPI, Starlette and uvicorn made unimportable,
which is what a bare install is, rather than monkeypatching `sys.modules` inside a process
that has already imported them.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

BLOCK = textwrap.dedent(
    """
    import importlib.abc, sys

    class _Blocked(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in {"fastapi", "starlette", "uvicorn"}:
                raise ModuleNotFoundError(f"No module named {name!r} (blocked by test)", name=name)

    sys.meta_path.insert(0, _Blocked())
    """
)


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", BLOCK + textwrap.dedent(code)],
                          capture_output=True, text=True, timeout=60)


def test_the_blocker_really_blocks_fastapi():
    r = _run("import fastapi")
    assert r.returncode != 0 and "blocked by test" in r.stderr


def test_the_cli_imports_and_prints_help_without_fastapi():
    r = _run(
        """
        import sys
        from agentco.cli import main
        assert not any(m.split(".")[0] in {"fastapi", "starlette", "uvicorn"} for m in sys.modules)
        try:
            main(["--help"])
        except SystemExit as exc:
            sys.exit(exc.code)
        """
    )
    assert r.returncode == 0, r.stderr
    assert "serve" in r.stdout


def test_a_non_server_command_runs_without_fastapi(tmp_path):
    r = _run(
        f"""
        import sys
        from agentco.cli import main
        sys.exit(main(["--db", {str(tmp_path / "r.sqlite3")!r}, "metrics"]))
        """
    )
    assert r.returncode == 0, r.stderr
    assert "GATE 1" in r.stdout


def test_serve_alone_asks_for_the_server_extra():
    r = _run(
        """
        import sys
        from agentco.cli import main
        main(["serve", "--port", "0"])
        """
    )
    assert r.returncode != 0
    assert "ModuleNotFoundError" in r.stderr
