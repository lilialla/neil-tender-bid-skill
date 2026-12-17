"""Synthetic tests for resumption, change detection, and source integrity."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import chapters
import sources


class ChangeTests(unittest.TestCase):
    def test_unmapped_shared_change_or_material_never_proves_no_change(self):
        original = {"chapters": [{"id": "A"}, {"id": "B", "shared_keys": ["X"]}],
                    "shared": {"X": {"value": "甲"}}, "materials": {}}
        for kind in ("shared", "materials"):
            altered = copy.deepcopy(original)
            altered[kind]["Y"] = {"value": "乙"}
            for old, new in ((original, altered), (altered, original)):
                changes = chapters.impact(old, new, [], [])
                self.assertEqual(changes["uncertain"], ["A", "B"])
                self.assertTrue(changes["issues"])
                self.assertFalse(changes["unchanged"])

    def test_linked_fact_changes_only_its_consumer(self):
        a = {"chapters": [{"id": "A"}, {"id": "B", "template": "{{person}}"}],
             "shared": {"person": {"value": "甲"}}}
        b = copy.deepcopy(a)
        b["shared"]["person"]["value"] = "乙"
        self.assertEqual(chapters.impact(a, b, [], []),
                         {"affected": ["B"], "unchanged": ["A"], "uncertain": [], "issues": []})

    def test_read_and_recheck_word_structural_locator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "form.docx"
            from docx import Document
            doc = Document()
            doc.add_paragraph("附件一")
            doc.add_table(1, 1).cell(0, 0).text = "不得少于三份"
            doc.sections[0].footer.paragraphs[0].text = "页下注明签字"
            doc.save(f)
            project = root / "project"
            record = sources.initialize(project, [f])
            src = record["sources"][0]
            self.assertEqual(src["health"], "readable")
            self.assertIn("不得少于三份", src["pages"][0]["text"])
            self.assertIn("页下注明签字", src["pages"][0]["text"])
            self.assertFalse(sources.check_project(project)["can_freeze"])
            src["pages"][0]["text"] = "篡改"
            src["pages"][0]["text_sha256"] = sources.text_sha256("篡改")
            sources.write_json(project / "sources.json", record)
            self.assertTrue(any(i["gate"] == "G1" and "原件不符" in i["evidence"]
                                for i in sources.check_project(project)["findings"]))

    def test_invalid_docx_cannot_be_marked_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "empty.docx"
            with zipfile.ZipFile(f, "w") as z:
                z.writestr("word/document.xml", "<test>no paragraphs</test>")
            self.assertEqual(sources.inspect_file(f)["health"], "invalid")


class DeskTests(unittest.TestCase):
    def setUp(self):
        from tender import parser
        self.cli = parser()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.doc = self.root / "稿件.txt"
        self.doc.write_text("初稿", encoding="utf8")

    def run_cmd(self, name, *argv):
        args = self.cli.parse_args([name, "--project", str(self.root), *map(str, argv)])
        return args.handler(args)

    def save(self, rev, who="甲", cid="A", *argv):
        return self.run_cmd("checkpoint", "--expect", rev, "--owner", who, "--id", cid,
                            "--state", "进行中", "--step", "对照初稿", "--file", self.doc, *argv)

    def test_interrupted_resume_detects_real_edit_and_never_mutates(self):
        self.assertEqual(self.run_cmd("resume")["revision"], "missing")
        new = self.save("missing")
        self.doc.write_text("手改稿", encoding="utf8")
        snapshot = self.run_cmd("resume")
        self.assertEqual(snapshot["revision"], new["revision"])
        self.assertTrue(snapshot["changes"])
        self.assertEqual(snapshot["ready"], [])
        self.assertEqual(snapshot["waiting"][0]["id"], "A")
        with self.assertRaises(ValueError):
            self.save("missing")
        accepted = self.save(snapshot["revision"])
        self.assertNotEqual(accepted["revision"], new["revision"])
        self.assertFalse(self.run_cmd("resume")["changes"])

    def test_owner_guard_and_one_current_writer(self):
        rev = self.save("missing")["revision"]
        with self.assertRaises(ValueError):
            self.save(rev, "乙")
        with self.assertRaises(ValueError):
            self.save(rev, "甲", "B")
        self.save(rev, "乙", "A", "--handover", "模拟确认交接")
        self.assertEqual(self.run_cmd("resume")["work"]["A"]["owner"], "乙")

    def test_broken_links_and_duplicates(self):
        d = self.root / "第二批"
        d.mkdir()
        (d / self.doc.name).write_text("其他版本")
        (d / "重复.txt").write_bytes(self.doc.read_bytes())
        (d / "说明.md").write_text("[丢失](无此文件.txt) [保留](重复.txt) [外部](https://example.org)")
        status = self.run_cmd("resume", "--scan", self.root)
        self.assertEqual([len(status["inventory"][key]) for key in ("identical", "name_conflicts", "broken_links")],
                         [1, 1, 1])
        self.assertFalse((self.root / "chapters.json").exists())

    def test_controls_bind_without_replacing_manual_decisions(self):
        import desk
        data = {"tasks": [{"id": "t", "chapter": "A", "requirement_ids": []},
                          {"id": "demo", "chapter": "B", "example": True}],
                "facts": [{"key": "test", "value": "甲", "source": "合成", "chapters": ["A"], "status": "已确认"}]}
        source = {"chapters": [], "shared": {}, "work": {"units": {"X": {"owner": "甲"}}}}
        first, info, errors = desk.prepare_links(source, data, [])
        self.assertFalse(errors)
        self.assertFalse(source["chapters"])
        self.assertEqual(first["chapters"][0]["shared_keys"], ["test"])
        self.assertEqual(len(first["chapters"]), 1)
        first["work"]["control"] = info
        second, info2, errors = desk.prepare_links(first, data, [])
        self.assertEqual(first, second)
        first["shared"]["test"]["value"] = "人工调整"
        # Even when stored objects are serialized separately, the reference snapshot protects hand edits.
        first["work"]["control"] = copy.deepcopy(info2)
        self.assertTrue(desk.prepare_links(first, data, [])[2])
        self.assertEqual(first["work"]["units"]["X"]["owner"], "甲")

    def test_control_change_between_preview_and_apply(self):
        import desk
        from unittest.mock import patch
        empty = {"tasks": [], "facts": []}
        with patch.object(desk, "_controls", return_value=(empty, "a" * 64)):
            with self.assertRaises(ValueError):
                self.run_cmd("bind", "--control", self.doc, "--apply",
                             "--expect", "missing", "--expected-control", "a" * 64)
        self.assertFalse((self.root / "chapters.json").exists())


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        import tender
        self.p = tender.parser()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_cmd(self, *args):
        import start
        parsed = self.p.parse_args(list(map(str, args)))
        if getattr(parsed, "project", None):
            parsed.project = start.resolve(parsed.project)
        return parsed.handler(parsed)

    def test_fresh_folder_portable_sibling_inputs_and_refuse_second_start(self):
        home = self.root / "source"
        home.mkdir()
        raw = home / "采购.txt"
        raw.write_text("测试项目条款。", encoding="utf-8")
        dest = home / "30010101_演练"
        with patch("doctor.diagnose", side_effect=OSError("synthetic")):
            result = self.run_cmd("start", "--source", raw, "--folder", dest)
        self.assertFalse(result["preflight"]["available"])
        self.assertEqual(result["summary"]["task_count"], 0)
        self.assertTrue(Path(result["control"]).exists())
        with self.assertRaises(ValueError):
            self.run_cmd("start", "--source", raw, "--folder", dest)
        copy = home.rename(self.root / "different")
        resumed = self.run_cmd("resume", "--project", copy / dest.name)
        self.assertFalse(resumed["changes"])
        self.assertEqual(resumed["sources"]["requirement_count"], 0)
        self.assertEqual(resumed["sources"]["freeze_status"], "none")
        self.assertEqual(resumed["sources"]["gates"]["G1"], "待核")
        (copy / "采购.txt").write_text("更新条件", encoding="utf-8")
        changed = self.run_cmd("resume", "--project", copy / dest.name)
        self.assertEqual(changed["sources"]["gates"]["G1"], "阻断")
        self.assertEqual(changed["first_action"]["id"], "采购原件")

    def test_preflight_only_exposes_counts_never_modifies_preferences(self):
        import doctor
        info = {"observed_span": ["01:00:01", "01:01:01"], "abnormal_closes": 1,
                "events": {"updates": {"count": 1}}, "unreadable_log_count": 0, "connections": []}
        with patch.object(doctor, "diagnose", return_value=info), patch.object(doctor, "_prefs", return_value={}), \
                patch("doctor.subprocess.run") as command:
            r = doctor.kickoff()
            command.assert_not_called()
        self.assertEqual(r["abnormal_closes"], 1)
        self.assertEqual(r["update_installations"], 1)
        self.assertNotIn("01:00:01", json.dumps(r))
        self.assertTrue(r["reminder"])

    def test_resume_focus_handles_non_owner_blocks(self):
        rev = "missing"
        for owner, key in [("甲", "X"), ("乙", "Y")]:
            result = self.run_cmd("checkpoint", "--project", self.root, "--id", key, "--expect", rev,
                                  "--state", "待决定", "--owner", owner, "--issue", "待审", "--step", key)
            rev = result["revision"]
        for selector, value in (("--owner", "乙"), ("--id", "Y")):
            status = self.run_cmd("resume", "--project", self.root, selector, value)
            self.assertEqual(status["first_action"]["id"], "Y")
            self.assertEqual(list(status["work"]), ["Y"])

    def test_blank_row_fill_preserves_missing_and_refuses_stale_data(self):
        from docx import Document
        old = self.root / "original.docx"
        new = self.root / "filled.docx"
        data = self.root / "cells.json"
        doc = Document()
        doc.add_paragraph("旧样例介绍")
        table = doc.add_table(rows=2, cols=2)
        table.style = "Table Grid"
        table.cell(0, 0).text = "成员"
        table.cell(0, 1).text = "资格"
        doc.save(old)
        sources.write_json(data, {"header": ["成员", "资格"], "rows": [["甲", "A"], ["乙", None]]})
        argv = ("word", "--source", old, "--table", 1, "--expect", sources.sha256(old), "--data", data, "--out", new)
        result = self.run_cmd(*argv)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["gaps"]), 1)
        readback = Document(new)
        self.assertEqual(len(readback.tables[0].rows), 3)
        self.assertEqual(readback.tables[0].cell(2, 1).text, "")
        self.assertNotIn("旧样例介绍", "".join(sources.word_texts(new)))
        self.assertEqual(readback.tables[0].style.name, table.style.name)
        with self.assertRaises(ValueError):
            self.run_cmd("word", "--source", new, "--table", 1, "--expect", sources.sha256(new),
                         "--data", data, "--out", self.root / "again.docx")
        self.assertFalse((self.root / "again.docx").exists())
