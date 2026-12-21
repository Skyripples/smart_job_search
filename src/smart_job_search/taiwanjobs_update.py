"""Update both TaiwanJobs park feeds and record posting changes."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from smart_job_search.collector import CollectionError, _atomic_write
from smart_job_search.taiwanjobs import DEFAULT_ROSTER, collect_nantun, hire_id, load_roster
from smart_job_search.taiwanjobs_ctsp import OUTPUT as CTSP_OUTPUT, collect as collect_ctsp
from smart_job_search.taiwanjobs_details import ENRICHED_OUTPUT, FAILED, enrich

FEEDS = {"ctsp": CTSP_OUTPUT.name, "nantun": ENRICHED_OUTPUT.name}
CHANGE_TYPES = ("added", "changed", "continued", "suspected_removed")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def nantun_feed(roster_path: Path) -> dict:
    report = collect_nantun(roster_path)
    return enrich(report, load_roster(roster_path)) if report["collection_complete"] else report


def posting_key(job: dict) -> str:
    ident = str(job.get("hire_id") or hire_id(job["job_url"]))
    if not ident.isdecimal():
        raise ValueError("職缺缺少有效 ID")
    return f"taiwanjobs:{ident}"


def observations(feeds: dict[str, dict]) -> dict[str, dict]:
    observed = {}
    for park, feed in feeds.items():
        for job in feed["jobs"]:
            key = posting_key(job)
            parks = observed.setdefault(key, {"parks": {}})["parks"]
            if park in parks:
                raise ValueError(f"{park} 有重複職缺 ID：{key}")
            record = {field: value for field, value in job.items() if field not in ("lifecycle", "query_districts")}
            if "employer_tax_id_lookup" in record:
                record["employer_tax_id_lookup"] = {
                    field: value for field, value in record["employer_tax_id_lookup"].items() if field != "checked_at"
                }
            parks[park] = record
    return observed


def seed_state(feeds: dict[str, dict], checked_at: str) -> dict:
    state = observations(feeds)
    for entry in state.values():
        snapshots = [feeds[park] for park in entry["parks"]]
        first = min(feed.get("collected_at") or checked_at for feed in snapshots)
        last = max(feed.get("detail_verified_at") or feed.get("collected_at") or checked_at for feed in snapshots)
        entry["lifecycle"] = {
            "first_seen_at": first, "last_confirmed_at": last, "data_updated_at": last,
            "status": "active", "suspected_removed_at": None,
        }
    return state


def reconcile(previous: dict, feeds: dict, checked_at: str) -> tuple[dict, dict]:
    current = observations(feeds)
    events = {kind: [] for kind in CHANGE_TYPES}
    for key, entry in current.items():
        old = previous.get(key)
        prior = old["lifecycle"] if old else None
        if not old:
            kind = "added"
        elif old["parks"] != entry["parks"] or prior["status"] != "active":
            kind = "changed"
        else:
            kind = "continued"
        entry["lifecycle"] = {
            "first_seen_at": prior["first_seen_at"] if prior else checked_at,
            "last_confirmed_at": checked_at,
            "data_updated_at": prior["data_updated_at"] if kind == "continued" else checked_at,
            "status": "active",
            "suspected_removed_at": None,
        }
        events[kind].append(key)
    for key in previous.keys() - current.keys():
        old = previous[key]
        lifecycle = old["lifecycle"]
        if lifecycle["status"] == "active":
            lifecycle = {**lifecycle, "status": "suspected_removed", "suspected_removed_at": checked_at}
            events["suspected_removed"].append(key)
        current[key] = {**old, "lifecycle": lifecycle}
    return current, {kind: sorted(ids) for kind, ids in events.items()}


def feed_issues(park: str, report: dict, previous: dict) -> list[str]:
    issues = []
    previous_districts = {item.get("zipno"): item for item in (previous.get("districts") or [previous])}
    for district in report.get("districts") or [report]:
        label = f"{park} {district.get('district', '')}".strip()
        if district.get("received_count") is None:
            issues.append(f"{label}：{district.get('error', '未取得來源資料')}")
        elif district.get("limit_reached"):
            issues.append(f"{label}：觸及來源筆數上限")
        elif district["received_count"] == 0 and previous_districts.get(district.get("zipno"), {}).get("received_count"):
            issues.append(f"{label}：本次來源回傳空列表，仍待確認")
    if report.get("records_without_hire_id"):
        issues.append(f"{park}：有職缺缺少有效 ID")
    if report.get("detail_read_failures") or any(job.get("factory_match_status") == FAILED for job in report["jobs"]):
        issues.append(f"{park}：職缺詳情驗證不完整")
    if report.get("collection_complete") is False and not issues:
        issues.append(f"{park}：蒐集結果不完整")
    return issues


def collect_feeds(roster_path: Path, previous: dict) -> tuple[dict, list[str]]:
    feeds = {}
    issues = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = {"ctsp": pool.submit(collect_ctsp, roster_path), "nantun": pool.submit(nantun_feed, roster_path)}
        for park, future in pending.items():
            try:
                report = future.result()
                feeds[park] = report
                issues.extend(feed_issues(park, report, previous.get(park, {})))
            except (OSError, CollectionError, ValueError, csv.Error) as error:
                issues.append(f"{park}：{error}")
    return feeds, issues


def seed_feeds(data_dir: Path) -> dict:
    feeds = {}
    for park, filename in FEEDS.items():
        path = data_dir / filename
        if path.exists():
            report = json.loads(path.read_text(encoding="utf-8-sig"))
            if report.get("collection_complete") is False or not isinstance(report.get("jobs"), list):
                raise ValueError(f"前次資料不完整，無法建立比對基準：{path}")
            feeds[park] = report
    return feeds


@contextmanager
def publish_transaction(data_dir: Path, feeds: dict, files: dict[str, str]):
    payloads = {data_dir / filename: dumps(feeds[park]).encode("utf-8") for park, filename in files.items()}
    originals = {}
    for path in payloads:
        try:
            originals[path] = path.read_bytes()
        except FileNotFoundError:
            originals[path] = None
    written = []
    try:
        for path, payload in payloads.items():
            _atomic_write(path, payload)
            written.append(path)
        yield
    except BaseException:
        for path in reversed(written):
            if originals[path] is None:
                path.unlink()
            else:
                _atomic_write(path, originals[path])
        raise


def publish_feeds(data_dir: Path, feeds: dict) -> None:
    with publish_transaction(data_dir, feeds, FEEDS):
        pass


def update(data_dir: Path, roster_path: Path) -> dict:
    data_dir.mkdir(parents=True, exist_ok=True)
    database = data_dir / "taiwanjobs_history.sqlite3"
    with closing(sqlite3.connect(database, timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY, checked_at TEXT NOT NULL, accepted INTEGER NOT NULL,
            summary TEXT NOT NULL, state TEXT, snapshots TEXT NOT NULL
        )""")
        # Serialize collection and publishing so older runs cannot overtake newer runs.
        db.execute("BEGIN IMMEDIATE")
        last = db.execute("SELECT state, snapshots FROM runs WHERE accepted = 1 ORDER BY rowid DESC LIMIT 1").fetchone()
        if last:
            previous, previous_feeds = map(json.loads, last)
        else:
            previous_feeds = seed_feeds(data_dir)
            baseline_time = now()
            previous = seed_state(previous_feeds, baseline_time)
            db.execute("INSERT INTO runs VALUES (?, ?, 1, ?, ?, ?)",
                       ("baseline", baseline_time, dumps({"status": "baseline"}), dumps(previous), dumps(previous_feeds)))

        feeds, issues = collect_feeds(roster_path, previous_feeds)
        finished = now()
        run_id = uuid4().hex
        state = events = None
        if not issues:
            try:
                state, events = reconcile(previous, feeds, finished)
            except ValueError as error:
                issues.append(str(error))
        if state is not None:
            for feed in feeds.values():
                for job in feed["jobs"]:
                    job["lifecycle"] = state[posting_key(job)]["lifecycle"]
            try:
                publish_feeds(data_dir, feeds)
            except OSError as error:
                issues.append(f"更新現行 JSON 失敗：{error}")
                state = events = None
        active_state = state if state is not None else previous
        summary = {
            "run_id": run_id, "checked_at": finished, "status": "kept_previous" if issues else "updated",
            "changes": {kind: len(ids) for kind, ids in events.items()} if events is not None else None,
            "change_ids": events, "issues": issues,
            "parks": {park: {field: value for field, value in report.items() if field != "jobs"}
                      for park, report in feeds.items()},
            "active_count": sum(entry["lifecycle"]["status"] == "active" for entry in active_state.values()),
            "suspected_removed_total": sum(entry["lifecycle"]["status"] == "suspected_removed"
                                           for entry in active_state.values()),
        }
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                   (run_id, finished, int(not issues), dumps(summary), dumps(state) if state is not None else None, dumps(feeds)))
    return {**summary, "history": str(database.resolve())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_ROSTER.parent)
    args = parser.parse_args()
    try:
        summary = update(args.data_dir, args.roster)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        parser.exit(1, f"更新失敗：{error}\n")
    print(dumps(summary))
    return 0 if summary["status"] == "updated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
