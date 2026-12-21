"""以台灣就業通公開公司介紹明載的統一編號匹配全國營業稅籍。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile

from smart_job_search.business_tax import taichung_district
from smart_job_search.collector import CollectionError, _atomic_write, decode_csv, download
from smart_job_search.taiwanjobs import compact
from smart_job_search.taiwanjobs_company_match import (
    ALIAS, AMBIGUOUS, EXACT, LOCAL_TAX, NATIONAL_CACHE, NATIONWIDE_OUTPUT, OTHER_TAX, PERSONAL,
    UNMATCHED, normalize_name, scan_national_tax,
)


OUTPUT = Path("data/processed/taiwanjobs_taichung_company_matches_tax_id.json")
CACHE = Path("data/processed/taiwanjobs_employer_tax_id_cache.json")
COMPANY_URL = "https://job.taiwanjobs.gov.tw/Internet/jobwanted/company_desc2.aspx?BRANCH_ID=&EMPLOYER_ID="
TAX_FIELD = re.compile(r"<dt\b[^>]*>\s*統一編號\s*</dt>\s*<dd\b[^>]*>(.*?)</dd>", re.I | re.S)
TAX_ID = re.compile(r"[0-9]{8}")
FETCHED = "已取得統編"
NO_ID = "公司頁未公開統編"
INVALID_ID = "公司頁統編無法判定"
NO_PROFILE = "公司介紹頁無可辨識資料"
FAILED = "公司頁讀取失敗"
NO_EMPLOYER = "職缺連結缺少有效 EMPLOYER_ID"
NO_TAX = "有統編但查無稅籍"
MULTIPLE_TAX = "同一統編有多筆稅籍"
MATCHED = "統編匹配"
MATCHED_STATUSES = {EXACT, ALIAS, MATCHED}
ELIGIBLE_STATUSES = {UNMATCHED, AMBIGUOUS}
CACHE_TTL = 7 * 24 * 60 * 60
REQUEST_INTERVAL = 1.25


def employer_id(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.netloc.lower() != "job.taiwanjobs.gov.tw":
        return ""
    values = parse_qs(parsed.query, keep_blank_values=True).get("EMPLOYER_ID", [])
    return values[0] if len(values) == 1 and re.fullmatch(r"[0-9]+", values[0]) else ""


def parse_company_page(html: str) -> dict:
    fields = TAX_FIELD.findall(html)
    if not fields:
        status = NO_ID if re.search(r"<h3\b[^>]*>\s*公司資訊\s*</h3>", html) else NO_PROFILE
        return {"status": status}
    values = {compact(unescape(re.sub(r"<[^>]*>", "", field))) for field in fields}
    if values <= {"", "未提供", "未登載", "不開放顯示", "-", "--", "00000000"}:
        return {"status": NO_ID}
    if len(values) == 1:
        value = next(iter(values))
        if TAX_ID.fullmatch(value):
            return {"status": FETCHED, "tax_id": value}
    return {"status": INVALID_ID}


def write_json(path: Path, payload: dict) -> None:
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def read_cache(path: Path) -> dict:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict) or saved.get("version") != 1 or not isinstance(saved.get("entries"), dict):
        return {}
    return saved["entries"]


def fresh(entry: object, now: float) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("checked_at"), (int, float)):
        return False
    status = entry.get("status")
    if not isinstance(status, str):
        return False
    ttl = CACHE_TTL if status in {FETCHED, NO_ID, INVALID_ID} else 900
    if not 0 <= now - entry["checked_at"] < ttl:
        return False
    if status != FETCHED:
        return status in {NO_ID, INVALID_ID, NO_PROFILE, FAILED}
    return isinstance(entry.get("tax_id"), str) and bool(TAX_ID.fullmatch(entry["tax_id"])) and entry["tax_id"] != "00000000"


def load_company_pages(ids: set[str], cache_path: Path) -> tuple[dict, int]:
    cache = read_cache(cache_path)
    now = time.time()
    pages = {key: cache[key] for key in sorted(ids) if fresh(cache.get(key), now)}
    hits = len(pages)
    lock = Lock()
    next_request = 0.0

    def fetch(key: str) -> dict:
        nonlocal next_request
        with lock:
            time.sleep(max(0.0, next_request - time.monotonic()))
            next_request = time.monotonic() + REQUEST_INTERVAL
        try:
            result = parse_company_page(decode_csv(download(COMPANY_URL + key, timeout=15)))
        except (OSError, CollectionError, HTTPException, ValueError) as error:
            result = {"status": FAILED, "error": str(error)}
        return {**result, "checked_at": time.time()}

    pending = sorted(ids - pages.keys(), key=int)
    with ThreadPoolExecutor(max_workers=3) as pool:
        requests = {pool.submit(fetch, key): key for key in pending}
        for index, future in enumerate(as_completed(requests), start=1):
            key = requests[future]
            pages[key] = cache[key] = future.result()
            write_json(cache_path, {"version": 1, "entries": cache})
            if index % 25 == 0:
                print(f"公司介紹頁已讀取 {index}/{len(pending)}", file=sys.stderr, flush=True)
    return pages, hits


def enrich(data: dict, tax_path: Path, cache_path: Path) -> tuple[dict, dict]:
    jobs = data["jobs"]
    eligible = [job for job in jobs if job["company_match"]["status"] in ELIGIBLE_STATUSES]
    ids = {employer_id(job["source_record"]["URL_QUERY"]) for job in eligible} - {""}
    pages, cache_hits = load_company_pages(ids, cache_path)
    tax_ids = {page["tax_id"] for page in pages.values() if page["status"] == FETCHED}
    tax_rows, tax_summary = scan_national_tax(tax_path, tax_ids, key_field="統一編號")

    enriched = []
    added_companies = set()
    added_employers = set()
    prior_tax_ids = {
        job["company_match"]["tax_registration"]["統一編號"]
        for job in jobs if job["company_match"]["status"] in MATCHED_STATUSES
    }
    added_jobs = 0
    reasons = Counter()
    names_by_reason = {}
    employers_by_reason = {}
    for job in jobs:
        prior = job["company_match"]
        if prior["status"] not in ELIGIBLE_STATUSES:
            enriched.append(job)
            continue
        name = normalize_name(job["source_record"]["COMPNAME"])
        key = employer_id(job["source_record"]["URL_QUERY"])
        page = pages.get(key, {"status": NO_EMPLOYER})
        lookup = {"employer_id": key, "company_url": COMPANY_URL + key if key else None, **page}
        match = prior
        if page["status"] == FETCHED:
            value = page["tax_id"]
            candidates = tax_rows.get(value, [])
            if len(candidates) == 1:
                tax = candidates[0]
                source = LOCAL_TAX if taichung_district(tax["營業地址"]) is not None else OTHER_TAX
                match = {"status": MATCHED, "match_source": source, "match_stage": 3, "tax_registration": tax}
                lookup["status"] = MATCHED
                added_companies.add(value)
                added_employers.add(key)
                added_jobs += 1
            elif candidates:
                lookup.update(status=MULTIPLE_TAX, candidates=candidates)
            else:
                lookup["status"] = NO_TAX
        reason = lookup["status"]
        if reason != MATCHED:
            reasons[reason] += 1
            names_by_reason.setdefault(reason, set()).add(name)
            if key:
                employers_by_reason.setdefault(reason, set()).add(key)
        entry = {**job, "company_match": match, "employer_tax_id_lookup": lookup}
        if reason == MATCHED and prior["status"] == AMBIGUOUS:
            entry["previous_company_match"] = prior
        enriched.append(entry)

    matched_jobs = sum(job["company_match"]["status"] in MATCHED_STATUSES for job in enriched)
    summary = {
        "job_count": len(jobs), "eligible_job_count": len(eligible), "eligible_employer_count": len(ids),
        "cache_hits": cache_hits, "employer_profiles_requested": len(ids) - cache_hits,
        "employer_profiles_with_tax_id": sum(page["status"] == FETCHED for page in pages.values()),
        "unique_tax_ids_obtained": len(tax_ids),
        "stage_matched_unique_tax_id_count": len(added_companies),
        "newly_matched_company_count": len(added_companies - prior_tax_ids),
        "newly_matched_employer_count": len(added_employers),
        "newly_matched_job_count": added_jobs, "matched_job_count": matched_jobs,
        "job_match_rate": matched_jobs / len(jobs) if jobs else None,
        "personal_listing_job_count": sum(job["company_match"]["status"] == PERSONAL for job in jobs),
        "remaining_unmatched_reasons": {
            reason: {"company_name_count": len(names_by_reason[reason] - {""}),
                     "employer_count": len(employers_by_reason.get(reason, ())), "job_count": count}
            for reason, count in reasons.most_common()
        },
        "national_tax": tax_summary,
    }
    return {**data, "jobs": enriched, "tax_id_match_summary": summary}, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prior", type=Path, default=NATIONWIDE_OUTPUT, help="第二階段 JSON")
    parser.add_argument("--national-tax", type=Path, default=NATIONAL_CACHE, help="全國稅籍 ZIP 或 CSV")
    parser.add_argument("--cache", type=Path, default=CACHE, help="公司頁統編快取 JSON")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="第三階段 JSON")
    args = parser.parse_args()
    if len({path.resolve() for path in (args.prior, args.national_tax, args.cache, args.output)}) != 4:
        parser.error("輸入、快取與輸出須使用不同檔案。")
    if not args.national_tax.is_file():
        parser.error(f"找不到全國稅籍原始檔 {args.national_tax}")
    try:
        data = json.loads(args.prior.read_text(encoding="utf-8-sig"))
        result, summary = enrich(data, args.national_tax, args.cache)
        write_json(args.output, result)
    except (OSError, ValueError, KeyError, TypeError, csv.Error, BadZipFile) as error:
        parser.exit(1, f"統編匹配失敗：{error}\n")
    print(json.dumps({"output": str(args.output.resolve()), **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
