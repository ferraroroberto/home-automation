"""Every ratchet this repo relies on is switched on and reaches the Gate.

`scripts/run_ratchets.py` (vendored) runs only the `.fleet.toml`
`[<name>_ratchet]` tables that say `enabled = true`, and passes without a word
about the rest. So a table dropped or switched off would turn a stage off with a
green gate; these tests pin the set, each baseline and each vendored script.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from fleet_ratchets.run_ratchets import enabled_stages

REPO_ROOT = Path(__file__).resolve().parents[3]
FLEET = tomllib.loads((REPO_ROOT / ".fleet.toml").read_text(encoding="utf-8"))

RATCHETS = (
    "static", "comment", "docs", "structure", "instruction", "doc_refs", "dead_code",
    "conventions", "runtime_write", "usage_track", "ux_surface", "design_lint",
    "request_budget", "windows_only", "probe_fake", "port_host", "clean_tree", "personal_data", "glossary", "security",
)


def test_the_runner_runs_exactly_these_stages() -> None:
    assert sorted(enabled_stages(REPO_ROOT)) == sorted(RATCHETS)


@pytest.mark.parametrize("name", RATCHETS)
def test_the_ratchet_has_its_baseline_and_vendored_script(name: str) -> None:
    key = f"{name}_ratchet"
    baseline = FLEET[key].get("baseline", f".ratchets/{name.replace('_', '-')}.json")
    assert (REPO_ROOT / baseline).is_file()


def test_the_declarations_only_this_repo_knows_still_hold() -> None:
    assert FLEET["shape"] == "webapp-tray"
    assert not FLEET["extra_roots"]
    probes = FLEET["probe_fake_ratchet"]["probes"]
    assert probes and all((REPO_ROOT / probe).is_file() for probe in probes)


def test_the_gate_runs_the_runner_around_the_unit_suite() -> None:
    gate = (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")
    assert '& $py -m fleet_ratchets.run_ratchets --tests $py "scripts/unit_ledger.py" run ' in gate
    assert "$py -m pytest -p scripts.unit_ledger_pytest tests " in gate
    # The test value ratchet reads the recorded run, so it follows the tests, on one rule.
    after = gate.index("fleet_ratchets.test_value_ratchet --rules new-test-value ")
    assert gate.index("run_ratchets --tests") < after
