"""Tests for the 2026-12-19 fixes (Dec 19 audit items 2.2 + 2.4,
approved by Jakob 2026-12-19). Run from nfl-picks-app/:
    python -m unittest discover -s tests -v
No network, no Streamlit needed.

Covers:
* pool_lines.import_pool_snapshots -- import correctness,
  idempotency, completed-weeks-only gating, and pick-logic
  isolation (imported snapshots can never drive a pick:
  pool_line_overrides stays empty and predict_week output is
  byte-identical with and without the import).
* weekly_run._import_pool_line_snapshots /
  weekly_run._run_staleness_report -- the diagnostics wiring and
  the below-gate not_enough_data behaviour.
* STALENESS_LIVE stays False and is not read by any pick path.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

import weekly_run
from nflpicks import config, data, db, model, pool_lines


def _games_frame():
    """Synthetic schedule: week 1 complete (2 games), week 2 half
    final (incomplete), week 3 complete (1 game)."""
    rows = [
        # season, week, home, away, result (home margin)
        (2026, 1, "KC", "DEN", 10.0),
        (2026, 1, "BUF", "MIA", -4.0),
        (2026, 2, "KC", "BUF", 3.0),
        (2026, 2, "DEN", "MIA", None),   # not played -> week 2 incomplete
        (2026, 3, "KC", "MIA", 7.0),
    ]
    return pd.DataFrame(
        [{"season": s, "week": w, "home_team": h, "away_team": a,
          "result": r,
          "home_score": (21.0 + r) if r is not None else None,
          "away_score": 21.0 if r is not None else None}
         for s, w, h, a, r in rows])


CSV_TEXT = """season,week,away_team,home_team,pool_spread,pool_total,note,convention
2026,1,DEN,KC,-3.5,,test,sportsbook
2026,1,MIA,BUF,2.5,,test,sportsbook
2026,2,BUF,KC,-6.5,,test,sportsbook
2026,2,MIA,DEN,3,,test,sportsbook
2026,3,MIA,KC,-7,,test,sportsbook
2026,3,NYG,SEA,-3,,not in schedule,sportsbook
"""


def _write_csv(tmpdir):
    path = os.path.join(tmpdir, "pool.csv")
    with open(path, "w") as f:
        f.write(CSV_TEXT)
    return path


def _pool_snapshot_rows(db_path):
    with db.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT season, week, home_team, away_team, line FROM line_snapshots "
            "WHERE source='pool' ORDER BY week, home_team").fetchall()
    return [(r["season"], r["week"], r["home_team"], r["away_team"], r["line"])
            for r in rows]


class TestPoolSnapshotImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "t.db")
        db.init_db(self.db_path)
        self.csv_path = _write_csv(self.tmp)
        self.games = _games_frame()

    def test_import_correctness_and_completed_weeks_only(self):
        res = pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=self.games, csv_path=self.csv_path)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["imported"], 3)
        self.assertEqual(res["already_present"], 0)
        # Both week-2 rows skipped: week 2 is not complete even
        # though one of its games is final.
        self.assertEqual(res["skipped_incomplete_week"], 2)
        # NYG@SEA is in a completed week but not in the schedule.
        self.assertEqual(res["skipped_no_final_game"], 1)
        self.assertEqual(res["weeks_imported"], [(2026, 1), (2026, 3)])
        rows = _pool_snapshot_rows(self.db_path)
        # Sportsbook -3.5 (KC home favorite) stored nflverse +3.5;
        # sportsbook +2.5 at BUF stored nflverse -2.5.
        self.assertEqual(rows, [
            (2026, 1, "BUF", "MIA", -2.5),
            (2026, 1, "KC", "DEN", 3.5),
            (2026, 3, "KC", "MIA", 7.0),
        ])

    def test_import_idempotent(self):
        pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=self.games, csv_path=self.csv_path)
        before = _pool_snapshot_rows(self.db_path)
        res2 = pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=self.games, csv_path=self.csv_path)
        after = _pool_snapshot_rows(self.db_path)
        self.assertEqual(before, after)
        self.assertEqual(res2["imported"], 0)
        self.assertEqual(res2["already_present"], 3)

    def test_import_empty_and_no_schedule_states(self):
        res = pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=self.games,
            csv_path=os.path.join(self.tmp, "missing.csv"))
        self.assertEqual(res["status"], "empty")
        self.assertEqual(res["imported"], 0)
        res = pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=None, csv_path=self.csv_path)
        self.assertEqual(res["status"], "no_schedule")
        self.assertEqual(_pool_snapshot_rows(self.db_path), [])

    def test_import_never_touches_overrides_and_predictions_identical(self):
        # Predictions for a future week, driven by overrides only.
        upcoming = pd.DataFrame([
            {"week": 4, "home_team": "KC", "away_team": "DEN",
             "spread_line": 3.0, "total_line": 45.0, "home_rest": 7,
             "away_rest": 7, "div_game": "0", "location": "Home",
             "gameday": "2026-09-27", "roof": "outdoors"},
            {"week": 4, "home_team": "BUF", "away_team": "MIA",
             "spread_line": -2.5, "total_line": 44.0, "home_rest": 7,
             "away_rest": 7, "div_game": "0", "location": "Home",
             "gameday": "2026-09-27", "roof": "outdoors"},
        ])
        ratings = {"KC": 5.0, "DEN": -5.0, "BUF": 3.0, "MIA": -3.0}
        gp = {t: 3 for t in ratings}

        def _predict():
            overrides = db.get_pool_line_overrides(2026, 4, db_path=self.db_path)
            preds = model.predict_week(upcoming, ratings, gp, 2.0,
                                       pool_lines=overrides,
                                       fetch_weather=False)
            return json.dumps([p.__dict__ for p in preds],
                              default=str, sort_keys=True)

        before = _predict()
        pool_lines.import_pool_snapshots(
            db_path=self.db_path, games=self.games, csv_path=self.csv_path)
        after = _predict()
        self.assertEqual(before, after)
        # The override table -- the only pool-line input the pick
        # path reads -- is untouched by the import, for every week.
        for wk in (1, 2, 3, 4):
            self.assertEqual(
                db.get_pool_line_overrides(2026, wk, db_path=self.db_path), {})
        with db.connect(self.db_path) as conn:
            n = conn.execute("SELECT COUNT(*) AS n FROM pool_line_overrides").fetchone()["n"]
        self.assertEqual(n, 0)


class TestWeeklyRunWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "t.db")
        db.init_db(self.db_path)
        self.csv_path = _write_csv(self.tmp)
        self.games = _games_frame()
        data.reset_diagnostics()

    def _diag(self, step):
        return [d for d in data.DIAGNOSTICS if d["step"] == step]

    def test_import_helper_records_diagnostic_and_imports(self):
        res = weekly_run._import_pool_line_snapshots(
            self.games, db_path=self.db_path, csv_path=self.csv_path)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(_pool_snapshot_rows(self.db_path)), 3)
        diags = self._diag("Pool line snapshot import")
        self.assertEqual(len(diags), 1)
        self.assertTrue(diags[0]["ok"])
        self.assertIn("completed weeks: 2026 wk1, 2026 wk3", diags[0]["detail"])

    def test_import_helper_empty_csv_is_not_a_failure(self):
        res = weekly_run._import_pool_line_snapshots(
            self.games, db_path=self.db_path,
            csv_path=os.path.join(self.tmp, "missing.csv"))
        self.assertEqual(res["status"], "empty")
        diags = self._diag("Pool line snapshot import")
        self.assertEqual(len(diags), 1)
        self.assertTrue(diags[0]["ok"])

    def _seed_pairs(self, n=3):
        played_rows = []
        for i in range(n):
            home, away = f"H{i}", f"A{i}"
            db.save_line_snapshot(2026, 1, home, away, "pool", 3.0,
                                  db_path=self.db_path)
            db.save_line_snapshot(2026, 1, home, away, "closing", 4.5,
                                  db_path=self.db_path)
            played_rows.append({"season": 2026, "week": 1,
                                "home_team": home, "away_team": away,
                                "result": 7.0, "home_score": 28.0,
                                "away_score": 21.0})
        return pd.DataFrame(played_rows)

    def test_staleness_report_below_gate(self):
        played = self._seed_pairs(3)
        report = weekly_run._run_staleness_report(played, db_path=self.db_path)
        self.assertEqual(report["status"], "not_enough_data")
        self.assertEqual(report["n_completed_pairs"], 3)
        self.assertEqual(report["n_snapshot_pairs"], 3)
        # Below the gate the report grades NOTHING.
        self.assertNotIn("follow", report)
        diags = self._diag("Pool-line staleness report")
        self.assertEqual(len(diags), 1)
        self.assertTrue(diags[0]["ok"])
        self.assertIn("status=not_enough_data", diags[0]["detail"])
        self.assertIn("97 short", diags[0]["detail"])

    def test_staleness_report_ready_at_gate(self):
        played = self._seed_pairs(3)
        report = weekly_run._run_staleness_report(
            played, db_path=self.db_path, threshold=3)
        self.assertEqual(report["status"], "ready")
        self.assertIn("follow", report)
        diags = self._diag("Pool-line staleness report")
        self.assertTrue(diags[0]["ok"])
        self.assertIn("status=ready", diags[0]["detail"])


class TestStalenessFlagIsolation(unittest.TestCase):
    def test_staleness_live_false_and_unread_by_pick_paths(self):
        self.assertFalse(config.STALENESS_LIVE)
        app_dir = Path(__file__).resolve().parent.parent
        model_src = (app_dir / "nflpicks" / "model.py").read_text()
        weekly_src = (app_dir / "weekly_run.py").read_text()
        # The pick engine never references the flag or the module.
        self.assertNotIn("STALENESS_LIVE", model_src)
        self.assertNotIn("staleness", model_src)
        # weekly_run wires the descriptive report but never reads
        # the flag itself (prose mentions are fine; a config read
        # is not).
        self.assertNotIn("config.STALENESS_LIVE", weekly_src)
        self.assertNotIn("getattr(config, \"STALENESS_LIVE\"", weekly_src)
        self.assertNotIn("getattr(config, 'STALENESS_LIVE'", weekly_src)


if __name__ == "__main__":
    unittest.main()
