"""No real inputs. Exercise the CLI and inspect the physical selection, not just its record."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link, Text
from pypdf.generic import DictionaryObject, NameObject

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "skills/neil-tender-bid-skill/scripts"))
from test_stamps import pdf, save
import assembly
import intake
import sources
import stamps
import storage
import tender


class GuardRoundtrip(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "工作"
        self.source = pdf(self.root / "合成原件.pdf", 3)

    def cli(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = tender.main(list(map(str, args)))
        self.assertEqual(code, expected, out.getvalue() + err.getvalue())
        return json.loads(err.getvalue() or out.getvalue() or "{}")

    def packet(self, master, numbers):
        info = self.cli("stamps", "--master", master)
        pages = [{"page": n, "printed_page": str(n), "title": "合成分项", "party": "合成机构",
                  "seal": "示例", "signature": "示例", "confirmation": "示例"} for n in numbers]
        plan = save(self.root / "plan.json", {"master_sha256": info["sha256"],
                    "page_count": info["page_count"], "pages": pages})
        return self.cli("stamps", "--master", master, "--plan", plan, "--out-dir", self.root / "办理")

    def refill(self, packet, master, scan, numbers, expected=0):
        info = self.cli("stamps", "--master", scan)
        rows = [{"page": n, "path": scan.name, "source_page": i, "sha256": info["sha256"],
                 "page_count": info["page_count"], "confirmed_by": "模拟复核", "basis": "隔离测试",
                 **{k: True for k in stamps.REVIEWS}} for i, n in enumerate(numbers, 1)]
        returns = save(self.root / "returns.json", {"master_sha256": sources.sha256(master), "pages": rows,
                       "stamp_sha256": packet["stamp_sha256"], "packet_sha256": packet["packet_sha256"]})
        return self.cli("stamps", "--master", master, "--verify", packet["manifest"], "--returns", returns,
                        "--out-dir", self.root / "回填", expected=expected)

    def test_intake_search_select_refill_and_drift(self):
        original = self.source.read_bytes()
        package = self.root / "来件.zip"
        with zipfile.ZipFile(package, "w") as z:
            z.writestr("未命名.bin", original)
            z.writestr("证明/合成.pdf", original)
            z.writestr("未传完.pdf", b"")
        cmd = ["intake", "--project", self.project, "--source", package, "--batch", "合成"]
        self.assertFalse(self.cli(*cmd, expected=1)["applied"])
        self.assertFalse(self.project.exists())
        intake_report = self.cli(*cmd, "--apply", expected=1)
        self.assertEqual([r["kind"] for r in intake_report["entries"]], ["new", "duplicate"])
        self.assertTrue(self.cli(*cmd, "--apply", expected=1)["replayed"])
        self.assertEqual(intake.summary(self.project)["batches"], 1)
        self.cli("intake", "--project", self.project, "--verify")
        found = self.cli("locate", "--source", self.project / "intake", "--content",
                         "--query", "section-3", expected=1)
        proof, = found["candidates"]
        self.assertEqual(len(proof["origins"]), 2)
        self.assertEqual(proof["hits"][0]["page"], 3)
        self.assertFalse(found["unmatched"])
        master, record = self.root / "母稿.pdf", self.root / "master.json"
        parts = save(self.root / "parts.json", [{"path": proof["path"], "sha256": proof["sha256"],
                                                 "pages": [3, 1, 2]}])
        self.cli("assemble", "--parts", parts, "--out", master, "--manifest", record)
        self.assertEqual([p.extract_text().strip() for p in PdfReader(master).pages],
                         ["section-3", "section-1", "section-2"])
        self.cli("derive", "--master", record, "--stamp-pages", "3,2", "--out-dir", self.root / "抽页")
        packet = self.packet(master, [3, 2])
        scan = pdf(self.root / "模拟扫描.pdf", 2, scan=True)
        result = self.refill(packet, master, scan, [2, 3])
        verify = ["stamps", "--verify", result["manifest"], "--master", master]
        self.cli(*verify)
        returned = PdfReader(self.root / "回填" / "回填后_待复核.pdf")
        self.assertEqual(returned.pages[0].extract_text().strip(), "section-3")
        self.assertEqual([p["/Resources"]["/XObject"]["/Scan"].get_data() for p in returned.pages[1:]],
                         [bytes([17]), bytes([18])])
        self.assertEqual(self.source.read_bytes(), original)
        for item in (scan, master):
            before = item.read_bytes()
            item.write_bytes(before + b"\n% synthetic revision\n")
            self.assertEqual(self.cli(*verify, expected=1)["status"], "failed")
            item.write_bytes(before)
        Path(proof["path"]).write_bytes(original + b"\n% revised proof\n")
        self.cli("intake", "--project", self.project, "--verify", expected=1)
        self.cli("derive", "--master", record, "--stamp-pages", "1", "--out-dir", self.root / "旧版", expected=2)
        self.assertFalse((self.root / "旧版").exists())

    def test_no_unsigned_image_master_as_return(self):
        master = pdf(self.root / "图像母稿.pdf", 2, scan=True)
        packet = self.packet(master, [2])
        stamp = self.root / "办理" / sources.read_json(Path(packet["manifest"]))["stamp"]["path"]
        for source in (master, stamp):
            duplicate = self.root / "改名回件.pdf"
            duplicate.write_bytes(source.read_bytes())
            self.refill(packet, master, duplicate, [2], expected=2)
            self.assertFalse((self.root / "回填").exists())
        duplicate.write_bytes(stamp.read_bytes() + b"\n% export with unchanged image")
        failed = self.refill(packet, master, duplicate, [2], expected=2)
        self.assertIn("回件图像", failed["error"])
        self.assertFalse((self.root / "回填").exists())

    def test_docx_alias_from_a_later_batch_keeps_first_physical_path(self):
        from docx import Document
        doc = Document()
        doc.add_table(1, 1).cell(0, 0).text = "合成表格正文"
        source = self.root / "补件.docx"
        doc.save(source)
        unknown = self.root / "起初无扩展名"
        unknown.write_bytes(source.read_bytes())
        first = intake.run(self.project, [unknown], apply=True)["entries"][0]
        second = intake.run(self.project, [source], apply=True)["entries"][0]
        self.assertEqual((second["kind"], second["path"]), ("renamed", first["path"]))
        found = self.cli("locate", "--source", self.project / "intake", "--query", "合成表格正文", "--content")
        candidate, = found["candidates"]
        self.assertEqual(candidate["hits"][0]["table"], 1)
        self.assertEqual(intake.document_suffix(candidate["path"]), ".docx")
        self.assertEqual(Path(candidate["path"]), self.project / first["path"])

    def test_same_scan_in_distinct_pdf_files_cannot_fill_two_pages(self):
        packet = self.packet(self.source, [1, 2])
        scan = pdf(self.root / "一次.pdf", 1, scan=True)
        another = self.root / "另存.pdf"
        another.write_bytes(scan.read_bytes() + b"\n% another export")
        returns = {"master_sha256": sources.sha256(self.source), "stamp_sha256": packet["stamp_sha256"],
                   "packet_sha256": packet["packet_sha256"], "pages": [
                       {"page": n, "path": p.name, "sha256": sources.sha256(p), "page_count": 1, "source_page": 1,
                        "confirmed_by": "模拟复核", "basis": "隔离测试", **{k: True for k in stamps.REVIEWS}}
                       for n, p in enumerate((scan, another), 1)]}
        failed = self.cli("stamps", "--verify", packet["manifest"], "--returns", save(self.root / "模拟.json", returns),
                          "--out-dir", self.root / "回填", expected=2)
        self.assertIn("扫描图像", failed["error"])
        self.assertFalse((self.root / "回填").exists())

    def test_current_and_legacy_assembly_maps(self):
        part = {"path": str(self.source), "sha256": sources.sha256(self.source), "pages": [3, 1]}
        master = assembly.assemble_pdf([part], self.root / "合编.pdf")
        assembly.validate_page_map(master, self.root)
        legacy = {k: v for k, v in master.items() if k != "page_map_sha256"}
        assembly.validate_page_map(legacy, self.root)
        master["page_map"][0]["source_page"] = 2
        with self.assertRaisesRegex(ValueError, "对应页"):
            assembly.derive_stamp_parts(master, [1], self.root / "误选")
        self.assertFalse((self.root / "误选").exists())

    def test_partial_extraction_never_left_for_signing(self):
        writer = PdfWriter(clone_from=self.source)
        writer.add_annotation(1, Text(rect=(1, 1, 20, 20), text="待核"))
        annotated = self.root / "带批注.pdf"
        writer.write(annotated)
        master = self.cli("stamps", "--master", annotated)
        with self.assertRaisesRegex(ValueError, "批注"):
            assembly.derive_stamp_parts(master, [1], self.root / "不完整")
        self.assertFalse((self.root / "不完整").exists())

    def test_only_used_scans_kept_even_with_shared_resources_and_link(self):
        writer = PdfWriter(clone_from=pdf(self.root / "图像.pdf", 2, scan=True))
        left, right = writer.pages
        images = DictionaryObject({NameObject(name): page["/Resources"]["/XObject"].raw_get("/Scan")
                                   for name, page in [("/Scan", left), ("/Other", right)]})
        resources = writer._add_object(DictionaryObject({NameObject("/XObject"): images}))
        left[NameObject("/Resources")] = right[NameObject("/Resources")] = resources
        right["/Contents"].set_data(b"q 200 0 0 300 0 0 cm /Other Do Q")
        right.rotate(90)
        writer.add_annotation(1, Link(rect=(0, 0, 20, 20), target_page_index=0))
        shared = self.root / "共享图像.pdf"
        writer.write(shared)
        part = {"path": str(shared), "sha256": sources.sha256(shared), "pages": [2, 2]}
        result = assembly.assemble_pdf([part], self.root / "选页.pdf")
        self.assertEqual(result["links_removed_pages"], [1, 2])
        reader = PdfReader(result["path"])
        self.assertEqual(len(reader.pages), 2)
        for page in reader.pages:
            self.assertNotIn("/Annots", page)
            self.assertEqual(page.rotation, 90)
            self.assertEqual(list(page["/Resources"]["/XObject"]), ["/Other"])
            self.assertEqual(page["/Resources"]["/XObject"]["/Other"].get_data(), bytes([18]))

    def test_storage_rejects_unexpected_locations_and_preserves_concurrent_edits(self):
        repo = self.root / "模拟仓库"
        (repo / ".git").mkdir(parents=True)
        linked = self.root / "链接"
        linked.symlink_to(self.root, target_is_directory=True)
        for dest in (repo, linked):
            with self.assertRaises(ValueError):
                intake.run(dest, [self.source], apply=True)
            with self.assertRaises(ValueError):
                storage.write(dest / "记录.json", b"new")
            self.assertFalse((dest / "记录.json").exists())
            self.assertFalse((dest / "intake").exists())
        target = self.root / "index.json"
        with self.assertRaises(FileExistsError):
            with storage.publish(target, replace=True) as output:
                output.write(b"draft")
                target.write_bytes(b"concurrent")
        self.assertEqual(target.read_bytes(), b"concurrent")
        with self.assertRaises(ValueError):
            with storage.publish(target, replace=True) as output:
                output.write(b"draft")
                target.write_bytes(b"concurrent revision")
        self.assertEqual(target.read_bytes(), b"concurrent revision")

    def test_assembly_rechecks_before_publish(self):
        original_write = PdfWriter.write
        part = {"path": str(self.source), "sha256": sources.sha256(self.source), "pages": [2]}
        target = self.root / "合编.pdf"

        def change(writer, stream):
            original_write(writer, stream)
            self.source.write_bytes(self.source.read_bytes() + b"\n% revision")

        with mock.patch.object(PdfWriter, "write", change), self.assertRaisesRegex(ValueError, "来源变化"):
            assembly.assemble_pdf([part], target)
        self.assertFalse(target.exists())

    def test_verify_reports_one_unreadable_object_and_checks_the_next(self):
        other = self.root / "另件.txt"
        other.write_text("另一份合成文书", encoding="utf8")
        intake.run(self.project, [self.source, other], apply=True)
        with mock.patch.object(intake, "_matches", side_effect=[PermissionError(), True]):
            result = intake.run(self.project, verify=True)
        self.assertEqual((result["verified"], result["counts"]["errors"]), (1, 1))
        self.assertEqual(result["status"], "failed")

    def test_resubmitted_version_does_not_hide_conflict(self):
        other = self.root / "补件" / "合成原件.PDF"
        other.parent.mkdir()
        pdf(other, 2)
        for i, path in enumerate([self.source, other, self.source], 1):
            intake.run(self.project, [path], apply=True, batch=str(i))
        item, = intake.summary(self.project)["version_conflicts"]
        self.assertEqual((item["name"], item["batch"]), (self.source.name, "3"))
        self.assertEqual(item["sha256"], sources.sha256(self.source))
        self.assertEqual(item["other_versions"], [sources.sha256(other)])
        self.assertEqual(sources.sha256(self.project / item["path"]), item["sha256"])

    def test_intake_never_replaces_an_unexpected_manifest(self):
        original = intake._Intake.scan
        manifest = self.project / "intake" / "manifest.json"

        def concurrent(scan, *args):
            result = original(scan, *args)
            manifest.write_bytes(b"independent edit")
            return result

        with mock.patch.object(intake._Intake, "scan", concurrent), self.assertRaises(intake.ArchiveError):
            intake.run(self.project, [self.source], apply=True)
        self.assertEqual(manifest.read_bytes(), b"independent edit")


if __name__ == "__main__":
    unittest.main()
