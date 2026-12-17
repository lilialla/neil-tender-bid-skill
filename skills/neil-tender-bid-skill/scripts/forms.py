"""Fill independently reviewed DOCX forms; take a clean text/table slice of an authorized precedent."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from decimal import Decimal
import zipfile

import chapters
import intake
import sources
import storage
from review import UNITS, money, normalized, number

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
SLOT = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")


MAX_DOCX_BYTES = 64 * 1024**2
MAX_XML_BYTES = 32 * 1024**2
DENIED = {W + key for key in (
    "ins", "del", "moveFrom", "moveTo", "sdt", "object", "pict", "drawing", "altChunk",
    "commentRangeStart", "commentRangeEnd", "commentReference", "footnoteReference", "endnoteReference",
    "vanish", "webHidden", "delText", "delInstrText", "subDoc", "control")}
FIELD_TAGS = {W + key for key in ("fldSimple", "fldChar", "instrText")}


def _clean_part(name, data):
    """Whole-document copies retain package parts. Inspect them before any editing."""
    from lxml import etree
    root = etree.fromstring(data, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    if name.endswith(".rels") and any((rel.get("TargetMode") or "").lower() == "external" for rel in root):
        raise ValueError("文档含外部引用，请先用原生工具核实")
    if name != "word/document.xml" and "{{" in "".join(root.itertext()):
        raise ValueError("正文以外含占位，请先核对")
    if name == "word/settings.xml" and any(n.tag in (W+"documentProtection", W+"trackRevisions", W+"writeProtection")
                                           for n in root):
        raise ValueError("原件有保护或开启修订，须使用原生工具")
    page_part = name.startswith(("word/header", "word/footer"))
    if not page_part and name != "word/document.xml":
        return
    for n in root.iter():
        if n.tag in DENIED or str(n.tag).endswith("Change"):
            raise ValueError("原件含修订、批注、图像、控件或隐藏文字，请使用原生工具")
        if n.tag in FIELD_TAGS:
            code = n.get(W+"instr") if n.tag == W+"fldSimple" else n.text
            if not page_part or (n.tag != W+"fldChar" and not re.fullmatch(
                    r"\s*(?:PAGE|NUMPAGES|SECTIONPAGES)(?:\s+\\\*\s+(?:MERGEFORMAT|Arabic))?\s*", code or "", re.I)):
                raise ValueError("文档含复杂域，请使用原生工具")


def _load(path, *, clean=False, expected=None):
    """Check a bounded snapshot, then parse those exact bytes. Never open a live original for edits."""
    from docx import Document
    path = storage.local_path(path)
    if not path.is_file() or path.stat().st_size > MAX_DOCX_BYTES:
        raise ValueError("请提供可读的DOCX，过大文档请先用原生工具选定授权章节")
    if intake.document_suffix(path) != ".docx":
        raise ValueError("请提供可读取的DOCX")
    with path.open("rb") as stream:
        raw = stream.read(MAX_DOCX_BYTES + 1)
    if len(raw) > MAX_DOCX_BYTES:
        raise ValueError("DOCX超过读取限制")
    stamp = sha256(raw).hexdigest()
    if expected is not None and stamp != expected:
        raise ValueError("原件或模板指纹不符，请先核对版本")
    try:
        with intake._bounded_zip(BytesIO(raw)) as package:
            parts = package.infolist()
            names = {intake._member_name(p).casefold() for p in parts}
            if len(names) != len(parts) or not {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}.issubset(
                    package.namelist()):
                raise ValueError("DOCX组件缺失或重复")
            if (sum(p.file_size for p in parts) > 2 * MAX_DOCX_BYTES or
                    sum(p.file_size for p in parts if p.filename.lower().endswith((".xml", ".rels"))) > MAX_XML_BYTES or
                    any(p.file_size > intake.MAX_RATIO * max(1, p.compress_size) or
                        p.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for p in parts)):
                raise ValueError("文档展开过大或压缩方式异常，请先用原生工具提取")
            for p in parts:
                name = p.filename.casefold()
                if "_xmlsignatures/" in name or "vbaproject" in name:
                    raise ValueError("签名文件或宏文档不能作为可编辑原表")
                if clean and name.startswith(("word/comments", "word/embeddings/", "word/media/", "word/activex/")):
                    raise ValueError("文档含嵌入资料、图片或批注，须先核对清洁底稿")
                if not name.endswith((".xml", ".rels")):
                    if clean:
                        package.read(p)  # Check CRC before carrying non-XML parts into a new document.
                    continue
                data = package.read(p)
                flags = data.replace(b"\0", b"").lower()
                if b"<!doctype" in flags or b"<!entity" in flags:
                    raise ValueError("文档包含XML实体或外部定义，须先用原生工具核对")
                if name == "[content_types].xml" and any(k in flags for k in (b"digital-signature", b"macroenabled", b"vbaproject")):
                    raise ValueError("签名文件或宏文档不能作为可编辑原表")
                if clean:
                    _clean_part(name, data)
        doc = Document(BytesIO(raw))
        if doc.element.body is None:
            raise ValueError("Word原件缺少有效正文")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("DOCX损坏或无法解析，请用原生工具检查原件") from exc
    return doc, raw, stamp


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
        if re.search(r"(?:^|_)(?:signature|seal|stamp)$", k):
            raise ValueError("签字、用印须另行办理，不能自动填入：" + prefix + k)
        if type(v) not in (str, int, float) or any(x in str(v) for x in ("{{", "}}", "\n", "\r", "\t")):
            raise ValueError("填充值须为独立单行文字或数字：" + prefix + k)
        return str(v)
    for n in e.iter(W + "t"):
        if n.text and "{{" in n.text:
            n.text = SLOT.sub(lookup, n.text)
            n.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _save_doc(doc, path, original=None):
    from docx import Document
    if not path or path.suffix.lower() != ".docx":
        raise ValueError("请指定新的 .docx 路径")
    buf = BytesIO()
    if original is None:
        doc.save(buf)
    else:
        # Preserve all other parts byte for byte, including headers, footers and numbering.
        with zipfile.ZipFile(BytesIO(original)) as src, zipfile.ZipFile(buf, "w") as dst:
            for info in src.infolist():
                data = doc.part.blob if info.filename == "word/document.xml" else src.read(info)
                dst.writestr(deepcopy(info), data)
    readback = Document(BytesIO(buf.getvalue()))
    if readback.element.body.xml != doc.element.body.xml:
        raise ValueError("回读核对未通过")
    storage.write(path, buf.getvalue())
    return {"path": str(path.resolve()), "sha256": sources.sha256(path),
            "stage": "工作稿，版面、事实、签署与外用待核"}


def _pending(fact):
    if not isinstance(fact, dict):
        raise ValueError("统一事实格式错误")
    missing = {"", "待核", "待补", "待确认", "-", "/"}
    if normalized(fact.get("source") or "") in missing:
        return True
    if fact.get("kind") == "commitment":
        approval = fact.get("approval")
        if not isinstance(approval, dict) or normalized(approval.get("by") or "") in missing:
            return True
    return bool(chapters._value_gap(fact))


def fill(template, form, data, shared, out=None):
    doc, raw, _ = _load(template, clean=True, expected=form["sha256"])
    if not isinstance(shared, dict) or any(not isinstance(f, dict) for f in shared.values()):
        raise ValueError("统一事实应为逐项登记的对象")
    if (not isinstance(data, dict) or set(data) - {"values", "rows"}
            or not isinstance(data.get("values", {}), dict) or not isinstance(data.get("rows", {}), dict)):
        raise ValueError("values 和 rows 须为对象")
    values = data.get("values", {}).copy()
    body = doc.element.body
    gaps, used, repeated, seen_rows = set(), set(), set(), set()
    sentinels = set(SLOT.findall(_text(body)))
    if sum(len(SLOT.findall(n.text or "")) for n in body.iter(W + "t")) != len(SLOT.findall(_text(body))):
        raise ValueError("占位跨文字片段，应重新核对模板")
    fields = set(form["fields"])
    for key in sorted(fields & shared.keys()):
        fact = shared[key]
        unit = "元" if key == "net_price" else UNITS.get(key)
        if (unit and fact.get("unit") != unit) or (key == "tax_rate" and fact.get("unit") not in (None, "", "%", "％")):
            raise ValueError("统一事实单位错误：" + key)
        if _pending(fact):
            if key in values:
                raise ValueError("不能用手填数据绕过未确认的共同事实：" + key)
            continue
        if key in values and str(values[key]) != str(fact["value"]):
            raise ValueError("与统一事实不一致：" + key)
        values[key] = fact["value"]
        used.add(key)
    notes = _check_values(values, shared)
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
        if k in ("services", "volume"):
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
        result.update(_save_doc(doc, out, raw))
    return result


def _amount(v):
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", str(v)):
        raise ValueError("金额只能填本币数值，不能填小时费率或混入单位")
    return money(number(str(v).replace(",", "")))


def _yuan_words(amount):
    """Canonical Chinese financial digits for ordinary yuan amounts, through 万亿."""
    digits = "零壹贰叁肆伍陆柒捌玖"
    whole, cents = divmod(int(amount * 100), 100)
    words, skipped = "", False
    for power, scale in ((12, "万亿"), (8, "亿"), (4, "万"), (0, "")):
        group, whole = divmod(whole, 10 ** power)
        if not group:
            skipped = True
            continue
        if words and (skipped or group < 1000):
            words += "零"
        skipped = False
        part = ""
        for digit, place in zip(f"{group:04}", ("仟", "佰", "拾", "")):
            if digit != "0":
                part += digits[int(digit)] + place
            elif part and not part.endswith("零"):
                part += "零"
        words += part.rstrip("零") + scale
    jiao, fen = divmod(cents, 10)
    return ((words or "零") + "元" + (digits[jiao] + "角" if jiao else "零" if fen else "")
            + (digits[fen] + "分" if fen else "整"))


def _check_values(values, shared):
    """Reject clear contradictions. Flag wording or conventions the check cannot establish."""
    notes = []
    provided = {k: v for k, v in values.items() if v is not None and str(v).strip()}
    if ("lead_firm" in provided and "member_firm" in provided and
            normalized(values["lead_firm"]) == normalized(values["member_firm"])):
        raise ValueError("联合体牵头方和成员方重复")
    if "expiry_days" in provided and not re.fullmatch(r"[1-9][0-9]*", str(provided["expiry_days"])):
        raise ValueError("报价有效期须以日为单位填写正整数")
    total = _amount(provided["total"]) if "total" in provided else None
    net = _amount(provided["net_price"]) if "net_price" in provided else None
    if total == 0:
        notes.append("总价为零，须核实采购条件及批准依据")
    if net is not None and total is not None and net > total:
        raise ValueError("不含税价高于含税总价")
    currency = normalized(provided.get("currency", ""))
    if re.search(r"万|千|百|亿|/|每", currency):
        raise ValueError("币种栏不能填金额倍数或费率")
    yuan = {"人民币", "cny", "rmb", "¥"}
    confirmed = normalized(shared.get("total", {}).get("currency", ""))
    if currency and confirmed and currency != confirmed and not {currency, confirmed} <= yuan:
        raise ValueError("币种与统一报价不符")
    if "price_words" in provided and total is not None:
        words = normalized(provided["price_words"]).removeprefix("人民币").translate(
            str.maketrans("圓圆貳陸萬億正", "元元贰陆万亿整"))
        if (currency and currency not in yuan) or total >= 10**16 or not re.fullmatch(
                r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]+元[零壹贰叁肆伍陆柒捌玖角分整]*", words):
            notes.append("大写金额或币种超出自动比对范围，须对照小写逐字核实")
        else:
            expected = _yuan_words(total)
            if words not in (expected, expected.replace("角整", "角"), expected.replace("元零", "元")):
                if words.replace("零", "").rstrip("整") == expected.replace("零", "").rstrip("整"):
                    notes.append("大写金额的零位或尾字写法需要复核")
                else:
                    raise ValueError("含税总价与大写金额不符，请核对元、角、分及数量级")
    if "tax_rate" in provided:
        match = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{1,6})?)%", normalized(provided["tax_rate"]))
        if not match:
            notes.append("税率未写成明确百分数，须核实税率及价税口径")
        else:
            rate = Decimal(match[1]) / 100
            if rate > 1:
                raise ValueError("税率超过100%，请核实百分数")
            if net is not None and total is not None and money(total / (1 + rate)) != net:
                raise ValueError("按所填税率折算的不含税价与报价不符")
    return notes


def _check_shares(rows, values, shared):
    amounts = []
    if len(rows) < 2:
        raise ValueError("联合体分摊应包含每一方，不应少于两行")
    firms = [normalized(row["firm"]) for row in rows if isinstance(row, dict) and row.get("firm")]
    if len(set(firms)) != len(firms):
        raise ValueError("分摊行的机构重复，请按机构合并后核对")
    expected = {normalized(values[k]) for k in ("lead_firm", "member_firm") if values.get(k)}
    if len(firms) == len(rows) and (not expected.issubset(firms) or (len(expected) == 2 and set(firms) != expected)):
        raise ValueError("分摊主体与联合体机构不符")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("分摊行格式错误")
        if row.get("amount") not in (None, ""):
            amounts.append(_amount(row["amount"]))
    total = values.get("total")
    if total not in (None, "") and len(amounts) == len(rows) and sum(amounts) != _amount(total):
        raise ValueError("分摊合计与含税总价不符")
    for who, key in (("lead_firm", "share_lead"), ("member_firm", "share_member")):
        if key not in shared or not values.get(who):
            continue
        for row in rows:
            if normalized(row.get("firm")) == normalized(values[who]) and row.get("amount") not in (None, ""):
                if shared[key].get("unit") != UNITS[key]:
                    raise ValueError("分摊金额单位错误：" + key)
                if _pending(shared[key]) or _amount(shared[key]["value"]) != _amount(row["amount"]):
                    raise ValueError("该机构的分摊金额未确认或与控制表冲突：" + key)


def _check_services(rows):
    notes = []
    unit = r"(小时|工时|人时|人天|分钟|天|日|次|份|场|件|项|人次|篇|宗|套)"
    quantity = r"([0-9]+(?:\.[0-9]+)?)" + unit
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("服务承诺明细应逐行填写")
        label = f"服务量第{i}行"
        floor, promise, rate = (normalized(row[k]) if row.get(k) is not None else ""
                                for k in ("minimum", "promise", "unit_price"))
        lower, offered = (re.fullmatch(quantity, value) for value in (floor, promise))
        if lower and offered and lower[2] == offered[2]:
            if number(lower[1]) > number(offered[1]):
                raise ValueError(label + "承诺数量低于年度下限")
            if number(lower[1]) < number(offered[1]):
                notes.append(label + "承诺超出采购下限，请核对额外工作量、赠送范围和批准依据")
        elif (floor and promise) or (promise and not offered):
            notes.append(label + "须核对数量、上下限及计量口径")
        if rate and rate not in ("免费", "不另收费", "不适用"):
            quote = r"(?:人民币)?[0-9]+(?:\.[0-9]{1,2})?元"
            if not re.fullmatch(rf"(?:{quote}/{unit}|每{unit}{quote})", rate):
                notes.append(label + "超量单价的金额或计费单位无法核实，请与原表比对")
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


def _quote_column(heading):
    """Map only explicit quote columns. Other headings remain for manual review."""
    key = re.sub(r"(?:\((?:人民币)?元\)|/元|\(小写\))$", "", heading)
    if re.fullmatch(r"(?:人民币)?(?:含税)?(?:固定)?(?:总价|总报价|报价总额|投标总价|响应总价)", key):
        return "total"
    if re.fullmatch(r"(?:不含税|未税)(?:总价|价|金额)", key):
        return "net_price"
    if re.fullmatch(r"(?:含税)?(?:总价|金额|报价)?(?:大写|\(大写\))|大写金额", key):
        return "price_words"
    if key in ("税率", "增值税率", "增值税税率"):
        return "tax_rate"
    if key == "币种":
        return "currency"
    return None


def _blank_rows(table, data):
    """Populate only an explicit two-row, unmerged table. Never replace existing answers."""
    if not isinstance(data, dict) or set(data) != {"header", "rows"} or len(table.rows) != 2:
        raise ValueError("原表直填只接受一行表头和一行空白样行，提供 header 和 rows")
    unsupported = DENIED | FIELD_TAGS | {W + key for key in (
        "gridSpan", "vMerge", "hMerge", "tbl", "gridBefore", "gridAfter", "bookmarkStart", "bookmarkEnd",
        "hyperlink", "sym", "br", "cr", "tab", "numPr", "trHeightChange", "sectPr")}
    if any(e.tag in unsupported or str(e.tag).endswith("Change") or any(a.startswith(R) for a in e.attrib)
           for e in table._tbl.iterdescendants()):
        raise ValueError("复合表请按原生Word流程处理")
    fields, rows = data["header"], data["rows"]
    if (not isinstance(fields, list) or not fields or not all(type(k) is str and k.strip() for k in fields)
            or fields != [cell.text.strip() for cell in table.rows[0].cells]
            or len(fields) != len(set(map(normalized, fields))) or not isinstance(rows, list) or not rows):
        raise ValueError("确认表头和列序完全匹配，并逐行提供同列数的数据")
    row = table.rows[1]
    if (len(row.cells) != len(fields) or _text(row._tr).strip() or
            any(c.text.strip() or len(c.paragraphs) != 1 for c in row.cells)):
        raise ValueError("样行非空、含多段或自动编号，不直接覆盖")
    gaps, notes = [], []
    for i, values in enumerate(rows, 1):
        quote = {}
        if not isinstance(values, list) or len(values) != len(fields):
            raise ValueError("原表行列数不符")
        row._tr.addprevious(deepcopy(row._tr))
        cells = table.rows[i].cells
        for key, val, cell in zip(fields, values, cells):
            if val is None or not str(val).strip():
                gaps.append(f"第{i}项 {key}")
                continue
            if type(val) not in (int, float, str) or any(x in str(val) for x in ("{{", "}}", "\n", "\r", "\t")):
                raise ValueError("样行只能填已确认的单行文字或数值")
            heading = normalized(key)
            if re.search(r"签字|签名|签章|盖章|印章|公章|用印|签署人签|signature|seal|stamp", heading):
                raise ValueError("原表签字、签章栏必须留空，另行按授权办理")
            column = _quote_column(heading)
            if column:
                if column in quote:
                    raise ValueError("存在多个同类报价列，需按原表核清各列口径")
                quote[column] = val
            elif re.fullmatch(r"(?:含税)?(?:金额|合计|报价|分摊金额)(?:\((?:人民币)?元\)|/元)", heading):
                _amount(val)
            para = cell.paragraphs[0]
            run = para.runs[0] if para.runs else para.add_run()
            run.text = str(val)
        notes.extend(f"第{i}项 {issue}" for issue in _check_values(quote, {}))
    row._tr.getparent().remove(row._tr)
    return gaps, notes


def _slice(original, selected):
    """Copy only the named blocks, with their applicable styles and basic page settings."""
    from docx import Document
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
    unsupported = DENIED | FIELD_TAGS | {W+"sectPr"}
    for block in selected:
        for item in block.iter():
            if (item.tag in unsupported or any(a.startswith(R) for a in item.attrib)
                    or str(item.tag).endswith("Change")):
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
    return dest


def precedent(args):
    src = args.source
    if args.keep_context and not args.data:
        raise ValueError("--keep-context 仅用于指定空表并用 --data 填写整份原件工作副本")
    export = args.table is not None or args.blocks is not None
    if export and not args.expect:
        raise ValueError("请先只读查找并用 --expect 指定已选原件的sha256")
    original, raw, stamp = _load(src, clean=args.keep_context, expected=args.expect)
    blocks = [b for b in original.element.body if b.tag in (W + "p", W + "tbl")]
    locations = {b: i for i, b in enumerate(blocks, 1)}
    if not export:
        if args.out or args.data:
            raise ValueError("导出旧稿须明确 --table 或 --blocks")
        return {"status": "ok", "sha256": stamp, "blocks": len(blocks),
                "notice": "默认只取选段。完整保留原件并填表须加 --keep-context 和 --data。",
                "tables": [{"table": i, "block": locations[table._tbl], "rows": len(table.rows),
                            "head": _text(table.rows[0]._tr)[:80] if table.rows else ""}
                           for i, table in enumerate(original.tables, 1)],
                "hits": [{"block": i, "text": _text(b)[:130]} for i, b in enumerate(blocks, 1)
                         if args.find and args.find in _text(b)]}
    if args.table is not None:
        if not 1 <= args.table <= len(original.tables):
            raise ValueError("表号超出范围")
        selected = [original.tables[args.table - 1]._tbl]
        a = b = locations[selected[0]]
    else:
        a, b = (int(x) for x in args.blocks.split("-"))
        if not 1 <= a <= b <= len(blocks):
            raise ValueError("正文块范围不正确")
        selected = blocks[a-1:b]
        body = list(original.element.body)
        if not args.keep_context and body[body.index(selected[0]):body.index(selected[-1])+1] != selected:
            raise ValueError("选段含控件或其他未编号内容，请用原生工具提取")
    tables = [i for i, t in enumerate(original.tables, 1) if a <= locations[t._tbl] <= b]
    if args.data and len(tables) != 1:
        raise ValueError("填表范围内须恰有一张正文表，请用 --table 或调整 --blocks")
    if args.keep_context:
        scope = "whole_document"
        dest = original
        notice = "完整原件工作副本，仅填写选定表格。原文、页眉页脚和原有属性均保留，复核旧内容、分页与签章后再使用。"
    else:
        scope = "table_only" if args.table is not None else "block_range"
        dest = _slice(original, selected)
        notice = (("仅提取指定表格" if args.table is not None else "仅提取指定正文块") +
                  "，不含范围外的标题、说明、签章栏及页眉页脚，不能作为完整响应文件。整份填表请加 --keep-context。")
    gaps, notes = [], []
    if args.data:
        table = dest.tables[tables[0] - 1 if args.keep_context else 0]
        gaps, notes = _blank_rows(table, sources.read_json(args.data))
    if "{{" in _text(dest.element.body):
        gaps.append("正文仍有未填占位，请逐一核对")
    if sources.sha256(src) != stamp:
        raise ValueError("选取期间原件变化")
    return {"status": "partial" if gaps or notes or (args.data and not args.keep_context) else "ok",
            "issues": notes,
            "scope": scope, "source_blocks": len(blocks), "selected_blocks": [a, b], "selected_tables": tables,
            "gaps": gaps, "source_sha256": stamp, "table": args.table, "blocks": args.blocks,
            "notice": notice, **_save_doc(dest, args.out, raw if args.keep_context else None)}


def run(args):
    if args.source:
        if args.library or args.id or args.checklist or args.chapter:
            raise ValueError("取原表与填表请分开办理")
        return precedent(args)
    if args.keep_context or args.table is not None or args.blocks is not None or args.find or args.expect:
        raise ValueError("原表定位和提取参数须与 --source 合用")
    if args.chapter and not args.checklist:
        raise ValueError("--chapter 需要指定 --checklist")
    root, items = _library(args.library)
    if not args.id:
        if args.data or args.out or args.checklist:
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
        checklist = storage.local_path(args.checklist)
        stamp = sources.sha256(checklist)
        value = sources.read_json(checklist)
        work = value.get("work", {})
        tasks = work.get("control", {}).get("tasks", {})
        known = set(chapters._chapter_index(value)) | set(work.get("units", {})) | set(tasks) | set(tasks.values())
        if args.chapter and args.chapter not in known:
            raise ValueError("未找到指定章节或分项，请先核对 --chapter")
        changed = desk.drift(checklist.parent, work)
        selected = {args.chapter, tasks.get(args.chapter, args.chapter)}
        if any(x["id"] in desk.UPSTREAM or {x["id"], tasks.get(x["id"], x["id"])} & selected for x in changed):
            raise ValueError("表或所选分项存在版本差异，请先运行 resume 确认")
        if changed and not args.chapter:
            raise ValueError("有分项发生变化，请核对后用 --chapter 指定独立分项")
        if stamp != sources.sha256(checklist):
            raise ValueError("核对期间章节清单已变化，请重新读取")
        shared = value.get("shared", {})
    return fill(root / item["file"], item, payload, shared, args.out)


def register(sub):
    parser = sub.add_parser("word", help="查询、按原表及重复行填Word工作稿，或从获准旧稿提取指定原表")
    for key in ("library", "data", "checklist", "source", "out"):
        parser.add_argument("--" + key, type=Path)
    for key in ("id", "expect", "find", "chapter"):
        parser.add_argument("--" + key)
    parser.add_argument("--keep-context", action="store_true", help="在完整清洁原件的副本中仅填写选定空表，须同时指定 --data")
    position = parser.add_mutually_exclusive_group()
    position.add_argument("--table", type=int, help="从1起算的正文表号")
    position.add_argument("--blocks", help="从1起算的正文块，如 3-6")
    parser.set_defaults(handler=run)
