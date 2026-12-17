"""Offline intake tests, using only disposable synthetic data."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import intake


def package(pairs):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in pairs:
            z.writestr(name, content)
    return buffer.getvalue()


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "private"
        self.archive = self.project / "intake"
        self.manifest = self.archive / "manifest.json"
        self.parser = argparse.ArgumentParser()
        intake.register(self.parser.add_subparsers(required=True))

    def source(self, name, data=b"synthetic"):
        p = self.root / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(data)
        return p

    def call(self, *sources, apply=False, batch=None, verify=False):
        argv = ["intake", "--project", str(self.project)]
        for src in sources:
            argv.extend(["--source", str(src)])
        if batch is not None:
            argv.extend(["--batch", batch])
        if apply:
            argv.append("--apply")
        if verify:
            argv.append("--verify")
        args = self.parser.parse_args(argv)
        return args.handler(args)

    def test_first_preview_and_cross_batch_delta(self):
        inner = package([("资料/甲.txt", b"one"), ("资料/乙.txt", b"one"),
                         ("__MACOSX/noise", b""), ("资料/.DS_Store", b"")])
        src = self.source("首批.zip", package([("原包.zip", inner), ("聊天.txt", b"two")]))
        initial = self.call(src)
        self.assertFalse(self.project.exists())
        self.assertFalse(initial["applied"])
        self.assertEqual(initial["counts"], dict(members=3, new=2, changed=0, renamed=0, duplicate=1, errors=0))
        received = self.call(src, apply=True, batch="第一轮")
        self.assertEqual(received["status"], "ok")
        self.assertEqual(received["counts"], initial["counts"])
        self.assertTrue((self.project / received["entries"][0]["path"]).is_file())
        self.assertIn("原包.zip!/", received["entries"][0]["location"])
        self.assertEqual(len(received["packages"]), 2)
        for row in received["packages"] + received["entries"]:
            content = (self.project / row["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(content).hexdigest(), row["sha256"])
        self.assertEqual(intake.summary(self.project)["objects"], 4)
        old = self.manifest.read_bytes()
        again = self.call(src, apply=True, batch="第一轮")
        self.assertTrue(again["replayed"])
        self.assertEqual(self.manifest.read_bytes(), old)
        self.assertEqual(intake.summary(self.project)["batches"], 1)
        changed = self.source("次批.zip", package([("甲.txt", b"new-one"), ("重命名.txt", b"two"),
                                                  ("乙.txt", b"one"), ("全新.txt", b"new")]))
        delta = self.call(changed, apply=True, batch="第二轮")
        self.assertEqual(delta["counts"], dict(members=4, new=1, changed=1, renamed=1, duplicate=1, errors=0))
        self.assertEqual(intake.summary(self.project)["batches"], 2)
        self.assertEqual(self.call(verify=True)["status"], "ok")
        self.assertTrue(src.exists())

    def test_chinese_gbk_and_directory_scope(self):
        raw = package([("abcd.txt", b"data")]).replace(b"abcd.txt", "报价.txt".encode("gbk"))
        self.source("选取/合同.zip", raw)
        self.source("选取/~$暂存.docx", b"none")
        self.source("选取/分项/说明.txt")
        self.source("其他/范围外.txt")
        report = self.call(self.root / "选取")
        self.assertEqual(report["status"], "ok")
        self.assertEqual([e["name"] for e in report["entries"]], ["说明.txt", "报价.txt"])

    def test_one_bad_source_or_member_keeps_independent_material(self):
        mixed = package([("正确.txt", b"good"), ("坏包.zip", b"bad"), ("零字节", b""), ("零内容", bytes(64))])
        report = self.call(self.source("包.zip", mixed), self.source("坏.pdf", b"bad"),
                           self.source("子项.txt", b"good again"), self.root / "missing", apply=True)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["members"], 2)
        self.assertEqual(report["counts"]["errors"], 5)
        self.assertEqual(intake.summary(self.project)["last"]["status"], "partial")
        self.assertEqual(self.call(self.source("空.zip", package([])))["status"], "failed")
        self.assertEqual(self.call(self.source("空文档.txt", b"   \n "))["status"], "failed")

    def test_reject_path_tricks_archive_symlinks_and_collisions(self):
        link = zipfile.ZipInfo("链接")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        pairs = [("../逃逸", b"data"), ("/绝对路径", b"data"), ("C:/路径", b"data"),
                 ("a\\..\\x", b"data"), (link, b"../target"), ("a.TXT", b"a"), ("A.txt", b"b"),
                 ("e\u0301.txt", b"a"), ("é.txt", b"b"), ("安全.txt", b"good")]
        src = self.source("压缩包.zip", package(pairs))
        report = self.call(src, apply=True)
        self.assertEqual(report["status"], "partial")
        self.assertEqual([e["name"] for e in report["entries"]], ["安全.txt"])
        self.assertFalse((self.root / "逃逸").exists())
        self.assertGreaterEqual(report["counts"]["errors"], 7)

    def test_invalid_size_depth_ratio_and_encryption(self):
        data = package([("item", b"Z" * 128)])
        with mock.patch.object(intake, "MAX_RATIO", 2):
            self.assertEqual(self.call(self.source("ratio.zip", data))["status"], "failed")
        with mock.patch.object(intake, "MAX_BYTES", 70):
            self.assertEqual(self.call(self.source("oversized", bytes(100)))["status"], "failed")
        with mock.patch.object(intake, "MAX_DEPTH", 1):
            self.assertEqual(self.call(self.source("nested.zip", package([("more.zip", data)])))["status"], "failed")
        enc = bytearray(data)
        enc[6] |= 1
        enc[enc.index(b"PK\x01\x02") + 8] |= 1
        self.assertEqual(self.call(self.source("encrypted.zip", enc))["status"], "failed")

    def test_source_and_archive_links_never_followed(self):
        src = self.source("other/proof.txt")
        linked = self.root / "link"
        linked.symlink_to(src)
        self.assertEqual(self.call(linked)["status"], "failed")
        linked.unlink()
        linked.symlink_to(src.parent, target_is_directory=True)
        self.assertEqual(self.call(linked / src.name)["status"], "failed")
        self.project.mkdir()
        self.archive.symlink_to(src.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.call(src, apply=True)
        self.assertFalse((src.parent / "manifest.json").exists())

    def test_recover_missing_blob_but_never_overwrite_tamper(self):
        src = self.source("first.txt")
        row = self.call(src, apply=True)["entries"][0]
        target = self.project / row["path"]
        target.unlink()
        self.assertEqual(self.call(verify=True)["status"], "failed")
        self.assertTrue(self.call(src, apply=True)["replayed"])
        self.assertEqual(target.read_bytes(), src.read_bytes())
        target.write_bytes(b"corruption")
        self.assertEqual(self.call(verify=True)["status"], "failed")
        with self.assertRaises(ValueError):
            self.call(src, apply=True)
        self.assertEqual(target.read_bytes(), b"corruption")

    def test_exclusive_writer_and_recovery_after_interruption(self):
        a, b = self.source("a.txt"), self.source("b.txt", b"second")
        self.call(a, apply=True)
        previous = self.manifest.read_bytes()
        with intake._writer(self.archive):
            with self.assertRaises((ValueError, OSError)):
                self.call(b, apply=True)
        with mock.patch.object(intake, "_save_manifest", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.call(b, apply=True)
        self.assertEqual(previous, self.manifest.read_bytes())
        self.assertEqual(self.call(b, apply=True)["status"], "ok")
        self.assertEqual(intake.summary(self.project)["objects"], 2)
        self.assertEqual(self.call(verify=True)["status"], "ok")

    def test_source_mutation_and_empty_office_body_rejected(self):
        src = self.source("来件.txt")
        original = intake._read

        def swap_input(stream, output):
            value = original(stream, output)
            src.write_bytes(b"partially-synchronized")
            return value

        with mock.patch.object(intake, "_read", side_effect=swap_input):
            self.assertEqual(self.call(src, apply=True)["status"], "failed")
        self.assertFalse(self.manifest.exists())
        doc = self.source("空文件.docx", package([("[Content_Types].xml", b"types"), ("word/document.xml", b"")]))
        self.assertEqual(self.call(doc)["status"], "failed")

    def test_pdf_page_provenance(self):
        from pypdf import PdfWriter
        pdf = PdfWriter()
        pdf.add_blank_page(width=210, height=297)
        pdf.add_blank_page(width=210, height=297)
        out = BytesIO()
        pdf.write(out)
        entry = self.call(self.source("证明.pdf", out.getvalue()))["entries"][0]
        self.assertEqual(entry["pages"], 2)

    def test_manifest_edit_blocks_reuse(self):
        self.call(self.source("本地.txt"), apply=True)
        data = json.loads(self.manifest.read_text())
        data["batches"][0]["entries"][0]["location"] = "other.txt"
        self.manifest.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            self.call(verify=True)
        with self.assertRaises(ValueError):
            self.call(self.source("补充.txt"), apply=True)

    def test_crc_bad_member_and_safe_regular_sibling(self):
        data = bytearray(package([("内容.txt", b"text"), ("保留.txt", b"kept")]))
        data[data.index(b"PK\x01\x02") + 16] ^= 1
        src = self.source("损坏.zip", data)
        result = self.call(src, apply=True)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["entries"][0]["name"], "保留.txt")
        package_row = result["packages"][0]
        self.assertTrue(package_row["partial"])
        self.assertTrue(package_row["path"].endswith(".bin"))
        self.assertEqual((self.project / package_row["path"]).read_bytes(), bytes(data))

    def test_uncompressed_budget_and_office_body(self):
        mixed = package([("小.txt", b"accepted"), ("大.txt", b"oversize")])
        with mock.patch.object(intake, "MAX_EXPANDED", 9):
            result = self.call(self.source("受限.zip", mixed))
        self.assertEqual(result["counts"]["members"], 1)
        self.assertEqual(result["status"], "partial")
        doc = self.source("损坏.docx", package([("word/document.xml", b"doc")]))
        valid = self.source("正常.docx", package([("[Content_Types].xml", b"types"), ("word/document.xml", b"doc")]))
        self.assertEqual(self.call(doc, valid)["status"], "partial")

    def test_conflicting_or_empty_inputs_and_scope(self):
        with self.assertRaises(ValueError):
            self.call()
        with self.assertRaises(ValueError):
            self.call(self.root / "f.txt", verify=True)
        with self.assertRaises(ValueError):
            self.call(self.root, apply=True)
        self.assertFalse(self.project.exists())
        self.assertFalse(intake.summary(self.project)["present"])


if __name__ == "__main__":
    unittest.main()
