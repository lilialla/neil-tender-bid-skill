"""Fill independently reviewed DOCX forms; take a clean text/table slice of an authorized precedent."""
from copy import deepcopy
from io import BytesIO
from pathlib import Path
import re
from decimal import Decimal
import zipfile

import chapters
import sources
import storage
from review import UNITS

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
SLOT = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")


def _load(path):
    from docx import Document
    if path.suffix.lower() != ".docx" or not path.is_file():
        raise ValueError("请提供可读取的DOCX")
    with zipfile.ZipFile(path) as package:
        parts = package.infolist()
        if sum(p.file_size for p in parts) > 512 * 1024**2 or len(parts) > 16000:
            raise ValueError("过大文档请先用原生工具选定授权章节")
        if any("_xmlsignatures/" in p.filename.lower() or "vbaproject" in p.filename.lower() for p in parts):
            raise ValueError("签名文件或宏文档不能作为可编辑原表")
    return Document(str(path))


def _library(path):
    if not path:
        here = Path(__file__).resolve().parents[1]
        choices = [here / "assets" / "forms" / "template_index.json"]
        choices.extend((here.parent.parent / "02_Word模板").glob("template_index.json"))
        cloud = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs"
        choices.extend(cloud.glob("*_投标工作台/02_Word模板/template_index.json"))
        found = {f.resolve() for f in choices if f.is_file()}
        if len(found) != 1:
            raise ValueError("未找到唯一的表式目录，请加 --library 明确指定")
        path = found.pop()
    index = path / "template_index.json" if path.is_dir() else path
    items = sources.read_json(index)["templates"]
    if len({f["id"] for f in items}) != len(items):
        raise ValueError("模板编号重复")
    return index.parent, items


def _text(e):
    return "".join(n.text or "" for n in e.iter(W + "t"))


def _replace(e, values, prefix, gaps):
    def lookup(m):
        k = m[1]
        v = values.get(k)
        if v is None or v == "" or (isinstance(v, str) and not v.strip()):
            gaps.add(prefix + k)
            return m[0]
        if type(v) not in (str, int, float) or any(x in str(v) for x in ("{{", "}}", "\n", "\r", "\t")):
            raise ValueError("填充值须为独立单行文字或数字：" + prefix + k)
        return str(v)
    for n in e.iter(W + "t"):
        if n.text and "{{" in n.text:
            n.text = SLOT.sub(lookup, n.text)
            n.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _save_doc(doc, path):
    from docx import Document
    if not path or path.suffix.lower() != ".docx":
        raise ValueError("请指定新的 .docx 路径")
    buf = BytesIO()
    doc.save(buf)
    readback = Document(BytesIO(buf.getvalue()))
    if _text(readback.element.body) != _text(doc.element.body):
        raise ValueError("回读核对未通过")
    storage.write(path, buf.getvalue())
    return {"path": str(path.resolve()), "sha256": sources.sha256(path),
            "stage": "工作稿，版面、事实、签署与外用待核"}


def fill(template, form, data, shared, out=None):
    if template.is_symlink() or sources.sha256(template) != form["sha256"]:
        raise ValueError("模板身份已变，请先核对批准的模板和指纹")
    with zipfile.ZipFile(template) as package:
        for name in package.namelist():
            if (name.startswith(("word/comments", "word/embeddings/", "word/media/"))
                    or (name.endswith(".rels") and b"External" in package.read(name))
                    or (name != "word/document.xml" and name.endswith(".xml") and b"{{" in package.read(name))):
                raise ValueError("模板含外部关系、嵌入资料、批注或非正文占位，须先清理")
    doc = _load(template)
    if (not isinstance(data, dict) or set(data) - {"values", "rows"}
            or not isinstance(data.get("values", {}), dict) or not isinstance(data.get("rows", {}), dict)):
        raise ValueError("values 和 rows 须为对象")
    values = data.get("values", {}).copy()
    body = doc.element.body
    gaps, used, repeated, seen_rows = set(), set(), set(), set()
    if any(n.tag in (W + "ins", W + "del", W + "object", W + "drawing", W + "vanish",
                     W + "webHidden", W + "fldChar", W + "instrText") for n in body.iter()):
        raise ValueError("仅接受无修订、无嵌入图像的清洁填表模板")
    sentinels = set(SLOT.findall(_text(body)))
    if sum(len(SLOT.findall(n.text or "")) for n in body.iter(W + "t")) != len(SLOT.findall(_text(body))):
        raise ValueError("占位跨文字片段，应重新核对模板")
    fields = set(form["fields"])
    for key in sorted(fields & shared.keys()):
        fact = shared[key]
        if key in UNITS and fact.get("unit") != UNITS[key]:
            raise ValueError("统一事实单位错误：" + key)
        if chapters._value_gap(fact):
            if key in values:
                raise ValueError("不能用手填数据绕过未确认的共同事实：" + key)
            continue
        if key in values and str(values[key]) != str(fact["value"]):
            raise ValueError("与统一事实不一致：" + key)
        values[key] = fact["value"]
        used.add(key)
    notes = []
    if "total" in fields and values.get("total") not in (None, ""):
        _amount(values["total"])
    repeated_rows = set()
    for spec in sorted(form.get("repeat", []), key=lambda s: (s["table"], s["row"]), reverse=True):
        t, i, k = spec["table"], spec["row"], spec["key"]
        if any(type(x) is not int or x < 0 for x in (t, i)) or (t, i) in seen_rows:
            raise ValueError("重复行定位错误")
        seen_rows.add((t, i))
        repeated.add(k)
        anchor = doc.tables[t].rows[i]._tr
        if set(SLOT.findall(_text(anchor))) != set(spec["fields"]):
            raise ValueError("表格字段与索引不符：" + k)
        rows = data.get("rows", {}).get(k, [])
        if not isinstance(rows, list):
            raise ValueError("重复行须为数组：" + k)
        if not rows:
            gaps.add("rows." + k)
            repeated_rows.add(anchor)
            continue
        if k == "shares" and "amount" in spec["fields"]:
            _check_shares(rows, values, shared)
        if k == "services":
            notes.extend(_check_services(rows))
        for pos, item in enumerate(rows, 1):
            if not isinstance(item, dict) or (item.keys() - set(spec["fields"])):
                raise ValueError(f"{k} 第{pos}行含未知字段或格式不符")
            clone = deepcopy(anchor)
            _replace(clone, item, f"{k}[{pos}].", gaps)
            anchor.addprevious(clone)
            repeated_rows.add(clone)
        anchor.getparent().remove(anchor)
    declared = fields.union(*(set(s["fields"]) for s in form.get("repeat", [])))
    if sentinels != declared:
        raise ValueError("占位与索引不一致：" + ", ".join(sorted(sentinels ^ declared)))
    # Never fill an omitted table column from a same-named scalar.
    for paragraph in body.iter(W + "p"):
        if any(parent in repeated_rows for parent in paragraph.iterancestors()):
            continue
        _replace(paragraph, {k: v for k, v in values.items() if k in fields}, "", gaps)
    unknown = sorted(set(values) - fields) + sorted(set(data.get("rows", {})) - repeated)
    if unknown:
        raise ValueError("本表未使用的输入字段：" + ", ".join(unknown))
    if "{{" in _text(body) and not gaps:
        raise ValueError("存在无法匹配的占位")
    if sources.sha256(template) != form["sha256"]:
        raise ValueError("模板在读取过程中变化")
    result = {"status": "partial" if gaps or notes else "ok", "template_sha256": form["sha256"],
              "issues": notes,
              "fields_from_checklist": sorted(used), "gaps": sorted(gaps), "pre_sign": form.get("pre_sign")}
    if out:
        result.update(_save_doc(doc, out))
    return result


def _amount(v):
    from review import money, number
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", str(v)):
        raise ValueError("分摊金额与合计只能填本币金额，不能填小时费率或混入单位")
    return money(number(str(v).replace(",", "")))


def _check_shares(rows, values, shared):
    amount = _amount
    amounts = []
    if len(rows) < 2:
        raise ValueError("联合体分摊应包含每一方，不应少于两行")
    firms = [row.get("firm") for row in rows if isinstance(row, dict) and row.get("firm")]
    if len(firms) == len(rows) and not {v for v in (values.get("lead_firm"), values.get("member_firm")) if v}.issubset(firms):
        raise ValueError("分摊主体与联合体机构不符")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("分摊行格式错误")
        if row.get("amount") not in (None, ""):
            amounts.append(amount(row["amount"]))
    total = values.get("total")
    if total not in (None, "") and len(amounts) == len(rows) and sum(amounts) != amount(total):
        raise ValueError("分摊合计与含税总价不符")
    for who, key in (("lead_firm", "share_lead"), ("member_firm", "share_member")):
        if key not in shared or not values.get(who):
            continue
        for row in rows:
            if row.get("firm") == values[who] and row.get("amount") not in (None, ""):
                if chapters._value_gap(shared[key]) or amount(shared[key]["value"]) != amount(row["amount"]):
                    raise ValueError("该机构的分摊金额未确认或与控制表冲突：" + key)


def _check_services(rows):
    notes = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("服务承诺明细应逐行填写")
        label = f"服务量第{i}行"
        values = [str(row.get(k) or "").replace(" ", "") for k in ("minimum", "promise")]
        matches = [re.fullmatch(r"(\d+(?:\.\d+)?)([^\d.]+)", s) for s in values]
        if all(matches) and matches[0][2] == matches[1][2]:
            if Decimal(matches[0][1]) > Decimal(matches[1][1]):
                raise ValueError(label + "承诺数量低于年度下限")
        elif all(values):
            notes.append(label + "需核对上下限、赠送量和计量口径")
        rate = str(row.get("unit_price") or "").replace(" ", "")
        if rate and not re.search(r"(?:/|／|每)[^\d\s]+", rate) and rate not in ("免费", "不另收费", "不适用"):
            notes.append(label + "费率未写明计费单位，请与采购表比对")
    return notes


def _numbering(original, dest):
    """Copy referenced list definitions only; never bring other project numbering into the slice."""
    ids = {e.get(W + "val") for e in dest.element.body.iter(W + "numId")} - {"0"}
    if not ids:
        return
    src = original.part.numbering_part.element
    out = dest.part.numbering_part.element
    nums = {n.get(W + "numId"): n for n in src.findall(W + "num")}
    definitions = {n.get(W + "abstractNumId"): n for n in src.findall(W + "abstractNum")}
    selected, used = [], {}
    for key in ids:
        if not key or key not in nums or nums[key].find(W + "abstractNumId") is None:
            raise ValueError("选段引用的列表定义缺失")
        n = nums[key]
        aid = n.find(W + "abstractNumId").get(W + "val")
        if aid not in definitions:
            raise ValueError("选段引用的抽象列表定义缺失")
        a = definitions[aid]
        if any(elem.tag in {W+"lvlPicBulletId", W+"numStyleLink", W+"styleLink"} or
               any(attr.startswith(R) for attr in elem.attrib) for item in (a, n) for elem in item.iter()):
            raise ValueError("编号引用图片或特殊样式，请使用原生工具")
        used[aid] = a
        selected.append(n)
    for n in list(out):
        out.remove(n)
    for node in [*used.values(), *selected]:
        out.append(deepcopy(node))


def _blank_rows(table, data):
    """Populate only an explicit two-row, unmerged table. Never replace existing answers."""
    if set(data) != {"header", "rows"} or len(table.rows) != 2:
        raise ValueError("原表直填只接受一行表头和一行空白样行，提供 header 和 rows")
    fields, rows = data["header"], data["rows"]
    if (not isinstance(fields, list) or not fields or not all(type(k) is str and k.strip() for k in fields)
            or fields != [cell.text.strip() for cell in table.rows[0].cells]
            or len(fields) != len(set(fields)) or not isinstance(rows, list) or not rows):
        raise ValueError("确认表头和列序完全匹配，并逐行提供同列数的数据")
    if any(e.tag in (W+"gridSpan", W+"vMerge", W+"hMerge", W+"tbl") for e in table._tbl.iterdescendants()):
        raise ValueError("复合表请按原生Word流程处理")
    row = table.rows[1]
    if (len(row.cells) != len(fields) or any(c.text.strip() or len(c.paragraphs) != 1 for c in row.cells)
            or next(row._tr.iter(W+"numPr"), None) is not None):
        raise ValueError("样行非空、含多段或自动编号，不直接覆盖")
    gaps = []
    for i, values in enumerate(rows, 1):
        if not isinstance(values, list) or len(values) != len(fields):
            raise ValueError("原表行列数不符")
        row._tr.addprevious(deepcopy(row._tr))
        cells = table.rows[i].cells
        for key, val, cell in zip(fields, values, cells):
            if val is None or not str(val).strip():
                gaps.append(f"第{i}项 {key}")
                continue
            if type(val) not in (int, float, str) or "{{" in str(val):
                raise ValueError("样行只能填已确认的文字或数值")
            para = cell.paragraphs[0]
            run = para.runs[0] if para.runs else para.add_run()
            run.text = str(val)
    row._tr.getparent().remove(row._tr)
    return gaps


def precedent(args):
    """Copy selected native table/paragraph XML into a new package, never copy old headers or relationships."""
    from docx import Document
    src = args.source
    stamp = sources.sha256(src)
    original = _load(src)
    blocks = [b for b in original.element.body if b.tag in (W + "p", W + "tbl")]
    if args.table is None and not args.blocks:
        if args.out or args.data:
            raise ValueError("导出旧稿须明确 --table 或 --blocks")
        return {"status": "ok", "sha256": stamp, "blocks": len(blocks),
                "tables": [{"table": i, "rows": len(table.rows), "head": _text(table.rows[0]._tr)[:80] if table.rows else ""}
                           for i, table in enumerate(original.tables, 1)],
                "hits": [{"block": i, "text": _text(b)[:130]} for i, b in enumerate(blocks, 1)
                         if args.find and args.find in _text(b)]}
    if args.expect != stamp:
        raise ValueError("请先只读查找并用 --expect 指定已选原件的sha256")
    if args.table is not None:
        if not 1 <= args.table <= len(original.tables):
            raise ValueError("表号超出范围")
        selected = [original.tables[args.table - 1]._tbl]
    else:
        a, b = (int(x) for x in args.blocks.split("-"))
        if not 1 <= a <= b <= len(blocks):
            raise ValueError("正文块范围不正确")
        selected = blocks[a-1:b]
    denied = {"ins", "del", "moveFrom", "moveTo", "sectPr", "sdt", "object", "pict", "drawing",
              "altChunk", "commentRangeStart", "commentRangeEnd", "commentReference", "footnoteReference",
              "endnoteReference", "fldSimple", "fldChar", "instrText", "vanish", "webHidden"}
    dest = Document()
    body = list(original.element.body)
    preceding = body[:body.index(selected[0])]
    section_index = sum(b.find(W + "pPr/" + W + "sectPr") is not None for b in preceding)
    section = original.sections[section_index]
    for name in ("orientation", "page_width", "page_height", "left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(dest.sections[0], name, getattr(section, name))
    wanted = {s.style_id for s in original.styles if s.element.get(W + "default") in ("1", "true")}
    original_defaults = original.styles.element.find(W + "docDefaults")
    if original_defaults is not None:
        old_defaults = dest.styles.element.find(W + "docDefaults")
        if old_defaults is not None:
            dest.styles.element.remove(old_defaults)
        dest.styles.element.insert(0, deepcopy(original_defaults))
    for block in selected:
        for item in block.iter():
            if (item.tag in {W + key for key in denied} or any(a.startswith(R) for a in item.attrib)
                    or item.tag.endswith("Change")):
                raise ValueError("选段含图片、域、批注、修订、编号或外部依赖，须用原生Word工具按原件提取")
            if item.tag in (W + "tblStyle", W + "pStyle", W + "rStyle"):
                wanted.add(item.get(W + "val"))
        dest.element.body.insert(len(dest.element.body) - 1, deepcopy(block))
    # Copy only referenced style definitions and their parents, not the source document package.
    styles = {s.style_id: s.element for s in original.styles}
    target = {s.style_id: s.element for s in dest.styles}
    copied = set()
    while wanted:
        key = wanted.pop()
        if key in copied or key not in styles:
            continue
        style = styles[key]
        if any(e.tag in {W + "numPr", W + "vanish", W + "webHidden"} for e in style.iter()):
            raise ValueError("引用样式存在编号或隐藏内容，须用原生Word工具核对")
        if key in target:
            target[key].getparent().remove(target[key])
        dest.styles.element.append(deepcopy(style))
        copied.add(key)
        wanted.update(e.get(W + "val") for e in style if e.tag in (W + "basedOn", W + "link"))
    _numbering(original, dest)
    if sources.sha256(src) != stamp:
        raise ValueError("选取期间原件变化")
    gaps = _blank_rows(dest.tables[0], sources.read_json(args.data)) if args.data else []
    return {"status": "partial" if gaps else "ok", "gaps": gaps, "source_sha256": stamp, "table": args.table, "blocks": args.blocks,
            "notice": "旧表原文保留。逐项更新本案事实并复查版式，禁止直接外发。", **_save_doc(dest, args.out)}


def run(args):
    if args.source:
        if args.library or args.id or args.checklist or (args.data and args.table is None):
            raise ValueError("取原表与填表请分开办理")
        return precedent(args)
    root, items = _library(args.library)
    if not args.id:
        if args.data or args.out:
            raise ValueError("填表须指定 --id")
        return {"status": "ok", "templates": items}
    item = next((i for i in items if i["id"] == args.id), None)
    if not item or Path(item["file"]).name != item["file"]:
        raise ValueError("模板编号或路径不正确")
    if not args.data and not args.checklist and not args.out:
        return {"status": "ok", **item}
    payload = sources.read_json(args.data) if args.data else {}
    shared = {}
    if args.checklist:
        import desk
        value = sources.read_json(args.checklist)
        changed = desk.drift(args.checklist.resolve().parent, value.get("work", {}))
        if any(x["id"] in desk.UPSTREAM or x["id"] == args.chapter for x in changed):
            raise ValueError("表或所选分项存在版本差异，请先运行 resume 确认")
        if changed and not args.chapter:
            raise ValueError("有分项发生变化，请核对后用 --chapter 指定独立分项")
        shared = value.get("shared", {})
    return fill(root / item["file"], item, payload, shared, args.out)


def register(sub):
    parser = sub.add_parser("word", help="查询、按原表及重复行填Word工作稿，或从获准旧稿提取指定原表")
    for key in ("library", "data", "checklist", "source", "out"):
        parser.add_argument("--" + key, type=Path)
    for key in ("id", "expect", "find", "chapter"):
        parser.add_argument("--" + key)
    position = parser.add_mutually_exclusive_group()
    position.add_argument("--table", type=int, help="从1起算的正文表号")
    position.add_argument("--blocks", help="从1起算的正文块，如 3-6")
    parser.set_defaults(handler=run)
