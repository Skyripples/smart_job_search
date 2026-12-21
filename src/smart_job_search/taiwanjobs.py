"""Import TaiwanJobs postings for companies in the Nantun park roster."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from smart_job_search.collector import CollectionError, _atomic_write, decode_csv, download
from smart_job_search.park_rosters import NANTUN, company_name

DATASET_URL = "https://data.gov.tw/dataset/44062"
SERVICE_URL = "https://free.taiwanjobs.gov.tw/webservice_taipei/Webservice.ashx"
ZIPNO = "408"
LIMIT = 1000
DEFAULT_ROSTER = Path("data/processed/taichung_park_rosters_2026-12-11.csv")
DEFAULT_OUTPUT = Path("data/processed/taiwanjobs_nantun_matches.json")
ROSTER_FIELDS = {"園區", "期別", "公司名稱", "園區廠址"}
JOB_FIELDS = {"COMPNAME", "OCCU_DESC", "CITYNAME", "URL_QUERY"}
LIST_FIELDS = JOB_FIELDS | {
    "WK_TYPE", "CJOB1_COUNT", "CJOB_NAME1", "CJOB2_COUNT", "CJOB_NAME2", "JOB_PERSON", "STOP_DATE",
    "JOB_DETAIL", "EXPERIENCE", "WKTIME", "SALARYCD", "NT_L", "NT_U", "EDGRDESC", "TRANDATE",
}
UNCONFIRMED = "廠區待確認"


def compact(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def company_key(value: str) -> str:
    return company_name(compact(value)).replace("臺", "台")


def address_key(value: str) -> str:
    address = compact(value).replace("臺", "台")
    address = re.sub(r"^(?:中部科學園區|\d{3,6})+(?=台中市)", "", address)
    address = re.sub(r"^(台中市[^區]{1,4}區)(?:[^\d路街巷弄號、，,]{1,8}里)?(?:\d+鄰)?", r"\1", address)
    if not re.fullmatch(r"台中市[^區]{1,4}區[^、，,]+(?:路|街|巷|弄)\d+(?:(?:-|之)\d+)?號.*", address):
        return ""
    address = re.sub(r"(?<=\d)[Ff](?=之|$)", "樓", address)
    floors = "零一二三四五六七八九"
    return re.sub(r"(?<=號)([一二三四五六七八九])樓", lambda m: f"{floors.index(m[1])}樓", address)


def load_roster(path: Path, park: str = NANTUN, *, name_key=company_key) -> dict[str, list[dict[str, str]]]:
    companies = defaultdict(list)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        if not ROSTER_FIELDS.issubset(reader.fieldnames or ()):
            raise ValueError("園區名冊缺少必要欄位")
        for row in reader:
            if row["園區"] == park:
                key = name_key(row["公司名稱"])
                if key:
                    companies[key].append(row)
    if not companies:
        raise ValueError(f"名冊沒有 {park} 公司")
    return dict(companies)


def load_jobs(raw: bytes, *, required_fields: set[str] = JOB_FIELDS) -> list[dict[str, str]]:
    reader = csv.reader(io.StringIO(decode_csv(raw), newline=""), strict=True)
    header = [re.split(r"[（(]", name, maxsplit=1)[0].strip() for name in next(reader, ())]
    if not required_fields.issubset(header) or len(header) != len(set(header)):
        raise ValueError("WebService 回應缺少職缺 CSV 欄位")
    jobs = []
    for row in reader:
        if not row:
            continue
        if len(row) != len(header):
            raise ValueError(f"職缺 CSV 第 {reader.line_num} 行的欄位數不符")
        jobs.append(dict(zip(header, row)))
    return jobs


def match_jobs(jobs: list[dict[str, str]], roster: dict[str, list[dict[str, str]]], *, name_key=company_key) -> list[dict]:
    matches = []
    seen = set()
    for job in jobs:
        key = name_key(job["COMPNAME"])
        if key not in roster:
            continue
        url = job["URL_QUERY"]
        query = parse_qs(urlsplit(url.strip()).query)
        hire_id = next(iter(query.get("HIRE_ID", [])), "")
        identifier = hire_id or url.strip() or tuple(job.items())
        if identifier in seen:
            continue
        seen.add(identifier)
        place = job["CITYNAME"]
        address = address_key(place)
        sites = {
            (row["公司名稱"], row["園區廠址"], row["期別"])
            for row in roster[key]
            if address and address == address_key(row["園區廠址"])
        }
        site = next(iter(sites)) if len(sites) == 1 else None
        matches.append({
            "matched_company_key": key,
            "company_name": job["COMPNAME"],
            "job_title": job["OCCU_DESC"],
            "work_location": place,
            "job_url": url,
            "factory_site": site[0] if site else UNCONFIRMED,
            "factory_address": site[1] if site else "",
            "factory_phase": site[2] if site else "",
            "source_record": job,
        })
    return matches


def district_url(zipno: str) -> str:
    return f"{SERVICE_URL}?{urlencode({'zipno': zipno, 'count': LIMIT, 'T': 'CSV'})}"


def fetch_job_rows(url: str, *, required_fields: set[str] = JOB_FIELDS) -> list[dict[str, str]]:
    raw = download(url, timeout=30)
    if "勞動力發展署系統維護公告".encode("utf-8") in raw[:4096]:
        raise ValueError("WebService 回傳勞動力發展署系統維護公告")
    return load_jobs(raw, required_fields=required_fields)


def hire_id(url: str) -> str:
    return parse_qs(urlsplit(url.strip()).query).get("HIRE_ID", [""])[0]


def collect_nantun(roster_path: Path, jobs: list[dict[str, str]] | None = None) -> dict:
    roster = load_roster(roster_path)
    url = district_url(ZIPNO)
    if jobs is None:
        jobs = fetch_job_rows(url)
    matches = match_jobs(jobs, roster)
    missing_ids = sum(not hire_id(job["URL_QUERY"]).isdecimal() for job in jobs)
    return {
        "dataset_url": DATASET_URL,
        "request_url": url,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "roster_company_count": len(roster),
        "received_count": len(jobs),
        "limit_reached": len(jobs) >= LIMIT,
        "records_without_hire_id": missing_ids,
        "collection_complete": not missing_ids and len(jobs) < LIMIT,
        "matched_company_count": len({job["matched_company_key"] for job in matches}),
        "matched_job_count": len(matches),
        "confirmed_site_count": sum(bool(job["factory_address"]) for job in matches),
        "jobs": matches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER, help="兩園區名冊 CSV")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="命中職缺 JSON")
    args = parser.parse_args()
    try:
        report = collect_nantun(args.roster)
    except (OSError, CollectionError, ValueError, csv.Error) as error:
        print(f"未取得：{error}", file=sys.stderr)
        return 1
    _atomic_write(args.output, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    print(json.dumps({"output": str(args.output.resolve()), **{k: v for k, v in report.items() if k != "jobs"}},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
