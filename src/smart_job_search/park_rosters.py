"""Export the official Taichung and Nantun park rosters."""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import quote, urljoin

from smart_job_search.collector import _atomic_write, download

CTSP_URL = "https://www.ctsp.gov.tw/chinese/03-Intro/05-search.aspx?v=1&fr=1028&no=1033"
CITY_URL = "https://www.economic.taichung.gov.tw/2157564/post"
CITY_CSV = (
    "https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download"
    "?rid=f119159d-ee45-4d8f-aca6-48571e1b4c01"
)
CITY_NOTICE = "https://www.economic.taichung.gov.tw/3376021/post"
CTSP = "中部科學園區－臺中園區"
NANTUN = "南屯精密機械科技創新園區"
HEADERS = ("園區", "期別", "公司名稱", "園區廠址", "資本額", "來源網址", "名冊日期", "名冊日期依據")
COMPANY_COUNT_ALIASES = {
    "上銀科技股份有限公司營運總部": "上銀科技股份有限公司",
    "上銀科技股份有限公司精科二廠": "上銀科技股份有限公司",
}


def plain(markup: str) -> str:
    markup = re.sub(r"<!--.*?-->", "", markup, flags=re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", "", markup)).split())


def rows(table: str) -> list[list[str]]:
    return [
        re.findall(r"<td\b[^>]*>(.*?)</td>", row, flags=re.S | re.I)
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, flags=re.S | re.I)
    ]


def get_html(url: str) -> str:
    for attempt in range(3):
        try:
            return download(url, timeout=16).decode("utf-8-sig")
        except (OSError, RuntimeError, UnicodeError):
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def ctsp_page(page: int) -> tuple[int, int, int, list[tuple[str, str, str]]]:
    url = f"{CTSP_URL}&pageno={page}&pagesize=50"
    source = get_html(url)
    pager = re.search(r"第\s*(\d+)\s*/\s*(\d+)\s*頁\s*，\s*共\s*(\d+)\s*筆資料", plain(source))
    table = re.search(r'<table\b[^>]*id="contentarea"[^>]*>(.*?)</table>', source, re.S)
    if not pager or not table:
        raise ValueError(f"查詢頁缺少分頁資訊或名冊：{url}")
    current, pages, total = map(int, pager.groups())
    entries = []
    for cells in rows(table[1]):
        if not cells:
            continue
        if len(cells) != 4 or not (link := re.search(r'href="([^"]+)"', cells[1])):
            raise ValueError(f"無法讀取廠商資料列：{url}")
        entries.append((plain(cells[1]), plain(cells[2]), urljoin(url, unescape(link[1]))))
    if current != page or len(entries) != min(50, total - 50 * (page - 1)):
        raise ValueError(f"查詢頁頁碼或筆數不符：{url}")
    return current, pages, total, entries


def ctsp_detail(entry: tuple[str, str, str]) -> tuple[tuple[str, ...], str]:
    name, _, url = entry
    address = capital = issue = ""
    try:
        for _ in range(3):
            source = get_html(url)
            fields = {
                key: plain(value)
                for key, value in re.findall(
                    r'<span\b[^>]*id="[^"]+_dv_(F_ADDRC|TOT_AMT)"[^>]*>(.*?)</span>',
                    source,
                    re.S,
                )
            }
            if fields:
                break
        if not fields:
            raise ValueError("明細缺少預期欄位")
        address, capital = fields.get("F_ADDRC", ""), fields.get("TOT_AMT", "")
    except (OSError, RuntimeError, ValueError) as error:
        issue = f"{name} 明細 {url} ({error})"
    return (CTSP, "", name, address, capital, url, "", ""), issue


def ctsp_roster() -> tuple[list[tuple[str, ...]], list[str]]:
    _, page_count, expected, entries = ctsp_page(1)
    issues = []
    for page in range(2, page_count + 1):
        try:
            _, pages, total, found = ctsp_page(page)
            if (pages, total) != (page_count, expected):
                raise ValueError("官網分頁總數在蒐集期間變動")
            entries.extend(found)
        except (OSError, RuntimeError, ValueError) as error:
            issues.append(f"中科查詢第 {page} 頁：{error}")
    if len({item[2] for item in entries}) != expected:
        issues.append(f"中科查詢可驗證的明細網址共 {len({item[2] for item in entries})}/{expected} 筆")
    selected = [entry for entry in entries if entry[1] in {"台中園區", "臺中園區"}]
    if not selected:
        raise ValueError("中科查詢無臺中園區廠商")
    print(f"CTSP source pages={page_count}, all parks={len(entries)}, Taichung={len(selected)}", flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(ctsp_detail, selected))
    issues.extend(issue for _, issue in results if issue)
    return [record for record, _ in results], issues


def factory_sites(address: str) -> list[str]:
    """Separate distinct door numbers while retaining multi-floor premises."""
    parts = address.split("、")
    initial = re.fullmatch(r"(.+[路街巷弄])(\d+(?:-\d+)?(?:之\d+)?)(號.*)?", parts[0])
    if len(parts) == 1 or not initial:
        return [address]
    street, door, suffix = initial.groups()
    sites = [parts[0] if suffix else parts[0] + "號"]
    district = re.match(r".+?區(?:[^路街]+里)?", street)
    for part in parts[1:]:
        next_site = re.fullmatch(r"(.*?[路街巷弄])?(\d+(?:-\d+)?(?:之\d+)?)號(.*)", part)
        if next_site:
            next_street, next_door, next_suffix = next_site.groups()
            if next_street and district and not next_street.startswith(("臺中市", "台中市")):
                next_street = district[0] + next_street
            if (next_street and next_street != street) or next_door != door:
                street = next_street or street
                door = next_door
                sites.append(f"{street}{next_door}號{next_suffix}")
                continue
        sites[-1] += "、" + part
    return sites


def company_name(registered_name: str) -> str:
    """Return the company name for counting, keeping roster rows intact."""
    if registered_name in COMPANY_COUNT_ALIASES:
        return COMPANY_COUNT_ALIASES[registered_name]
    match = re.fullmatch(r"(.+?有限公司(?:中科園區分公司|台灣分公司|臺灣分公司)?).+廠", registered_name)
    return match[1] if match else registered_name


def city_roster() -> tuple[list[tuple[str, ...]], list[str]]:
    source = get_html(CITY_URL)
    article = re.search(r'<article\b[^>]*id="cpArticle"[^>]*>(.*?)</article>', source, re.S)
    if not article:
        raise ValueError("市府頁缺少廠商名冊")
    updated = re.search(r"最後異動日期[：:]\s*(\d{4}-\d{2}-\d{2})", plain(source))
    roster_date = updated[1] if updated else ""
    date_basis = "市府網頁最後異動日期" if roster_date else ""
    issues = []
    handout = ""
    try:
        notice = get_html(CITY_NOTICE)
        link = re.search(r'href="([^"]*/標準廠房第12次出租手冊\.pdf)"', notice)
        if not link:
            raise ValueError("缺少第 12 次官方出租手冊連結")
        handout = quote(urljoin(CITY_NOTICE, link[1]), safe=":/%")
        if not download(handout, timeout=25).startswith(b"%PDF-"):
            raise ValueError("附件內容不是 PDF")
    except (OSError, RuntimeError, ValueError) as error:
        issues.append(f"二期標準廠房官方附件：{error}")
        handout = ""

    official_pairs = set()
    try:
        raw = download(CITY_CSV, timeout=25)
        # The directory export can end mid-row. Match only complete lines.
        complete, _, _ = raw.rpartition(b"\n")
        try:
            data = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            data = complete.decode("utf-8-sig")
            issues.append("市府開放資料 CSV 下載內容末列截斷；市府網頁三份名冊另已逐列讀取")
        reader = csv.DictReader(io.StringIO(data.lstrip("\ufeff")))
        if not {"工廠名稱", "廠址"}.issubset(reader.fieldnames or ()):
            raise ValueError("附件欄位與預期不符")
        official_pairs = {
            (re.sub(r"\s+", "", item["工廠名稱"]), re.sub(r"\s+", "", item["廠址"]))
            for item in reader if item.get("工廠名稱") and item.get("廠址")
        }
    except (OSError, RuntimeError, ValueError) as error:
        issues.append(f"市府開放資料名錄附件：{error}")

    records = []
    for label, phase in (("一期廠商名冊", "一期"), ("二期廠商名冊", "二期"), ("標準廠房廠商名冊", "二期（標準廠房）")):
        table = re.search(rf"{label}.*?<table\b[^>]*>(.*?)</table>", article[1], re.S)
        if not table:
            issues.append(f"市府未取得{label}")
            continue
        numbering = []
        for cells in rows(table[1]):
            if len(cells) < 3 or not plain(cells[0]).isdigit():
                continue
            numbering.append(int(plain(cells[0])))
            name, address = plain(cells[1]), plain(cells[2])
            sources = [CITY_URL]
            if (re.sub(r"\s+", "", name), re.sub(r"\s+", "", address)) in official_pairs:
                sources.append(CITY_CSV)
            if handout and label == "標準廠房廠商名冊":
                sources.append(handout)
            for site in factory_sites(address):
                records.append((NANTUN, phase, name, site, "", " | ".join(sources), roster_date, date_basis))
        print(f"{label}: {len(numbering)}", flush=True)
        if not numbering or numbering != list(range(1, max(numbering) + 1)):
            issues.append(f"市府{label}的編號有缺漏")
    return records, issues


def print_totals(records: list[tuple[str, ...]]) -> None:
    for park in (CTSP, NANTUN):
        park_rows = [record for record in records if record[0] == park]
        counts = Counter(record[1] for record in park_rows)
        companies = {company_name(record[2]) for record in park_rows}
        print(f"{park}: {len(companies)} 公司 / {len(park_rows)} 筆 {dict(counts)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    paths = parser.add_mutually_exclusive_group(required=True)
    paths.add_argument("--output", type=Path, help="蒐集名冊並輸出 CSV")
    paths.add_argument("--input", type=Path, help="讀取已匯出的名冊 CSV 並重算統計")
    args = parser.parse_args()
    if args.input:
        try:
            with args.input.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.reader(handle)
                if tuple(next(reader, ())) != HEADERS:
                    parser.error("名冊 CSV 欄位與預期不符")
                records = [tuple(row) for row in reader]
                if any(len(row) != len(HEADERS) for row in records):
                    parser.error("名冊 CSV 資料列欄位數與表頭不符")
        except (OSError, UnicodeError, csv.Error) as error:
            parser.error(f"無法讀取名冊 CSV：{error}")
        print_totals(records)
        return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        ctsp_future = pool.submit(ctsp_roster)
        city_future = pool.submit(city_roster)
        ctsp, ctsp_issues = ctsp_future.result()
        city, city_issues = city_future.result()
    records = list(dict.fromkeys(ctsp + city))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(HEADERS)
    writer.writerows(records)
    _atomic_write(args.output, stream.getvalue().encode("utf-8-sig"))
    print_totals(records)
    for issue in ctsp_issues + city_issues:
        print(issue, file=sys.stderr)
    print(args.output.resolve())
    return 1 if ctsp_issues or city_issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
