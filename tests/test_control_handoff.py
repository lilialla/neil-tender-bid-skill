"""Synthetic two-operator round trips. Run with unittest discover -s tests."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import desk
import sources
import tender
import workbook


def legacy(path):
    """A legacy Excel table with a displayed two-digit sequence and ordinary remarks."""
    ns = workbook.NS
    parts = {
        "xl/workbook.xml": f'<workbook xmlns="{ns}"><sheets><sheet name="旧表" '
                           'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                           'r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships><Relationship Id="r1" '
                                     'Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/styles.xml": f'<styleSheet xmlns="{ns}"><numFmts><numFmt numFmtId="164" formatCode="00"/>'
                         '</numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="164"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{ns}"><sheetData><row r="1">'
            '<c r="A1" t="str"><v>序号</v></c><c r="B1" t="str"><v>事项</v></c>'
            '<c r="C1" t="str"><v>备注</v></c><c r="D1" t="str"><v>具体要求</v></c>'
            '<c r="E1" t="str"><v>要求编号</v></c></row>'
            '<row r="2"><c r="A2" s="1"><v>5</v></c><c r="B2" t="str"><v>演练价目表</v></c>'
            '<c r="C2" t="str"><v>请用原格式</v></c><c r="D2" t="str"><v>按元</v></c>'
            '<c r="E2" t="str"><v>Q1</v></c></row></sheetData></worksheet>'}
    with ZipFile(path, "x") as z:
        for name, value in parts.items():
            z.writestr(name, value)


class ControlHandoff(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.p = Path(t.name)
        self.sheet = self.p / "team.xlsx"
        self.raw = self.p / "procurement.txt"
        self.raw.write_text("合成采购说明", encoding="utf-8")
        self.doc = self.p / "response.txt"
        self.doc.write_text("报价工作稿", encoding="utf-8")
        self.ledger = self.p / "requirements.csv"
        self.rows = [dict.fromkeys(sources.COLUMNS, "测试") for _ in range(2)]
        for i, r in enumerate(self.rows, 1):
            r.update(requirement_id=f"Q{i}", status="待复核", ambiguity_or_clarification="")
        sources.write_requirements(self.ledger, self.rows)
        self.data = {"tasks": [
            {"id": "T1", "chapter": "01", "title": "报价", "requirement_ids": ["Q1"],
             "owner": "甲", "version": "v1", "decision": "采用短表", "handoff": "乙复核", "status": "编制中"},
            {"id": "T2", "chapter": "02", "title": "履历", "requirement_ids": ["Q2"],
             "owner": "乙", "status": "待办"}],
            "evidence": [], "execution": [], "facts": [], "schedule": {"deadline": "演练全天"}}
        self.cli = tender.parser()

    def call(self, *args):
        parser = self.cli.parse_args([*map(str, args), "--project", str(self.p)])
        with patch.object(workbook, "read_control", return_value=self.data):
            return parser.handler(parser)

    def preview(self):
        self.sheet.write_text(repr(self.data), encoding="utf-8")
        return self.call("bind", "--control", self.sheet)

    def bind(self, preview=None):
        prev = preview or self.preview()
        options = ["--expected-sources", prev["sources_sha256"]] if "sources_sha256" in prev else []
        return self.call("bind", "--control", self.sheet, "--apply",
                         "--expect", prev["revision"], "--expected-control", prev["control_sha256"],
                         "--expected-ledger", prev["ledger_sha256"], *options)

    def save(self, rev, *opts, tid="T1", owner="甲", state="待复核"):
        return self.call("checkpoint", "--expect", rev, "--id", tid, "--owner", owner,
                         "--step", "对照人工修订", "--state", state, *opts)

    def test_legacy_remarks_and_visible_ids_survive_import(self):
        legacy(self.sheet)
        actual = workbook.build(self.p / "new.xlsx", source=self.sheet)["tasks"][0]
        self.assertEqual(actual["issue"], "")
        self.assertIn("请用原格式", actual["detail"])
        self.assertIn("按元", actual["detail"])
        self.assertEqual(actual["id"], "05")
        sources.write_requirements(self.ledger, self.rows[1:])
        self.assertIn("不在", " ".join(workbook.build(source=self.sheet, requirements=self.ledger)["issues"]))

    def test_completed_handoff_does_not_reopen_and_keeps_instructions(self):
        rev = self.bind()["revision"]
        self.save(rev, "--file", self.doc, "--handover", "演练交接", state="已交接")
        report = self.call("resume", "--id", "01")
        self.assertFalse(report["ready"])
        self.assertEqual(report["completed"][0]["tasks"][0]["decision"], "采用短表")
        self.assertEqual(report["schedule"]["deadline"], "演练全天")
        self.assertEqual(report["work"]["T1"]["handover"], "演练交接")

    def test_changed_assignment_review_and_handover_persist(self):
        self.save(self.bind()["revision"], "--file", self.doc)
        self.data["tasks"][0].update(owner="乙", decision="采用长表", version="v2")
        result = self.bind()
        self.assertEqual(result["recheck"], ["T1"])
        self.assertEqual(result["impact"]["unchanged"], ["02"])
        self.assertEqual(self.bind()["recheck"], ["T1"])
        report = self.call("resume", "--owner", "乙")
        self.assertNotIn("T1", [x["id"] for x in report["ready"]])
        self.assertEqual(report["waiting"][0]["tasks"][0]["version"], "v2")
        with self.assertRaises(ValueError):
            self.save(report["revision"], "--decision", "旧负责人不应继续写")
        new = self.p / "new.txt"
        new.write_text("演练换版", encoding="utf-8")
        r = self.save(report["revision"], "--decision", "模拟核对", "--handover", "演练移交",
                      "--file", new, owner="乙")
        r = self.save(r["revision"], owner="乙")
        self.assertEqual(r["current"]["handover"], "演练移交")
        self.assertEqual(r["current"]["previous"][0]["path"], self.doc.name)
        with self.assertRaises(ValueError):
            self.save(report["revision"], owner="乙")

    def test_change_or_remove_task_before_first_chapter_link(self):
        self.data["tasks"][0]["chapter"] = ""
        self.save(self.bind()["revision"], "--file", self.doc)
        self.data["tasks"].pop(0)
        report = self.bind()
        self.assertIn("T1", report["recheck"])
        self.assertTrue(any("Q1" in issue for issue in report["pending"]))

    def test_draft_not_rechecked_for_due_date_only_or_routine_status(self):
        self.save(self.bind()["revision"], "--file", self.doc)
        self.data["tasks"][0].update(due="明天", status="待复核")
        self.assertFalse(self.bind()["recheck"])

    def test_evidence_and_execution_gaps_remain_visible_for_the_right_owner(self):
        self.data["evidence"] = [{"id": "P1", "task_ids": ["T1"], "version": "v1",
                                  "status": "已核实", "pages": "1"}]
        self.save(self.bind()["revision"], "--file", self.doc)
        self.data["evidence"][0].update(version="v2", status="需补证", issue="缺签字")
        self.data["execution"] = [{"id": "S1", "task_ids": ["T1"], "owner": "甲",
                                   "kind": "回收", "status": "办理中", "issue": "等扫描"}]
        result = self.bind()
        self.assertEqual(result["recheck"], ["T1"])
        report = self.call("resume", "--owner", "甲")
        self.assertEqual(report["evidence"][0]["issue"], "缺签字")
        self.assertEqual(report["execution"][0]["issue"], "等扫描")
        self.assertIn("等扫描", " ".join(report["open"]))
        self.assertFalse(self.call("resume", "--owner", "乙")["execution"])

    def test_lost_or_emptied_ledger_cannot_be_rebaselined(self):
        before = self.bind()
        self.ledger.rename(self.p / "lost.csv")
        for cleared in (False, True):
            if cleared:
                sources.write_requirements(self.ledger, [])
            self.assertFalse(self.bind()["applied"])
            self.assertEqual(self.call("resume")["revision"], before["revision"])
            with self.assertRaises(ValueError):
                self.save(before["revision"], "--decision", "演练")

    def test_changed_procurement_identity_cannot_be_silently_adopted(self):
        records = {"sources": [sources.inspect_file(self.raw)], "schema_version": 1}
        src = self.p / "sources.json"
        sources.write_json(src, records)
        self.save(self.bind()["revision"], "--file", self.doc)
        stale = self.preview()
        self.raw.write_text("补遗后的采购说明", encoding="utf-8")
        records["sources"] = [sources.inspect_file(self.raw)]
        sources.write_json(src, records)
        report = self.call("resume")
        self.assertTrue(any(x["id"] == "采购原件" for x in report["changes"]))
        with self.assertRaises(ValueError):
            self.bind(stale)
        with self.assertRaises(ValueError):
            self.save(report["revision"], "--decision", "演练")
        result = self.bind()
        self.assertEqual(result["recheck"], ["T1"])
        src.rename(self.p / "missing.json")
        self.assertFalse(self.bind()["applied"])

    def test_replacement_ledger_with_same_id_still_rechecks_scoped_task(self):
        self.save(self.bind()["revision"], "--file", self.doc)
        self.rows[0]["requirement"] = "新报价口径"
        sources.write_requirements(self.ledger, self.rows)
        self.assertEqual(self.bind()["recheck"], ["T1"])
        self.assertEqual(self.call("resume", "--id", "01")["first_action"]["id"], "T1")

    def test_first_writer_respects_assigned_owner(self):
        rev = self.bind()["revision"]
        with self.assertRaises(ValueError):
            self.save(rev, "--file", self.doc, owner="乙")

    def test_recorded_transfer_not_requested_again_while_table_owner_is_unchanged(self):
        rev = self.save(self.bind()["revision"], "--file", self.doc)["revision"]
        fixed = self.save(rev, "--handover", "演练由甲移交乙", owner="乙")
        self.save(fixed["revision"], owner="乙")
        self.assertTrue(self.call("resume", "--owner", "乙")["ready"])
        self.assertFalse(self.call("resume", "--owner", "甲")["ready"])
        self.data["tasks"][0]["owner"] = "丙"
        self.assertEqual(self.bind()["recheck"], ["T1"])

    def test_missing_sheet_still_exposes_the_current_draft_by_last_chapter(self):
        self.save(self.bind()["revision"], "--file", self.doc)
        self.sheet.rename(self.p / "missing.xlsx")
        with patch.object(workbook, "read_control", side_effect=ValueError("演练缺表")):
            args = self.cli.parse_args(["resume", "--project", str(self.p), "--id", "01"])
            result = args.handler(args)
        self.assertIn("T1", result["work"])
        self.assertEqual(result["waiting"][0]["id"], "T1")
        self.assertFalse(result["ready"])

    def test_link_local_evidence_as_pending_then_detect_replacement(self):
        proof = self.p / "proof.txt"
        proof.write_text("演练证据", encoding="utf-8")
        self.data["evidence"] = [{"id": "E1", "task_ids": ["T1"], "version": proof.name,
                                  "pages": "1", "status": "已收件"}]
        result = self.bind()
        self.save(result["revision"], "--file", self.doc)
        saved = sources.read_json(self.p / "chapters.json")
        self.assertEqual(saved["materials"]["E1"]["status"], "pending")
        self.assertEqual(saved["materials"]["E1"]["pages"], [1])
        self.assertEqual(saved["chapters"][0]["material_ids"], ["E1"])
        self.assertFalse(saved["chapters"][1]["material_ids"])
        proof.write_text("演练更换", encoding="utf-8")
        self.assertTrue(self.call("resume", "--id", "T1")["waiting"])
        self.assertEqual(self.bind()["recheck"], ["T1"])

    def test_label_only_is_not_proof_and_outside_file_is_not_read(self):
        self.data["evidence"] = [{"id": "E1", "task_ids": ["T1"], "version": "v2",
                                  "pages": "1", "status": "已核实"},
                                 {"id": "E2", "task_ids": ["T1"], "version": "../other.txt",
                                  "pages": "1", "status": "已核实"}]
        result = self.bind()
        for key in ("E1", "E2"):
            self.assertTrue(any(key in message and "路径" in message for message in result["pending"]))
        self.assertFalse(sources.read_json(self.p / "chapters.json")["materials"])

    def test_human_evidence_verification_does_not_move_to_a_silent_replacement(self):
        file = self.p / "attachment.txt"
        file.write_text("第一种演练内容", encoding="utf-8")
        row = {"id": "P1", "task_ids": ["T1"], "version": file.name, "pages": "1",
               "subject": "演练主体", "status": "已核实", "disclosure": "同意披露"}
        self.data["evidence"] = [row]
        def status():
            self.assertTrue(self.bind()["applied"])
            return sources.read_json(self.p / "chapters.json")["materials"]["P1"]["status"]
        self.assertEqual(status(), "confirmed")
        file.write_text("同名内容已换", encoding="utf-8")
        self.assertEqual(status(), "pending")
        self.assertEqual(status(), "pending")
        row["status"] = "待核"
        self.assertEqual(status(), "pending")
        row["status"] = "已核实"
        self.assertEqual(status(), "confirmed")
        row["disclosure"] = "禁止披露"
        self.assertIn("禁止披露", " ".join(self.bind()["pending"]))

    def test_first_checkpoint_from_old_binding_observes_chapter_owner(self):
        self.bind()
        f = self.p / "chapters.json"
        saved = sources.read_json(f)
        saved["work"]["control"].pop("owners", None)
        sources.write_json(f, saved)
        with self.assertRaises(ValueError):
            self.save(desk.digest(f), "--file", self.doc, tid="01", owner="乙")

    def test_only_receipts_do_not_invalidate_bound_work(self):
        row = {"id": "S1", "kind": "审批", "title": "报价", "task_ids": ["T1"], "master": "v1",
               "owner": "甲", "status": "待办", "receipt": "", "date": ""}
        self.data["execution"] = [row]
        original = self.bind()
        row.update(receipt="演练凭据", date="2030-01-01", status="已核实")
        self.preview()
        r = self.call("resume")
        self.assertFalse(r["changes"])
        self.assertTrue(r["control_receipts_changed"])
        self.assertEqual(self.bind()["substantive_sha256"], original["substantive_sha256"])
        self.data["execution"].append({**row, "id": "S2", "kind": "递交"})
        self.preview()
        self.assertFalse(self.call("resume")["changes"])
        self.data["execution"][1]["task_ids"] = ["T2"]
        self.preview()
        self.assertTrue(self.call("resume")["changes"])
        self.data["execution"][1]["task_ids"] = ["T1"]
        row["master"] = "v2"
        self.preview()
        self.assertTrue(self.call("resume")["changes"])

    def test_signature_rows_and_control_terms_still_invalidate_review(self):
        row = {"id": "S1", "kind": "签章", "title": "报价", "master": "v1", "status": "待办"}
        self.data["execution"] = [row]
        self.bind()
        row["status"] = "已核实"
        self.preview()
        self.assertTrue(self.call("resume")["changes"])
        self.bind()
        self.data["tasks"][0]["decision"] = "换格式"
        self.preview()
        self.assertTrue(self.call("resume")["changes"])

    def test_same_output_under_hard_link_cannot_have_two_writers(self):
        rev = self.save(self.bind()["revision"], "--file", self.doc)["revision"]
        alias = self.p / "other.txt"
        alias.hardlink_to(self.doc)
        with self.assertRaises(ValueError):
            self.save(rev, "--file", alias, tid="T2", owner="乙")

    def setup_chain(self):
        self.master = self.p / "master.txt"
        self.scan = self.p / "scan.txt"
        self.master.write_text("演练母稿", encoding="utf-8")
        self.scan.write_text("演练抽页", encoding="utf-8")
        rev = self.save(self.bind()["revision"], "--file", self.doc)["revision"]
        rev = self.save(rev, "--file", self.master, "--watch", self.doc, tid="05")["revision"]
        return self.save(rev, "--file", self.scan, "--watch", self.master, tid="06")["revision"]

    def test_replaced_file_rechecks_all_consumers_even_if_old_file_exists(self):
        rev = self.setup_chain()
        new = self.p / "replacement.txt"
        new.write_text("新报价", encoding="utf-8")
        result = self.save(rev, "--file", new)
        self.assertTrue(self.doc.exists())
        report = self.call("resume")
        self.assertEqual({x["id"] for x in report["waiting"]}, {"05", "06"})
        self.assertIn(new.name, str(report["changes"]))
        with self.assertRaises(ValueError):
            self.save(result["revision"], "--decision", "未重选依赖", tid="05")
        rev = self.save(result["revision"], "--decision", "演练核对采用件", "--watch", new, tid="05")["revision"]
        self.save(rev, "--decision", "演练重新核页", tid="06")
        self.assertFalse(self.call("resume")["changes"])

    def test_bind_and_new_watch_cascade_only_to_consumers(self):
        rev = self.setup_chain()
        extra = self.p / "price.txt"
        extra.write_text("演练报价依据", encoding="utf-8")
        self.save(rev, "--watch", extra)
        self.assertEqual({x["id"] for x in self.call("resume")["waiting"]}, {"05", "06"})
        self.data["tasks"][0]["version"] = "v3"
        self.assertEqual(self.bind()["recheck"], ["05", "06", "T1"])

    def test_ledger_delta_propagates_to_dependent_units(self):
        self.setup_chain()
        self.rows[0]["requirement"] = "新报价口径"
        sources.write_requirements(self.ledger, self.rows)
        self.assertEqual(self.bind()["recheck"], ["05", "06", "T1"])

    def test_mutual_watches_do_not_requeue_the_unit_being_saved(self):
        rev = self.setup_chain()
        self.save(rev, "--watch", self.scan)
        self.assertEqual({r["id"] for r in self.call("resume")["waiting"]}, {"05", "06"})

    def test_uncheckpointed_file_edit_holds_indirect_copies(self):
        rev = self.setup_chain()
        self.doc.write_text("未登记的改动", encoding="utf-8")
        self.assertEqual({r["id"] for r in self.call("resume")["waiting"]}, {"T1", "05", "06"})
        with self.assertRaises(ValueError):
            self.save(rev, "--decision", "未核上游", tid="06")

    def test_handoff_cannot_claim_an_unfinished_new_dependency(self):
        self.setup_chain()
        self.rows[0]["requirement"] = "更新报价"
        sources.write_requirements(self.ledger, self.rows)
        rev = self.bind()["revision"]
        out = self.p / "newcopy.txt"
        out.write_text("编号07演练", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.save(rev, "--watch", self.doc, "--file", out, "--handover", "未处理的依赖",
                      tid="07", state="已交接")

    def test_intake_new_version_is_not_selected_or_dismissed_without_decision(self):
        file = self.p / "证明.txt"
        def receive(batch):
            file.write_text(batch, encoding="utf-8")
            return self.call("intake", "--source", file, "--batch", batch, "--apply")["entries"][0]
        v1 = receive("第一批")
        r = self.save(self.bind()["revision"], "--file", self.doc, "--watch", self.p / v1["path"])
        v2 = receive("第二批")
        report = self.call("resume")
        self.assertIn("同名异版", " ".join(report["open"]))
        self.assertEqual(report["intake"]["unreviewed_versions"][0]["sha256"], v2["sha256"])
        self.assertEqual(report["work"]["T1"]["watch"][0]["sha256"], v1["sha256"])
        with self.assertRaises(ValueError):
            self.save(r["revision"], "--reviewed-intake", v2["sha256"])
        with self.assertRaises(ValueError):
            self.save(r["revision"], "--reviewed-intake", v1["sha256"], "--decision", "演练")
        self.save(r["revision"], "--reviewed-intake", v2["sha256"], "--decision", "演练保留首批")
        report = self.call("resume")
        self.assertFalse(report["intake"]["unreviewed_versions"])
        self.assertEqual(report["work"]["T1"]["watch"][0]["sha256"], v1["sha256"])
        receive("第三批")
        self.assertEqual(len(self.call("resume")["intake"]["unreviewed_versions"]), 1)


if __name__ == "__main__":
    unittest.main()
