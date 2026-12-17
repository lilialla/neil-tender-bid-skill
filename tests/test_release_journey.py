"""Offline bid: versioned evidence, assembly, hand-off and submission history."""
from copy import deepcopy
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

S = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(S))
import assembly
import sources
import start
import tender


class Lifecycle(unittest.TestCase):
    def setUp(self):
        from pypdf import PdfWriter
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "工作"
        self.raw = self.base / "采购.txt"
        self.raw.write_text("应提供团队证明。")
        index = sources.initialize(self.root, [self.raw])
        index["scope"] = {"status": "confirmed", "basis": "合成来源", "missing": []}
        index["sources"][0]["pages"][0].update(read_status="verified", read_basis="合成核对",
            coverage=[dict(start_line=1, end_line=1, status="requirements_found",
                           checks=["structure","meaning","risk"], requirement_ids=["R1"])])
        index["cross_checks"] = {k: {"status": "不适用", "basis": "本例无该事项"}
                                  for k in ("references", "scoring", "forms")}
        sources.write_json(self.root / "sources.json", index)
        row = dict(zip(sources.COLUMNS, ["R1", "主｜采购.txt｜1｜第一段", "应提供团队证明。", "提供证明",
                    "资格要求", "有证明", "团队证明", "", "已确认"]))
        sources.write_requirements(self.root / "requirements.csv", [row])
        self.frozen = sources.freeze(self.root, "合成复核员", "演练批准", sources.check_project(self.root)["digest"])
        self.file = self.root / "册.pdf"
        w = PdfWriter()
        w.add_blank_page(width=300, height=200)
        w.write(self.file)
        self.files = [{"path": str(self.file), "sha256": sources.sha256(self.file)}]
        self.context = {"chapters": [{"id": "05", "requirement_ids": ["R1"]}]}
        self.execution = {}
        self.checks = []

    def assess(self, stage="signing"):
        return assembly.assess_files(self.files, self.checks, self.execution, stage, source_project=self.root,
                                     context=self.context, checklist_dir=self.root)

    def gates(self, stage="signing"):
        r = self.assess(stage)
        self.checks.extend({"gate": "G"+str(k), "result":"通过", "stage":stage, "evidence":"合成逐项核对",
                            "files_digest":r["files_digest"], "basis_digest":r["basis_digest"]} for k in range(1,7))
        return self.assess(stage)

    def test_relative_files_are_resolved_from_checklist_not_process_dir(self):
        self.files[0]["path"] = self.file.name
        self.context["chapters"][0]["material_ids"] = ["m"]
        self.context["materials"] = {"m": {**self.files[0], "pages": [1], "status": "confirmed"}}
        self.assertTrue(self.gates()["all_checks_passed"])

    def test_history_not_a_failed_current_gate(self):
        self.gates("draft")
        self.assertTrue(self.gates()["all_checks_passed"])
        self.checks[-1]["evidence"] = "  "
        self.assertFalse(self.assess()["all_checks_passed"])

    def test_current_manual_checks_never_bypass_unmapped_requirement(self):
        self.context = {}
        self.assertFalse(self.gates()["all_checks_passed"])

    def test_current_manual_checks_never_bypass_unapproved_commitment(self):
        self.context["shared"] = {"hours": {"kind":"commitment","status":"confirmed","value":5,"source":"合成说明"}}
        self.context["chapters"][0]["shared_keys"] = ["hours"]
        self.assertFalse(self.gates()["all_checks_passed"])

    def test_changed_source_document_invalidates_assembly_review(self):
        candidate = assembly.assemble_pdf([{**self.files[0], "pages": [1]}], self.root / "待签.pdf")
        self.files = [candidate]
        self.assertTrue(self.gates()["all_checks_passed"])
        self.file.write_bytes(b"changed")
        self.assertFalse(self.assess()["all_checks_passed"])

    def test_submitted_needs_receipt_do_not_suggest_resubmission(self):
        r = self.gates("submitted")
        self.execution["submission_approval"] = {"basis": "合成确认", "confirmed_by": "合成审定员",
                  "files_digest": r["files_digest"], "basis_digest": r["basis_digest"]}
        self.assertFalse(self.assess("submitted")["all_checks_passed"])
        self.execution["submission"] = {**self.execution["submission_approval"], **self.files[0]}
        self.assertFalse(self.assess("submitted")["submitted"], "候选文件本身不能充当回执")
        receipt = self.root / "假回执.txt"
        receipt.write_text("TEST ONLY")
        self.execution["submission"].update(path=receipt.name, sha256=sources.sha256(receipt))
        ok = self.assess("submitted")
        self.assertTrue(ok["submitted"] and ok["all_checks_passed"])
        receipt.write_text("CHANGED")
        missing = self.assess("submitted")
        self.assertFalse(missing["all_checks_passed"] or missing["submitted"])
        self.assertNotIn("可递交", missing["state"])
        self.assertIn("原", missing["state"])

    def test_freeze_snapshot_and_human_record_reconciled(self):
        f = self.root / "freeze.json"
        prior = sources.read_json(f)
        sources.write_json(f, {"digest": prior["digest"]})
        self.assertNotEqual(sources.check_project(self.root)["freeze_status"], "current")
        sources.write_json(f, prior)
        (self.frozen / "requirements.csv").write_bytes(b"tampered")
        self.assertNotEqual(sources.check_project(self.root)["freeze_status"], "current")
        with self.assertRaises(ValueError):
            sources.freeze(self.root, "模拟", "演练", prior["digest"])

    def test_missing_nested_index_does_not_create_another(self):
        folder = self.base / "正常项目"
        (folder / start.INNER).mkdir(parents=True)
        (folder / start.INNER / "sources.json").write_text("{}")
        with self.assertRaises(ValueError):
            start.resolve(folder)

    def test_garbled_pdf_uses_clean_secondary_reader_or_stays_open(self):
        from pypdf._page import PageObject
        with patch.object(PageObject, "extract_text", return_value="\x00\x00坏字\ufffd"), \
                patch.object(sources, "_alternate_native_text", return_value=["正常文字"]) as reader:
            from pypdf import PdfWriter
            from pypdf.generic import DecodedStreamObject, NameObject
            w = PdfWriter()
            p = w.add_blank_page(width=200, height=300)
            p[NameObject("/Contents")] = w._add_object(DecodedStreamObject())
            p["/Contents"].set_data(b"BT ET")
            w.write(self.file)
            page = sources.inspect_file(self.file)["pages"][0]
            self.assertEqual(page["text"], "正常文字")
            reader.return_value = []
            page = sources.inspect_file(self.file)["pages"][0]
            self.assertEqual(page["read_status"], "unreadable")
            self.assertEqual(page["text"], "")

    def test_inconsistent_and_ambiguous_json_fail(self):
        f = self.root / "event.json"
        for value in ('{"price":2,"price":3}', '{"a":NaN}', '{"a":1e999}'):
            f.write_text(value)
            with self.assertRaises(ValueError):
                sources.read_json(f)

    def test_missing_original_evidence_file_cannot_be_new_output(self):
        parts = self.root / "parts.json"
        sources.write_json(parts, [{**self.files[0], "pages":[1]}])
        out = self.root / "out.pdf"
        r = subprocess.run([sys.executable, str(S/"tender.py"), "assemble", "--parts", str(parts),
                         "--out", str(out), "--manifest", str(out/"map.json")], capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(out.exists())


    def cmd(self, *args, want=None):
        proc = subprocess.run([sys.executable, "-B", str(S/"tender.py"), *map(str, args)],
                              cwd=self.base, capture_output=True, text=True, timeout=45)
        self.assertIn(proc.returncode, (0, 1) if want is None else (want,), proc.stderr + proc.stdout[:280])
        return json.loads(proc.stdout if proc.stdout else proc.stderr)

    def _register(self, *args):
        argv = ("record", "--project", self.root, *args)
        before = (self.root / "chapters.json").read_bytes()
        preview = self.cmd(*argv)
        self.assertEqual(before, (self.root / "chapters.json").read_bytes())
        self.assertFalse(preview["applied"])
        applied = self.cmd(*argv, "--apply", "--expect", preview["preview_digest"])
        self.assertTrue(applied["applied"])
        return applied["recorded"]

    def test_complete_release_without_hand_editing_the_index(self):
        sources.write_json(self.root / "chapters.json", self.context)
        self._register("--file", self.file)
        checks = [a for k in range(1, 7) for a in ("--gate",f"G{k}=通过=合成第{k}项已核")]
        self.assertTrue(self._register("--by","合成甲","--stage","signing", *checks)["all_checks_passed"])
        self.assertTrue(self._register("--by","合成甲","--stage","submission", *checks)["all_checks_passed"])
        self.assertTrue(self._register("--approve","--by","合成乙","--basis","TEST演示认可")["submission_approved"])
        receipt = self.base / "TEST-receipt.txt"
        receipt.write_text("Synthetic simulation only.")
        filed = self._register("--receipt", receipt, "--by", "合成甲", "--basis", "TEST演示凭据")
        self.assertTrue(filed["submitted"])
        self.assertTrue(self._register("--by","合成甲","--stage","submitted", *checks)["all_checks_passed"])
        res = self.cmd("resume", "--project", self.root)
        self.assertTrue(res["delivery"]["submitted"])
        self.assertIn("不重复", res["first_action"])
        receipt.unlink()
        bad = self.cmd("resume", "--project", self.root, want=1)
        self.assertIn("勿重复", bad["first_action"])
        self.assertFalse(bad["delivery"]["submitted"])
        report = self.cmd("status","--project", self.root,"--stage","submitted",want=1)
        self.assertFalse(report["all_checks_passed"])

    def test_candidate_changes_in_preview_reject_write(self):
        idx = self.root / "chapters.json"
        sources.write_json(idx, self.context)
        before = idx.read_bytes()
        args = ("record", "--project", self.root, "--file", self.file)
        preview = self.cmd(*args)
        self.file.write_bytes(b"changed")
        self.cmd(*args, "--apply", "--expect", preview["preview_digest"], want=2)
        self.assertEqual(before, idx.read_bytes())

    def test_pages_and_originals_move_together(self):
        sources.write_json(self.root / "chapters.json", self.context)
        result = assembly.assemble_pdf([{**self.files[0], "pages":[1]}], self.root / "new.pdf")
        mapping = self.base / "metadata.json"
        sources.write_json(mapping, result)
        self._register("--file",self.root / "new.pdf","--manifest",mapping)
        self.file.write_bytes(b"changed")
        report = self.cmd("status","--project", self.root,"--stage","signing",want=1)
        self.assertTrue(any(r["item"] == "装配来源或页映射" for r in report["findings"]))


    def test_official_candidate_must_be_readable_and_no_template_slots(self):
        import docx
        self.file.write_bytes(b"not pdf")
        self.files[0]["sha256"] = sources.sha256(self.file)
        self.assertFalse(self.gates()["all_checks_passed"])
        path = self.root / "引用表.docx"
        doc = docx.Document()
        p = doc.add_paragraph("报价")
        p.add_run("{{未填")
        p.add_run("金额}}")
        doc.save(path)
        self.files = [{"path": path.name, "sha256": sources.sha256(path)}]
        self.assertFalse(self.gates()["all_checks_passed"])

    def test_pending_attribution_cannot_be_whitespace(self):
        self.context.update(shared={"x":{"status":"confirmed","source":"  ","value":"演示"}},
                            chapters=[{"id":"A","requirement_ids":["R1"],"shared_keys":["x"]}])
        self.assertFalse(self.gates()["all_checks_passed"])

    def test_separate_approval_and_actual_execution(self):
        self.assertTrue(self.gates("submission")["all_checks_passed"])
        self.assertFalse(self.assess("submission")["submission_approved"])
        initial = self.assess("submission")
        self.execution["submission_approval"] = dict(confirmed_by="TEST", basis="真实决定位置仅模拟",
            files_digest=initial["files_digest"], basis_digest=initial["basis_digest"])
        self.assertTrue(self.assess("submission")["submission_approved"])
        self.execution["submission"] = {"path":"回执不存在.txt"}
        self.assertFalse(self.assess("submission")["all_checks_passed"])
        self.assertNotIn("可递交", self.assess("submission")["state"])

    def test_same_batch_changes_before_commit(self):
        import intake
        item = self.base / "draft.txt"
        item.write_text("first")
        p = intake.run(self.root, [item])
        item.write_text("changed")
        with self.assertRaises(ValueError):
            intake.run(self.root, [item], apply=True, expect=p["preview_digest"])
        self.assertFalse((self.root/"intake/manifest.json").exists())
        p = intake.run(self.root, [item])
        self.assertTrue(intake.run(self.root,[item],apply=True,expect=p["preview_digest"])["applied"])


    def _through_approval(self):
        sources.write_json(self.root / "chapters.json", self.context)
        self._register("--file", self.file)
        checks = [x for n in range(1,7) for x in ("--gate", f"G{n}=通过=测试第{n}项")]
        self._register("--stage","submission","--by","演练人员",*checks)
        approved = self._register("--approve","--by","合成复核","--basis","演练决定")
        self.assertTrue(approved["submission_approved"])
        return checks

    def test_approval_does_not_survive_new_blocked_finding(self):
        checks = self._through_approval()
        after = self._register("--stage","submission","--by","演练人员","--gate","G6=阻断=签章差异")
        self.assertFalse(after["submission_approved"])
        self.assertNotIn("人工决定递交",after["state"])
        self.cmd("record","--project",self.root,"--approve","--by","合成复核","--basis","演练",want=2)
        self._register("--stage","submission","--by","演练人员",*checks[:-2],"--gate","G6=通过=已核对回传签章")
        new = self._register("--approve","--by","合成复核","--basis","演练重新审定")
        self.assertTrue(new["all_checks_passed"] and new["submission_approved"])
        index = sources.read_json(self.root/"chapters.json")
        self.assertEqual(index["execution_history"][0]["submission_approval"]["basis"], "演练决定")
        self.cmd("record","--project",self.root,"--approve","--by","合成复核","--basis","演练重新审定",want=2)

    def test_chapter_index_is_not_a_receipt_and_corrections_do_not_overwrite(self):
        self._through_approval()
        prefix = ("record","--project",self.root, "--by","测试经办", "--basis","模拟")
        self.cmd(*prefix,"--receipt",self.root/"chapters.json",want=2)
        a,b=self.root/"receiptA.txt",self.root/"receiptB.txt"
        a.write_text("原测试回执")
        b.write_text("替代测试回执")
        self._register("--by","测试经办","--basis","模拟","--receipt",a)
        self.cmd(*prefix,"--receipt",b,want=2)
        self._register("--by","测试经办","--basis","模拟","--receipt",b,"--correct-receipt","核原办理记录后更正附件")
        history=sources.read_json(self.root/"chapters.json")["execution_history"]
        self.assertEqual(history[-1]["submission"]["path"], a.name)
        self.assertTrue(a.is_file())

    def test_gate_cannot_bind_positive_attestation_to_old_file_digest(self):
        sources.write_json(self.root/"chapters.json",self.context)
        self._register("--file", self.file)
        self.file.write_bytes(b"unrelated")
        self.cmd("record","--project",self.root,"--by","测试","--stage","signing","--gate","G5=通过=核毕",want=2)

    def test_derive_resolves_pages_from_parent_directory(self):
        src = self.root/"master.json"
        sources.write_json(src, {"path":self.file.name,"sha256":sources.sha256(self.file),"page_count":1})
        self.cmd_empty("derive","--master",src,"--out-dir",self.root/"exports","--stamp-pages","1")
        self.assertTrue((self.root/"exports/page_map.json").is_file())

    def cmd_empty(self,*args):
        r=subprocess.run([sys.executable,"-B",str(S/"tender.py"),*map(str,args)],cwd=self.base,
                         text=True,capture_output=True,timeout=20)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_proof_marks_stable_across_processes(self):
        ctx = self.context
        ctx["materials"] = {"sample"+str(n):{"sha256":"0"*64,"path":"missing"+str(n)} for n in range(6)}
        ctx["chapters"][0]["material_ids"] = list(ctx["materials"])
        sources.write_json(self.root/"chapters.json",ctx)
        self._register("--file",self.file)
        args=("record","--project",self.root,"--stage","signing","--by","测试","--gate","G3=待核=六项待取")
        digests=set()
        for seed in ("1","2","33"):
            with patch.dict(os.environ,{"PYTHONHASHSEED":seed}):
                digests.add(self.cmd(*args)["preview_digest"])
        self.assertEqual(len(digests),1)

    def test_whitespace_review_evidence_is_not_confirmation(self):
        idx = self.root/"sources.json"
        d = sources.read_json(idx)
        d["scope"]["basis"] = " "
        d["sources"][0]["pages"][0]["read_basis"] = "\t"
        d["cross_checks"]["scoring"]["basis"] = "　"
        sources.write_json(idx,d)
        r=sources.check_project(self.root)
        self.assertFalse(r["can_freeze"])
        self.assertGreaterEqual(len(r["findings"]),3)

    def test_global_submission_warning_is_not_lost_when_filtered(self):
        import delivery
        ctx = {"work":{"control":{"path":"demo.xlsx"}},"files":self.files}
        report = {"first_action":"下一章","open":[],"scope_filter":{"id":"B"}}
        recorded={"execution":[{"kind":"递交","receipt":"合成平台回执","status":"已核实","task_ids":["A"]}]}
        with patch("desk._controls",return_value=(recorded,"test")):
            self.assertTrue(delivery._possible_submission(ctx,self.root))
            with patch("delivery.status",return_value={"state":"待核", "submission_approved":False,
                      "submitted":False,"all_checks_passed":False,"files_digest":"demo","findings":[]}):
                delivery.resume_delivery(self.root,ctx,report)
        self.assertIn("勿重复",report["first_action"])
        self.assertFalse(report["delivery"]["submitted"])
