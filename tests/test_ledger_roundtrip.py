"""Offline candidate compilation and fail-closed writes against synthetic sources."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"))
import sources
import start
import storage
import tender


class LedgerRoundtrip(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "工作"
        self.source = self.root / "合成.txt"
        self.source.write_text("第一章\n\n证明须在有效期内，\f但延期证明除外。\n每项得1分。", encoding="utf-8")
        self.path = self.root / "判断.json"
        self.cli("init", "--project", self.project, "--source", self.source)
        self.plan = {"base_digest": self.read()["base_digest"], "pages": [
            {"source": self.source.name, "page": 1, "blocks": [
                {"lines": [1, 2], "status": "no_requirement", "note": "章名和空行"},
                {"lines": [3, 3], "ids": ["R1"], "role": "主", "location": "第一章首段", "anchor": "有效期内"}]},
            {"source": self.source.name, "page": 2, "blocks": [
                {"lines": [1, 1], "ids": ["R1"], "role": "主", "location": "续段例外", "anchor": "延期证明"},
                {"lines": [2, 2], "ids": ["R2"], "role": "主", "location": "计分段", "anchor": "得1分"}]}],
            "requirements": [
                {"id": "R1", "requirement": "提交有效证明", "consequence": "资格，未写失效后果",
                 "condition": "有效期内，延期证明除外", "proof": "证明", "clarification": "", "status": "待复核"},
                {"id": "R2", "requirement": "按项计分", "consequence": "评分", "condition": "每项1分",
                 "proof": "相应证明", "clarification": "未写明上限", "status": "待澄清"}]}

    def cli(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = tender.main(list(map(str, args)))
        self.assertEqual(actual, code, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue() or err.getvalue())

    def read(self, *args, code=0):
        return self.cli("ledger", "--project", self.project, *args, code=code)

    def preview(self, *args, code=1):
        sources.write_json(self.path, self.plan)
        return self.read("--input", self.path, *args, code=code)

    def apply(self, digest, code=1):
        return self.read("--input", self.path, "--apply", "--expected-digest", digest, code=code)

    def snapshot(self):
        return {p.relative_to(self.project): p.read_bytes() for p in self.project.rglob("*") if p.is_file()}

    def test_read_preview_apply_recheck_and_protect(self):
        before = self.snapshot()
        view = self.read("--source", self.source.name, "--page", 1)
        page, = view["sources"][0]["pages"]
        self.assertEqual(page["lines"], {"1": "第一章", "2": "", "3": "证明须在有效期内，"})
        self.assertEqual(view["base_digest"], self.plan["base_digest"])
        self.assertEqual(self.read("--source", self.source.name, "--page", 3, code=1)["status"], "failed")
        self.assertEqual(self.read("--page", 1, code=1)["status"], "failed")
        preview = self.preview()
        self.assertEqual(preview["status"], "partial")
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["digest"], self.preview()["digest"])
        self.assertEqual(before, self.snapshot())
        row = preview["requirements"][0]
        self.assertEqual(list(row), sources.COLUMNS)
        self.assertEqual(row["source_text"], "证明须在有效期内，\n但延期证明除外。")
        self.assertIn("主｜合成.txt｜1—2｜", row["source_locations"])
        self.assertIn("第3行", row["source_locations"])
        applied = self.apply(preview["digest"])
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["requirements"], sources.read_requirements(self.project / "requirements.csv"))
        data = sources.read_json(self.project / "sources.json")
        self.assertEqual(data["scope"]["status"], "needs_review")
        self.assertEqual(data["cross_checks"]["references"]["status"], "待核")
        first, second = data["sources"][0]["pages"]
        self.assertEqual(first["read_status"], "needs_review")
        self.assertEqual(first["coverage"][1]["checks"], [])
        self.assertEqual(second["coverage"][0]["requirement_ids"], ["R1"])
        report = self.cli("check", "--project", self.project, "--full", code=1)
        self.assertEqual(report["gates"], preview["gates"])
        self.assertFalse(report["can_freeze"])
        self.assertEqual(report["freeze_status"], "none")
        saved = self.snapshot()
        self.assertTrue(self.read()["protected"])
        self.assertFalse(self.apply(preview["digest"])["applied"])
        self.assertEqual(saved, self.snapshot())

    def test_full_review_uses_real_bindings_and_does_not_freeze(self):
        self.plan.update(scope={"status": "confirmed", "basis": "合成输入全本", "missing": []},
                         versions={self.source.name: "合成版"},
                         cross_checks={"references": {"status": "通过", "basis": "第二页承接首段"},
                                       "scoring": {"status": "通过", "basis": "第二页按项计分"},
                                       "forms": {"status": "不适用", "basis": "两页均无表式"}})
        for p in self.plan["pages"]:
            p.update(read_status="verified", read_basis="逐行比对合成原件")
            for b in p["blocks"]:
                b["checks"] = ["structure", "meaning", "risk"]
        for r in self.plan["requirements"]:
            r.update(status="已确认", clarification="")
        report = self.preview(code=0)
        self.assertTrue(self.apply(report["digest"], code=0)["applied"])
        full = self.cli("check", "--project", self.project)
        self.assertTrue(full["can_freeze"])
        self.assertEqual(full["freeze_status"], "none")
        sources.freeze(self.project, "合成测试员", "仅模拟确认", full["digest"])
        before = self.snapshot()
        self.assertEqual(self.read()["freeze_status"], "current")
        self.assertFalse(self.apply(report["digest"])["applied"])
        self.assertEqual(before, self.snapshot())

    def test_bad_inputs_never_write(self):
        original, before = deepcopy(self.plan), self.snapshot()
        for change in (
            lambda d, p, b, r: d.update(requirements=[]),
            lambda d, p, b, r: d.update(base_digest="stale"),
            lambda d, p, b, r: d["pages"].pop(),
            lambda d, p, b, r: d["pages"].append(p),
            lambda d, p, b, r: p.update(page=True),
            lambda d, p, b, r: p.update(page=3),
            lambda d, p, b, r: p.update(source="误选.txt"),
            lambda d, p, b, r: p.update(read_status="verified", read_basis=" "),
            lambda d, p, b, r: p.update(read_status="verified", read_basis="已核", blank_verified=True),
            lambda d, p, b, r: p["blocks"].pop(),
            lambda d, p, b, r: b.update(lines=[2, 3]),
            lambda d, p, b, r: b.update(lines=[3, 4]),
            lambda d, p, b, r: b.update(anchor="延期证明"),
            lambda d, p, b, r: b.update(ids=["R1", "R1"]),
            lambda d, p, b, r: b.update(ids=["R1", "R3"]),
            lambda d, p, b, r: b.update(status="no_requirement"),
            lambda d, p, b, r: b.update(checks=["risk", "risk"]),
            lambda d, p, b, r: b.update(role="冲突"),
            lambda d, p, b, r: d["requirements"].append(r),
            lambda d, p, b, r: d["requirements"].append(dict(r, id="R3")),
            lambda d, p, b, r: r.update(proof=""),
            lambda d, p, b, r: r.update(source_text="自填引文"),
            lambda d, p, b, r: r.update(status="待澄清"),
            lambda d, p, b, r: r.update(status="已被补遗取代", clarification="替代要求：R999"),
            lambda d, p, b, r: r.update(status="已被补遗取代", clarification="替代要求：R2"),
            lambda d, p, b, r: d.update(scope={"status": "confirmed", "basis": "缺附表", "missing": ["附表"]}),
            lambda d, p, b, r: d.update(cross_checks={"forms": {"status": "通过", "basis": ""}}),
        ):
            self.plan = deepcopy(original)
            page = self.plan["pages"][0]
            change(self.plan, page, page["blocks"][1], self.plan["requirements"][0])
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertEqual(self.preview()["status"], "failed")
                self.assertEqual(self.snapshot(), before)

    def test_empty_page_pending_conflict_and_proven_replacement(self):
        self.project = self.root / "附空白页"
        self.source.write_bytes(self.source.read_bytes() + b"\f")
        sources.initialize(self.project, [self.source])
        self.plan["base_digest"] = self.read()["base_digest"]
        blank = {"source": self.source.name, "page": 3, "blocks": []}
        self.plan["pages"].append(blank)
        self.plan["pages"][1]["blocks"][0]["role"] = "冲突"
        self.plan["requirements"][0].update(status="待澄清", clarification="例外范围待解释")
        report = self.preview()
        self.assertNotIn("blank_verified", report["pages"][2])
        self.assertEqual(report["pages"][2]["read_status"], "unreadable")
        self.assertIn("冲突｜合成.txt｜2｜", report["requirements"][0]["source_locations"])
        blank.update(read_status="verified", read_basis="模拟逐页核对")
        self.assertEqual(self.preview()["status"], "failed")
        blank["blank_verified"] = True
        self.plan["pages"][1]["blocks"][0]["role"] = "主"
        self.plan["requirements"][0].update(status="已被补遗取代", clarification="替代要求：R2")
        self.plan["requirements"][1].update(status="已确认", clarification="")
        result = self.apply(self.preview()["digest"])
        self.assertTrue(result["pages"][2]["blank_verified"])
        self.assertEqual(result["requirements"][0]["status"], "已被补遗取代")

    def test_identical_duplicates_and_duplicate_json_keys(self):
        before = self.snapshot()
        for p in self.plan["pages"]:
            for block in p["blocks"]:
                if block.get("ids") == ["R1"]:
                    block["ids"].append("R3")
        self.plan["requirements"].append(dict(self.plan["requirements"][0], id="R3"))
        self.assertIn("重复", self.preview()["error"])
        self.path.write_text('{"pages":[],"pages":[]}', encoding="utf-8")
        self.assertIn("重复", self.read("--input", self.path, code=1)["error"])
        self.assertEqual(before, self.snapshot())

    def test_preview_binding_concurrency_and_rollback(self):
        before = self.snapshot()
        digest = self.preview()["digest"]
        self.assertFalse(self.preview("--apply")["applied"])
        self.assertFalse(self.preview("--expected-digest", digest)["applied"])
        self.assertFalse(self.apply("stale")["applied"])
        with storage.project_guard(self.project):
            self.assertFalse(self.apply(digest)["applied"])
        self.path.write_bytes(self.path.read_bytes() + b"\n")
        self.assertFalse(self.apply(digest)["applied"])
        digest = self.preview()["digest"]
        replace = os.replace

        def fail_csv(src, dst):
            if Path(dst).name == "requirements.csv":
                raise OSError("模拟第二项发布失败")
            return replace(src, dst)

        with patch.object(storage.os, "replace", side_effect=fail_csv):
            self.assertIn("模拟", self.apply(digest)["error"])
        self.assertEqual(before, self.snapshot())
        self.source.write_text("撤回上一版", encoding="utf-8")
        self.assertFalse(self.apply(digest)["applied"])
        self.assertEqual(before, self.snapshot())

    def test_source_link_cannot_replace_the_expected_file(self):
        before = self.snapshot()
        digest = self.preview()["digest"]
        other = self.source.rename(self.root / "另一个合成来源.txt")
        self.source.symlink_to(other)
        self.assertIn("符号链接", self.apply(digest)["error"])
        self.assertEqual(self.snapshot(), before)

    def test_old_coverage_and_manual_changes_are_protected(self):
        digest = self.preview()["digest"]
        path = self.project / "sources.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertFalse(self.apply(digest)["applied"])
        inv = sources.read_json(path)
        inv["sources"][0]["pages"][0]["read_basis"] = "旧人工笔记"
        sources.write_json(path, inv)
        self.plan["base_digest"] = self.read()["base_digest"]
        self.assertEqual(self.preview()["status"], "failed")
        self.assertEqual(inv, sources.read_json(path))

    def test_start_and_distinct_source_roles(self):
        self.project = self.root / "新项目"
        extra = self.root / "补充.txt"
        extra.write_text("例外仅适用于延期证明原件。", encoding="utf-8")
        with patch.object(start.doctor, "kickoff", return_value={}):
            self.cli("start", "--folder", self.project, "--source", self.source, "--source", extra)
        self.plan["base_digest"] = self.read()["base_digest"]
        self.plan["pages"].append({"source": extra.name, "page": 1, "blocks": [
            {"lines": [1, 1], "role": "修", "location": "补充第一条", "anchor": "原件", "ids": ["R1"]}]})
        preview = self.preview()
        row = self.apply(preview["digest"])["requirements"][0]
        self.assertIn("\n修｜补充.txt｜1｜", row["source_locations"])
        self.assertTrue(row["source_text"].endswith("\n---\n例外仅适用于延期证明原件。"))
        self.assertTrue((self.project / start.INNER / "requirements.csv").exists())
        self.assertFalse((self.project / "requirements.csv").exists())

    def test_word_and_ocr_use_working_lines(self):
        from pypdf import PdfWriter
        self.project = self.root / "逻辑单元与扫描"
        doc = self.root / "合成.docx"
        with zipfile.ZipFile(doc, "w") as z:
            z.writestr("word/document.xml", '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                       '<body><p/><p><r><t>原文要求</t></r></p></body></document>')
        pdf = self.root / "合成.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=100)
        writer.write(pdf)
        result = self.root / "ocr.json"
        sources.write_json(result, [{"page_idx": 0, "type": "text", "text": "附条伴"}])
        sources.initialize(self.project, [doc, pdf])
        sources.attach_ocr(self.project, pdf, pdf, result)
        path = self.project / "sources.json"
        data = sources.read_json(path)
        data["sources"][1]["pages"][0]["ocr"]["corrections"] = [
            {"before": "伴", "after": "件", "basis": "合成更正"}]
        sources.write_json(path, data)
        view = self.read()
        self.assertEqual(view["sources"][1]["pages"][0]["lines"]["1"], "附条件")
        self.plan.update(base_digest=view["base_digest"], pages=[
            {"source": doc.name, "page": 1, "blocks": [{"lines": [1, 1], "ids": ["R1", "R2"],
             "role": "主", "location": "正文", "anchor": "原文"}]},
            {"source": pdf.name, "page": 1, "read_status": "verified", "read_basis": "模拟原图复核",
             "blocks": [{"lines": [1, 1], "ids": ["R1"], "role": "补", "location": "附注", "anchor": "附条件"}]}])
        row = self.apply(self.preview()["digest"])["requirements"][0]
        self.assertEqual(row["source_text"], "[document P2] 原文要求\n---\n附条件")
        self.assertIn("Word逻辑单元", row["source_locations"])
        self.assertIn("document P2", row["source_locations"])
        record = sources.read_json(path)["sources"][1]
        page = record["pages"][0]
        self.assertEqual(page["reviewed_digest"], sources.expected_review_digest(record, page))


if __name__ == "__main__":
    unittest.main()
