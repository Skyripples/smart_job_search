from __future__ import annotations

import csv
import io
import json
from collections import Counter
from pathlib import Path

from smart_job_search.models import Company


def load_companies(path: Path) -> list[Company]:
    if not path.exists():
        raise FileNotFoundError(f"找不到資料檔：{path}，請先執行 collect。")
    if path.suffix.lower() == ".json":
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
    else:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    return [Company.from_dict(row) for row in rows]


def search_companies(
    companies: list[Company],
    *,
    keywords: list[str] | None = None,
    parks: list[str] | None = None,
    industries: list[str] | None = None,
    cities: list[str] | None = None,
) -> list[Company]:
    keywords = [value.casefold() for value in keywords or [] if value.strip()]
    parks = [value.casefold() for value in parks or [] if value.strip()]
    industries = [value.casefold() for value in industries or [] if value.strip()]
    cities = [value.casefold() for value in cities or [] if value.strip()]

    def matches(company: Company) -> bool:
        haystack = " ".join(
            (
                company.company_name,
                company.company_name_en,
                company.park,
                company.industry,
                company.address,
                company.products,
            )
        ).casefold()
        return (
            all(keyword in haystack for keyword in keywords)
            and (not parks or any(park in company.park.casefold() for park in parks))
            and (not industries or any(industry in company.industry.casefold() for industry in industries))
            and (not cities or any(city in company.address.casefold() for city in cities))
        )

    return [company for company in companies if matches(company)]


def summarize(companies: list[Company]) -> dict[str, object]:
    periods = sorted({f"{item.stat_year_roc:03d}-{item.stat_month:02d}" for item in companies})
    return {
        "records": len(companies),
        "data_periods_roc": periods,
        "data_periods_gregorian": sorted(
            {f"{item.stat_year_roc + 1911:04d}-{item.stat_month:02d}" for item in companies}
        ),
        "parks": dict(sorted(Counter(item.park for item in companies).items())),
        "industries": dict(sorted(Counter(item.industry for item in companies).items())),
    }


def render_csv(companies: list[Company]) -> str:
    if not companies:
        return ""
    output = io.StringIO(newline="")
    fields = list(companies[0].to_dict())
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(item.to_dict() for item in companies)
    return output.getvalue()

