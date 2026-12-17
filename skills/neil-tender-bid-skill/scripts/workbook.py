"""Local bid control workbook. Preserve manual rows, never infer filing or approval."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import posixpath
import re
import unicodedata
from xml.dom import minidom
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import sources
import storage

TEMPLATE = Path(__file__).resolve().parent.parent / "assets" / "control.xlsx"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
X = "{" + NS + "}"
LIMIT = 507  # 500 working rows, consistent with the formulas and filters in the asset
HEADERS = {
    "分工": ("编号 事项 范围 责任人 状态 内部时限 缺件及下一步 章节 证据编号或位置 决定及依据 "
           "当前版本 签署或交接 要求编号 性质 原文位置 具体要求 来源表 来源摘要"),
    "共用事实": "字段编号 内容 取值 单位 确认状态 来源及依据 引用章节 变更记录 核对人",
    "证据": "证据编号 类别 主体 证明事项 关联任务 文件版本 证明页 核验状态 有效至 披露范围 缺件及说明",
    "签章递交": "记录号 环节 文件或事项 关联任务 母稿版本 印刷页 PDF页 经办方 签署人或平台 状态 办理时间 回执或依据 变更及下一步",
}
FIELDS = {
    "分工": ("id title scope owner status due issue chapter evidence decision version handoff "
           "requirements kind source detail origin digest"),
    "共用事实": "key title value unit status source references change reviewer",
    "证据": "id kind subject title task_ids version pages status due disclosure issue",
    "签章递交": "id kind title task_ids master print_page pdf_page owner signer status date receipt issue",
}
TASK_STATES = ("待办", "收集中", "待补件", "编制中", "待决定", "待复核", "已复核", "已合编", "不适用")
FACT_STATES = ("已确认", "待确认", "待澄清", "已停用")
LEGACY = {
    "id": ("编号", "序号", "任务编号", "事项编号", "要求编号"),
    "title": ("事项", "文件或事项", "工作事项", "任务", "任务名称", "文件名称", "材料名称"),
    "owner": ("责任人", "主办", "负责人", "经办人", "提供人"),
    "status": ("状态", "进度", "当前状态", "完成状态", "确认状态"),
    "due": ("内部时限", "截止时间", "截止日期", "内部截止"),
    "issue": ("缺件及下一步", "缺件"),
    "remarks": ("备注",),
    "next_step": ("下一步",),
    "chapter": ("章节", "对应章节", "分项编号"),
    "evidence": ("证据编号或位置", "证明材料", "证据位置"),
    "decision": ("决定及依据", "人工决定", "处理决定"),
    "version": ("当前版本", "文件版本", "版次"),
    "handoff": ("签署或交接", "签章及交接", "交接"),
    "requirements": ("要求编号", "采购要求编号"),
    "kind": ("性质", "类型", "分类"),
    "source": ("原文位置", "采购文件依据", "依据", "采购依据"),
    "detail": ("具体要求", "完成标准", "说明"),
}
MONEY = {"total": "元", "share_lead": "元", "share_member": "元", "unit_rate": "元/小时"}
UNITS = {**MONEY, "service_hours": "小时", "extra_hours": "小时", "expiry_days": "日"}


def _text(value):
    return "" if value is None else str(value).strip()


def _ids(value):
    return [s for s in re.split(r"[\s,，、;；]+", _text(value)) if s]


def _key(value):
    return unicodedata.normalize("NFKC", _text(value)).casefold()


def _load(path):
    path = storage.local_path(path)
    if path.suffix.lower() != ".xlsx" or path.is_symlink() or not path.is_file():
        raise ValueError(f"请指定存在的普通 .xlsx 工作簿，不接受链接或宏文件（{path.name}）")
    if path.stat().st_size > 32 * 1024**2:
        raise ValueError("控制表超过 32 MiB，请仅导入分工数据")
    raw = path.read_bytes()
    return raw, _unpack(raw)


def _unpack(raw):
    try:
        with ZipFile(BytesIO(raw)) as z:
            names = z.namelist()
            if len(names) > 4096 or len(names) != len(set(names)) or sum(
                    i.file_size for i in z.infolist()) > 64 * 1024**2:
                raise ValueError("工作簿异常或解压后超过 64 MiB")
            if any(n.startswith(("/", "_xmlsignatures/")) or ".." in n.split("/")
                   or n.lower().endswith("vbaproject.bin") for n in names):
                raise ValueError("工作簿包含签名、宏或异常路径，请改用无宏分工副本")
            parts = {n: z.read(n) for n in names}
    except (BadZipFile, RuntimeError, NotImplementedError) as e:
        raise ValueError("工作簿损坏、加密或压缩方式不支持") from e
    if any(re.search(br"<!DOCTYPE|<!ENTITY", b.replace(b"\x00", b""), re.I)
           for k, b in parts.items() if k.lower().endswith((".xml", ".rels"))):
        raise ValueError("工作簿含不支持的 XML 声明")
    return parts


def _xml(parts, name):
    try:
        return ET.fromstring(parts[name])
    except (KeyError, ET.ParseError, LookupError) as e:
        raise ValueError(f"工作簿缺少或无法读取 {name}") from e


def _strings(e):
    return "".join(t.text or "" for t in e.iter(X + "t"))


def _sheets(parts):
    book = _xml(parts, "xl/workbook.xml")
    rels = _xml(parts, "xl/_rels/workbook.xml.rels")
    links = {x.get("Id"): x.get("Target", "") for x in rels if x.get("TargetMode") != "External"}
    result = {}
    for s in book.findall(f"{X}sheets/{X}sheet"):
        target = posixpath.normpath(posixpath.join("xl", links.get(s.get(R), ""))).lstrip("/")
        if not target.startswith("xl/worksheets/") or not s.get("name") or s.get("name") in result:
            raise ValueError("工作表名称或引用不受支持")
        result[s.get("name")] = target
    return result


def _number_widths(parts):
    """Preserve plain zero-padded Excel identifiers. Do not interpret currency/date formats."""
    if "xl/styles.xml" not in parts:
        return {}
    styles = _xml(parts, "xl/styles.xml")
    widths = {e.get("numFmtId"): len(e.get("formatCode"))
              for e in styles.findall(f"{X}numFmts/{X}numFmt")
              if re.fullmatch(r"0{2,64}", e.get("formatCode", ""))}
    return {str(i): widths[style.get("numFmtId")]
            for i, style in enumerate(styles.findall(f"{X}cellXfs/{X}xf"))
            if style.get("numFmtId") in widths}


def _rows(parts, target, strings, widths=None, formatted=None):
    rows = {}
    xml = _xml(parts, target)
    for cell in xml.iter(X + "c"):
        ref = cell.get("r", "")
        match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d{0,6})", ref)
        if not match:
            raise ValueError("缺少单元格坐标")
        col, number = match.groups()
        row = rows.setdefault(int(number), {})
        if col in row:
            raise ValueError(f"重复单元格 {ref}")
        kind = cell.get("t", "n")
        v = cell.findtext(X + "v")
        # Formula results are never used as a person's recorded decision.
        if cell.find(X + "f") is not None or kind == "e":
            row[col] = None
        elif kind == "inlineStr":
            row[col] = _strings(cell)
        elif v is None:
            row[col] = ""
        elif kind == "s":
            if not v.isdigit() or int(v) >= len(strings):
                raise ValueError(f"文本引用失效 {ref}")
            row[col] = strings[int(v)]
        elif kind == "n":
            try:
                n = float(v)
                if not math.isfinite(n):
                    raise ValueError
                row[col] = int(n) if n.is_integer() else n
                if widths and cell.get("s") in widths and n.is_integer() and n >= 0:
                    formatted[ref] = str(int(n)).zfill(widths[cell.get("s")])
            except ValueError as e:
                raise ValueError(f"无效数值 {ref}") from e
        elif kind == "b":
            row[col] = "是" if v == "1" else "否"
        else:
            row[col] = v
    return rows


def _record(row, mapping, sheet, num, issues, epoch, formatted=None):
    record = {}
    for field, col in mapping.items():
        value = row.get(col, "")
        if formatted and field in ("id", "key", "chapter", "references", "requirements", "task_ids"):
            value = formatted.get(f"{col}{num}", value)
        if value is None:
            issues.append(f"{sheet}!{col}{num} 含公式或错误值，未作为人工记录读取")
            value = ""
        if field in ("date", "due") and isinstance(value, (float, int)) and 0 < value < 2900000:
            value = (epoch + timedelta(days=value)).isoformat(sep=" ", timespec="seconds")
        record[field] = value if field == "value" else _text(value)
    return record


def _legacy_header(rows):
    for num in sorted(rows)[:20]:
        columns = {_text(value): col for col, value in rows[num].items() if _text(value)}
        mapping = {k: next((columns[title] for title in variants if title in columns), "")
                   for k, variants in LEGACY.items()}
        if mapping["id"] and mapping["title"]:
            headers = [_text(value) for value in rows[num].values()]
            for col in set(mapping.values()) - {""}:
                title = _text(rows[num][col])
                if headers.count(title) > 1:
                    raise ValueError(f"旧表第{num}行表头“{title}”重复，请明确采用列")
            return num, mapping
    return None, {}


def _native_header(rows, sheet):
    headings = HEADERS[sheet].split()
    cols = [chr(66 + i) for i in range(len(headings))]
    if [_text(rows.get(7, {}).get(c)) for c in cols] != headings:
        raise ValueError(f"{sheet} 第7行列名或列序变化，请按底版核对")
    return dict(zip(FIELDS[sheet].split(), cols))


def _check_fact(f, issues):
    key, value = f["key"], f["value"]
    if f["status"] and f["status"] not in FACT_STATES:
        issues.append(f"事实 {key} 确认状态未识别")
    if f["status"] == "已停用":
        return
    if f["status"] == "已确认" and (_text(value) == "" or not f["source"]):
        issues.append(f"事实 {key} 已确认但缺取值或依据")
    if _text(value) and not f["chapters"]:
        issues.append(f"事实 {key} 缺引用章节")
    if _text(value) and key in UNITS:
        if f["unit"] != UNITS[key]:
            issues.append(f"事实 {key} 单位应为{UNITS[key]}")
        if not isinstance(value, (int, float)) or value < 0 or (key == "total" and value == 0):
            issues.append(f"事实 {key} 应填写独立数值，检查数量、符号和单位")
        elif f["unit"] == "元" and value != round(value, 2):
            issues.append(f"事实 {key} 金额最多两位小数")


def _read(parts):
    paths = _sheets(parts)
    strings = [_strings(i) for i in _xml(parts, "xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in parts else []
    props = _xml(parts, "xl/workbook.xml").find(X + "workbookPr")
    epoch = datetime(1904, 1, 1) if props is not None and props.get("date1904") in ("true", "1") else datetime(1899, 12, 30)
    native = set(HEADERS).issubset(paths)
    if (not native and len(set(HEADERS).intersection(paths)) >= 2) or (native and not {"总览", "模拟评审"}.issubset(paths)):
        raise ValueError("控制表缺工作页，不能按旧分工表导入")
    result = {"tasks": [], "facts": [], "evidence": [], "execution": [], "issues": [],
              "format": "control" if native else "legacy", "sheets": []}
    issues = result["issues"]
    kinds = dict(zip(HEADERS, ("tasks", "facts", "evidence", "execution")))
    seen = {k: set() for k in kinds.values()}
    widths = _number_widths(parts)
    if native:
        summary = _rows(parts, paths["总览"], strings)
        scoring = _rows(parts, paths["模拟评审"], strings)
        result["overview_sha256"] = sha256(json.dumps(
            [{n: {c: v for c, v in row.items() if v != ""} for n, row in sheet.items()
              if any(v != "" for v in row.values())} for sheet in (summary, scoring)],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        result["schedule"] = {
            k: _record(summary.get(n, {}), {"due": "F"}, "总览", n, issues, epoch)["due"]
            for k, n in (("queries", 7), ("deadline", 8), ("internal", 9))
        }
        result["schedule"]["compiler"] = _text(summary.get(9, {}).get("C"))
    for sheet in HEADERS if native else paths:
        formatted = {}
        rows = _rows(parts, paths[sheet], strings, widths, formatted)
        if native:
            start, mapping, kind = 7, _native_header(rows, sheet), kinds[sheet]
        else:
            start, mapping = _legacy_header(rows)
            if start is None:
                issues.append(f"{sheet} 未识别编号和事项列，未导入")
                continue
            kind = "tasks"
        result["sheets"].append(sheet)
        active = {_key(t["id"]) for t in result["tasks"] if t["scope"] == "本案"}
        for num, row in sorted(rows.items()):
            if num <= start or not any(v is None or _text(v) for v in row.values()):
                continue
            r = _record(row, mapping, sheet, num, issues, epoch, formatted)
            key = r.get("key") if kind == "facts" else r.get("id")
            if not key:
                issues.append(f"{sheet} 第{num}行缺编号，未导入")
                continue
            if _key(key) in seen[kind]:
                raise ValueError(f"{sheet} 第{num}行编号重复 {key}")
            seen[kind].add(_key(key))
            if native and num > LIMIT:
                issues.append(f"{sheet} 第{num}行超出控制表预设统计范围")
            if kind == "tasks":
                if not native:
                    r.update(origin=sheet, scope="本案", digest="")
                    # An instruction such as “按原表填” is not a missing attachment.
                    for field, label in (("next_step", "下一步"), ("remarks", "备注")):
                        note = r.pop(field)
                        if note:
                            r["detail"] = "\n".join(filter(None, (r["detail"], f"{label} {note}")))
                r["example"] = r["scope"] == "示例"
                r["requirement_ids"] = _ids(r.pop("requirements"))
                if r["scope"] not in ("本案", "示例"):
                    issues.append(f"{key} 未选择本案或示例，核对后再分派")
                if not r["title"]:
                    issues.append(f"{key} 缺事项")
                if native and not r["example"] and r["status"] and r["status"] not in TASK_STATES:
                    issues.append(f"{key} 保留原状态“{r['status']}”，未归入标准进度")
                if r["status"] in ("已复核", "已合编") and not (r["version"] or r["evidence"]):
                    issues.append(f"{key} 缺版本或证据位置")
            if kind == "facts":
                if key == "sign_date" and isinstance(r["value"], (int, float)):
                    if 0 < r["value"] < 2900000:
                        r["value"] = (epoch + timedelta(days=r["value"])).date().isoformat()
                    else:
                        issues.append("事实 sign_date 签署日期无效")
                r["chapters"] = _ids(r.pop("references"))
                _check_fact(r, issues)
            if kind in ("execution", "evidence"):
                r["task_ids"] = _ids(r["task_ids"])
                for task_id in r["task_ids"]:
                    if _key(task_id) not in active:
                        issues.append(f"{sheet} {key} 关联任务未启用或未找到 {task_id}")
            if kind == "evidence" and r["status"] == "已核实" and not (r["version"] and r["pages"]):
                issues.append(f"证据 {key} 已核实但缺文件版本或证明页")
            if kind == "execution" and r["status"] == "已核实":
                if not r["receipt"] or not r["date"] or not r["master"]:
                    issues.append(f"{key} 已核实但缺版本、时间或确认依据")
            result[kind].append(r)
    if not result["sheets"]:
        raise ValueError("找不到含编号和事项的分工数据表")
    tasks = [t for t in result["tasks"] if t["scope"] == "本案"]
    result["summary"] = {"task_count": len(tasks), "example_count": sum(t["example"] for t in result["tasks"]),
                         "by_status": dict(Counter(t["status"] or "未列状态" for t in tasks)),
                         "confirmed_facts": sum(f["status"] == "已确认" and not any(
                             m.startswith(f"事实 {f['key']} ") for m in issues) for f in result["facts"])}
    return result


def read_control(path):
    """Read native or legacy .xlsx; formula caches never count as approvals."""
    raw, parts = _load(path)
    result = _read(parts)
    result["sha256"] = sha256(raw).hexdigest()
    return result


def _requirement_row(r):
    rid = r["requirement_id"]
    fingerprint = sha256(json.dumps(r, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "id": rid, "scope": "本案", "title": r["requirement"], "requirement_ids": [rid],
        "status": "待办", "kind": r["type_and_consequence"], "source": r["source_locations"],
        "detail": "\n".join([r["satisfaction_condition"], r["required_response_or_proof"]]),
        "issue": r["ambiguity_or_clarification"], "origin": "采购要求总账", "digest": fingerprint,
    }


def _additions(tasks, requirements, issues):
    """Only add uncovered IDs. Human text/decisions win, including withdrawn rows."""
    aliases = {}
    for task in tasks:
        for rid in task["requirement_ids"] or [task["id"]]:
            aliases.setdefault(_key(rid), []).append(task)
    used = {_key(t["id"]) for t in tasks}
    incoming = set()
    new = []
    for row in requirements:
        task = _requirement_row(row)
        key = _key(task["id"])
        if key in incoming or len(_ids(task["id"])) != 1:
            raise ValueError(f"总账编号不唯一或含分隔符 {task['id']}")
        incoming.add(key)
        present = aliases.get(key, [])
        if row["status"] == "已被补遗取代":
            if present:
                issues.append(f"{task['id']} 已被补遗取代，请核对受影响任务")
        elif present:
            for previous in present:
                if previous["scope"] != "本案":
                    issues.append(f"{task['id']} 只在未启用行出现，请确认本案适用性")
                elif previous["digest"] and previous["digest"] != task["digest"]:
                    issues.append(f"{task['id']} 总账内容或状态已变，保留人工记录，请复核")
                elif not previous["digest"] and not previous["requirement_ids"]:
                    issues.append(f"{task['id']} 与人工任务同号，尚未明确关联，请核对")
        elif key in used:
            issues.append(f"{task['id']} 与已占用任务编号冲突，请人工关联")
        else:
            new.append(task)
    for old in tasks:
        removed = [rid for rid in old["requirement_ids"] if _key(rid) not in incoming]
        if old["scope"] == "本案" and removed:
            issues.append(f"{old['id']} 对应要求 {'、'.join(removed)} 已不在本次总账内，保留原记录待核")
    return new


def _serialize(dom):
    return dom.toxml(encoding="utf-8")


def _set_text(cell, value):
    # Write untrusted titles literally, including leading "=". No Excel auto-detection.
    if len(value.encode("utf-16-le")) > 65534 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise ValueError("导入文字超长或含无效控制字符，请精简分工条目")
    dom = cell.ownerDocument
    name = (cell.prefix + ":") if cell.prefix else ""
    for child in list(cell.childNodes):
        cell.removeChild(child)
    if not value:
        if cell.hasAttribute("t"):
            cell.removeAttribute("t")
        return
    cell.setAttribute("t", "inlineStr")
    inline = dom.createElementNS(NS, name + "is")
    text = dom.createElementNS(NS, name + "t")
    text.setAttribute("xml:space", "preserve")
    text.appendChild(dom.createTextNode(value))
    inline.appendChild(text)
    cell.appendChild(inline)


def _change_sheet(parts, rows_to_add, clear_examples):
    """Update only known input cells in a copy of the existing XML package."""
    if not rows_to_add and not clear_examples:
        return
    paths = _sheets(parts)
    target = paths["分工"]
    dom = minidom.parseString(parts[target])
    if dom.getElementsByTagNameNS(NS, "sheetProtection"):
        raise ValueError("分工页受保护，请使用可编辑副本")
    col_widths = {}
    for node in dom.getElementsByTagNameNS(NS, "col"):
        for n in range(int(node.getAttribute("min")), min(int(node.getAttribute("max")), 19) + 1):
            col_widths[chr(n + 64)] = max(6, float(node.getAttribute("width") or 12) - 3)
    field_names = FIELDS["分工"].split()
    pending = iter(rows_to_add)
    current = next(pending, None)
    rows = dom.getElementsByTagNameNS(NS, "row")

    def occupied(row):
        return (row.getElementsByTagNameNS(NS, "f") or row.getElementsByTagNameNS(NS, "is")
                or any(v.firstChild for v in row.getElementsByTagNameNS(NS, "v")))
    def has_identifier(row):
        return any(c.getAttribute("r") == "B" + row.getAttribute("r") and occupied(c)
                   for c in row.getElementsByTagNameNS(NS, "c"))

    start = 8 if clear_examples else 1 + max(
        (int(r.getAttribute("r")) for r in rows if has_identifier(r)), default=7)
    for row in rows:
        num = int(row.getAttribute("r"))
        if num < max(8, start) or num > LIMIT:
            continue
        clearing = num in clear_examples
        cols = {c.getAttribute("r").rstrip("0123456789"): c for c in row.getElementsByTagNameNS(NS, "c")}
        # Skip every row containing any handwritten cell, including additional columns.
        if not clearing and (not current or occupied(row)):
            continue
        height = 1
        for index, field in enumerate(field_names):
            col = chr(66 + index)
            value = ""
            if current:
                value = (",".join(current["requirement_ids"]) if field == "requirements"
                         else _text(current.get(field)))
            if col not in cols:
                raise ValueError("空白行的模板格式缺失，请使用保留输入网格的控制表")
            _set_text(cols[col], value)
            if value and field != "digest":
                width = col_widths.get(col, 12)
                lines = sum(max(1, math.ceil(sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1
                                                   for c in line) / width)) for line in value.splitlines())
                height = max(height, lines)
        row.setAttribute("ht", str(min(408, 14 * height)))
        row.setAttribute("customHeight", "1")
        if current:
            current = next(pending, None)
    if current:
        raise ValueError("有效空白行不足，未生成截断版本。请核对分工页范围及已有筛选")
    parts[target] = _serialize(dom)
    # Cached status counts must not survive a change to the underlying rows.
    summary = paths.get("总览")
    if summary:
        dom = minidom.parseString(parts[summary])
        for cell in dom.getElementsByTagNameNS(NS, "c"):
            if cell.getElementsByTagNameNS(NS, "f"):
                for node in list(cell.getElementsByTagNameNS(NS, "v")):
                    cell.removeChild(node)
        parts[summary] = _serialize(dom)
    book = minidom.parseString(parts["xl/workbook.xml"])
    for settings in book.getElementsByTagNameNS(NS, "calcPr"):
        settings.setAttribute("fullCalcOnLoad", "1")
    parts["xl/workbook.xml"] = _serialize(book)


def _write_new(parts, destination, expected, guards):
    path = storage.private_path(destination)
    if path.suffix.lower() != ".xlsx":
        raise ValueError("输出必须是 .xlsx")
    if path.exists() or path.is_symlink():
        raise FileExistsError("请指定未占用的新文件名")
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=8) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    raw = buffer.getvalue()
    result = _read(_unpack(raw))
    if [t["id"] for t in result["tasks"]] != expected:
        raise ValueError("增补复查时发现编号或顺序不一致，未输出")
    if any(sources.sha256(p) != before for p, before in guards.items()):
        raise ValueError("导入过程中分工、底版或总账已变化，请重读")
    storage.write(path, raw)
    result["sha256"] = sha256(raw).hexdigest()
    return result


def build(output=None, *, template=None, source=None, requirements=None, examples=False):
    """Read or stage a new workbook. Use explicit --input for any live workbook."""
    if examples and (source or requirements):
        raise ValueError("示例仅限新建模板，不能并入本案")
    if not output and not source:
        raise ValueError("只读时请指定 --input，建表时请指定 --output")
    guards = {}
    if source:
        source = Path(source)
        raw, parts = _load(source)
        control = _read(parts)
        control["sha256"] = guards[source] = sha256(raw).hexdigest()
    else:
        control = {"format": "new", "tasks": [], "issues": []}
    new_rows = []
    issues = list(control["issues"])
    clearing = set()
    if output and control["format"] != "control":
        asset = Path(template or TEMPLATE)
        raw, parts = _load(asset)
        guards[asset] = sha256(raw).hexdigest()
        if template and guards[asset] != sources.sha256(TEMPLATE):
            raise ValueError("外部底版与当前清洁模板不同，已填写的工作表请改用 --input")
        base = _read(parts)
        if base["format"] != "control" or any(not t["example"] for t in base["tasks"]):
            raise ValueError("请使用未启用任务的通用底版，现有控制表应通过 --input 接续")
        if base["evidence"] or base["execution"] or any(
                _text(f["value"]) or f["source"] or f["status"] for f in base["facts"]):
            raise ValueError("通用底版带有业务记录，请另选干净底版")
        if len(base["tasks"]) != 43:
            raise ValueError("底版应包含43项可选示例，请核对版本")
        if not examples:
            clearing = set(range(8, 8 + len(base["tasks"])))
            new_rows.extend(control["tasks"])
        else:
            control = base
    elif template:
        raise ValueError("--template 仅适用于新建或从旧表整理")
    additions = []
    if requirements:
        requirements = storage.local_path(requirements)
        guards[requirements] = sources.sha256(requirements)
        additions = _additions(control["tasks"], sources.read_requirements(requirements), issues)
    if output:
        new_rows.extend(additions)
        _change_sheet(parts, new_rows, clearing)
        expected = [task["id"] for task in control["tasks"] + additions]
        updated = _write_new(parts, output, expected, guards)
        issues.extend(updated["issues"])
        control = updated
    control["issues"] = list(dict.fromkeys(issues))
    control["additions"] = [r["id"] for r in additions]
    return control


def _run(args):
    report = build(args.output, template=args.template, source=args.input,
                   requirements=args.requirements, examples=args.examples)
    if not args.full:
        report = {k: report[k] for k in ("format", "sha256", "summary", "issues", "additions", "sheets")}
    if args.output:
        report["output"] = str(args.output)
    return report


def register(subparsers):
    p = subparsers.add_parser("workbook", help="读取已有分工表，或在新副本上增补总账任务")
    p.add_argument("--input", type=Path, help="本控制表或已有分工表（.xlsx）")
    p.add_argument("--requirements", type=Path, help="原九列总账，保留已有人工记录")
    p.add_argument("--template", type=Path, help="新建使用的清洁版，默认使用技能内置底版")
    p.add_argument("--output", "--out", type=Path, help="不存在的新 .xlsx，省略时只读检查")
    p.add_argument("--examples", action="store_true", help="新建保留可选分工示例，仅用于空项目")
    p.add_argument("--full", action="store_true", help="额外输出逐行资料，仅限项目内使用")
    p.set_defaults(handler=_run)
