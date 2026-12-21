"""下載臺中市 29 區的台灣就業通職缺列表。"""

from __future__ import annotations

import argparse
import csv
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path

from smart_job_search.collector import CollectionError, _atomic_write
from smart_job_search.taiwanjobs import (
    DATASET_URL, LIMIT, LIST_FIELDS, compact, district_url, fetch_job_rows, hire_id,
)


OUTPUT = Path("data/processed/taiwanjobs_taichung_all_jobs.json")
POST_SOURCE = (
    "https://www.post.gov.tw/post/download/"
    "%E7%94%A8%E9%83%B5%E6%89%8B%E5%86%8A%281150813%E7%89%88%29.pdf#page=159"
)
DISTRICT_ZIP = {
    "中區": "400", "東區": "401", "南區": "402", "西區": "403", "北區": "404",
    "北屯區": "406", "西屯區": "407", "南屯區": "408", "太平區": "411", "大里區": "412",
    "霧峰區": "413", "烏日區": "414", "豐原區": "420", "后里區": "421", "石岡區": "422",
    "東勢區": "423", "和平區": "424", "新社區": "426", "潭子區": "427", "大雅區": "428",
    "神岡區": "429", "大肚區": "432", "沙鹿區": "433", "龍井區": "434", "梧棲區": "435",
    "清水區": "436", "大甲區": "437", "外埔區": "438", "大安區": "439",
}


def fetch_district(district: str) -> tuple[dict, list[dict[str, str]]]:
    zipno = DISTRICT_ZIP[district]
    url = district_url(zipno)
    summary = {"district": district, "zipno": zipno, "request_url": url}
    try:
        rows = fetch_job_rows(url, required_fields=LIST_FIELDS)
    except (OSError, CollectionError, HTTPException, ValueError, csv.Error) as error:
        summary.update(status="未取得", received_count=None, limit_reached=None, error=str(error))
        return summary, []
    summary.update(status="已取得", received_count=len(rows), limit_reached=len(rows) >= LIMIT)
    return summary, rows


def collect_districts() -> list[tuple[dict, list[dict[str, str]]]]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(fetch_district, DISTRICT_ZIP))


def summarize_districts(results: list[tuple[dict, list[dict[str, str]]]]) -> dict:
    districts = []
    by_id = {}
    unidentified = []
    company_names = set()
    received_count = 0
    missing_company_names = 0

    for summary, rows in results:
        districts.append(summary)
        district = summary["district"]
        received_count += len(rows)
        for row in rows:
            name = compact(row["COMPNAME"]).replace("臺", "台")
            if name:
                company_names.add(name)
            else:
                missing_company_names += 1

            try:
                job_id = hire_id(row["URL_QUERY"])
            except ValueError:
                job_id = ""
            if not (job_id.isascii() and job_id.isdecimal()):
                unidentified.append({"query_district": district, "source_record": row})
                continue

            posting = by_id.setdefault(job_id, {
                "hire_id": job_id, "query_districts": [], "source_record": row,
            })
            if district not in posting["query_districts"]:
                posting["query_districts"].append(district)
            if row != posting["source_record"]:
                variants = posting.setdefault("additional_source_records", [])
                observation = {"query_district": district, "source_record": row}
                if observation not in variants:
                    variants.append(observation)

    failed = [item["district"] for item in districts if item["status"] == "未取得"]
    capped = [item["district"] for item in districts if item["limit_reached"]]
    return {
        "dataset_url": DATASET_URL,
        "postal_code_source": POST_SOURCE,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requested_limit_per_district": LIMIT,
        "districts": districts,
        "failed_districts": failed,
        "capped_districts": capped,
        "collection_complete": not (failed or capped or unidentified),
        "received_count": received_count,
        "unique_job_count": len(by_id),
        "duplicate_rows_by_hire_id": received_count - len(by_id) - len(unidentified),
        "records_without_hire_id": len(unidentified),
        "unique_company_name_count": len(company_names),
        "records_without_company_name": missing_company_names,
        "jobs": list(by_id.values()),
        "unidentified_records": unidentified,
    }


def collect() -> dict:
    return summarize_districts(collect_districts())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT, help="職缺列表 JSON 路徑")
    args = parser.parse_args()
    report = collect()
    output = args.output
    if not report["collection_complete"]:
        output = output.with_suffix(".partial.json")
    try:
        _atomic_write(output, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError as error:
        parser.exit(1, f"無法儲存職缺列表：{error}\n")
    summary = {key: value for key, value in report.items() if key not in {"jobs", "unidentified_records"}}
    print(json.dumps({"output": str(output.resolve()), **summary}, ensure_ascii=False, indent=2))
    return 0 if report["collection_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
