"""Only synthetic inputs. Exercise the control workbook and review CLI together."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_workbook import edit_cells, legacy_book
import review
import sources
import workbook


QUOTE = {"D13": 94500, "F13": "已确认", "G13": "合成报价记录", "H13": "Q1"}
RATIO = {"F5": "通过", "H5": "基准价比例", "C6": "仅结果两位", "F6": 30,
         "H6": "合成计分规则", "D16": 80000, "E16": 90000, "F16": 94500,
         "B18": "方案", "C18": 50, "D18": 30, "E18": 40, "F18": 48,
         "B19": "业绩", "C19": 20, "D19": 10, "E19": 20, "F19": 20}


class ScoreJourney(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.seq = 0

    def book(self, scoring, facts=QUOTE, evidence=None):
        self.seq += 1
        path = self.root / f"{self.seq}.xlsx"
        sheets = {"模拟评审": scoring, "共用事实": facts}
        if evidence:
            sheets["证据"] = evidence
        edit_cells(workbook.TEMPLATE, path, sheets)
        return path

    def cli(self, path, data=None, code=0):
        cmd = [sys.executable, "-B", str(Path(review.__file__).with_name("tender.py")),
               "review", "--control", str(path)]
        if data is not None:
            payload = self.root / "input.json"
            payload.write_text(json.dumps(data), encoding="utf-8")
            cmd += ["--data", str(payload)]
        before = sources.sha256(path)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, proc.stderr or proc.stdout)
        self.assertEqual(sources.sha256(path), before)
        return json.loads(proc.stdout)

    def test_three_scenarios_from_inputs_ignore_cache(self):
        report = self.cli(self.book(dict(RATIO, C10=("1", 1), H33=("4", 4), C36=("1", 1))))
        self.assertEqual(report["eligibility"], "通过")
        self.assertEqual(report["control_review"]["selected"], "常规")
        self.assertEqual([(x["label"], x["price"], x["conditional_total"]) for x in report["scenarios"]],
                         [("保守", "25.40", "65.40"), ("常规", "28.57", "88.57"), ("充分", "30.00", "98.00")])
        self.assertEqual(report["scenarios"][1]["basis"], RATIO["H6"])
        self.assertEqual(report["control_review"]["quote_basis"], QUOTE["G13"])
        self.assertIn("批准", report["scope"])

    def test_one_scenario_manual_zero_without_ratio_or_quote(self):
        manual = {"F5": "假设通过", "H5": "手填价格分", "F6": 25, "H6": "合成规则",
                  "E17": 0, "B18": "其他", "C18": 75, "E18": 0}
        report = self.cli(self.book(manual, {}), code=1)
        self.assertEqual(report["eligibility"], "假设通过")
        self.assertEqual([s["conditional_total"] for s in report["scenarios"]], ["0.00"])
        self.assertEqual(report["scenarios"][0]["method"], "manual")

    def test_pending_or_failed_does_not_release_a_total(self):
        for value in ("待核", "未通过", None, ("1", "通过")):
            with self.subTest(value=value):
                result = review.evaluate({}, control=self.book(dict(RATIO, F5=value)))
                self.assertNotEqual(result["eligibility"], "通过")
                self.assertEqual(result["status"], "partial")
                self.assertFalse(any(s["conditional_total"] for s in result["scenarios"]))

    def test_bad_scenario_does_not_block_other_columns(self):
        for value in (None, -1, 51, ("40", 40), "40"):
            with self.subTest(value=value):
                report = review.evaluate({}, control=self.book(dict(RATIO, E18=value)))
                self.assertIn("E18", " ".join(report["issues"]))
                self.assertEqual([s["label"] for s in report["scenarios"]], ["保守", "充分"])

    def test_no_borrowed_quote_or_basis(self):
        for row, changes in (({}, {"F13": "待确认"}), ({}, {"F13": "confirmed"}),
                             ({}, {"G13": " "}), ({}, {"D13": ("1", 94500)}),
                             ({}, {"E13": "万元"}), ({"H6": None}, {}), ({"H6": ("1", "来源")}, {}),
                             ({"C6": "四舍五入"}, {}), ({"C5": None}, {}), ({"F6": -1}, {})):
            with self.subTest(row=row, changes=changes):
                report = review.evaluate({"facts": [{"key": "total", "value": 94500, "unit": "元",
                                         "status": "confirmed", "source": "合成"}]},
                                         control=self.book({**RATIO, **row}, {**QUOTE, **changes}))
                self.assertTrue(report["issues"])
                self.assertFalse(any(x["conditional_total"] for x in report.get("scenarios", [])))

    def test_rounding_step_and_price_ceiling(self):
        report = self.cli(self.book(dict(RATIO, C6="中间保留两位", F16=100000)))
        self.assertEqual([x["price"] for x in report["scenarios"]], ["25.50", "28.50", "30.00"])
        # 1 / 48 * 30 is exactly 0.625. Rounding the recurring quotient prematurely drops a cent.
        half = self.cli(self.book(dict(RATIO, E16=1), dict(QUOTE, D13=48)))
        self.assertEqual(half["scenarios"][1]["price"], "0.63")

    def test_dual_inputs_disclose_differences_and_veto(self):
        data = {"eligibility": [{"id": "Q", "status": "未通过", "basis": "合成否决记录"}],
                "simulation": {"maximum": 100, "caps": {"price": 30, "方案": 50, "业绩": 20},
                               "scenarios": [{"label": "常规", "method": "ratio-end", "base": 90001,
                                              "scores": {"方案": 39, "业绩": 20}, "basis": "另一合成依据"}]}}
        report = self.cli(self.book(RATIO), data, code=1)
        self.assertEqual(report["eligibility"], "未通过")
        self.assertFalse(any(s["conditional_total"] for s in report["scenarios"]))
        self.assertFalse(any(s["conditional_total"] for s in report["control_review"]["scenarios"]))
        for field in ("JSON", "资格", "基准价", "非价格", "依据"):
            self.assertIn(field, " ".join(report["issues"]))

    def test_matching_inputs_then_stale_json_quote(self):
        book = self.book(RATIO)
        config = {"maximum": 100, "caps": {"price": 30, "方案": 50, "业绩": 20},
                  "scenarios": [{"label": label, "method": "ratio-end", "base": RATIO[c + "16"],
                                 "scores": {"方案": RATIO[c + "18"], "业绩": RATIO[c + "19"]},
                                 "basis": RATIO["H6"]} for c, label in zip("DEF", ("保守", "常规", "充分"))]}
        same = self.cli(book, {"simulation": config})
        self.assertEqual(same["scenarios"], same["control_review"]["scenarios"])
        config["scenarios"][0]["quote"] = 10
        changed = self.cli(book, {"simulation": config}, code=1)
        self.assertIn("保守", " ".join(changed["issues"]))
        self.assertEqual(changed["control_review"]["scenarios"][0]["conditional_total"], "65.40")

    def test_blank_template_is_not_a_success_and_invalidated_totals_stay_empty(self):
        empty = self.cli(self.book({}, {}), code=1)
        self.assertEqual(len(empty["issues"]), 1)
        self.assertNotIn("scenarios", empty)
        report = self.cli(self.book({"C11": "适用"}), code=1)
        self.assertIn("分摊", " ".join(report["issues"]))
        incomplete = self.cli(self.book(dict(RATIO, B19="方 案")), code=1)
        self.assertIn("B19", " ".join(incomplete["issues"]))
        self.assertEqual(incomplete["scenarios"], [])

    def test_fact_only_legacy_and_expiry_day(self):
        book = self.book({}, evidence={"B8": "E", "J8": "2030-01-01"})
        report = self.cli(book, {"as_of": "2030-01-01"})
        self.assertEqual(report["fact_count"], 1)
        self.assertNotIn("scenarios", report)
        self.assertTrue(review.evaluate({"as_of": "2030-01-02"}, control=book)["issues"])
        malformed = self.book({}, evidence={"B8": "E", "J8": "2030-01-01待核"})
        self.assertIn("期限待核", " ".join(review.evaluate({"as_of": "2030-01-01"}, control=malformed)["issues"]))
        self.assertEqual(review.evaluate({"as_of": "2030-01-01"}, control=self.book({}, {}))["status"], "partial")
        old = self.root / "legacy.xlsx"
        legacy_book(old)
        self.assertNotIn("scenarios", self.cli(old, {"facts": [{"key": "A", "value": 1,
                         "status": "已确认", "source": "合成"}]}))

    def test_missing_member_details_and_duplicate_or_undated_contracts(self):
        p = {"id": "L", "name": "甲", "firm": "乙", "role": "主办"}
        for missing in ("name", "role", "firm"):
            other = dict(p)
            del other[missing]
            report = review.evaluate({"rosters": [{"label": "甲", "members": [p]},
                                                  {"label": "乙", "members": [other]}]})
            self.assertTrue(report["issues"])
        self.assertTrue(review.evaluate({"rosters": [{"label": "甲", "members": [None]}]})["issues"])
        rows = [{"id": str(i), "group": "A", "eligible": True, "basis": "合成", "contract_ref": k}
                for i, k in enumerate(("Ｘ 1", "x1", "X2", "X3"))]
        rows[3]["date"] = "2030-01-01"
        result = review.portfolio({"weights": {"A": 1}, "cap": 3, "candidates": rows, "end": "2030-01-01"})
        self.assertEqual(result["considered"], ["3"])
        self.assertEqual(len(result["excluded"]), 3)

    def test_json_alone_cannot_confirm_pending_facts_or_qualification(self):
        data = {"simulation": {"maximum": 100, "caps": {"price": 25, "方案": 75},
                "scenarios": [{"label": "常规", "method": "ratio-end", "quote": 100, "base": 90,
                               "scores": {"方案": 55}, "basis": "合成依据"}]}}
        self.assertIsNone(review.evaluate(data)["scenarios"][0]["conditional_total"])
        data["eligibility"] = [{"id": "Q", "status": "通过", "basis": "合成资格参考"}]
        data["facts"] = [{"key": "total", "value": 100, "unit": "元", "status": "待确认", "source": "合成报价"}]
        pending = review.evaluate(data)
        self.assertTrue(pending["issues"])
        self.assertIsNone(pending["scenarios"][0]["conditional_total"])
