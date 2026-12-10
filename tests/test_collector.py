import csv
import io
import unittest

from smart_job_search.collector import CollectionError, decode_csv, parse_companies


HEADERS = [
    "統計年度",
    "統計月份",
    "廠商代碼",
    "廠商名稱",
    "廠商名稱(英)",
    "基地別",
    "主產業",
    "地址",
    "電話",
    "產品描述",
]


def sample_csv(rows):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=HEADERS)
    writer.writeheader()
    writer.writerows(rows)
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


class CollectorTests(unittest.TestCase):
    def test_decode_cp950(self):
        self.assertEqual(decode_csv("中科".encode("cp950")), "中科")

    def test_parse_and_normalize(self):
        raw = sample_csv(
            [
                {
                    "統計年度": "114",
                    "統計月份": "03",
                    "廠商代碼": " C0001 ",
                    "廠商名稱": "測試公司",
                    "廠商名稱(英)": "Test Inc.",
                    "基地別": "台中園區",
                    "主產業": "光電",
                    "地址": "臺中市",
                    "電話": "04-12345678",
                    "產品描述": "面板",
                }
            ]
        )
        result = parse_companies(raw, collected_at="2026-01-01T00:00:00+00:00")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].company_code, "C0001")
        self.assertEqual(result[0].stat_month, 3)

    def test_reject_duplicate_code(self):
        row = {key: "x" for key in HEADERS}
        row.update({"統計年度": "114", "統計月份": "03", "廠商代碼": "C1"})
        with self.assertRaises(CollectionError):
            parse_companies(sample_csv([row, row]))


if __name__ == "__main__":
    unittest.main()

