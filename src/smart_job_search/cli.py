from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from smart_job_search import __version__
from smart_job_search.collector import CollectionError, DEFAULT_SOURCE_URL, collect
from smart_job_search.repository import load_companies, render_csv, search_companies, summarize


DEFAULT_DATA = Path("data/processed/ctsp_companies.csv")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smart-job-search",
        description="蒐集與篩選中部科學園區公司資料。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    collect_parser = subparsers.add_parser("collect", help="下載並標準化官方公司資料")
    collect_parser.add_argument("--data-dir", type=Path, default=Path("data"))
    collect_parser.add_argument("--source-url", default=DEFAULT_SOURCE_URL)
    collect_parser.add_argument("--timeout", type=int, default=60)

    search_parser = subparsers.add_parser("search", help="依條件篩選公司")
    search_parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    search_parser.add_argument("-k", "--keyword", action="append", default=[])
    search_parser.add_argument("--park", action="append", default=[])
    search_parser.add_argument("--industry", action="append", default=[])
    search_parser.add_argument("--city", action="append", default=[])
    search_parser.add_argument("--format", choices=("table", "json", "csv"), default="table")
    search_parser.add_argument("--limit", type=int, default=50)

    summary_parser = subparsers.add_parser("summary", help="顯示資料摘要")
    summary_parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    return parser


def _display_table(companies: list, limit: int) -> None:
    displayed = companies[:limit] if limit >= 0 else companies
    print(f"符合 {len(companies)} 家，顯示 {len(displayed)} 家")
    print("代碼\t園區\t產業\t公司名稱\t地址")
    for item in displayed:
        print(
            f"{item.company_code}\t{item.park}\t{item.industry}\t"
            f"{item.company_name}\t{item.address}"
        )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "collect":
            metadata = collect(args.data_dir, source_url=args.source_url, timeout=args.timeout)
            print(json.dumps(metadata, ensure_ascii=False, indent=2))
            return 0

        companies = load_companies(args.data)
        if args.command == "summary":
            print(json.dumps(summarize(companies), ensure_ascii=False, indent=2))
            return 0

        matches = search_companies(
            companies,
            keywords=args.keyword,
            parks=args.park,
            industries=args.industry,
            cities=args.city,
        )
        limited = matches[: args.limit] if args.limit >= 0 else matches
        if args.format == "json":
            print(json.dumps([item.to_dict() for item in limited], ensure_ascii=False, indent=2))
        elif args.format == "csv":
            sys.stdout.write(render_csv(limited))
        else:
            _display_table(matches, args.limit)
        return 0
    except (CollectionError, FileNotFoundError, json.JSONDecodeError, ValueError) as error:
        print(f"錯誤：{error}", file=sys.stderr)
        return 1

