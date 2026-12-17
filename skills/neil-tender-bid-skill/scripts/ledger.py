"""Read numbered source lines and compile one explicitly reviewed candidate ledger."""
from contextlib import nullcontext
import csv
from pathlib import Path
import re

import sources
import storage


def register(sub):
    p = sub.add_parser("ledger", help="按页行读原文，按拆标判断预览或首次写入九列总账和覆盖")
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--source", help="只看指定登记文件名")
    p.add_argument("--page", type=int, action="append", help="只看指定文件的第几页，可重复。Word 逻辑单元为 1")
    p.add_argument("--input", type=Path, help="分段和要求判断 JSON，不指定则只读原文")
    p.add_argument("--apply", action="store_true", help="仅对空账写入本次预览")
    p.add_argument("--expected-digest", help="本次预览的 digest，写入时必填")
    p.set_defaults(handler=run)


def _fields(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ValueError("此处须为 JSON 对象")
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing:
        raise ValueError("缺少字段：" + "、".join(sorted(missing)))
    if extra:
        raise ValueError("不接受字段：" + "、".join(sorted(extra)))


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 须为非空文字")
    return value


def _unique(values, field):
    if not isinstance(values, list) or any(not isinstance(s, str) or not s.strip() for s in values) or (
            len(values) != len(set(values))):
        raise ValueError(f"{field} 须为不重复的文字数组")
    return values


def _base(project):
    return sources.text_sha256("\n".join([str(project)] + [
        sources.sha256(storage.private_path(project / f)) for f in ("sources.json", "requirements.csv")]))


def _protected(project, records, rows):
    if any((project / f).exists() or (project / f).is_symlink() for f in ("freeze.json", "frozen")):
        return "已有冻结记录或快照目录，保留原版本"
    if rows or any(p.get("coverage") or p.get("read_basis") or p.get("read_status") == "verified"
                   or p.get("blank_verified") or p.get("reviewed_digest")
                   for r in records for p in r["pages"]):
        return "已有要求、读取依据或覆盖，请接续原账，不重复导入"
    return ""


def _view(args, inventory, rows, base, protected):
    report = sources.check_project(args.project, inventory=inventory, rows=rows)
    if args.page and (not args.source or len(set(args.page)) != len(args.page)):
        raise ValueError("--page 须同时指定 --source 且页码不重复")
    result = []
    for record in inventory["sources"]:
        if args.source is not None and args.source != record["name"]:
            continue
        info = {k: record[k] for k in ("name", "path", "role", "required", "version", "health",
                                       "error", "exclusion_basis", "locator") if k in record}
        info["pages"] = []
        for page in record["pages"]:
            if args.page and page["number"] not in args.page:
                continue
            lines = sources.page_working_text(page).splitlines()
            info["pages"].append({"page": page["number"], "method": page["method"],
                                  "text_source": page.get("working_text_source", "native"),
                                  "read_status": page["read_status"], "read_basis": page["read_basis"],
                                  "lines": dict(enumerate(lines, 1)), "coverage": page["coverage"]})
        if args.page and len(info["pages"]) != len(args.page):
            raise ValueError("指定页码不在来源中")
        result.append(info)
    if not result:
        raise ValueError("未找到登记来源，请使用准确文件名")
    if _base(args.project) != base:
        raise ValueError("读取期间工作账已变，请重读")
    blocked = [f for f in report["findings"] if f["gate"] == "G1" and f["result"] == "阻断"]
    return {"status": "partial" if blocked else "ok", "mode": "read", "base_digest": base,
            "protected": protected, "freeze_status": report["freeze_status"], "source_issues": blocked,
            "scope": inventory["scope"], "cross_checks": inventory["cross_checks"], "sources": result,
            "note": "行号含空行。按完整语义块回看原件后再填判断，来源异常时先核版本。"}


def _decisions(plan, inventory, records):
    if "scope" in plan:
        scope = plan["scope"]
        _fields(scope, ("status", "basis", "missing"))
        _unique(scope["missing"], "missing")
        _text(scope["basis"], "控制范围依据")
        if scope["status"] not in ("confirmed", "needs_review") or (
                scope["status"] == "confirmed" and scope["missing"]):
            raise ValueError("控制范围状态无效或仍列有缺件")
        old = inventory["scope"]
        if old != scope and old != {"status": "needs_review", "basis": "", "missing": []}:
            raise ValueError("已有不同的控制范围记录，请接续原账")
        inventory["scope"] = scope
    checks = plan.get("cross_checks", {})
    _fields(checks, (), ("references", "scoring", "forms"))
    for key, check in checks.items():
        _fields(check, ("status", "basis"))
        _text(check["basis"], key)
        if check["status"] not in ("通过", "待核", "不适用"):
            raise ValueError(f"{key} 反查状态无效")
        old = inventory["cross_checks"][key]
        if old != check and old != {"status": "待核", "basis": ""}:
            raise ValueError(f"{key} 已有不同的反查记录")
        inventory["cross_checks"][key] = check
    versions = plan.get("versions", {})
    _fields(versions, (), records)
    for name, version in versions.items():
        if records[name]["version"] not in ("待核对原文版本", version):
            raise ValueError(f"{name} 已登记其他版本")
        records[name]["version"] = _text(version, name)


def _block(block, lines, first, name, number, citations):
    _fields(block, ("lines",), ("ids", "role", "location", "anchor", "status", "checks", "note"))
    span = block["lines"]
    if (not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
            or span[0] != first or not first <= span[1] <= len(lines)):
        raise ValueError(f"行段须按原文连续且不重叠，本段应从第 {first} 行开始，末行不超过 {len(lines)}")
    end = span[1]
    ids = _unique(block.get("ids", []), "ids")
    checks = _unique(block.get("checks", []), "checks")
    if not set(checks) <= {"structure", "meaning", "risk"}:
        raise ValueError("checks 仅登记实际完成的 structure、meaning、risk")
    status = block.get("status", "requirements_found" if ids else "needs_review")
    note = block.get("note", "")
    if status not in ("requirements_found", "no_requirement", "needs_review", "unreadable") or (
            (status == "requirements_found") != bool(ids)) or not isinstance(note, str):
        raise ValueError("分段处置结果、要求编号或说明冲突")
    if ids:
        role = block.get("role")
        location = _text(block.get("location"), "段落位置")
        if role not in ("主", "补", "修", "冲突") or "｜" in location or location.splitlines() != [location]:
            raise ValueError("须写明来源关系及单行段落位置")
        quote = "\n".join(lines[first - 1:end])
        if _text(block.get("anchor"), "定位短语") not in quote:
            raise ValueError(f"定位短语与第 {first}—{end} 行原文不符")
        for rid in ids:
            citations.setdefault(rid, []).append((role, name, number, first, end, len(lines), location, quote))
    else:
        _text(note, "未关联要求的行段须有理由或待核事项")
        if block.keys() & {"role", "location", "anchor"}:
            raise ValueError("未关联要求的行段不能带有引用字段")
    return {"start_line": first, "end_line": end, "status": status, "checks": checks,
            "requirement_ids": ids, "note": note}


def _page(item, record, page, citations):
    name, number = record["name"], page["number"]
    raw = sources.page_working_text(page)
    lines = raw.splitlines()
    status = item.get("read_status", page["read_status"])
    basis = item.get("read_basis", "")
    if status not in ("verified", "needs_review", "unreadable") or not isinstance(basis, str):
        raise ValueError("原页阅读状态或依据无效")
    if status == "verified":
        _text(basis, "原页阅读依据")
        if not raw.strip() and item.get("blank_verified") is not True:
            raise ValueError("无文字页须保留待核，已实核空白时明示 blank_verified")
        if page.get("working_text_source") == "ocr":
            page["reviewed_digest"] = sources.expected_review_digest(record, page)
    if "blank_verified" in item:
        if item["blank_verified"] is not True or status != "verified" or raw.strip():
            raise ValueError("只有回看原件且确无文字的页才可明确登记空白")
        page["blank_verified"] = True
    if not isinstance(item["blocks"], list):
        raise ValueError("blocks 须为数组")
    first = 1
    coverage = []
    for block in item["blocks"]:
        part = _block(block, lines, first, name, number, citations)
        if status == "unreadable" and part["status"] in ("requirements_found", "no_requirement"):
            raise ValueError("不可读页不能提取要求或判定无要求")
        if status == "verified" and part["status"] == "unreadable":
            raise ValueError("含不可读行段的页面须保留待核")
        coverage.append(part)
        first = part["end_line"] + 1
    if first <= len(lines):
        raise ValueError(f"漏行，须处置第 {first}—{len(lines)} 行")
    page.update(read_status=status, read_basis=basis, coverage=coverage)


def _row(item, citations):
    _fields(item, ("id", "requirement", "consequence", "condition", "proof", "clarification", "status"))
    rid = _text(item["id"], "要求编号")
    refs = citations.get(rid)
    if not refs:
        raise ValueError(f"{rid} 未关联任何来源段落")
    if item["status"] == "待澄清" or any(part[0] == "冲突" for part in refs):
        _text(item["clarification"], f"{rid} 冲突或待澄清事项")
    locations, quotes = [], []
    for role, name, page, first, end, count, location, quote in refs:
        marker = f"第{first}行" if first == end else f"第{first}—{end}行"
        if name.lower().endswith(".docx"):
            tags = re.findall(r"^\[([^\]\n]+ P\d+)\]", quote, re.MULTILINE)
            if not tags:
                raise ValueError("Word 工作文字仅有图片或修订提示，须回看原件")
            paragraphs = tags[0] if len(tags) == 1 else f"{tags[0]} 至 {tags[-1]}"
            marker = f"Word逻辑单元 {marker}，{paragraphs}"
        detail = f"{location}（{marker}）"
        if (locations and locations[-1][:2] == [role, name] and locations[-1][3] + 1 == page
                and locations[-1][4] and first == 1):
            loc = locations[-1]
            loc[3:5] = page, end == count
            loc[5].append(detail)
            quotes[-1] += "\n" + quote
        else:
            locations.append([role, name, page, page, end == count, [detail]])
            quotes.append(quote)
    rendered = []
    for role, name, start, end, _, details in locations:
        pages = str(start) if start == end else f"{start}—{end}"
        detail = details[0] if start == end else "、".join(
            f"第{n}页{d}" for n, d in enumerate(details, start))
        rendered.append(f"{role}｜{name}｜{pages}｜{detail}")
    positions = "\n".join(rendered)
    sources.parse_locations(positions)
    return dict(zip(sources.COLUMNS, [rid, positions, "\n---\n".join(quotes), item["requirement"],
                item["consequence"], item["condition"], item["proof"], item["clarification"], item["status"]]))


def _compile(plan, inventory):
    records = {r["name"]: r for r in inventory["sources"] if r["required"] is True and r["role"] == "procurement"}
    _decisions(plan, inventory, records)
    pages = {}
    for item in plan["pages"]:
        _fields(item, ("source", "page", "blocks"), ("read_status", "read_basis", "blank_verified"))
        name, number = _text(item["source"], "来源文件名"), item["page"]
        if (name not in records or type(number) is not int or not 1 <= number <= len(records[name]["pages"])
                or (name, number) in pages):
            raise ValueError(f"{name} 第 {number} 页重复、越界或不属当前采购来源")
        pages[name, number] = item
    citations = {}
    for name, record in records.items():
        for page in record["pages"]:
            n = page["number"]
            if (name, n) not in pages:
                raise ValueError(f"漏页：{name} 第 {n} 页，未核范围须单列待核")
            try:
                _page(pages[name, n], record, page, citations)
            except ValueError as error:
                raise ValueError(f"{name} 第 {n} 页：{error}") from error
    rows = [_row(item, citations) for item in plan["requirements"]]
    indexed = sources.validate_requirements(rows)
    seen = {}
    for rid, row in indexed.items():
        entry = tuple(row[k] for k in sources.COLUMNS[1:])
        if entry in seen:
            raise ValueError(f"{rid} 和 {seen[entry]} 的来源和判断完全重复，请合并或区分独立要求")
        seen[entry] = rid
        if row["status"] == "已被补遗取代":
            target = re.findall(r"替代要求[：:]\s*([A-Za-z0-9_-]+)(?=$|[\s，,。；;、])",
                                row["ambiguity_or_clarification"])
            if len(target) != 1 or indexed.get(target[0], {}).get("status") != "已确认":
                raise ValueError(f"{rid} 须明确指向一项已确认的现行替代要求，未核清时请保留待复核")
    if citations.keys() - indexed.keys():
        raise ValueError("段落引用未知编号：" + ", ".join(sorted(citations.keys() - indexed.keys())))
    if any(len(v) > csv.field_size_limit() for row in rows for v in row.values()):
        raise ValueError("单个字段超出 CSV 回读限制，请按独立要求重新拆分")
    return rows


def _publish(project, inventory, rows, base, path, input_hash):
    src, dst = project / "sources.json", project / "requirements.csv"
    before, after = src.read_bytes(), storage.encode(inventory)
    wrote = False
    try:
        with storage.publish(dst, replace=True) as csv_out:
            with storage.publish(src, replace=True) as json_out:
                csv_out.write(sources.encode_requirements(rows))
                json_out.write(after)
                if _base(project) != base or sources.sha256(storage.private_path(path)) != input_hash or (
                        _protected(project, [], [])):
                    raise ValueError("工作账、冻结记录或拆标输入已变，请重读")
                for r in inventory["sources"]:
                    if r["required"] is True and r["role"] == "procurement":
                        if sources.sha256(storage.local_path(sources.source_path(project, r))) != r["sha256"]:
                            raise ValueError("写入前原件已变，请重读")
                        if "ocr" in r:
                            for key in ("input", "result"):
                                if sources.sha256(storage.local_path(r["ocr"][key + "_path"])) != r["ocr"][key + "_sha256"]:
                                    raise ValueError("写入前 OCR 文件已变，请重读")
            wrote = True
    except BaseException:
        if wrote:
            with storage.publish(src, replace=True) as revert:
                if storage.private_path(src).read_bytes() != after:
                    raise ValueError("两账写入间来源清单又被其他人修改，请核对当前两份文件")
                revert.write(before)
        raise


def _run(args, project):
    base = _base(project)
    inventory = sources.read_json(project / "sources.json")
    existing = sources.read_requirements(project / "requirements.csv")
    for record in inventory["sources"]:
        storage.local_path(sources.source_path(project, record))
        if "ocr" in record:
            for key in ("input_path", "result_path"):
                storage.local_path(record["ocr"][key])
    protected = _protected(project, inventory["sources"], existing)
    if args.apply != (args.expected_digest is not None) or (args.apply and not args.input):
        raise ValueError("写入须同时指定 --input --apply --expected-digest，并先核对预览")
    if not args.input:
        return _view(args, inventory, existing, base, protected)
    if args.source is not None or args.page:
        raise ValueError("仅在只读原文时可筛选来源和页码")
    if protected:
        raise ValueError(protected)
    path = storage.private_path(args.input)
    input_hash = sources.sha256(path)
    plan = sources.read_json(path)
    _fields(plan, ("base_digest", "pages", "requirements"), ("scope", "versions", "cross_checks"))
    if plan["base_digest"] != base:
        raise ValueError("原始工作账指纹不同，请重新读取来源和核对判断")
    if any(not isinstance(plan[k], list) or not plan[k] for k in ("pages", "requirements")):
        raise ValueError("pages 和 requirements 须为非空数组")
    rows = _compile(plan, inventory)
    report = sources.check_project(project, inventory=inventory, rows=rows)
    if _base(project) != base or sources.sha256(path) != input_hash:
        raise ValueError("预览期间工作账或输入已变，请重读")
    if "阻断" in report["gates"].values():
        return {"status": "failed", "applied": False, "findings": report["findings"]}
    digest = sources.text_sha256(base + input_hash + report["digest"])
    result = {"status": "partial" if report["findings"] else "ok", "applied": args.apply,
            "digest": digest, "gates": report["gates"], "findings": report["findings"],
            "requirements": rows, "scope": inventory["scope"], "cross_checks": inventory["cross_checks"],
            "versions": {r["name"]: r["version"] for r in inventory["sources"]},
            "pages": [{"source": r["name"], **{k: p[k] for k in ("number", "read_status", "read_basis",
                       "blank_verified", "coverage") if k in p}} for r in inventory["sources"] for p in r["pages"]],
            "note": "仅处理工作账，未冻结。写入后运行 check --full；已有团队表时再预览 bind。"}
    if args.apply:
        if args.expected_digest != digest:
            raise ValueError("与预览指纹不符，请核对本次输入并重新预览")
        _publish(project, inventory, rows, base, path, input_hash)
    return result


def run(args):
    try:
        project = storage.private_path(args.project)
        with storage.project_guard(project) if args.apply else nullcontext():
            return _run(args, project)
    except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError, csv.Error) as error:
        return {"status": "failed", "applied": False, "error": str(error)}
