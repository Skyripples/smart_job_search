"""Verify Nantun park sites from TaiwanJobs posting detail pages."""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from smart_job_search.collector import CollectionError, _atomic_write, download
from smart_job_search.taiwanjobs import DEFAULT_OUTPUT, DEFAULT_ROSTER, NANTUN, UNCONFIRMED, address_key, compact, company_key, load_roster

ENRICHED_OUTPUT = Path("data/processed/taiwanjobs_nantun_matches_enriched.json")
MATCHED = "已匹配名冊廠址"
UNMATCHED = "未匹配名冊廠址"
FAILED = "頁面讀取失敗"
STATUSES = (MATCHED, UNMATCHED, UNCONFIRMED, FAILED)
LOCATION_FIELD = re.compile(r"<dt\b[^>]*>\s*工作地點\s*</dt>\s*<dd\b[^>]*>(.*?)</dd>", re.I | re.S)
COMPLETE_ADDRESS = re.compile(
    r"[\u4e00-\u9fff]{2,3}[縣市][\u4e00-\u9fff]{1,4}[區鄉鎮市]"
    r"[^、，,]+(?:路|街|巷|弄|村|里|鄰)\d+(?:(?:-|之)\d+)?號"
)


def extract_work_location(html: str) -> str:
    match = LOCATION_FIELD.search(html)
    if not match:
        if re.search(r'"@type"\s*:\s*"JobPosting"', html):
            return ""
        raise ValueError("回應未包含可辨識的職缺詳情")
    # Map links in the field are controls, not part of the address text.
    field = re.sub(r"<a\b[^>]*>.*?</a>", "", match[1], flags=re.I | re.S)
    field = re.sub(r"<br\b[^>]*>", "\n", field, flags=re.I)
    return unescape(re.sub(r"<[^>]+>", "", field)).strip()


def find_site(location: str, candidates: list[dict[str, str]]) -> tuple[str, tuple[str, str, str] | None]:
    key = address_key(location)
    indexed = [
        (address_key(row["園區廠址"]), (row["公司名稱"], row["期別"], row["園區廠址"]))
        for row in candidates
    ]
    sites = {site for address, site in indexed if key and address == key}
    if not sites and key.endswith("號1樓"):
        # An explicit ground floor can confirm a unique roster site listed by door number.
        door = key.removesuffix("1樓")
        same_door = {site for address, site in indexed if address.startswith(door)}
        if len(same_door) == 1:
            sites = {site for address, site in indexed if address == door}
    if len(sites) == 1:
        return MATCHED, next(iter(sites))
    if sites or not COMPLETE_ADDRESS.search(compact(location)):
        return UNCONFIRMED, None
    return UNMATCHED, None


def verify_job(job: dict, roster: dict[str, list[dict[str, str]]], park: str = NANTUN) -> dict:
    url = job["job_url"]
    parsed = urlsplit(url)
    hire_id = parse_qs(parsed.query).get("HIRE_ID", [""])[0]
    enriched = {
        **job,
        "hire_id": hire_id,
        "detail_work_location": None,
        "factory_park": "",
        "factory_phase": "",
        "factory_address": "",
        "factory_site": "",
        "factory_match_status": FAILED,
    }
    try:
        if parsed.scheme != "https" or parsed.netloc != "job.taiwanjobs.gov.tw" or not hire_id.isdecimal():
            raise ValueError("無法辨識原始職缺網址")
        location = extract_work_location(download(url, timeout=15).decode("utf-8-sig"))
    except (OSError, CollectionError, ValueError) as error:
        enriched["detail_error"] = str(error)
        enriched["factory_site"] = FAILED
        return enriched

    key = job.get("matched_company_key") or company_key(job["company_name"])
    candidates = roster.get(key, [])
    status, site = find_site(location, candidates)
    enriched["detail_work_location"] = location
    enriched["factory_match_status"] = status
    if site:
        enriched["factory_park"] = park
        enriched["factory_site"], enriched["factory_phase"], enriched["factory_address"] = site
    else:
        enriched["factory_site"] = status
    return enriched


def enrich(original: dict, roster: dict[str, list[dict[str, str]]]) -> dict:
    with ThreadPoolExecutor(max_workers=3) as pool:
        records = list(pool.map(lambda job: verify_job(job, roster), original["jobs"]))
    counts = Counter(job["factory_match_status"] for job in records)
    failures = [
        {"hire_id": job["hire_id"], "job_url": job["job_url"], "error": job["detail_error"]}
        for job in records if job["factory_match_status"] == FAILED
    ]
    return {
        **original,
        "detail_verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "detail_status_counts": {status: counts[status] for status in STATUSES},
        "detail_read_failures": failures,
        "confirmed_site_count": counts[MATCHED],
        "jobs": records,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument("--output", type=Path, default=ENRICHED_OUTPUT)
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error("請指定不同的輸入與輸出檔案")
    try:
        original = json.loads(args.input.read_text(encoding="utf-8-sig"))
        jobs = original["jobs"]
        if not isinstance(jobs, list) or any(
            not isinstance(job, dict) or any(not isinstance(job.get(key), str) for key in ("company_name", "job_url"))
            for job in jobs
        ):
            raise ValueError("職缺資料格式不符")
        roster = load_roster(args.roster)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        parser.error(str(error))

    report = enrich(original, roster)
    _atomic_write(args.output, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    print(json.dumps({"output": str(args.output.resolve()), "total": len(report["jobs"]), **report["detail_status_counts"]},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
