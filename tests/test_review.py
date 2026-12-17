"""Business controls use only invented data, including negative and boundary cases."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import assembly
import desk
import doctor
import forms
import review
import sources
import tender


def fact(k, v, u="元"):
    return {"key": k, "value": v, "unit": u, "status": "confirmed", "source": "合成数据"}


class Business(unittest.TestCase):
    def test_units_and_totals_checked_together(self):
        amounts = [fact("total", 100), fact("share_lead", 60), fact("share_member", 50)]
        time = [fact(k, v, "小时") for k, v in (("a", 1), ("b", 2), ("service_hours", 3))]
        rule = {"facts": amounts + time, "sums": [{"parts": ["a", "b"], "total": "service_hours"}],
                "units": {"a": "小时", "b": "小时"}}
        self.assertEqual(review.evaluate(rule)["status"], "partial")
        amounts[2]["value"] = 40
        self.assertEqual(review.evaluate(rule)["status"], "ok")
        amounts[2]["unit"] = "元/小时"
        rule["units"]["share_member"] = "元/小时"
        self.assertEqual(review.evaluate(rule)["status"], "partial")

    def test_mixed_contract_caps_backups_and_unverified_string(self):
        rows = [{"id": str(i), "group": "A" if i < 3 else "B", "eligible": True, "basis": "按示例核对",
                 "contract_ref": "T" + str(i), "proof": {"seal": [1, 3]}} for i in range(7)]
        rule = {"candidates": rows, "weights": {"A": 3, "B": 1}, "cap": 10, "required_proof": ["seal"]}
        result = review.portfolio(rule)
        self.assertEqual((result["minimum_for_cap"], result["minimum_for_one_loss"]), (4, 7))
        rows[0]["proof"]["seal"] = "否"
        rows[1]["contract_ref"] = rows[2]["contract_ref"]
        invalid = review.portfolio(rule)
        self.assertEqual(len(invalid["excluded"]), 3)
        self.assertIsNone(invalid["minimum_for_cap"])

    def test_failed_eligibility_no_total_two_rounding_policies(self):
        scenarios = [{"label": x, "method": x, "base": 10, "quote": 11,
                      "scores": {"other": 65}, "basis": "合成假设"} for x in ("ratio-step", "ratio-end")]
        data = {"simulation": {"caps": {"price": 25, "other": 75}, "maximum": 100, "scenarios": scenarios}}
        result = review.evaluate(data)
        self.assertEqual([s["price"] for s in result["scenarios"]], ["22.75", "22.73"])
        self.assertEqual(result["status"], "partial")
        data["eligibility"] = [{"id": "a", "status": "未通过"}]
        self.assertIsNone(review.evaluate(data)["scenarios"][0]["conditional_total"])
        scenarios[0]["scores"]["other"] = 80
        with self.assertRaises(ValueError):
            review.evaluate(data)

    def test_person_matching_by_identity(self):
        members = [{"firm": "甲", "name": "示例", "role": "负责"}, {"firm": "乙", "name": "示例"}]
        data = {"rosters": [{"label": "A", "members": members}, {"label": "B", "members": members[::-1]}]}
        self.assertEqual(review.evaluate(data)["status"], "ok")
        data["rosters"][1]["members"][1] = dict(members[0], role="辅助")
        self.assertTrue(review.evaluate(data)["issues"])

    def test_limits_conflicts_and_service_units(self):
        self.assertTrue(review.evaluate({"facts": [fact("total", 1), fact("total", 2)]})["issues"])
        self.assertTrue(review.evaluate({"facts": [fact("expiry_days", 5, "日")],
                                        "limits": {"expiry_days": {"min": 6, "unit": "日"}}})["issues"])
        with self.assertRaises(ValueError):
            forms._check_services([{"minimum": "5份", "promise": "2份"}])
        self.assertTrue(forms._check_services([{"minimum": "2份", "promise": "2小时", "unit_price": "100元"}]))
        with self.assertRaises(ValueError):
            forms._check_shares([{"amount": "100元/小时"}, {"amount": "30"}], {"total": 130}, {})
        with self.assertRaises(ValueError):
            forms._check_shares([{"amount": "90"}, {"amount": "30"}], {"total": 130}, {})


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def call(self, *argv):
        args = tender.parser().parse_args(list(map(str, argv)))
        return args.handler(args)

    def test_horizontal_second_section_extract_defaults_and_no_header(self):
        from docx import Document
        from docx.enum.section import WD_ORIENT
        from docx.shared import Inches, Pt
        doc = Document()
        doc.styles["Normal"].font.size = Pt(17)
        doc.sections[0].header.paragraphs[0].text = "旧项目"
        sec = doc.add_section()
        sec.orientation = WD_ORIENT.LANDSCAPE
        sec.page_width, sec.page_height = Inches(11), Inches(8.5)
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "样表"
        src = self.root / "选段.docx"
        out = self.root / "抽表.docx"
        doc.save(src)
        self.call("word", "--source", src, "--table", 1, "--expect", sources.sha256(src), "--out", out)
        copy = Document(out)
        self.assertEqual(copy.sections[0].page_width, Inches(11))
        self.assertEqual(copy.styles["Normal"].font.size, Pt(17))
        self.assertEqual(copy.tables[0].cell(0, 0).text, "样表")
        self.assertNotIn("旧项目", "".join(sources.word_texts(out)))

    def test_extract_does_not_clone_unselected_page_through_link(self):
        from pypdf import PdfReader, PdfWriter
        from pypdf.annotations import Link
        from pypdf.generic import DecodedStreamObject, NameObject
        writer = PdfWriter()
        for i in range(2):
            writer.add_blank_page(width=200, height=200)
        stream = DecodedStreamObject()
        stream.set_data(b"BT (OMITTED_MARKER_PAGE_TWO) Tj ET")
        writer.pages[1][NameObject("/Contents")] = writer._add_object(stream)
        ann = writer.add_annotation(0, Link(rect=(0, 0, 40, 40), target_page_index=1))
        ann["/Dest"][0] = writer.pages[1].indirect_reference
        path, out = self.root / "before.pdf", self.root / "extracted.pdf"
        with path.open("xb") as f:
            writer.write(f)
        self.assertIn(b"OMITTED_MARKER_PAGE_TWO", path.read_bytes())
        result = assembly.assemble_pdf([{"path": str(path), "sha256": sources.sha256(path), "pages": [1]}], out)
        self.assertEqual(result["links_removed_pages"], [1])
        self.assertNotIn(b"OMITTED_MARKER_PAGE_TWO", out.read_bytes())
        self.assertEqual(len(PdfReader(out).pages), 1)

    def test_template_repeat_pending_wrong_unit_and_hidden_field(self):
        from docx import Document
        doc = Document()
        doc.add_paragraph("{{total}}")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "{{name}}"
        template = self.root / "sample.docx"
        doc.save(template)
        spec = {"fields": ["total"], "sha256": sources.sha256(template),
                "repeat": [{"table": 0, "row": 0, "key": "team", "fields": ["name"]}]}
        shared = {"total": fact("total", 500)}
        data = {"rows": {"team": [{"name": "甲"}, {"name": "乙"}]}}
        out = self.root / "two.docx"
        self.assertEqual(forms.fill(template, spec, data, shared, out)["status"], "ok")
        self.assertEqual(len(Document(out).tables[0].rows), 2)
        self.assertTrue(forms.fill(template, spec, {}, {})["gaps"])
        shared["total"]["unit"] = "元/小时"
        with self.assertRaises(ValueError):
            forms.fill(template, spec, data, shared)
        doc.sections[0].header.paragraphs[0].text = "{{hidden_field}}"
        doc.save(template)
        spec["sha256"] = sources.sha256(template)
        with self.assertRaises(ValueError):
            forms.fill(template, spec, data, {})

    def test_change_of_ledger_detected_even_same_id_and_same_control(self):
        root = self.root
        ctl = root / "table.xlsx"
        ctl.write_bytes(b"synthetic")
        row = {c: "测试" for c in sources.COLUMNS}
        row.update(status="已确认", requirement_id="R1")
        sources.write_requirements(root / "requirements.csv", [row])
        opts = ["bind", "--project", root, "--control", ctl]
        control = {"tasks": [{"id": "X", "chapter": "A", "requirement_ids": ["R1"]}]}
        def apply(preview):
            return self.call(*opts, "--apply", "--expect", preview["revision"],
                             "--expected-control", preview["control_sha256"],
                             "--expected-ledger", preview["ledger_sha256"])
        with patch.object(desk, "_controls", return_value=(control, sources.sha256(ctl))):
            first = apply(self.call(*opts))
            preview = self.call(*opts)
            self.assertEqual(preview["impact"]["unchanged"], ["A"])
            row["requirement"] = "改为两项"
            sources.write_requirements(root / "requirements.csv", [row])
            with self.assertRaises(ValueError):
                apply(preview)
            self.assertEqual(self.call(*opts)["impact"]["affected"], ["A"])
            self.assertTrue(first["applied"])

    def test_resume_keeps_issue_from_sheet(self):
        root = self.root
        self.call("checkpoint", "--project", root, "--expect", "missing", "--id", "A", "--state", "进行中",
                  "--owner", "示范", "--step", "提取页面")
        data = {"tasks": [{"id": "T", "chapter": "A", "status": "待补件", "issue": "缺一页"}]}
        with patch.object(desk, "_controls", return_value=(data, "x")):
            r = self.call("resume", "--project", root, "--control", root / "t.xlsx")
        self.assertFalse(r["ready"])
        self.assertEqual(r["waiting"][0]["tasks"][0]["issue"], "缺一页")

    def test_doctor_correlation_and_no_raw_log_output(self):
        folder = self.root / "2025/01/01"
        folder.mkdir(parents=True)
        rows = ["01.000Z app_server_connection.closed code=1006 hostKind=durable secret-marker",
                "03.100Z cause=post_initialize_connection_state hostId=durable",
                "04.400Z app_server_connection.connection_failed_before_ready before secure TLS connection was established"]
        (folder / "codex-desktop-test.log").write_text("\n".join("2025-01-01T07:00:" + s for s in rows))
        log = self.root / "proxy.log"
        log.write_text("[2025-01-01 07:00:01.818] Selected node for proxy: secret-marker")
        result = doctor.diagnose(self.root, datetime(2025, 1, 1, tzinfo=timezone.utc),
                                 datetime(2025, 1, 2, tzinfo=timezone.utc), log)
        self.assertEqual(result["abnormal_closes"], 1)
        self.assertTrue(result["connections"][0]["proxy_event_within_3s"])
        self.assertEqual(result["connections"][0]["reconnected_seconds"], 2.1)
        self.assertNotIn("secret-marker", json.dumps(result))
