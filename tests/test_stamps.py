"""Synthetic native PDF, extraction and return-mapping scenarios only."""
import argparse
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, NameObject,
                           NumberObject, TextStringObject)

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/neil-tender-bid-skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import sources
import stamps


def pdf(path, pages, *, scan=False, field=False, width=200):
    writer = PdfWriter()
    for n in range(pages):
        page = writer.add_blank_page(width, 300)
        content = DecodedStreamObject()
        if scan:
            # Only a tiny test image, representing one full physical scan per page.
            image = DecodedStreamObject()
            image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                          NameObject("/Width"): NumberObject(1), NameObject("/Height"): NumberObject(1),
                          NameObject("/BitsPerComponent"): NumberObject(8), NameObject("/ColorSpace"): NameObject("/DeviceGray")})
            image.set_data(bytes([n + 17]))
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject(
                {NameObject("/Scan"): writer._add_object(image)})})
            content.set_data(b"q 200 0 0 300 0 0 cm /Scan Do Q")
        else:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
                {NameObject("/F"): writer._add_object(font)})})
            content.set_data(f"BT /F 12 Tf 24 210 Td (section-{n+1}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    if field:
        sign = DictionaryObject({NameObject("/FT"): NameObject("/Sig"), NameObject("/T"): TextStringObject("Example")})
        writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
            NameObject("/Fields"): ArrayObject([writer._add_object(sign)])})
    if not scan:
        writer.add_outline_item("Section", pages - 1)
    writer.write(path)
    return path


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


class StampTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parser = argparse.ArgumentParser()
        stamps.register(self.parser.add_subparsers(required=True))
        self.master = pdf(self.root / "资料.pdf", 4)
        self.packet = self.root / "审阅"
        self.scan = pdf(self.root / "回件.pdf", 2, scan=True)
        self.output = self.root / "回填"
        self.plan = {"master_sha256": sources.sha256(self.master), "page_count": 4, "pages": [
            {"page": n, "printed_page": str(n - 1), "title": f"合成事项 {n}", "party": "示例机构",
             "signature": "签署人", "seal": "机构章", "confirmation": "需另一方确认"} for n in [4, 2]],
            "index": [{"page": 2, "printed_page": "1", "title": "事项目录", "anchor": "section-2"}]}

    def call(self, *argv):
        args = self.parser.parse_args(["stamps", *map(str, argv)])
        return args.handler(args)

    def extract(self):
        plan = save(self.root / "plan.json", self.plan)
        return self.call("--master", self.master, "--plan", plan, "--out-dir", self.packet)

    def returns(self):
        data = self.extract()
        self.map = self.packet / "page_map.json"
        return {"master_sha256": self.plan["master_sha256"], "stamp_sha256": data["stamp_sha256"],
                "packet_sha256": sources.sha256(self.map), "pages": [
                    {"page": n, "path": self.scan.name, "sha256": sources.sha256(self.scan),
                     "source_page": i + 1, "page_count": 2, "paper_scan": True,
                     "confirmed_by": "合成核对人", "basis": "仅用于回归测试",
                     "content_checked": True, "signature_checked": True, "seal_checked": True,
                     "confirmation_checked": True} for i, n in enumerate([2, 4])]}

    def refill(self, data):
        path = save(self.root / "return.json", data)
        return self.call("--verify", self.map, "--returns", path, "--out-dir", self.output)

    def test_package_preserves_master_order_scope_and_roles(self):
        sha = self.plan["master_sha256"]
        self.assertEqual(self.call("--master", self.master)["sha256"], sha)
        result = self.extract()
        self.assertEqual(result["status"], "ok")
        manifest = self.packet / "page_map.json"
        data = sources.read_json(manifest)
        self.assertEqual([r["source_page"] for r in data["stamp"]["page_map"]], [4, 2])
        self.assertEqual([r["source_page"] for r in data["regular"]["page_map"]], [1, 3])
        self.assertEqual([r["printed_page"] for r in data["pages"]], ["3", "1"])
        sheet = self.packet / data["checklist"]["path"]
        self.assertIn("合成事项 4", sheet.read_text(encoding="utf-8-sig"))
        self.assertIn(sha, sheet.read_text(encoding="utf-8-sig"))
        self.assertEqual(self.call("--verify", manifest)["status"], "ok")
        with self.assertRaises(FileExistsError):
            self.extract()
        self.assertEqual(sources.sha256(self.master), sha)

    def test_all_pages_and_no_guessed_pages(self):
        for bad in [[], [self.plan["pages"][0]] * 2, [{**self.plan["pages"][0], "page": True}],
                    [{**self.plan["pages"][0], "confirmation": ""}], [{**self.plan["pages"][0], "page": 5}]]:
            old = self.plan["pages"]
            self.plan["pages"] = bad
            with self.assertRaises(ValueError):
                self.extract()
            self.assertFalse(self.packet.exists())
            self.plan["pages"] = old
        self.plan["pages"] = [{**self.plan["pages"][0], "page": i, "printed_page": str(i-1)} for i in range(1,5)]
        self.extract()
        self.assertIsNone(sources.read_json(self.packet / "page_map.json")["regular"])

    def test_stale_plan_or_bad_anchor_fails_before_publish(self):
        for key, value in [("page_count", 3), ("master_sha256", "0"*64),
                           ("index", [{"title":"test", "page":2, "printed_page": "1", "anchor":"absent"}])]:
            old, self.plan[key] = self.plan[key], value
            with self.assertRaises(ValueError):
                self.extract()
            self.assertFalse(self.packet.exists())
            self.plan[key] = old

    def test_master_change_or_damaged_extract_prevents_reuse(self):
        data = self.returns()
        revised = pdf(self.root / "other.pdf", 4, width=250)
        self.assertEqual(self.call("--verify", self.map, "--master", revised)["status"], "failed")
        doc = sources.read_json(self.map)
        regular = self.packet / doc["regular"]["path"]
        original = regular.read_bytes()
        regular.write_bytes(b"changed")
        self.assertEqual(self.call("--verify", self.map)["status"], "failed")
        regular.write_bytes(original)
        pdf(self.master, 4, width=201)
        self.assertEqual(self.call("--verify", self.map)["status"], "failed")
        with self.assertRaises(ValueError):
            self.refill(data)
        self.assertFalse(self.output.exists())

    def test_paper_return_exactly_once_keeps_other_pages_and_bookmark(self):
        data = self.returns()
        loaded = self.refill(data)
        self.assertEqual(loaded["status"], "ok")
        out_map = self.output / "page_map.json"
        manifest = sources.read_json(out_map)
        out = PdfReader(self.output / manifest["draft"]["path"])
        self.assertEqual(len(out.pages), 4)
        self.assertEqual(out.get_destination_page_number(out.outline[0]), 3)
        self.assertEqual([out.pages[i].extract_text().strip() for i in (0, 2)], ["section-1", "section-3"])
        for i, n in enumerate([1, 3]):
            self.assertEqual(out.pages[n]["/Resources"]["/XObject"]["/Scan"].get_data(), bytes([i+17]))
            self.assertNotIn("section-", out.pages[n].extract_text())
        self.assertEqual([r["source_page"] for r in manifest["draft"]["page_map"]], [1,1,3,2])
        self.assertEqual(self.call("--verify", out_map)["status"], "ok")
        self.scan.write_bytes(b"changed")
        self.assertEqual(self.call("--verify", out_map)["status"], "failed")
        self.assertEqual(sources.sha256(self.master), self.plan["master_sha256"])

    def test_missing_duplicate_unchecked_or_wrong_version_returns(self):
        valid = self.returns()
        for key, val in [("sha256", "1"*64), ("page_count", 1), ("source_page", 0), ("source_page", 2),
                         ("page", 1), ("page", 4), ("basis", " "), ("confirmed_by", ""),
                         ("content_checked", False), ("signature_checked", 1), ("seal_checked", False),
                         ("confirmation_checked", False), ("paper_scan", False)]:
            data = copy.deepcopy(valid)
            data["pages"][0][key] = val
            with self.subTest(key=key, value=val), self.assertRaises(ValueError):
                self.refill(data)
        for key, val in [("pages", valid["pages"][:1]), ("stamp_sha256","f"*64),
                         ("packet_sha256","f"*64), ("master_sha256", "f"*64)]:
            with self.assertRaises(ValueError):
                self.refill({**valid, key: val})
        self.assertFalse(self.output.exists())

    def test_forms_or_electronic_signature_markers_cannot_be_extracted(self):
        for kind in ("field", "byte_range"):
            if kind == "field":
                pdf(self.master, 4, field=True)
            else:
                pdf(self.master, 4)
                with self.master.open("ab") as f:
                    f.write(b"\n% /ByteRange [0 1 2 3]\n")
            self.plan["master_sha256"] = sources.sha256(self.master)
            self.assertFalse(self.call("--master", self.master)["eligible"])
            with self.assertRaises(ValueError):
                self.extract()
            self.assertFalse(self.packet.exists())

    def test_geometry_mismatch_is_not_silent(self):
        self.scan = pdf(self.scan, 2, scan=True, width=280)
        result = self.refill(self.returns())
        self.assertEqual(result["status"], "partial")
        self.assertEqual([r["page"] for r in result["geometry_review"]], [2, 4])
        self.assertEqual(self.call("--verify", self.output / "page_map.json")["status"], "partial")

    def test_manifest_csv_and_scan_recheck(self):
        result = self.extract()
        path = Path(result["manifest"])
        doc = sources.read_json(path)
        original = path.read_bytes()
        doc["pages"][0]["party"] = "unexpected"
        save(path, doc)
        self.assertEqual(self.call("--verify", path)["status"], "failed")
        path.write_bytes(original)
        (self.packet / doc["checklist"]["path"]).write_text("changed")
        self.assertEqual(self.call("--verify", path)["status"], "failed")

    def test_reject_signature_in_scan_and_text_only_attachment(self):
        data = self.returns()
        for kind in ["form", "text"]:
            pdf(self.scan, 2, scan=(kind == "form"), field=(kind == "form"))
            for item in data["pages"]:
                item["sha256"] = sources.sha256(self.scan)
            with self.assertRaises(ValueError):
                self.refill(data)
            self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
