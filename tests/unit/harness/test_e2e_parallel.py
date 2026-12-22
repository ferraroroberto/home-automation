"""The browser suite on pytest-xdist workers shares nothing a worker could trample.

Each worker is its own pytest process booting its own disposable instance, so what
one serial run could own alone is now shared: the port it picks, the boot log it
truncates, the progress log it appends to, and the one test whose ledger needs both
projections in the same process. No browser is started.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.no_window import NO_WINDOW
from tests._progress_log import PROGRESS_ENV
from tests.e2e import conftest as e2e_conftest
from tests.e2e.conftest import _autoboot_log_name, _worker_port
from tests.e2e.webapp import test_browser_isolation

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _as_worker(monkeypatch: pytest.MonkeyPatch, worker: str, count: int) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", str(count))


def test_two_workers_offered_the_same_ports_never_take_the_same_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken = []
    for index in range(4):
        _as_worker(monkeypatch, f"gw{index}", 4)
        offered = iter(range(50000, 50008))
        taken.append(_worker_port(lambda: next(offered)))

    assert taken == [50000, 50001, 50002, 50003]


def test_a_serial_run_takes_the_first_free_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER_COUNT", raising=False)

    assert _worker_port(lambda: 50001) == 50001
    assert _autoboot_log_name() == "e2e-autoboot.log"


def test_each_worker_writes_its_own_boot_log(monkeypatch: pytest.MonkeyPatch) -> None:
    _as_worker(monkeypatch, "gw3", 4)

    assert _autoboot_log_name() == "e2e-autoboot-gw3.log"


def test_the_driver_ledger_test_stays_on_one_worker() -> None:
    """Split across workers, each projection would see an empty ledger and pass unchecked."""
    marks = test_browser_isolation.test_browser_process_isolation.pytestmark
    gate = (_REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")

    assert "xdist_group" in [mark.name for mark in marks]
    # xdist_group is honoured by this distribution mode only.
    assert '"--dist", "loadgroup"' in gate


class _ControllerConfig:
    """What ``pytest_configure`` reads on an xdist controller."""

    def __init__(self, **options: object) -> None:
        self.option = type("Option", (), {"browser": []})()
        self.stash: dict = {}
        self._options = options

    def addinivalue_line(self, name: str, line: str) -> None:
        pass

    def getoption(self, name: str, default: object = None) -> object:
        return self._options.get(name, default)


@pytest.mark.parametrize(
    ("options", "asked"),
    [({"numprocesses": 4}, 1), ({"numprocesses": 4, "--e2e-autoboot": True}, 0), ({}, 0)],
    ids=["workers", "autoboot", "serial"],
)
def test_a_parallel_run_asks_about_the_occupied_port_before_any_worker_starts(
    monkeypatch: pytest.MonkeyPatch, options: dict, asked: int
) -> None:
    calls: list = []
    monkeypatch.setattr(e2e_conftest, "require_disposable_instance", lambda port, flag: calls.append(flag))
    monkeypatch.setattr(e2e_conftest, "_reap_orphaned_webkit_zombies", lambda: None)
    monkeypatch.setattr(e2e_conftest, "_wedged_helper_pids", lambda: None)

    e2e_conftest.pytest_configure(_ControllerConfig(**options))

    assert calls == ["E2E_LIVE"] * asked


_CASES = """\
from tests._progress_log import note


def test_first():
    note("breadcrumb from the test process")


def test_second():
    raise AssertionError("expected 3 rows, saw 2")
"""


def test_the_progress_log_holds_each_test_once_and_names_its_worker(tmp_path: Path) -> None:
    (tmp_path / "test_cases.py").write_text(_CASES, encoding="utf-8")
    log = tmp_path / "progress.log"
    path = os.pathsep.join(p for p in (str(_REPO_ROOT), os.environ.get("PYTHONPATH")) if p)
    env = {**os.environ, "PYTHONPATH": path, "PYTHONUTF8": "1", PROGRESS_ENV: str(log)}
    # What a killed run's worker left behind must not reach this run's log.
    (tmp_path / "progress.gw7.log").write_text("[00:00:00 +    0.0s] stale breadcrumb\n", encoding="utf-8")

    subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "tests._progress_log",
         "-q", "-n", "2", str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, timeout=120, creationflags=NO_WINDOW,
    )
    lines = log.read_text(encoding="utf-8").splitlines()
    events = [line.split("] ", 1)[1] for line in lines if line.startswith("[")]

    for name in ("test_first", "test_second"):
        assert len([e for e in events if e.startswith("START") and name in e]) == 1, events
        done = [e for e in events if e.startswith("DONE") and name in e]
        assert len(done) == 1 and re.search(r" \[gw\d\]$", done[0]), events
    assert any(re.match(r"FAILED \(call\) .*test_second \[gw\d\]$", e) for e in events), events
    assert events.count("breadcrumb from the test process") == 1, events
    assert "stale breadcrumb" not in events, events
    assert not list(tmp_path.glob("progress.gw*.log")), "a worker's side file was not folded in"
    assert len([e for e in events if e.startswith("pytest session finished")]) == 1, events
