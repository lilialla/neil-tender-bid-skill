"""Pin one native PDF, extract explicitly selected pages and map checked paper returns."""
from __future__ import annotations

import csv
import hashlib
import io
import mmap
import os
from pathlib import Path
import re
import tempfile

import assembly
import sources
import storage

ROLES = ("party", "signature", "seal", "confirmation")
REVIEWS = ("paper_scan", "content_checked", "signature_checked", "seal_checked", "confirmation_checked")
WARNING = "仅作内部办理及复核。未鉴定签章真实性、权限或递交状态。"


def register(subparsers):
    command = subparsers.add_parser("stamps", help="只读核对母稿，依清单抽页或按核实记录回填纸质签章页")
    command.add_argument("--master", type=Path, help="原生 PDF，核验时可指定另存的新候选稿")
    command.add_argument("--plan", type=Path, help="绑至原件的物理页、印刷页与责任清单 JSON")
    command.add_argument("--verify", type=Path, help="核对既有 page_map.json 及其文件")
    command.add_argument("--returns", type=Path, help="配合 --verify 使用，指定逐页纸件回签依据 JSON")
    command.add_argument("--out-dir", type=Path, help="新的内部工作目录，不得覆盖")
    command.set_defaults(handler=run)


def _pdf(path):
    from pypdf import PdfReader
    path = Path(path)
    if not path.is_file() or path.is_symlink() or path.suffix.lower() != ".pdf":
        raise ValueError("只接受明确指定的普通 PDF 文件")
    digest = sources.sha256(path)
    try:
        reader = PdfReader(path, strict=True)
        if reader.is_encrypted or not reader.pages:
            raise ValueError("PDF 加密或无有效页面")
        root = reader.trailer["/Root"]
        form = root.get("/AcroForm")
        form = form.get_object() if form else {}
        blocked = bool(root.get("/Perms") or form.get("/SigFlags") or form.get("/Fields") or form.get("/XFA"))
        with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as content:
            blocked |= bool(re.search(rb"/ByteRange\s*\[|/Type\s*/(?:Sig|DocTimeStamp)\b|/FT\s*/Sig\b", content))
        for page in reader.pages:
            if page.get("/Annots") and any(a.get_object().get("/Subtype") == "/Widget"
                                          for a in page["/Annots"]):
                blocked = True
    except Exception as exc:
        raise ValueError(f"不能可靠读取 PDF：{path.name}") from exc
    if sources.sha256(path) != digest:
        raise ValueError("PDF 正在变化，先固定版本")
    return reader, {"path": str(path.resolve()), "sha256": digest, "page_count": len(reader.pages),
                    "eligible": not blocked}


def _confirmed_pdf(path, record):
    reader, info = _pdf(path)
    if not info["eligible"]:
        raise ValueError(f"存在签名标记、权限或交互表单，保留原件，禁止抽换：{Path(path).name}")
    if (record.get("sha256") != info["sha256"] or type(record.get("page_count")) is not int
            or record["page_count"] != info["page_count"]):
        raise ValueError(f"PDF 已变化或给定页数、哈希错误：{Path(path).name}")
    return reader


def _page(item, key, count):
    number = item.get(key)
    if type(number) is not int or not 1 <= number <= count:
        raise ValueError(f"{key} 需要从 1 起算的有效物理页码")
    return number


def _text(row, field):
    value = row.get(field)
    if field == "printed_page" and type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or not value.strip() or not value.replace("　", " ").isprintable():
        raise ValueError(f"缺少具体填写内容或含控制符：{field}")
    return value.strip()


def _plan(reader, plan):
    pages, index = plan.get("pages"), plan.get("index", [])
    if not isinstance(pages, list) or not pages or not isinstance(index, list):
        raise ValueError("列明具体页面，不能自动猜测")
    seen, printed = set(), {}
    for rows, stamps in ((pages, True), (index, False)):
        for i, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise ValueError("页面记录应为对象")
            pg = _page(row, "page", len(reader.pages))
            for key in ("printed_page", "title", *(ROLES if stamps else ())):
                row[key] = _text(row, key)
            if printed.setdefault(pg, row["printed_page"]) != row["printed_page"]:
                raise ValueError(f"物理第 {pg} 页对应的印刷标识冲突")
            if stamps:
                if pg in seen:
                    raise ValueError("同一物理页只列一次，合并填写该页的各方责任")
                seen.add(pg)
                row["stamp_page"] = i
            if "anchor" in row:
                anchor = "".join(_text(row, "anchor").split())
                actual = "".join(reader.pages[pg - 1].extract_text().split())
                if anchor not in actual:
                    raise ValueError(f"物理第 {pg} 页未找到指定原文，核对实际页面与 OCR 结果")
    return pages, index


def _csv(directory, name, rows):
    # Untrusted document and party names should not become spreadsheet formulae.
    def cell(value):
        return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
    with io.StringIO(newline="") as body:
        writer = csv.writer(body)
        writer.writerows([cell(c) for c in row] for row in rows)
        storage.write(directory / name, body.getvalue().encode("utf-8-sig"))
    return {"path": name, "sha256": sources.sha256(directory / name)}


def _rel(path, directory):
    return os.path.relpath(Path(path).resolve(), directory)


def _extract(directory, dest, master, plan):
    if not isinstance(plan, dict):
        raise ValueError("用印页清单应为对象")
    reader = _confirmed_pdf(master, {"sha256": plan.get("master_sha256"), "page_count": plan.get("page_count")})
    pages, index = _plan(reader, plan)
    pin = {"path": str(master.resolve()), "sha256": plan["master_sha256"], "page_count": plan["page_count"]}
    packet = assembly.derive_stamp_parts(pin, [p["page"] for p in pages], directory)
    pin["path"] = _rel(master, dest)
    for key in ("stamp", "regular"):
        part = packet[key]
        if part:
            part["path"] = Path(part["path"]).name
            for mapping in part["page_map"]:
                mapping["source_path"] = pin["path"]
    rows = [["抽页序号", "母稿物理页", "印刷页", "文件名称", "办理方", "签字", "盖章", "确认事项", "母稿 SHA-256"]]
    rows += [[row["stamp_page"], row["page"], row["printed_page"], row["title"],
              *(row[k] for k in ROLES), pin["sha256"]] for row in pages]
    packet.update(kind="stamp_packet", master=pin, pages=pages, index=index,
                  checklist=_csv(directory, "签章办理清单_内部.csv", rows))
    if index:
        rows = [["母稿物理页", "印刷页", "文件名称", "原文定位", "核对范围", "母稿 SHA-256"]]
        rows += [[r["page"], r["printed_page"], r["title"], r.get("anchor", ""),
                  "文字定位相符" if "anchor" in r else "待核原页", pin["sha256"]] for r in index]
        packet["index_file"] = _csv(directory, "装配索引_内部.csv", rows)
    return packet


def _checkfile(directory, item):
    path = Path(os.path.normpath(directory / item["path"]))
    if not path.is_file() or path.is_symlink() or sources.sha256(path) != item["sha256"]:
        raise ValueError(f"引用文件缺失或版本改变：{path.name}")
    return path


def _packet(file, master=None, *, require_extract=False):
    data = sources.read_json(file)
    if not isinstance(data, dict) or data.pop("checksum", None) != hashlib.sha256(storage.encode(data)).hexdigest():
        raise ValueError("页映射清单已变，不能沿用")
    base = file.resolve().parent
    if data["kind"] == "stamp_packet":
        _confirmed_pdf(base / data["master"]["path"], data["master"])
        if master:
            _confirmed_pdf(master, data["master"])
        for key in ("stamp", "regular", "checklist", "index_file"):
            if data.get(key):
                _checkfile(base, data[key])
    elif data["kind"] == "return_draft" and not require_extract:
        source = _checkfile(base, data["packet"])
        _packet(source, master, require_extract=True)
        _checkfile(base, data["draft"])
        for item in data["scans"]:
            _checkfile(base, item)
    else:
        raise ValueError("必须提供原始用印包清单")
    return data


def _paper(page):
    # Refuse annotation-only marks or a typed replacement with no visible scan.
    if page.get("/Annots") and page["/Annots"]:
        raise ValueError("回件含批注或动态标记，请核对展平的纸质回签扫描原页")
    contents = page.get_contents()
    objects = page["/Resources"].get("/XObject") if page.get("/Resources") else None
    images = objects.get_object() if objects else {}
    if contents is not None:
        for operands, operator in contents.operations:
            if operator == b"INLINE IMAGE":
                return
            if operator == b"Do" and operands[0] in images and images[operands[0]]["/Subtype"] == "/Image":
                return
    raise ValueError("回件页没有可定位的扫描图像，无法自动回填")


def _return_pages(returns, packet, file, dest, path):
    if (not isinstance(returns, dict) or returns.get("master_sha256") != packet["master"]["sha256"]
            or returns.get("stamp_sha256") != packet["stamp"]["sha256"]
            or returns.get("packet_sha256") != sources.sha256(file)):
        raise ValueError("回填记录未绑定本次母稿、抽页和办理清单")
    if not isinstance(returns.get("pages"), list):
        raise ValueError("逐页列明回签来源")
    scans, used, replacements = {}, set(), {}
    allowed = {r["page"] for r in packet["pages"]}
    for item in returns["pages"]:
        if not isinstance(item, dict):
            raise ValueError("回签记录应为对象")
        target = _page(item, "page", packet["master"]["page_count"])
        if target in replacements or target not in allowed:
            raise ValueError("回填目标重复或不在本次用印清单内")
        if any(item.get(flag) is not True for flag in REVIEWS):
            raise ValueError("核对纸质回签、内容、签字、盖章和授权确认后再回填")
        audit = {k: _text(item, k) for k in ("confirmed_by", "basis")}
        audit.update({k: True for k in REVIEWS})
        origin = path.resolve().parent / _text(item, "path")
        if origin not in scans:
            scan = _confirmed_pdf(origin, item)
            record = {"path": _rel(origin, dest), "sha256": item["sha256"], "page_count": len(scan.pages)}
            scans[origin] = (scan, record)
        scan, record = scans[origin]
        if (record["sha256"] != item["sha256"] or type(item["page_count"]) is not int
                or item["page_count"] != record["page_count"]):
            raise ValueError("同一回件出现不同版本或页数")
        pg = _page(item, "source_page", len(scan.pages))
        key = (record["sha256"], pg)
        if key in used:
            raise ValueError("一张扫描页不能回填两处")
        used.add(key)
        _paper(scan.pages[pg - 1])
        replacements[target] = (scan.pages[pg - 1], record, pg, audit)
    if allowed != set(replacements):
        raise ValueError("尚有未对应的签章页：" + str(sorted(allowed - set(replacements))))
    return replacements, [s[1] for s in scans.values()]


def _refill(directory, dest, file, path, master):
    from pypdf import PdfWriter
    from pypdf.generic import NameObject
    packet = _packet(file, master, require_extract=True)
    returns = sources.read_json(path)
    replacements, scans = _return_pages(returns, packet, file, dest, path)
    original = packet["master"]
    origin = file.resolve().parent / original["path"]
    reader = _confirmed_pdf(origin, original)
    writer = PdfWriter(clone_from=reader)
    mapping, geometry = [], []

    def box(page):
        return (round(float(page.cropbox.width) * page.user_unit, 1),
                round(float(page.cropbox.height) * page.user_unit, 1), page.rotation % 360)

    for number, page in enumerate(writer.pages, 1):
        row = {"output_page": number, "source_page": number, "source_sha256": original["sha256"],
               "source_path": _rel(origin, dest)}
        if number in replacements:
            replacement, source, pg, audit = replacements[number]
            if box(page) != box(replacement):
                geometry.append({"page": number, "master": box(page), "scan": box(replacement)})
            # Retain the target page object so bookmarks and internal destinations stay on the same page.
            parent = page.raw_get("/Parent")
            full_page = replacement.clone(writer, ignore_fields=("/Parent", "/StructParents", "/Metadata", "/AA", "/B"))
            page.clear()
            page.update(full_page)
            page[NameObject("/Parent")] = parent
            row.update(source_path=source["path"], source_sha256=source["sha256"], source_page=pg, review=audit)
        mapping.append(row)
    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    directory.mkdir()
    draft = directory / "回填后_待复核.pdf"
    with draft.open("xb") as stream:
        writer.write(stream)
    _, info = _pdf(draft)
    if info["page_count"] != original["page_count"] or not info["eligible"]:
        raise ValueError("回填后页数或交互内容异常")
    info.update(path=draft.name, page_map=mapping, state="工作稿", visual_review="待核")
    return {"kind": "return_draft", "state": "纸件按记录回填，待核对整册及签章", "draft": info,
            "geometry_review": geometry,
            "packet": {"path": _rel(file, dest), "sha256": returns["packet_sha256"]},
            "master_sha256": original["sha256"], "scans": scans}


def _publish(args):
    dest = args.out_dir.absolute()
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("输出目录已存在，请使用新的内部目录")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest = dest.resolve()
    with tempfile.TemporaryDirectory(prefix=".stamps-", dir=dest.parent) as temp:
        folder = Path(temp) / "bundle"
        if args.plan:
            data = _extract(folder, dest, args.master, sources.read_json(args.plan))
            _confirmed_pdf(args.master, data["master"])
            extra = {"stamp_sha256": data["stamp"]["sha256"]}
        else:
            data = _refill(folder, dest, args.verify, args.returns, args.master)
            _checkfile(dest, data["packet"])
            _packet(args.verify, args.master, require_extract=True)
            for scan in data["scans"]:
                _checkfile(dest, scan)
            extra = {"draft_sha256": data["draft"]["sha256"], "geometry_review": data["geometry_review"]}
        data["checksum"] = hashlib.sha256(storage.encode(data)).hexdigest()
        mapping = folder / "page_map.json"
        storage.write(mapping, storage.encode(data))
        digest = sources.sha256(mapping)
        with storage.project_guard(dest.parent):
            if dest.exists() or dest.is_symlink():
                raise FileExistsError("输出目录已存在，停止发布")
            folder.rename(dest)
    key = "packet_sha256" if args.plan else "return_map_sha256"
    return {"status": "partial" if data.get("geometry_review") else "ok", "state": data["state"],
            "manifest": str(dest / mapping.name), key: digest, **extra, "limit": WARNING}


def run(args):
    if args.master and not any((args.plan, args.verify, args.returns, args.out_dir)):
        _, info = _pdf(args.master)
        return {**info, "status": "ok" if info["eligible"] else "failed", "limit": WARNING,
                "state": "仅读取原件" if info["eligible"] else "签名或表单保护，保留原件，不抽换"}
    if args.verify and not any((args.plan, args.returns, args.out_dir)):
        try:
            data = _packet(args.verify, args.master)
            return {"status": "partial" if data.get("geometry_review") else "ok",
                    "geometry_review": data.get("geometry_review", []),
                    "kind": data["kind"], "state": data["state"], "limit": WARNING}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return {"status": "failed", "error": str(exc), "state": "旧映射不可复用，请重新核对"}
    if args.out_dir and ((args.plan and args.master and not (args.verify or args.returns))
                         or (args.returns and args.verify and not args.plan)):
        try:
            return _publish(args)
        except (RuntimeError, IndexError, AttributeError) as exc:
            raise ValueError("核对 PDF 结构和逐页输入，原件保持不动") from exc
    raise ValueError("请选择查看母稿、依计划抽页、核验既有包，或依核实记录回填纸件")
