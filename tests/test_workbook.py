"""Synthetic checks for private, versioned team spreadsheet handoffs."""
from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import sources
import workbook as w


def pack(path, parts):
    with ZipFile(path, "x", compression=8) as z:
        for name, data in parts.items():
            z.writestr(name, data)


def edit_cells(original, path, sheets):
    """Represent isolated editor changes on a disposable file."""
    _, parts = w._load(original)
    paths = w._sheets(parts)
    for sheet, changes in sheets.items():
        root = w._xml(parts, paths[sheet])
        cells = {c.get("r"): c for c in root.iter(w.X + "c")}
        for ref, value in changes.items():
            cell = cells[ref]
            cell[:] = []
            cell.attrib.pop("t", None)
            if value is None:
                continue
            if isinstance(value, str):
                cell.set("t", "str")
            if isinstance(value, tuple):
                cell.set("t", "str")
                ET.SubElement(cell, w.X + "f").text = value[0]
                value = value[1]
            ET.SubElement(cell, w.X + "v").text = str(value)
        parts[paths[sheet]] = ET.tostring(root)
    pack(path, parts)


def legacy_book(path):
    book = ET.Element(w.X + "workbook")
    names = ET.SubElement(book, w.X + "sheets")
    rels = ET.Element("Relationships")
    parts = {}
    for i in range(4):
        key = f"rId{i + 1}"
        target = f"worksheets/sheet{i + 1}.xml"
        ET.SubElement(names, w.X + "sheet", {"name": f"小组{i}", w.R: key})
        ET.SubElement(rels, "Relationship", {"Id": key, "Target": target})
        doc = ET.Element(w.X + "worksheet")
        data = ET.SubElement(doc, w.X + "sheetData")
        for row_num, record in enumerate([
            ["序号", "文件或事项", "性质", "具体要求", "签署或交接", "采购文件依据", "当前状态", "责任人"],
            [f"00{i}", f"任务{i}", "资格", "核验批准日期", "共同确认", "模拟样本", "已确认", "经办甲"],
        ], 3):
            row = ET.SubElement(data, w.X + "row", r=str(row_num))
            for j, value in enumerate(record):
                c = ET.SubElement(row, w.X + "c", r=f"{chr(65+j)}{row_num}", t="str")
                ET.SubElement(c, w.X + "v").text = value
        parts["xl/" + target] = ET.tostring(doc)
    parts["xl/workbook.xml"] = ET.tostring(book)
    parts["xl/_rels/workbook.xml.rels"] = ET.tostring(rels)
    pack(path, parts)


class WorkbookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / "copy.xlsx"
        self.sheet = self.root / "hand.xlsx"
        self.csv = self.root / "requirements.csv"

    def requirements(self, *ids):
        rows = []
        for rid in ids:
            row = dict.fromkeys(sources.COLUMNS, "测试")
            row.update(requirement_id=rid, requirement="更新证照", status="已确认",
                       ambiguity_or_clarification="")
            rows.append(row)
        sources.write_requirements(self.csv, rows)
        return rows

    def test_asset_examples_are_inert_and_portable(self):
        raw, parts = w._load(w.TEMPLATE)
        data = w.read_control(w.TEMPLATE)
        self.assertEqual(data["summary"]["task_count"], 0)
        self.assertEqual(data["summary"]["example_count"], 43)
        self.assertEqual(data["issues"], [])
        self.assertTrue(all(not f["status"] and f["value"] == "" for f in data["facts"]))
        self.assertFalse(any(p.startswith(("docProps/", "xl/media/", "xl/externalLinks/")) for p in parts))
        self.assertNotIn(b'TargetMode="External"', b"".join(parts.values()))
        for tab, part in w._sheets(parts).items():
            if tab not in w.HEADERS:
                continue
            sheet = w._xml(parts, part)
            self.assertIsNotNone(sheet.find(w.X + "autoFilter"))
            self.assertEqual(next(sheet.iter(w.X + "pane")).get("topLeftCell"), "D8")
            self.assertIsNotNone(sheet.find(w.X + "dataValidations"))
        report = w.build(self.output, examples=True)
        self.assertEqual(report["summary"], data["summary"])
        self.assertEqual(sha256(raw).hexdigest(), sources.sha256(w.TEMPLATE))

    def test_empty_control_is_not_a_frozen_ledger(self):
        report = w.build(self.output)
        self.assertEqual(report["tasks"], [])
        self.assertEqual(report["execution"], [])
        self.assertEqual(report["summary"]["confirmed_facts"], 0)
        self.assertEqual(report["sha256"], sources.sha256(self.output))

    def test_legacy_four_tabs_no_unintended_approval_or_new_number(self):
        legacy_book(self.sheet)
        prior = w.read_control(self.sheet)
        self.assertEqual(prior["summary"]["task_count"], 4)
        actual = w.build(self.output, source=self.sheet)
        self.assertEqual(prior["tasks"], actual["tasks"])
        self.assertEqual(actual["tasks"][0]["status"], "已确认")
        self.assertEqual(actual["tasks"][0]["id"], "000")
        self.assertEqual(actual["tasks"][0]["origin"], "小组0")
        self.assertEqual(actual["summary"]["example_count"], 0)
        self.assertEqual(prior["sha256"], sources.sha256(self.sheet))
        self.assertFalse(actual["execution"])

    def test_add_missing_requirements_but_keep_manual_progress(self):
        self.requirements("Q1")
        prior = self.root / "first.xlsx"
        before = w.build(prior, requirements=self.csv)
        self.assertEqual(before["tasks"][0]["status"], "待办")
        edit_cells(prior, self.sheet, {"分工": {"E8": "乙", "F8": "待补件", "K8": "保留既有决定",
                                              "B11": "T7", "C11": "手填任务", "D11": "本案", "N11": "Q2，Q3"}})
        original = w.read_control(self.sheet)
        self.requirements("Q1", "Q2", "Q3", "Q4")
        report = w.build(self.output, source=self.sheet, requirements=self.csv)
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["tasks"][:2], original["tasks"])
        self.assertEqual(report["additions"], ["Q4"])
        self.assertEqual(report["summary"]["task_count"], 3)
        self.assertEqual(w.build(source=self.output, requirements=self.csv)["additions"], [])
        self.assertEqual(sources.sha256(self.sheet), original["sha256"])
        old, new = w._load(self.sheet)[1], w._load(self.output)[1]
        for name in ("xl/styles.xml", "xl/worksheets/sheet5.xml", "xl/worksheets/sheet6.xml"):
            self.assertEqual(old[name], new[name])

    def test_partial_last_row_is_flagged_but_does_not_hide_free_rows(self):
        edit_cells(w.TEMPLATE, self.sheet, {"分工": {"F507": "待补件"}})
        self.requirements("Q1")
        updated = w.build(self.output, source=self.sheet, requirements=self.csv)
        self.assertEqual(updated["additions"], ["Q1"])
        self.assertTrue(any("507" in m for m in updated["issues"]))
        self.assertEqual(updated["summary"]["task_count"], 1)

    def test_new_or_removed_source_never_changes_approved_task_in_place(self):
        rows = self.requirements("Q1", "Q2", "Q3")
        before = w.build(self.sheet, requirements=self.csv)["tasks"]
        rows[0]["source_text"] = "补遗后的内容"
        rows[1]["status"] = "已被补遗取代"
        sources.write_requirements(self.csv, rows[:2])
        result = w.build(self.output, source=self.sheet, requirements=self.csv)
        self.assertEqual(result["tasks"], before)
        self.assertEqual(len(result["issues"]), 3)

    def test_duplicate_ids_and_ambiguous_header_are_rejected(self):
        edit_cells(w.TEMPLATE, self.sheet, {"分工": {"B9": "ａ01"}})
        with self.assertRaisesRegex(ValueError, "重复"):
            w.read_control(self.sheet)
        edit_cells(w.TEMPLATE, self.output, {"分工": {"D7": "已移动"}})
        with self.assertRaisesRegex(ValueError, "列名"):
            w.read_control(self.output)

    def test_formula_cache_cannot_certify_or_supply_source(self):
        edit_cells(w.TEMPLATE, self.sheet, {
            "共用事实": {"D13": 0, "F13": ('"已确认"', "已确认"), "H13": "甲,乙",
                       "D14": "12元/小时", "E14": "元/小时", "F14": "已确认"},
            "证据": {"B8": "P1", "I8": "已核实", "F8": "A01"},
            "签章递交": {"B8": "S1", "K8": "已核实", "C8": "递交"},
        })
        data = w.read_control(self.sheet)
        total = next(f for f in data["facts"] if f["key"] == "total")
        self.assertEqual((total["value"], total["status"], total["chapters"]), (0, "", ["甲", "乙"]))
        for word in ["公式", "单位应为", "引用章节", "缺版本", "证明页", "未启用"]:
            self.assertIn(word, " ".join(data["issues"]))

    def test_dates_keep_calendar_meaning(self):
        edit_cells(w.TEMPLATE, self.sheet, {"总览": {"F8": 45000.5}, "共用事实": {"D12": 45000},
                                          "证据": {"B8": "P1", "J8": 45000}})
        result = w.read_control(self.sheet)
        self.assertEqual(result["schedule"]["deadline"], "2023-03-15 12:00:00")
        self.assertEqual(next(f for f in result["facts"] if f["key"] == "sign_date")["value"], "2023-03-15")
        self.assertTrue(result["evidence"][0]["due"].startswith("2023-03-15"))

    def test_csv_text_is_literal_and_reimported_once(self):
        rows = self.requirements("A1")
        text = "=1+2"
        rows[0]["requirement"] = text
        sources.write_requirements(self.csv, rows)
        result = w.build(self.output, requirements=self.csv)
        self.assertEqual(result["tasks"][0]["title"], text)
        source = w._load(self.output)[1]["xl/worksheets/sheet2.xml"]
        self.assertFalse(list(ET.fromstring(source).iter(w.X + "f")))

    def test_refuse_overwrite_changed_inputs_and_modified_template(self):
        w.build(self.sheet)
        with self.assertRaises(FileExistsError):
            w.build(self.sheet)
        with self.assertRaisesRegex(ValueError, "清洁模板"):
            w.build(self.output, template=self.sheet)
        self.requirements("Q9")
        with patch.object(sources, "sha256", return_value="changed"):
            with self.assertRaisesRegex(ValueError, "已变化"):
                w.build(self.output, source=self.sheet, requirements=self.csv)
        self.assertFalse(self.output.exists())

    def test_bad_xml_and_zip_fail_without_output(self):
        self.sheet.write_text("损坏", encoding="utf8")
        with self.assertRaises(ValueError):
            w.build(self.output, source=self.sheet)
        other = self.root / "malformed.xlsx"
        pack(other, {"xl/workbook.xml": b"<!DOCTYPE example>"})
        with self.assertRaises(ValueError):
            w.build(self.output, source=other)
        self.assertFalse(self.output.exists())

    def test_cli_read_only_by_default(self):
        parser = argparse.ArgumentParser()
        w.register(parser.add_subparsers())
        args = parser.parse_args(["workbook", "--input", str(w.TEMPLATE)])
        before = list(self.root.iterdir())
        report = args.handler(args)
        self.assertEqual(report["summary"]["example_count"], 43)
        self.assertNotIn("tasks", report)
        self.assertEqual(before, list(self.root.iterdir()))


if __name__ == "__main__":
    unittest.main()
