"""App audit 2026-12-19: regression tests for the injury-path fixes.

Covered:
* review_injuries: a starting QB listed OUT produces a CRITICAL flag
  and the full starter suggestion (the Part-1 headline behaviour --
  it worked, and must keep working).
* injuries.qb_change_review: the batch-1 QB-change signal, wired
  into weekly_run by this audit after sitting callerless since
  batch 1. Fires on a depth-chart QB1 change, stays silent on no
  change, and never double-counts a QB the injury report already
  flags OUT/DOUBTFUL.
* data.load_qb_depth_comparison: snapshot selection (latest vs the
  most recent snapshot >=5 days older) over a synthetic depth file.
"""
from __future__ import annotations

import unittest
from unittest import mock

import pandas as pd

from nflpicks import data, injuries


def _injury_row(team, player, pos, status, gsis="00-0000001"):
    return {"team": team, "full_name": player, "position": pos,
            "report_status": status, "practice_status": "", "gsis_id": gsis}


def _depth_row(team, player, rank, gsis="00-0000001"):
    return {"team": team, "player_name": player, "pos_rank": rank, "gsis_id": gsis}


class TestStarterQBOut(unittest.TestCase):
    def test_starting_qb_out_flags_critical_and_full_value(self):
        inj = pd.DataFrame([_injury_row("AAA", "Starter Qb", "QB", "Out")])
        depth = pd.DataFrame([_depth_row("AAA", "Starter Qb", 1)])
        rev = injuries.review_injuries(inj, 13, depth, None)
        self.assertIn("AAA", rev["flags"])
        self.assertTrue(any("CRITICAL" in f for f in rev["flags"]["AAA"]))
        self.assertEqual(rev["suggested"].get("AAA"), -5.0)
        qb_rows = [d for d in rev["detail"] if d[2] == "QB"]
        self.assertEqual(len(qb_rows), 1)
        self.assertEqual(qb_rows[0][4], "Starter")

    def test_backup_qb_out_is_not_critical(self):
        inj = pd.DataFrame([_injury_row("AAA", "Backup Qb", "QB", "Out", gsis="00-0000002")])
        depth = pd.DataFrame([_depth_row("AAA", "Backup Qb", 2, gsis="00-0000002")])
        rev = injuries.review_injuries(inj, 13, depth, None)
        self.assertFalse(any("CRITICAL" in f for f in rev["flags"].get("AAA", [])))


class TestQBChangeReview(unittest.TestCase):
    def test_fires_on_qb1_change(self):
        comp = {"AAA": {"previous_qb": "Old Qb", "current_qb": "New Qb"}}
        out = injuries.qb_change_review(comp, [])
        self.assertEqual(len(out["detail"]), 1)
        self.assertEqual(out["suggested"], {"AAA": -1.5})
        team, player, pos, status, depth_status, impact, note = out["detail"][0]
        self.assertEqual((team, player, pos), ("AAA", "New Qb", "QB"))
        self.assertEqual(impact, -1.5)

    def test_silent_when_unchanged_or_missing(self):
        comp = {"AAA": {"previous_qb": "Same Qb", "current_qb": "Same Qb"},
                "BBB": {"previous_qb": None, "current_qb": "New Qb"},
                "CCC": {"previous_qb": "Old Qb", "current_qb": None}}
        out = injuries.qb_change_review(comp, [])
        self.assertEqual(out["detail"], [])
        self.assertEqual(out["suggested"], {})

    def test_skips_when_injury_report_already_flags_old_qb(self):
        detail = [("AAA", "Old Qb", "QB", "OUT", "Starter", -5.0, "REVIEW -- critical position")]
        comp = {"AAA": {"previous_qb": "Old Qb", "current_qb": "New Qb"}}
        out = injuries.qb_change_review(comp, detail)
        self.assertEqual(out["detail"], [])


class TestQBDepthComparison(unittest.TestCase):
    def _frame(self):
        rows = []
        # Snapshot 8 days before the latest: AAA starts Old Qb.
        for team, name, rank in (("AAA", "Old Qb", 1), ("AAA", "Backup Qb", 2),
                                 ("BBB", "Steady Qb", 1)):
            rows.append({"dt": "2026-12-11T17:00:00Z", "team": team,
                         "player_name": name, "pos_abb": "QB", "pos_rank": rank,
                         "gsis_id": f"g-{name}"})
        # A snapshot only 2 days before the latest must NOT be the
        # "previous" one (inside the 5-day window).
        rows.append({"dt": "2026-12-17T17:00:00Z", "team": "AAA",
                     "player_name": "Old Qb", "pos_abb": "QB", "pos_rank": 1,
                     "gsis_id": "g-Old Qb"})
        # Latest snapshot: AAA has changed to New Qb; BBB unchanged.
        for team, name, rank in (("AAA", "New Qb", 1), ("AAA", "Old Qb", 2),
                                 ("BBB", "Steady Qb", 1)):
            rows.append({"dt": "2026-12-19T17:00:00Z", "team": team,
                         "player_name": name, "pos_abb": "QB", "pos_rank": rank,
                         "gsis_id": f"g-{name}"})
        return pd.DataFrame(rows)

    def test_compares_latest_vs_five_plus_days_older(self):
        with mock.patch.object(data, "_fetch_csv", return_value=self._frame()):
            comp = data.load_qb_depth_comparison(2026)
        self.assertEqual(comp["AAA"], {"previous_qb": "Old Qb", "current_qb": "New Qb"})
        self.assertEqual(comp["BBB"], {"previous_qb": "Steady Qb", "current_qb": "Steady Qb"})

    def test_single_snapshot_returns_empty(self):
        frame = self._frame()
        frame = frame[frame["dt"] == "2026-12-19T17:00:00Z"]
        with mock.patch.object(data, "_fetch_csv", return_value=frame):
            self.assertEqual(data.load_qb_depth_comparison(2026), {})


if __name__ == "__main__":
    unittest.main()
