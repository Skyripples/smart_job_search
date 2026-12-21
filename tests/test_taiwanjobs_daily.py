import csv
import io
import json
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from smart_job_search import taiwanjobs_daily as daily
from smart_job_search.park_rosters import CTSP, NANTUN
from smart_job_search.taiwanjobs import LIST_FIELDS, district_url
from smart_job_search.taiwanjobs_company_match import TAX_FIELDS
from smart_job_search.taiwanjobs_tax_id_match import FETCHED, read_cache


def district_results():
    results = []
    for district, zipno in daily.DISTRICT_ZIP.items():
        row = dict.fromkeys(LIST_FIELDS, "")
        row.update(COMPNAME="測試公司", OCCU_DESC="職缺", CITYNAME=f"台中市{district}",
                   URL_QUERY=f"https://job.taiwanjobs.gov.tw/Internet/jobwanted/JobDetail.aspx?EMPLOYER_ID=77&HIRE_ID={zipno}")
        details = {"district": district, "zipno": zipno, "request_url": district_url(zipno),
                   "received_count": 1, "status": "已取得", "limit_reached": False}
        results.append((details, [row]))
    return results


class TaiwanJobsDailyTests(unittest.TestCase):
    def test_shared_collection_monthly_cache_and_guarded_history(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            roster, source = root / "roster.csv", root / "tax.zip"
            roster.write_text("園區,期別,公司名稱,園區廠址\n"
                              f"{CTSP},,其他廠商,臺中市西屯區科園一路１號\n"
                              f"{NANTUN},一期,其他廠商,臺中市南屯區精科一路２號\n", encoding="utf-8")
            content = io.StringIO(newline="")
            writer = csv.DictWriter(content, TAX_FIELDS)
            writer.writeheader()
            writer.writerow({"營業人名稱": "測試公司", "統一編號": "01234567", "營業地址": "臺中市西區其他路1號"})
            with ZipFile(source, "w") as archive:
                archive.writestr("BGMOPEN1.csv", content.getvalue())
            data, cache = root / "processed", root / "cache"
            month = "2026-12"
            results = district_results()
            with (patch.object(daily, "collect_districts", return_value=results) as collect,
                  patch("smart_job_search.taiwanjobs.fetch_job_rows", side_effect=AssertionError("duplicated Nantun request")),
                  patch("smart_job_search.taiwanjobs_ctsp.fetch_job_rows", side_effect=AssertionError("duplicated CTSP request"))):
                first = daily.update(data, roster, cache, month, source)
                collect.assert_called_once_with()
            self.assertEqual(first["status"], "updated")
            self.assertEqual(first["city_job_count"], 29)
            self.assertEqual(first["city_company_match_rate"], 1.0)
            self.assertFalse(first["tax_cache"]["cache_hit"])
            self.assertEqual(first["changes"]["added"], 29)
            self.assertEqual(first["employer_profiles_requested"], 0)
            with (patch.object(daily, "collect_districts", return_value=results),
                  patch.object(daily, "download", side_effect=AssertionError("monthly ZIP already cached"))):
                second = daily.update(data, roster, cache, month)
            self.assertEqual(second["status"], "updated")
            self.assertTrue(second["tax_cache"]["cache_hit"])
            self.assertEqual(second["changes"]["continued"], 29)
            self.assertEqual(second["changes"]["changed"], 0)
            files = [data / name for name in (*daily.DAILY_FEEDS.values(), "taiwanjobs_history.sqlite3")]
            before = {file: file.read_bytes() for file in files}
            for info in ({"received_count": None, "status": "未取得", "error": "模擬來源故障"},
                         {"received_count": 0}, {"received_count": 1000, "limit_reached": True}):
                incomplete = [({**results[0][0], **info}, []), *results[1:]]
                with (patch.object(daily, "collect_districts", return_value=incomplete),
                      patch.object(daily, "collect_ctsp", side_effect=AssertionError("failed city should stop pipeline"))):
                    failed = daily.update(data, roster, cache, month)
                self.assertEqual(failed["status"], "kept_previous")
                self.assertIsNone(failed["changes"])
                self.assertEqual(before, {file: file.read_bytes() for file in files})
            with closing(sqlite3.connect(files[-1])) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM city_runs").fetchone(), (2,))
                self.assertEqual(db.execute("SELECT kind, COUNT(*) FROM city_events GROUP BY kind").fetchall(), [("added", 29)])

    def test_employer_cache_recovers_recent_confirmed_number_from_city_feed(self):
        with TemporaryDirectory() as directory:
            cache = Path(directory) / "employers.json"
            city = [{
                "source_record": {"URL_QUERY": "https://job.taiwanjobs.gov.tw/?EMPLOYER_ID=77"},
                "employer_tax_id_lookup": {
                    "employer_id": "77", "status": "有統編但查無稅籍", "tax_id": "01234567", "checked_at": time.time(),
                },
            }]
            daily.seed_employer_cache(cache, city)
            result = read_cache(cache)["77"]
            self.assertEqual(result["tax_id"], "01234567")
            self.assertEqual(result["status"], FETCHED)
