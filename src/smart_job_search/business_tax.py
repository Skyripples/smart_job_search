"""下載全國營業稅籍登記資料並匯出臺中市資料。"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from smart_job_search.collector import CollectionError, download


SOURCE_URL = "https://eip.fia.gov.tw/data/BGMOPEN1.zip"
DEFAULT_OUTPUT = Path("data/processed/taichung_business_tax_registration.csv")
DISTRICTS = (
    "中區", "東區", "南區", "西區", "北區", "西屯區", "南屯區", "北屯區",
    "豐原區", "東勢區", "大甲區", "清水區", "沙鹿區", "梧棲區", "后里區",
    "神岡區", "潭子區", "大雅區", "新社區", "石岡區", "外埔區", "大安區",
    "烏日區", "大肚區", "龍井區", "霧峰區", "太平區", "大里區", "和平區",
)
TAICHUNG_ADDRESS = re.compile(r"^(?:[0-9]{6}|[0-9]{5}|[0-9]{3})?[台臺]中市(.*)")
SOURCE_DATE = re.compile(r"[0-9]{1,2}-(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)-[0-9]{2}", re.I)
UNKNOWN_DISTRICT = "未辨識行政區"


def taichung_district(address: str) -> str | None:
    normalized = "".join(unicodedata.normalize("NFKC", address).split())
    match = TAICHUNG_ADDRESS.match(normalized)
    if match is None:
        return None
    district = match[1].partition("區")[0] + "區"
    return district if district in DISTRICTS else UNKNOWN_DISTRICT


def export_taichung(archive: ZipFile, output: Path) -> dict:
    members = [info for info in archive.infolist() if not info.is_dir()]
    csv_files = [info for info in members if Path(info.filename).suffix.lower() == ".csv"]
    if len(csv_files) != 1:
        raise CollectionError("官方壓縮檔須包含一份稅籍 CSV。")

    national = Counter(national_rows=0, missing_capital=0, missing_address=0)
    taichung = Counter(taichung_rows=0, missing_capital=0, missing_address=0)
    districts = dict.fromkeys(DISTRICTS, 0)
    organizations: Counter[str] = Counter()
    source_date = None

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".business-tax-", dir=output.parent) as temp:
        pending = Path(temp) / output.name
        with (
            archive.open(csv_files[0]) as source,
            io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as source_text,
            pending.open("w", encoding="utf-8-sig", newline="") as result,
        ):
            rows = csv.reader(source_text, strict=True)
            header = next(rows, [])
            required = ("營業地址", "統一編號", "資本額", "組織別名稱")
            if any(header.count(field) != 1 for field in required):
                raise CollectionError("官方 CSV 缺少必要欄位或必要欄位重複。")
            address_index, _, capital_index, organization_index = map(header.index, required)
            writer = csv.writer(result)
            writer.writerow(header)
            for record_number, row in enumerate(rows, start=1):
                if len(row) != len(header):
                    raise CollectionError(f"官方 CSV 第 {rows.line_num} 行欄位數不一致。")
                if record_number == 1 and SOURCE_DATE.fullmatch(row[0]) and not any(row[1:]):
                    source_date = row[0]
                    continue

                address = row[address_index]
                missing_address = not address.strip()
                missing_capital = not row[capital_index].strip()
                national["national_rows"] += 1
                national["missing_address"] += missing_address
                national["missing_capital"] += missing_capital
                district = taichung_district(address)
                if district is None:
                    continue

                writer.writerow(row)
                taichung["taichung_rows"] += 1
                taichung["missing_address"] += missing_address
                taichung["missing_capital"] += missing_capital
                districts[district] = districts.get(district, 0) + 1
                organizations[row[organization_index].strip() or "（空白）"] += 1

        if not national["national_rows"]:
            raise CollectionError("官方 CSV 沒有稅籍資料。")
        pending.replace(output)

    return {
        "output": str(output.resolve()),
        "source_date": source_date,
        "national": dict(national),
        "taichung": dict(taichung),
        "districts": districts,
        "organizations": dict(organizations.most_common()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="輸出 CSV 路徑")
    args = parser.parse_args()
    try:
        with ZipFile(io.BytesIO(download(SOURCE_URL, timeout=180))) as archive:
            summary = export_taichung(archive, args.output)
    except (CollectionError, OSError, BadZipFile, UnicodeError, csv.Error) as error:
        parser.exit(1, f"稅籍資料匯出失敗：{error}\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
