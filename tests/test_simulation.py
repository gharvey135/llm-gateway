"""Runs the full 1,000-request replay and checks the properties the README claims."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sim"))

import simulate  # noqa: E402


def test_simulation_invariants(tmp_path, capsys):
    out = tmp_path / "results.json"
    assert simulate.main(["--json", str(out)]) == 0
    res = json.loads(out.read_text())
    avail = res["availability"]
    outage = avail["A: primary hard outage"]
    assert outage["ok"] / outage["n"] > 0.8 and outage["direct_ok"] == 0
    for team, b in res["budget"].items():
        assert b["wrong_rejections"] == 0 and b["wrong_admissions"] == 0 and b["wrong_soft_warnings"] == 0, team
    assert res["budget"]["growth"]["rejected"] > 0  # the hard limit was actually exercised
    assert res["summary"]["cache_hit_rate_eligible"] > 0.5
    assert res["summary"]["requests"] == 1000
    assert "Availability" in capsys.readouterr().out
