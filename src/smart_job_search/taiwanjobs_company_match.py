"""將臺中市台灣就業通職缺與營業稅籍資料依公司名稱關聯。"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import TextIO
from zipfile import BadZipFile, ZipFile

from smart_job_search.business_tax import DEFAULT_OUTPUT as TAX_CSV
from smart_job_search.business_tax import SOURCE_DATE, SOURCE_URL, taichung_district
from smart_job_search.collector import CollectionError, _atomic_write, download
from smart_job_search.park_rosters import COMPANY_COUNT_ALIASES
from smart_job_search.taiwanjobs import compact
from smart_job_search.taiwanjobs_taichung import OUTPUT as JOBS_JSON


OUTPUT = Path("data/processed/taiwanjobs_taichung_company_matches.json")
NATIONWIDE_OUTPUT = Path("data/processed/taiwanjobs_taichung_company_matches_nationwide.json")
NATIONAL_CACHE = Path("data/raw/BGMOPEN1.zip")
NAME = "營業人名稱"
TAX_FIELDS = (
    NAME, "統一編號", "總機構統一編號", "資本額", "組織別名稱", "營業地址",
    "行業代號", "名稱", "行業代號1", "名稱1", "行業代號2", "名稱2", "行業代號3", "名稱3",
)
EXACT, ALIAS, AMBIGUOUS, UNMATCHED = "精確匹配", "別名匹配", "多筆候選", "未匹配"
PERSONAL, LOCAL_TAX, OTHER_TAX = "個人刊登", "臺中稅籍", "外縣市稅籍"
PERSONAL_NAME = re.compile(r"(?:[\u4e00-\u9fff]|歐陽|司馬|司徒|上官|諸葛|夏侯)(?:先生|小姐|女士|太太)")


def normalize_name(name: str) -> str:
    return compact(name).replace("臺", "台")


def scan_tax_rows(handle: TextIO, keys: set[str], *, key_field: str = NAME) -> tuple[dict[str, list[dict[str, str]]], dict]:
    by_key = defaultdict(list)
    reader = csv.reader(handle, strict=True)
    header = next(reader, [])
    if not set(TAX_FIELDS).issubset(header) or len(header) != len(set(header)):
        raise ValueError("稅籍 CSV 缺少必要欄位或欄位重複。")
    key_index = header.index(key_field)
    fields = [(field, header.index(field)) for field in TAX_FIELDS]
    source_date = None
    count = 0
    for row in reader:
        if not row:
            continue
        if len(row) != len(header):
            raise ValueError(f"稅籍 CSV 第 {reader.line_num} 行欄位數不一致。")
        if not count and source_date is None and SOURCE_DATE.fullmatch(row[0]) and not any(row[1:]):
            source_date = row[0]
            continue
        count += 1
        key = normalize_name(row[key_index]) if key_field == NAME else row[key_index]
        if key and key in keys:
            by_key[key].append({field: row[index] for field, index in fields})
    if not count:
        raise ValueError("稅籍 CSV 沒有營業人資料。")
    return dict(by_key), {"source_date": source_date, "row_count": count}


def scan_national_tax(path: Path, keys: set[str], *, key_field: str = NAME) -> tuple[dict, dict]:
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return scan_tax_rows(handle, keys, key_field=key_field)
    with ZipFile(path) as archive:
        members = [member for member in archive.infolist() if member.filename.lower().endswith(".csv")]
        if len(members) != 1:
            raise ValueError("全國稅籍 ZIP 須包含一份 CSV。")
        with archive.open(members[0]) as member, io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as handle:
            return scan_tax_rows(handle, keys, key_field=key_field)


def match_company(name: str, tax_rows: dict, alias_groups: dict) -> dict:
    candidates = tax_rows.get(name, [])
    basis = EXACT
    if not candidates:
        candidates = [row for alias in alias_groups.get(name, ()) for row in tax_rows.get(alias, ())]
        basis = ALIAS
    if len(candidates) == 1:
        return {"status": basis, "tax_registration": candidates[0]}
    if candidates:
        return {"status": AMBIGUOUS, "candidate_basis": basis, "candidates": candidates}
    return {"status": UNMATCHED}


def summarize(jobs: list[dict], *, nationwide: bool = False) -> dict:
    display_names = {}
    job_counts = Counter()
    names_by_status = defaultdict(set)
    jobs_by_status = Counter()
    for job in jobs:
        original = job["source_record"]["COMPNAME"]
        name = normalize_name(original)
        display_names.setdefault(name, original)
        job_counts[name] += 1
        status = job["company_match"]["status"]
        jobs_by_status[status] += 1
        if name:
            names_by_status[status].add(name)

    statuses = (EXACT, ALIAS, AMBIGUOUS, UNMATCHED, PERSONAL) if nationwide else (EXACT, ALIAS, AMBIGUOUS, UNMATCHED)
    stats = {
        status: {"company_count": len(names_by_status[status]), "job_count": jobs_by_status[status]}
        for status in statuses
    }
    matched_jobs = stats[EXACT]["job_count"] + stats[ALIAS]["job_count"]
    company_count = sum(item["company_count"] for item in stats.values())
    matched_companies = stats[EXACT]["company_count"] + stats[ALIAS]["company_count"]
    top_unmatched = sorted(
        names_by_status[UNMATCHED],
        key=lambda name: (-job_counts[name], name),
    )[:10]
    return {
        "job_count": len(jobs),
        "company_count": company_count,
        "status_counts": stats,
        "job_match_rate": matched_jobs / len(jobs) if jobs else None,
        "company_match_rate": matched_companies / company_count if company_count else None,
        "top_unmatched_companies": [
            {"company_name": display_names[name], "job_count": job_counts[name]} for name in top_unmatched
        ],
    }


def enrich(data: dict, tax_path: Path) -> tuple[dict, dict]:
    jobs = data["jobs"]
    names = {normalize_name(job["source_record"]["COMPNAME"]) for job in jobs}
    names_by_canonical = defaultdict(set)
    for alias, canonical in COMPANY_COUNT_ALIASES.items():
        canonical = normalize_name(canonical)
        names_by_canonical[canonical].update((normalize_name(alias), canonical))
    alias_groups = {
        name: sorted(group - {name}) for group in names_by_canonical.values() for name in group
    }
    with tax_path.open(encoding="utf-8-sig", newline="") as handle:
        tax_rows, _ = scan_tax_rows(handle, names | alias_groups.keys())
    matches = {name: match_company(name, tax_rows, alias_groups) for name in names}
    enriched_jobs = [
        {
            **job,
            "work_location": job["source_record"]["CITYNAME"],
            "company_match": matches[normalize_name(job["source_record"]["COMPNAME"])],
        }
        for job in jobs
    ]
    summary = summarize(enriched_jobs)
    return {**data, "jobs": enriched_jobs, "company_match_summary": summary}, summary


def enrich_nationwide(data: dict, path: Path) -> tuple[dict, dict]:
    jobs = data["jobs"]
    names = {
        normalize_name(job["source_record"]["COMPNAME"])
        for job in jobs if job["company_match"]["status"] == UNMATCHED
    }
    personal_names = {name for name in names if PERSONAL_NAME.fullmatch(name)}
    lookup_names = names - personal_names - {""}
    tax_rows, national_summary = scan_national_tax(path, lookup_names)
    matches = {
        name: {"status": PERSONAL, "match_source": UNMATCHED} for name in personal_names
    }
    for name in lookup_names:
        match = match_company(name, tax_rows, {})
        source = UNMATCHED
        if match["status"] == EXACT:
            address = match["tax_registration"]["營業地址"]
            source = LOCAL_TAX if taichung_district(address) is not None else OTHER_TAX
            match["match_stage"] = 2
        elif match["status"] == AMBIGUOUS:
            match["match_stage"] = 2
            match["candidate_source"] = "全國稅籍"
        matches[name] = {**match, "match_source": source}

    enriched_jobs = []
    added = Counter()
    sources = Counter()
    for job in jobs:
        name = normalize_name(job["source_record"]["COMPNAME"])
        prior = job["company_match"]
        source = LOCAL_TAX if prior["status"] in (EXACT, ALIAS) else UNMATCHED
        match = {**prior, "match_source": source}
        if prior["status"] == UNMATCHED and name in matches:
            match = matches[name]
            if match["status"] == EXACT:
                added[name] += 1
        sources[match["match_source"]] += 1
        enriched_jobs.append({**job, "company_match": match})

    summary = summarize(enriched_jobs, nationwide=True)
    summary.update(
        national_tax={"path": str(path.resolve()), **national_summary},
        nationwide_lookup_name_count=len(lookup_names),
        newly_matched_company_count=len(added),
        newly_matched_job_count=sum(added.values()),
        match_source_job_counts={source: sources[source] for source in (LOCAL_TAX, OTHER_TAX, UNMATCHED)},
    )
    return {
        **data, "jobs": enriched_jobs,
        "first_pass_match_summary": data["company_match_summary"],
        "company_match_summary": summary,
    }, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tax", type=Path, default=TAX_CSV)
    parser.add_argument("--jobs", type=Path, default=JOBS_JSON)
    parser.add_argument("--nationwide", action="store_true", help="針對第一階段的未匹配名稱查全國稅籍")
    parser.add_argument("--first-pass", type=Path, default=OUTPUT, help="第一階段輸出 JSON")
    parser.add_argument("--national-tax", type=Path, help="既有全國稅籍 ZIP 或 CSV，未指定時使用本機快取")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or (NATIONWIDE_OUTPUT if args.nationwide else OUTPUT)
    national_path = args.national_tax or NATIONAL_CACHE
    inputs = [args.first_pass, national_path] if args.nationwide else [args.tax, args.jobs]
    if output.resolve() in {path.resolve() for path in inputs}:
        parser.error("輸出路徑須與來源檔案不同。")
    try:
        if args.nationwide:
            data = json.loads(args.first_pass.read_text(encoding="utf-8-sig"))
            if args.national_tax is None and not national_path.exists():
                raw = download(SOURCE_URL, timeout=180)
                with ZipFile(io.BytesIO(raw)):
                    pass
                _atomic_write(national_path, raw)
            result, summary = enrich_nationwide(data, national_path)
        else:
            data = json.loads(args.jobs.read_text(encoding="utf-8-sig"))
            result, summary = enrich(data, args.tax)
        _atomic_write(output, json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"))
    except (OSError, ValueError, KeyError, TypeError, csv.Error, BadZipFile, CollectionError) as error:
        parser.exit(1, f"公司資料匹配失敗：{error}\n")
    print(json.dumps({"output": str(output.resolve()), **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
