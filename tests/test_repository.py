import unittest

from smart_job_search.models import Company
from smart_job_search.repository import search_companies, summarize


def company(name, park, industry, address, products=""):
    return Company(114, 3, name, name, "", park, industry, address, "", products)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            company("A", "台中園區", "光電", "臺中市西屯區", "面板"),
            company("B", "后里園區", "積體電路", "臺中市后里區", "晶圓"),
            company("C", "二林園區", "精密機械", "彰化縣二林鎮", "機台"),
        ]

    def test_filters_are_and_across_groups(self):
        result = search_companies(
            self.rows, keywords=["晶圓"], parks=["后里"], cities=["臺中"]
        )
        self.assertEqual([item.company_name for item in result], ["B"])

    def test_values_within_group_are_or(self):
        result = search_companies(self.rows, parks=["后里", "二林"])
        self.assertEqual([item.company_name for item in result], ["B", "C"])

    def test_summary(self):
        summary = summarize(self.rows)
        self.assertEqual(summary["records"], 3)
        self.assertEqual(summary["parks"]["台中園區"], 1)


if __name__ == "__main__":
    unittest.main()

