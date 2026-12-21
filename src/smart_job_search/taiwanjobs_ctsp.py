"""Query TaiwanJobs by district and verify matches against the CTSP Taichung roster."""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from smart_job_search.collector import CollectionError, _atomic_write
from smart_job_search.park_rosters import CTSP
from smart_job_search.taiwanjobs import (
    DATASET_URL, DEFAULT_ROSTER, LIMIT, compact, company_key, district_url, fetch_job_rows, hire_id, load_roster, match_jobs,
)
from smart_job_search.taiwanjobs_details import FAILED, STATUSES, verify_job

OUTPUT = Path("data/processed/taiwanjobs_ctsp_taichung_matches.json")
DISTRICT_ZIP = {"西屯區": "407", "大雅區": "428"}
POST_SOURCE = "https://www.post.gov.tw/post/internet/Postal/index.jsp?ID=2010108&city=%E8%87%BA%E4%B8%AD%E5%B8%82&pageType=result"


def ctsp_name_key(name: str) -> str:
    return re.sub(r"(?<=有限公司)(?:中科(?:園區)?|台中(?:科學)?(?:園區)?)分公司$", "", company_key(name))


def district_counts(roster: dict[str, list[dict[str, str]]]) -> Counter:
    counts = Counter()
    for sites in roster.values():
        for site in sites:
            address = compact(site["園區廠址"])
            result = re.search(r"[台臺]中市([^區]{1,4}區)", address)
            if not result or result[1] not in DISTRICT_ZIP:
                raise ValueError(f"廠址沒有已驗證的郵遞區號：{site['公司名稱']} {address}")
            counts[result[1]] += 1
    return counts


def get_district(district: str, roster_count: int) -> tuple[dict, list[dict[str, str]]]:
    zipno = DISTRICT_ZIP[district]
    url = district_url(zipno)
    report = {
        "district": district, "zipno": zipno, "roster_site_count": roster_count, "request_url": url,
        "received_count": None, "limit_reached": None,
    }
    try:
        jobs = fetch_job_rows(url)
    except (OSError, ValueError, CollectionError, csv.Error) as error:
        report.update(status="未取得", error=str(error))
        return report, []
    report.update(status="已取得", received_count=len(jobs), limit_reached=len(jobs) >= LIMIT)
    return report, jobs


def collect(roster_path: Path, district_data: dict[str, tuple[dict, list[dict[str, str]]]] | None = None) -> dict:
    roster = load_roster(roster_path, CTSP, name_key=ctsp_name_key)
    districts = district_counts(roster)
    summaries = []
    by_id = {}
    districts_by_id = {}
    missing_ids = 0
    for district in sorted(districts, key=DISTRICT_ZIP.__getitem__):
        if district_data is None:
            summary, jobs = get_district(district, districts[district])
        else:
            shared, jobs = district_data[district]
            summary = {**shared, "roster_site_count": districts[district]}
        summaries.append(summary)
        for job in jobs:
            job_id = hire_id(job["URL_QUERY"])
            if not job_id.isdecimal():
                missing_ids += 1
                continue
            by_id.setdefault(job_id, job)
            districts_by_id.setdefault(job_id, set()).add(district)

    matches = match_jobs(list(by_id.values()), roster, name_key=ctsp_name_key)
    with ThreadPoolExecutor(max_workers=3) as pool:
        records = list(pool.map(partial(verify_job, roster=roster, park=CTSP), matches))
    for record in records:
        record["query_districts"] = sorted(districts_by_id[record["hire_id"]], key=DISTRICT_ZIP.__getitem__)
    counts = Counter(record["factory_match_status"] for record in records)
    any_received = any(summary["received_count"] is not None for summary in summaries)
    complete = not missing_ids and all(
        summary["received_count"] is not None and not summary["limit_reached"] for summary in summaries
    )
    return {
        "dataset_url": DATASET_URL,
        "postal_code_source": POST_SOURCE,
        "park": CTSP,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "roster_company_count": len(roster),
        "roster_site_count": sum(districts.values()),
        "districts": summaries,
        "collection_complete": complete,
        "records_without_hire_id": missing_ids if any_received else None,
        "unique_received_count": len(by_id) if any_received else None,
        "matched_company_count": len({record["matched_company_key"] for record in records}) if any_received else None,
        "matched_job_count": len(records) if any_received else None,
        "detail_status_counts": {status: counts[status] for status in STATUSES} if any_received else None,
        "detail_read_failures": [
            {"hire_id": record["hire_id"], "job_url": record["job_url"], "error": record["detail_error"]}
            for record in records if record["factory_match_status"] == FAILED
        ],
        "jobs": records,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        report = collect(args.roster)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    output = args.output
    if not report["collection_complete"]:
        output = output.with_name(f"{output.stem}.partial{output.suffix}")
    _atomic_write(output, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    print(json.dumps({"output": str(output.resolve()), **{k: v for k, v in report.items() if k != "jobs"}},
                     ensure_ascii=False, indent=2))
    return 0 if report["collection_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
