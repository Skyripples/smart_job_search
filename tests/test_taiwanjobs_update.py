import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from smart_job_search import taiwanjobs_update as updater


def job(ident, title="測試職缺"):
    return {"hire_id": str(ident), "job_title": title, "source_record": {"TRANDATE": "20261217"}}


def feed(*jobs):
    return {"collected_at": "2026-12-12T12:00:00+00:00", "received_count": 10, "jobs": list(jobs)}


class TaiwanJobsUpdateTests(unittest.TestCase):
    def test_composite_identity_and_lifecycle(self):
        old = {"ctsp": feed(job(1), job(2), job(3)), "nantun": feed(job(1))}
        previous = updater.seed_state(old, "2026-12-12T12:00:00+00:00")
        fresh = {"ctsp": feed(job(1), job(2, "新職稱"), job(4)), "nantun": feed(job(1))}
        checked = "2026-12-17T01:00:00+00:00"
        state, changes = updater.reconcile(previous, fresh, checked)
        self.assertEqual(changes, {
            "added": ["taiwanjobs:4"], "changed": ["taiwanjobs:2"], "continued": ["taiwanjobs:1"],
            "suspected_removed": ["taiwanjobs:3"],
        })
        stable = state["taiwanjobs:1"]["lifecycle"]
        self.assertEqual(stable["first_seen_at"], old["ctsp"]["collected_at"])
        self.assertEqual(stable["data_updated_at"], stable["first_seen_at"])
        self.assertEqual(stable["last_confirmed_at"], checked)
        self.assertEqual(state["taiwanjobs:3"]["lifecycle"]["last_confirmed_at"], stable["first_seen_at"])
        returned, events = updater.reconcile(state, old, "2026-12-18T01:00:00+00:00")
        self.assertIn("taiwanjobs:3", events["changed"])
        self.assertIsNone(returned["taiwanjobs:3"]["lifecycle"]["suspected_removed_at"])

    def test_failed_feed_preserves_previous_files_and_history(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for park, filename in updater.FEEDS.items():
                (root / filename).write_text(json.dumps(feed(job(1 if park == "ctsp" else 2))), encoding="utf-8")
            before = {name: (root / name).read_bytes() for name in updater.FEEDS.values()}
            with patch.object(updater, "collect_feeds", return_value=({"ctsp": feed()}, ["nantun：來源維護"])):
                report = updater.update(root, root / "roster.csv")
            self.assertEqual(report["status"], "kept_previous")
            self.assertIsNone(report["changes"])
            self.assertEqual(report["active_count"], 2)
            self.assertEqual({name: (root / name).read_bytes() for name in before}, before)
            with closing(sqlite3.connect(root / "taiwanjobs_history.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT accepted FROM runs ORDER BY rowid").fetchall(), [(1,), (0,)])

    def test_incomplete_feed_cannot_be_used_to_mark_removal(self):
        previous = {"received_count": 80}
        for report in (
            {"received_count": 0, "jobs": []},
            {"received_count": 1000, "limit_reached": True, "jobs": []},
            {"received_count": 30, "records_without_hire_id": 1, "jobs": []},
            {"received_count": 30, "detail_read_failures": [{"hire_id": "7"}], "jobs": []},
        ):
            self.assertTrue(updater.feed_issues("nantun", report, previous))


if __name__ == "__main__":
    unittest.main()
