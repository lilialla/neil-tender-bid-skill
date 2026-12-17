"""An operator's DOCX journey, with synthetic files only."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from docx import Document
from docx.oxml import OxmlElement

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import forms
import intake
import sources
import tender


class WordJourney(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "buyer.docx"
        self.out = self.root / "draft.docx"
        self.data = self.root / "input.json"
        self.fields = ["机构", "含税总价（元）"]
        self.doc = Document()
        self.doc.sections[0].header.paragraphs[0].text = "合成页眉"
        self.doc.sections[0].footer.paragraphs[0].text = "合成页脚"
        self.doc.add_table(1, 1).cell(0, 0).text = "律师已确认"
        self.doc.add_section()
        self.doc.add_paragraph("附件 报价表")
        self.table = self.doc.add_table(2, 2)
        self.table.style = "Table Grid"
        for cell, name in zip(self.table.rows[0].cells, self.fields):
            cell.text = name
        self.doc.add_paragraph("合计含全部成本")
        self.doc.add_paragraph("签字____________")
        self.doc.save(self.source)
        sources.write_json(self.data, {"header": self.fields, "rows": [["示例甲", 106]]})
        self.cli = tender.parser()

    def call(self, *argv):
        args = self.cli.parse_args(["word", "--source", str(self.source), *map(str, argv)])
        return args.handler(args)

    def export(self, *argv):
        return self.call("--expect", sources.sha256(self.source), "--data", self.data, "--out", self.out, *argv)

    def test_context_keeps_other_tables_section_and_all_non_body_parts(self):
        before = self.source.read_bytes()
        self.assertEqual(self.call()["tables"][1]["block"], 4)
        result = self.export("--table", 2, "--keep-context")
        self.assertEqual(result["scope"], "whole_document")
        self.assertEqual(self.source.read_bytes(), before)
        after = Document(self.out)
        self.assertEqual(after.tables[0]._tbl.xml, self.doc.tables[0]._tbl.xml)
        self.assertEqual([p.text for p in after.paragraphs], [p.text for p in self.doc.paragraphs])
        self.assertEqual(len(after.sections), 2)
        self.assertEqual(after.tables[1].cell(1, 1).text, "106")
        with zipfile.ZipFile(self.source) as src, zipfile.ZipFile(self.out) as dst:
            self.assertEqual(set(src.namelist()), set(dst.namelist()))
            for name in src.namelist():
                if name != "word/document.xml":
                    self.assertEqual(src.read(name), dst.read(name))
        with self.assertRaises(FileExistsError):
            self.export("--table", 2, "--keep-context")

    def test_slice_shows_scope_even_when_cells_complete(self):
        result = self.export("--table", 2)
        self.assertEqual(result["scope"], "table_only")
        self.assertIn("签章", result["notice"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(Document(self.out).paragraphs), 0)

    def test_block_selection_keeps_caption_and_notes_with_single_table(self):
        result = self.export("--blocks", "3-6")
        self.assertEqual(result["scope"], "block_range")
        output = Document(self.out)
        self.assertEqual([p.text for p in output.paragraphs], ["附件 报价表", "合计含全部成本", "签字____________"])
        self.assertEqual(output.tables[0].cell(1, 0).text, "示例甲")

    def test_unambiguous_original_quote_columns_follow_price_checks(self):
        self.table.cell(0, 0).text = "金额大写"
        self.doc.save(self.source)
        fields = ["金额大写", self.fields[1]]
        sources.write_json(self.data, {"header": fields, "rows": [["壹佰元整", 106]]})
        with self.assertRaises(ValueError):
            self.export("--table", 2, "--keep-context")
        self.assertFalse(self.out.exists())
        sources.write_json(self.data, {"header": fields, "rows": [["零元整", 0]]})
        result = self.export("--table", 2, "--keep-context")
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["issues"])

    def test_reject_ambiguous_tables_data_or_unsupported_edit(self):
        for args in (("--blocks", "3-3"), ("--blocks", "1-6", "--keep-context")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.export(*args)
        with self.assertRaises(ValueError):
            self.call("--keep-context")
        for value in ("12万元", "10元/小时", "6\n7", -5, {"amount": 1}):
            sources.write_json(self.data, {"header": self.fields, "rows": [["示例甲", value]]})
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.export("--table", 2)
        self.assertFalse(self.out.exists())

    def test_no_filling_signature_or_overwriting_existing_cell(self):
        self.table.cell(0, 0).text = "负责人签字"
        self.doc.save(self.source)
        sources.write_json(self.data, {"header": ["负责人签字", self.fields[1]], "rows": [["示例甲", 106]]})
        with self.assertRaises(ValueError):
            self.export("--table", 2)
        self.table.cell(0, 0).text = self.fields[0]
        self.table.cell(1, 0).text = "已有手改"
        self.doc.save(self.source)
        sources.write_json(self.data, {"header": self.fields, "rows": [["示例甲", 106]]})
        with self.assertRaises(ValueError):
            self.export("--table", 2, "--keep-context")
        self.assertFalse(self.out.exists())

    def test_revisions_outside_table_and_duplicate_archive_components_refused(self):
        self.doc.paragraphs[-1]._p.append(OxmlElement("w:ins"))
        self.doc.save(self.source)
        with self.assertRaises(ValueError):
            self.export("--table", 2, "--keep-context")
        with zipfile.ZipFile(self.source, "a") as z:
            z.writestr("WORD/document.xml", b"duplicate")
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.out.exists())

    def test_archive_alias_and_invalid_zip(self):
        first = self.root / "initial.bin"
        first.write_bytes(self.source.read_bytes())
        project = self.root / "project"
        intake.run(project, [first], batch="first", apply=True)
        intake.run(project, [self.source], batch="second", apply=True)
        self.source = project / "intake/objects" / (sources.sha256(first) + ".bin")
        self.assertEqual(len(self.call()["tables"]), 2)
        self.export("--blocks", "3-6", "--keep-context")
        self.assertEqual(len(Document(self.out).sections), 2)
        self.source = self.root / "bad.docx"
        self.source.write_bytes(b"not a zip")
        with self.assertRaises(ValueError):
            self.call()

    def test_context_allows_page_fields_but_refuses_hidden_or_active_content(self):
        field = OxmlElement("w:fldSimple")
        field.set(forms.W + "instr", " PAGE ")
        self.doc.sections[0].footer.paragraphs[0]._p.append(field)
        self.doc.save(self.source)
        self.export("--table", 2, "--keep-context")
        self.out = self.root / "unsafe.docx"
        field.set(forms.W + "instr", " EXTERNAL ")
        self.doc.save(self.source)
        with self.assertRaises(ValueError):
            self.export("--table", 2, "--keep-context")
        self.assertFalse(self.out.exists())

    def test_unresolved_text_around_table_keeps_draft_partial(self):
        self.doc.add_paragraph("经办人 {{responsible}}")
        self.doc.save(self.source)
        r = self.export("--table", 2, "--keep-context")
        self.assertEqual(r["status"], "partial")
        self.assertTrue(r["gaps"])
        self.assertIn("{{responsible}}", Document(self.out).paragraphs[-1].text)

    def test_merge_and_signatures_refused_without_writing(self):
        self.table.cell(1, 0).merge(self.table.cell(1, 1))
        self.doc.save(self.source)
        with self.assertRaises(ValueError):
            self.export("--table", 2, "--keep-context")
        with zipfile.ZipFile(self.source, "a") as package:
            package.writestr("_xmlsignatures/sig1.xml", "<Signature/>")
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.out.exists())

    def test_reject_high_expansion_before_native_parser(self):
        with zipfile.ZipFile(self.source, "a", compression=zipfile.ZIP_DEFLATED) as package:
            package.writestr("word/extra.xml", b"X" * (1024 * 1024))
        with patch("docx.Document") as opened, self.assertRaises(ValueError):
            self.call()
        opened.assert_not_called()

    def test_size_limit_before_native_parser(self):
        with patch.object(forms, "MAX_DOCX_BYTES", 100, create=True), patch("docx.Document") as opened:
            with self.assertRaises(ValueError):
                self.call()
            opened.assert_not_called()


class PriceJourney(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.template = Path(tmp.name) / "quote.docx"
        self.values = dict(currency="人民币", total="1,060.00", price_words="壹仟零陆拾元整", tax_rate="6%",
                           net_price="1000", expiry_days=30, lead_firm="示例甲", member_firm="示例乙")
        doc = Document()
        doc.add_paragraph(" ".join("{{" + f + "}}" for f in self.values))
        doc.save(self.template)
        self.definition = {"fields": list(self.values), "sha256": sources.sha256(self.template)}

    def fill(self, **updates):
        return forms.fill(self.template, self.definition, {"values": {**self.values, **updates}}, {})

    def test_task_alias_never_bypasses_a_changed_chapter(self):
        lib = self.template.parent
        sources.write_json(lib / "template_index.json", {"templates": [
            {**self.definition, "file": self.template.name, "id": "TEST"}]})
        checklist = lib / "chapters.json"
        sources.write_json(checklist, {"chapters": [{"id": "A"}, {"id": "B"}], "shared": {},
                                      "work": {"control": {"tasks": {"T1": "A"}}}})
        cli = tender.parser()
        def query(chapter):
            args = cli.parse_args(["word", "--library", str(lib), "--id", "TEST",
                                   "--checklist", str(checklist), "--chapter", chapter])
            return args.handler(args)
        for stale, selector in (("A", "T1"), ("T1", "A"), ("T1", "unknown")):
            with self.subTest(stale=stale, selector=selector), patch("desk.drift", return_value=[{"id": stale}]):
                with self.assertRaises(ValueError):
                    query(selector)
                self.assertTrue(query("B")["gaps"])

    def test_currency_and_approval_mismatch(self):
        for key, fact in (
                ("total", dict(value="1,060.00", currency="USD", unit="元", source="合成", status="confirmed")),
                ("expiry_days", dict(value=30, unit="日", source="合成", status="confirmed", kind="commitment",
                                     approval={"decision": "approve", "by": "  "})),
                ("expiry_days", dict(value=30, unit="日", source=" ", status="confirmed"))):
            with self.subTest(key=key, fact=fact), self.assertRaises(ValueError):
                forms.fill(self.template, self.definition, {"values": self.values}, {key: fact})

    def test_consistent_quote_and_fen(self):
        self.assertEqual(self.fill()["status"], "ok")
        self.assertEqual(self.fill(total="106.01", net_price="100.01", price_words="人民币壹佰零陆元零壹分")["status"], "ok")

    def test_zero_across_an_empty_ten_thousand_group(self):
        values = {"total": "100001000.00", "price_words": "壹亿零壹仟元整"}
        self.assertFalse(forms._check_values(values, {}))

    def test_conflicts_or_unchecked_data_never_pass_silently(self):
        for changes in ({"tax_rate": "13%"}, {"net_price": 900}, {"net_price": "1000元/小时"},
                        {"price_words": "壹仟元整"}, {"price_words": "文字待定"}, {"tax_rate": "6"},
                        {"expiry_days": 0}, {"expiry_days": "30小时"}, {"member_firm": " 示 例甲 "},
                        {"currency": "万元"}, {"total": "1060万元"}):
            with self.subTest(changes=changes):
                try:
                    result = self.fill(**changes)
                except ValueError:
                    continue
                self.assertEqual(result["status"], "partial")
                self.assertTrue(result["issues"])

    def test_duplicate_shares_and_inconsistent_unit(self):
        rows = [dict(firm="示例甲", amount=500), dict(firm="示例乙", amount=560)]
        facts = {"share_lead": dict(status="confirmed", source="合成", value=500, unit="万元")}
        with self.assertRaises(ValueError):
            forms._check_shares(rows, self.values, facts)
        with self.assertRaises(ValueError):
            forms._check_shares(rows + [dict(firm="示例 甲", amount=0)], self.values, {})

    def test_rate_and_unusually_broad_promises(self):
        row = dict(item="服务", minimum="5小时", promise="5小时", unit_price="50元/小时")
        self.assertFalse(forms._check_services([row]))
        for change in (dict(promise="无限量"), dict(promise="50000小时"), dict(unit_price="元/小时"),
                       dict(unit_price="-1元/小时"), dict(promise="0小时"), dict(unit_price="10元/小时/小时")):
            with self.subTest(change=change):
                try:
                    notes = forms._check_services([{**row, **change}])
                except ValueError:
                    continue
                self.assertTrue(notes)
