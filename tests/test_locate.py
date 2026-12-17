"""Local candidate search and handoff, entirely in disposable synthetic directories."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import intake
import locate
import tender


class LocateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.parser = tender.parser()

    def call(self, *argv):
        args = self.parser.parse_args(list(map(str, argv)))
        return args.handler(args)

    def file(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf8")
        return path

    def test_name_search_groups_bytes_not_names_and_respects_source_order(self):
        first = self.file("指定/资质.txt", "甲")
        other = self.file("其他/资质.txt", "乙")
        self.file("其他/资质副本.txt", "甲")
        self.file("其他/未命中.txt", "资质")
        with mock.patch.object(locate, "_find", side_effect=AssertionError):
            report = self.call("locate", "--source", first, "--source", other.parent, "--query", "资质")
        self.assertEqual(report["status"], "partial")
        a, b = report["candidates"]
        self.assertEqual([a["path"], b["path"]], [str(first), str(other)])
        self.assertEqual([x["source"] for x in a["origins"]], [1, 2])
        self.assertEqual({x["sha256"] for x in report["name_conflicts"][0]["versions"]},
                         {a["sha256"], b["sha256"]})

    def test_word_positions_feed_actual_table_export_and_fail_after_edit(self):
        from docx import Document
        src = self.root / "原稿.docx"
        doc = Document()
        doc.add_table(1, 1).cell(0, 0).add_table(1, 1)
        doc.add_paragraph()
        doc.add_paragraph("人员清单")
        p = doc.add_table(1, 1).cell(0, 0).paragraphs[0]
        p.add_run("执业")
        p.add_run("证明")
        doc.save(src)
        report = self.call("locate", "--source", src, "--query", "人员清单", "--query", "执业证明", "--content")
        self.assertEqual(report["status"], "ok")
        item, = report["candidates"]
        paragraph, table = item["hits"]
        self.assertEqual((paragraph["paragraph"], paragraph["block"]), (2, 3))
        self.assertEqual(paragraph["following_table"], 2)
        self.assertEqual((table["table"], table["block"]), (2, 4))
        out = self.root / "工作稿.docx"
        argv = ["word", "--source", item["path"], "--table", table["table"], "--expect", item["sha256"]]
        self.call(*argv, "--out", out)
        self.assertEqual(Document(out).tables[0].cell(0, 0).text, "执业证明")
        doc.add_paragraph("内容变化")
        doc.save(src)
        with self.assertRaises(ValueError):
            self.call(*argv, "--out", self.root / "拒绝.docx")

    def test_missing_root_temporary_entries_and_symlinks(self):
        target = self.file("外部/证明.txt", "外部")
        folder = self.file("指定/证明.txt", "内文").parent
        self.file("指定/隐藏/.证明.txt", "隐藏")
        self.file("指定/~$证明.docx", "临时")
        (folder / "证明链接.txt").symlink_to(target)
        link = folder / "链接目录"
        link.symlink_to(target.parent, target_is_directory=True)
        missing = self.root / "缺失"
        for invalid in (missing, link / target.name):
            self.assertEqual(self.call("locate", "--source", invalid, "--query", "证明")["status"], "failed")
        report = self.call("locate", "--source", missing, "--source", folder, "--query", "证明")
        self.assertEqual(report["status"], "partial")
        item, = report["candidates"]
        self.assertEqual(item["path"], str(folder / "证明.txt"))
        self.assertEqual(len(report["gaps"]), 3)

    def test_original_intake_names_and_archive_tampering(self):
        src = self.file("首批/律师材料.txt", "合成文字")
        copy = self.file("补件/另一个名称.txt", "合成文字")
        work = self.root / "私有工作目录"
        intake.run(work, [src], batch="甲", apply=True)
        intake.run(work, [copy], batch="乙", apply=True)
        args = ("locate", "--source", work / "intake", "--query", "律师")
        result = self.call(*args)
        item, = result["candidates"]
        self.assertEqual([a["batch"] for a in item["origins"]], ["甲", "乙"])
        self.assertEqual(Path(item["path"]).stem, item["sha256"])
        Path(item["path"]).write_bytes(b"changed")
        result = self.call(*args)
        self.assertFalse(result["candidates"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("哈希", result["gaps"][0]["reason"])

    def test_selected_proof_can_be_watched_and_rechecked_on_resume(self):
        src = self.file("证明.txt", "第一版")
        project = self.root / "工作区"
        self.call("intake", "--project", project, "--source", src, "--apply")
        found = self.call("locate", "--source", project / "intake", "--query", "证明")
        item, = found["candidates"]
        revision = self.call("resume", "--project", project)["revision"]
        self.call("checkpoint", "--project", project, "--id", "A1", "--owner", "甲",
                  "--watch", item["path"], "--step", "复核证明页", "--state", "待复核", "--expect", revision)
        report = self.call("resume", "--project", project)
        self.assertEqual(report["work"]["A1"]["watch"][0]["sha256"], item["sha256"])
        self.assertEqual(report["changes"], [])
        Path(item["path"]).write_bytes(b"changed")
        self.assertEqual(self.call("resume", "--project", project)["changes"][0]["id"], "A1")

    def test_content_reuse_and_nonmatching_version_are_both_visible(self):
        self.file("一/表.txt", "执业年限")
        self.file("二/副本.txt", "执业年限")
        self.file("三/表.txt", "另一版")
        with mock.patch.object(locate, "_find", wraps=locate._find) as read:
            result = self.call("locate", "--source", self.root, "--content", "--query", "执业")
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(len(result["candidates"][0]["origins"]), 2)
        self.assertEqual(len(result["name_conflicts"][0]["versions"]), 2)

    def test_partial_index_and_source_changed_while_reading(self):
        target = self.file("说明.md", "材料\n材料\n")
        with mock.patch.object(locate, "MAX_HITS", 1):
            result = self.call("locate", "--source", target, "--query", "材料", "--content")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["candidates"][0]["hits"]), 1)
        original = locate._find

        def change(*args):
            found = original(*args)
            target.write_bytes(b"changed")
            return found

        with mock.patch.object(locate, "_find", side_effect=change):
            result = self.call("locate", "--source", target, "--query", "材料", "--content")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["candidates"])

    def test_bad_office_oversize_zip_and_missing_text_do_not_hide_valid_results(self):
        self.file("库/坏.docx", "bad")
        self.file("库/大.txt", "Z" * 1024)
        self.file("库/可读.md", "行一\n证明\n")
        with zipfile.ZipFile(self.root / "库/原包.zip", "w") as z:
            z.writestr("证明.txt", "包内")
        with mock.patch.object(locate, "MAX_BYTES", 512):
            report = self.call("locate", "--source", self.root / "库", "--content",
                               "--query", "证明", "--query", "包内")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["unmatched"], ["包内"])
        self.assertEqual(len(report["gaps"]), 3)
        item, = report["candidates"]
        self.assertEqual(item["hits"][0]["line"], 2)

    def test_pdf_page_with_text_and_page_without_text(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        src = self.root / "附件.pdf"
        pdf = PdfWriter()
        pdf.add_blank_page(300, 400)
        page = pdf.add_blank_page(300, 400)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): pdf._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 20 Td (Certificate) Tj ET")
        page[NameObject("/Contents")] = pdf._add_object(stream)
        pdf.write(src)
        report = self.call("locate", "--source", src, "--query", "certificate", "--content")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["candidates"][0]["hits"][0]["page"], 2)
        self.assertEqual(report["gaps"][0]["page"], 1)

    def test_optional_output_only_new_private_json_without_text(self):
        src = self.file("原件.md", "说明 不写入缓存的内容")
        out = self.root / "内部/定位.json"
        argv = ["locate", "--source", src, "--query", "说明", "--content", "--out"]
        result = self.call(*argv, out)
        self.assertEqual(result, json.loads(out.read_text(encoding="utf8")))
        self.assertNotIn("不写入缓存的内容", out.read_text(encoding="utf8"))
        (self.root / "仓库/.git").mkdir(parents=True)
        link = self.root / "链接"
        link.symlink_to(self.root / "仓库", target_is_directory=True)
        for dest in (out, self.root / "仓库/子目录/索引.json", link / "索引.json", self.root / "输出.txt"):
            with self.assertRaises(ValueError):
                self.call(*argv, dest)
        self.assertFalse((self.root / "仓库/子目录").exists())


if __name__ == "__main__":
    unittest.main()
