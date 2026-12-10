from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class Company:
    stat_year_roc: int
    stat_month: int
    company_code: str
    company_name: str
    company_name_en: str
    park: str
    industry: str
    address: str
    phone: str
    products: str
    source_url: str = ""
    collected_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, row: dict[str, object]) -> "Company":
        return cls(
            stat_year_roc=int(row.get("stat_year_roc") or 0),
            stat_month=int(row.get("stat_month") or 0),
            company_code=str(row.get("company_code") or "").strip(),
            company_name=str(row.get("company_name") or "").strip(),
            company_name_en=str(row.get("company_name_en") or "").strip(),
            park=str(row.get("park") or "").strip(),
            industry=str(row.get("industry") or "").strip(),
            address=str(row.get("address") or "").strip(),
            phone=str(row.get("phone") or "").strip(),
            products=str(row.get("products") or "").strip(),
            source_url=str(row.get("source_url") or "").strip(),
            collected_at=str(row.get("collected_at") or "").strip(),
        )

