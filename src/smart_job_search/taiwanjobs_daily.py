"""更新臺中市與兩個園區的台灣就業通職缺，延續 SQLite 歷史。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4
from zipfile import BadZipFile, ZipFile
from zlib import compress, decompress

from smart_job_search.business_tax import SOURCE_URL, export_taichung, taichung_district
from smart_job_search.collector import CollectionError, _atomic_write, download
from smart_job_search.taiwanjobs import DEFAULT_ROSTER, collect_nantun, load_roster
from smart_job_search.taiwanjobs_company_match import enrich as match_local, enrich_nationwide
from smart_job_search.taiwanjobs_ctsp import collect as collect_ctsp
from smart_job_search.taiwanjobs_details import MATCHED as CONFIRMED_SITE, enrich as match_nantun_sites
from smart_job_search.taiwanjobs_taichung import DISTRICT_ZIP, collect_districts, summarize_districts
from smart_job_search.taiwanjobs_tax_id_match import (
    FAILED as PROFILE_FAILED, FETCHED, MATCHED_STATUSES, OUTPUT, employer_id, enrich as match_tax_id, fresh, write_json,
)
from smart_job_search.taiwanjobs_update import (
    FEEDS, dumps, feed_issues, now, posting_key, publish_transaction, reconcile, seed_feeds, seed_state,
)


CACHE_DIR = Path(".cache/taiwanjobs")
DAILY_FEEDS = {**FEEDS, "city": OUTPUT.name}
TAIPEI = timezone(timedelta(hours=8))
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS city_runs (run_id TEXT PRIMARY KEY, checked_at TEXT NOT NULL, summary TEXT NOT NULL, feed_metadata TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS city_current (posting_key TEXT PRIMARY KEY, body BLOB NOT NULL)",
    """CREATE TABLE IF NOT EXISTS city_events (
        run_id TEXT NOT NULL REFERENCES city_runs, posting_key TEXT NOT NULL, kind TEXT NOT NULL,
        body BLOB NOT NULL, PRIMARY KEY (run_id, posting_key)
    )""",
    "CREATE INDEX IF NOT EXISTS city_events_by_posting ON city_events(posting_key)",
)
UPDATE_ERRORS = (CollectionError, OSError, ValueError, KeyError, TypeError, csv.Error, HTTPException, BadZipFile, sqlite3.Error)


def monthly_tax(cache: Path, month: str, seed: Path | None = None) -> tuple[Path, Path, dict]:
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "BGMOPEN1.zip"
    local = cache / "taichung.csv"
    marker = cache / "tax-month.json"
    try:
        saved = json.loads(marker.read_bytes())
    except (FileNotFoundError, ValueError):
        saved = {}
    if isinstance(saved, dict) and saved.get("month") == month and archive.is_file() and local.is_file():
        return archive, local, {**saved, "cache_hit": True}

    # Build the local subset from the same monthly archive used by stages two and three.
    with TemporaryDirectory(prefix="tax-", dir=cache) as directory:
        pending = Path(directory) / archive.name
        if seed is None:
            pending.write_bytes(download(SOURCE_URL, timeout=180))
        else:
            copyfile(seed, pending)
        pending_local = Path(directory) / local.name
        with ZipFile(pending) as source:
            summary = export_taichung(source, pending_local)
        if not summary["taichung"]["taichung_rows"]:
            raise ValueError("全國稅籍 ZIP 未包含臺中市資料")
        saved = {
            "month": month, "source_date": summary["source_date"],
            "national_rows": summary["national"]["national_rows"],
            "taichung_rows": summary["taichung"]["taichung_rows"],
        }
        marker.unlink(missing_ok=True)
        pending.replace(archive)
        pending_local.replace(local)
        _atomic_write(marker, dumps(saved).encode("utf-8"))
    return archive, local, {**saved, "cache_hit": False}


def feed_metadata(feeds: dict) -> dict:
    return {
        name: {key: value for key, value in feed.items() if key not in {"jobs", "unidentified_records"}}
        for name, feed in feeds.items()
    }


def seed_employer_cache(path: Path, previous_jobs: list[dict]) -> None:
    if path.exists():
        return
    entries = {}
    timestamp = datetime.now(timezone.utc).timestamp()
    for city in previous_jobs:
        lookup = city.get("employer_tax_id_lookup", {})
        key = employer_id(city.get("source_record", {}).get("URL_QUERY", ""))
        if not key or key != lookup.get("employer_id"):
            continue
        result = {field: lookup[field] for field in ("status", "tax_id", "checked_at") if field in lookup}
        if "tax_id" in result:
            result["status"] = FETCHED
        if fresh(result, timestamp):
            entries[key] = result
    if entries:
        write_json(path, {"version": 1, "entries": entries})


def history_baseline(db: sqlite3.Connection, data_dir: Path) -> tuple[dict, dict, bool]:
    latest = db.execute("SELECT feed_metadata FROM city_runs ORDER BY rowid DESC LIMIT 1").fetchone()
    if latest:
        state = {key: json.loads(decompress(body)) for key, body in db.execute("SELECT posting_key, body FROM city_current")}
        return state, json.loads(latest[0]), False

    snapshots = seed_feeds(data_dir)
    city_path = data_dir / DAILY_FEEDS["city"]
    if city_path.exists():
        city = json.loads(city_path.read_bytes())
        if city.get("collection_complete") is not True or not isinstance(city.get("jobs"), list):
            raise ValueError("前次全市資料不完整，無法作為歷史基準")
        snapshots["city"] = city
    baseline = seed_state(snapshots, now())
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
        legacy = db.execute("SELECT state FROM runs WHERE accepted = 1 ORDER BY rowid DESC LIMIT 1").fetchone()
        if legacy:
            for key, old in json.loads(legacy[0]).items():
                if key not in baseline:
                    baseline[key] = old
                    continue
                entry = baseline[key]
                entry["lifecycle"]["first_seen_at"] = min(
                    entry["lifecycle"]["first_seen_at"], old["lifecycle"]["first_seen_at"]
                )
                if old["lifecycle"]["status"] == "active":
                    entry["lifecycle"]["last_confirmed_at"] = max(
                        entry["lifecycle"]["last_confirmed_at"], old["lifecycle"]["last_confirmed_at"]
                    )
    return baseline, feed_metadata(snapshots), True


def encoded(entry: dict) -> bytes:
    return compress(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def write_history(db: sqlite3.Connection, state: dict, previous: dict, events: dict, summary: dict, metadata: dict, first: bool) -> None:
    run_id, checked = summary["run_id"], summary["checked_at"]
    if first and previous:
        baseline_id = uuid4().hex
        db.execute("INSERT INTO city_runs VALUES (?, ?, ?, ?)", (baseline_id, checked, dumps({"status": "baseline"}), "{}"))
        db.executemany("INSERT INTO city_events VALUES (?, ?, ?, ?)",
                       ((baseline_id, key, "baseline", encoded(entry)) for key, entry in previous.items()))
    db.execute("INSERT INTO city_runs VALUES (?, ?, ?, ?)", (run_id, checked, dumps(summary), dumps(metadata)))
    db.executemany("INSERT INTO city_current VALUES (?, ?) ON CONFLICT(posting_key) DO UPDATE SET body=excluded.body",
                   ((key, encoded(entry)) for key, entry in state.items() if entry != previous.get(key) or first))
    db.executemany("INSERT INTO city_events VALUES (?, ?, ?, ?)",
                   ((run_id, key, kind, encoded(state[key])) for kind, keys in events.items()
                    if kind != "continued" for key in keys))


def collect_daily(roster: Path, prior: dict, tax_cache: Path, employer_cache: Path, month: str, seed: Path | None) -> tuple[dict, dict, list[str]]:
    results = collect_districts()
    city = summarize_districts(results)
    feeds = {"city": city}
    issues = feed_issues("臺中市", city, prior.get("city", {}))
    if len(results) != len(DISTRICT_ZIP) or {row[0]["zipno"] for row in results} != set(DISTRICT_ZIP.values()):
        issues.append("臺中市：查詢結果未涵蓋全部 29 區")
    if not city["jobs"]:
        issues.append("臺中市：未收到任何有效職缺")
    if issues:
        return feeds, {}, issues
    shared = {summary["district"]: (summary, rows) for summary, rows in results}
    with ThreadPoolExecutor(max_workers=2) as pool:
        def nantun_feed() -> dict:
            return match_nantun_sites(collect_nantun(roster, shared["南屯區"][1]), load_roster(roster))

        pending = {"ctsp": pool.submit(collect_ctsp, roster, shared), "nantun": pool.submit(nantun_feed)}
        for park, future in pending.items():
            try:
                feeds[park] = future.result()
                issues.extend(feed_issues(park, feeds[park], prior.get(park, {})))
            except UPDATE_ERRORS as error:
                issues.append(f"{park}：{error}")
    if issues:
        return feeds, {}, issues

    tax_info = {}
    try:
        national, local, tax_info = monthly_tax(tax_cache, month, seed)
        local_matches, _ = match_local(city, local)
        nationwide, _ = enrich_nationwide(local_matches, national)
        feeds["city"], third_pass = match_tax_id(nationwide, national, employer_cache)
    except UPDATE_ERRORS as error:
        return feeds, tax_info, [f"公司匹配：{error}"]
    if PROFILE_FAILED in third_pass["remaining_unmatched_reasons"]:
        count = third_pass["remaining_unmatched_reasons"][PROFILE_FAILED]["employer_count"]
        issues.append(f"統編查詢：{count} 個雇主頁面讀取失敗")
    return feeds, tax_info, issues


def city_counts(feeds: dict) -> dict:
    place_by_id = {}
    for park in FEEDS:
        for job in feeds.get(park, {}).get("jobs", []):
            place = job.get("detail_work_location") or ""
            if re.match(r"^\s*(?:[0-9]{3,6}\s*)?[\u4e00-\u9fff]{2,3}[縣市]", place):
                place_by_id[posting_key(job)] = place
    jobs = feeds.get("city", {}).get("jobs", [])
    in_city = [job for job in jobs if taichung_district(place_by_id.get(posting_key(job), job.get("work_location", ""))) is not None]
    matched = sum(job["company_match"]["status"] in MATCHED_STATUSES for job in in_city)
    return {
        "city_job_count": len(in_city), "city_source_job_count": len(jobs), "city_company_matched_jobs": matched,
        "city_company_match_rate": matched / len(in_city) if in_city else None,
        "parks": {
            park: {"jobs": len(feeds[park]["jobs"]), "confirmed": sum(
                job.get("factory_match_status") == CONFIRMED_SITE for job in feeds[park]["jobs"]
            )} for park in FEEDS if park in feeds
        },
    }


def update(data_dir: Path, roster: Path, cache_dir: Path, month: str, seed: Path | None = None) -> dict:
    started = monotonic()
    data_dir.mkdir(parents=True, exist_ok=True)
    database = data_dir / "taiwanjobs_history.sqlite3"
    with closing(sqlite3.connect(database, timeout=1)) as db:
        db.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            db.execute(statement)
        previous, prior, first = history_baseline(db, data_dir)
        feeds, tax_info, issues = {}, {}, []
        try:
            employer_cache = cache_dir / "employers.json"
            if not employer_cache.exists():
                city_path = data_dir / DAILY_FEEDS["city"]
                if city_path.is_file():
                    current = json.loads(city_path.read_bytes())
                    seed_employer_cache(employer_cache, current["jobs"])
            feeds, tax_info, issues = collect_daily(roster, prior, cache_dir / "tax", employer_cache, month, seed)
            if not issues:
                checked = now()
                state, events = reconcile(previous, feeds, checked)
                for feed in feeds.values():
                    for job in feed["jobs"]:
                        job["lifecycle"] = state[posting_key(job)]["lifecycle"]
                summary = {
                    "run_id": uuid4().hex, "checked_at": checked, "status": "updated", "issues": [],
                    **city_counts(feeds), "changes": {kind: len(keys) for kind, keys in events.items()},
                    "districts": feeds["city"]["districts"], "tax_cache": tax_info,
                    "employer_cache_hits": feeds["city"]["tax_id_match_summary"]["cache_hits"],
                    "employer_profiles_requested": feeds["city"]["tax_id_match_summary"]["employer_profiles_requested"],
                    "elapsed_seconds": round(monotonic() - started, 2),
                }
                write_history(db, state, previous, events, summary, feed_metadata(feeds), first)
                with publish_transaction(data_dir, feeds, DAILY_FEEDS):
                    db.commit()
                return summary
        except UPDATE_ERRORS as error:
            issues.append(str(error))
        db.rollback()
    return {
        "status": "kept_previous", "checked_at": now(), "changes": None, "issues": issues,
        "districts": feeds.get("city", {}).get("districts", []), "tax_cache": tax_info,
        "elapsed_seconds": round(monotonic() - started, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_ROSTER.parent)
    parser.add_argument("--cache-dir", type=Path, default=CACHE_DIR)
    parser.add_argument("--tax-month", default=datetime.now(TAIPEI).strftime("%Y-%m"))
    parser.add_argument("--tax-seed", type=Path, help="首次建快取時使用的本機全國稅籍 ZIP")
    args = parser.parse_args()
    try:
        datetime.strptime(args.tax_month, "%Y-%m")
        report = update(args.data_dir, args.roster, args.cache_dir, args.tax_month, args.tax_seed)
    except UPDATE_ERRORS as error:
        report = {"status": "kept_previous", "changes": None, "issues": [str(error)]}
    print(dumps(report))
    return 0 if report["status"] == "updated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
