from __future__ import annotations

import csv
import io
import json
import shutil
import ssl
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from smart_job_search.models import Company


DEFAULT_SOURCE_URL = (
    "https://mas.nstc.gov.tw/OPENDATA/"
    "GetFile?fileodr=0&format=csv&serialno=192"
)
SOURCE_PAGE_URL = "https://data.gov.tw/dataset/41197"

SOURCE_FIELDS = {
    "統計年度": "stat_year_roc",
    "統計月份": "stat_month",
    "廠商代碼": "company_code",
    "廠商名稱": "company_name",
    "廠商名稱(英)": "company_name_en",
    "基地別": "park",
    "主產業": "industry",
    "地址": "address",
    "電話": "phone",
    "產品描述": "products",
}


class CollectionError(RuntimeError):
    """Raised when official data cannot be downloaded or validated."""


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Some Taiwanese government certificates fail OpenSSL's optional strict
    # legacy-extension check while still validating against the trust store.
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _download_with_urllib(url: str, timeout: int) -> bytes:
    request = Request(
        url,
        headers={
            "User-Agent": "smart-job-search/1.0 (+https://data.gov.tw/dataset/41197)",
            "Accept": "text/csv,application/csv,*/*;q=0.8",
        },
    )
    with urlopen(request, timeout=timeout, context=_ssl_context()) as response:
        return response.read()


def _download_with_curl(url: str, timeout: int) -> bytes:
    curl = shutil.which("curl")
    if not curl:
        raise CollectionError("找不到 curl，且 Python 無法與官方資料站建立 TLS 連線。")
    with tempfile.TemporaryDirectory(prefix="smart-job-search-") as temp_dir:
        output = Path(temp_dir) / "source.csv"
        command = [
            curl,
            "--location",
            "--fail",
            "--silent",
            "--show-error",
            "--connect-timeout",
            str(min(timeout, 30)),
            "--max-time",
            str(timeout),
            "--output",
            str(output),
            url,
        ]
        completed = subprocess.run(command, capture_output=True, text=True, errors="replace", check=False)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"curl exit code {completed.returncode}"
            raise CollectionError(f"官方資料下載失敗：{detail}")
        return output.read_bytes()


def download(url: str = DEFAULT_SOURCE_URL, timeout: int = 60) -> bytes:
    try:
        return _download_with_urllib(url, timeout)
    except (OSError, ssl.SSLError, URLError) as urllib_error:
        try:
            return _download_with_curl(url, timeout)
        except CollectionError as curl_error:
            raise CollectionError(
                f"官方資料下載失敗（Python: {urllib_error}; curl: {curl_error}）"
            ) from curl_error


def decode_csv(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CollectionError("官方 CSV 不是支援的 UTF-8、CP950 或 Big5 編碼。")


def parse_companies(
    raw: bytes,
    *,
    source_url: str = DEFAULT_SOURCE_URL,
    collected_at: str | None = None,
) -> list[Company]:
    collected_at = collected_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    reader = csv.DictReader(io.StringIO(decode_csv(raw), newline=""))
    headers = set(reader.fieldnames or ())
    missing = set(SOURCE_FIELDS) - headers
    if missing:
        raise CollectionError(f"官方 CSV 缺少欄位：{', '.join(sorted(missing))}")

    companies: list[Company] = []
    seen_codes: set[str] = set()
    for line_number, source_row in enumerate(reader, start=2):
        values = {
            target: (source_row.get(source) or "").strip()
            for source, target in SOURCE_FIELDS.items()
        }
        if not values["company_code"] or not values["company_name"]:
            raise CollectionError(f"官方 CSV 第 {line_number} 列缺少廠商代碼或名稱。")
        if values["company_code"] in seen_codes:
            raise CollectionError(f"官方 CSV 有重複廠商代碼：{values['company_code']}")
        seen_codes.add(values["company_code"])
        try:
            company = Company(
                stat_year_roc=int(values["stat_year_roc"]),
                stat_month=int(values["stat_month"]),
                company_code=values["company_code"],
                company_name=values["company_name"],
                company_name_en=values["company_name_en"],
                park=values["park"],
                industry=values["industry"],
                address=values["address"],
                phone=values["phone"],
                products=values["products"],
                source_url=source_url,
                collected_at=collected_at,
            )
        except ValueError as error:
            raise CollectionError(f"官方 CSV 第 {line_number} 列期別格式錯誤。") from error
        companies.append(company)

    if not companies:
        raise CollectionError("官方 CSV 沒有任何廠商資料。")
    return companies


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


def _companies_csv(companies: list[Company]) -> bytes:
    buffer = io.StringIO(newline="")
    fields = list(companies[0].to_dict())
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(company.to_dict() for company in companies)
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def collect(
    data_dir: Path,
    *,
    source_url: str = DEFAULT_SOURCE_URL,
    timeout: int = 60,
) -> dict[str, object]:
    raw = download(source_url, timeout)
    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    companies = parse_companies(raw, source_url=source_url, collected_at=collected_at)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    raw_path = data_dir / "raw" / f"ctsp_companies_{stamp}.csv"
    csv_path = data_dir / "processed" / "ctsp_companies.csv"
    json_path = data_dir / "processed" / "ctsp_companies.json"
    metadata_path = data_dir / "processed" / "metadata.json"

    _atomic_write(raw_path, raw)
    _atomic_write(csv_path, _companies_csv(companies))
    _atomic_write(
        json_path,
        json.dumps(
            [company.to_dict() for company in companies],
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8"),
    )
    periods = sorted({f"{company.stat_year_roc:03d}-{company.stat_month:02d}" for company in companies})
    gregorian_periods = sorted(
        {f"{company.stat_year_roc + 1911:04d}-{company.stat_month:02d}" for company in companies}
    )
    metadata: dict[str, object] = {
        "schema_version": "1.0.0",
        "source_name": "中部科學園區管理局核准入區廠商一覽",
        "source_page_url": SOURCE_PAGE_URL,
        "source_download_url": source_url,
        "collected_at": collected_at,
        "record_count": len(companies),
        "data_periods_roc": periods,
        "data_periods_gregorian": gregorian_periods,
        "raw_file": str(raw_path),
    }
    _atomic_write(
        metadata_path,
        json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    return metadata

