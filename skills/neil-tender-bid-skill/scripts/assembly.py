"""Assemble existing PDFs and keep exact page provenance; never sign or submit."""
import hashlib
from copy import copy, deepcopy
import json
from pathlib import Path
import re

from sources import sha256, check_project, read_requirements
import storage


def assemble_pdf(parts, destination):
    """Parts are explicit path/hash/one-based page lists. Repeated pages are allowed."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PyPdfError
    from stamps import _pdf, _selected_page
    destination = storage.private_path(destination)
    if destination.exists():
        raise FileExistsError("输出已存在，不能覆盖原件或已有候选")
    if destination.suffix.lower() != ".pdf":
        raise ValueError("装配输出须为新的 PDF 文件")
    if not isinstance(parts, list) or not parts:
        raise ValueError("未指定装配来源")
    writer, mapping, opened, links = PdfWriter(), [], {}, []
    for part in parts:
        if not isinstance(part, dict) or not part.get("path"):
            raise ValueError("每项装配来源须列出原件、哈希和物理页列表")
        path = storage.local_path(part["path"])
        try:
            if path not in opened:
                opened[path] = _pdf(path)
            reader, info = opened[path]
            if info["sha256"] != part.get("sha256") or not info["eligible"]:
                raise ValueError("来源变化或含电子签名、特殊权限、交互表单，需保留原文件")
            pages = part.get("pages")
            if not isinstance(pages, list) or not pages or any(type(p) is not int or p < 1 or p > len(reader.pages) for p in pages):
                raise ValueError("必须提供有效且非空的逐页列表")
        except Exception as error:
            raise ValueError(f"无法装配{path.name}：{error}") from error
        for page in pages:
            source = reader.pages[page - 1]
            # Following a link during cloning can silently copy an unselected page.
            annots = source.get("/Annots")
            if annots:
                for ref in annots.get_object():
                    annotation = ref.get_object()
                    if (annotation.get("/Subtype") != "/Link" or annotation.get("/AP")
                            or annotation.get("/Contents") or annotation.get("/FS")):
                        raise ValueError("含批注或可见标记，先核对经授权展平的工作副本")
                links.append(len(mapping) + 1)
                source = copy(source)
                del source["/Annots"]
            try:
                writer.add_page(_selected_page(source), excluded_keys=(
                    "/Annots", "/AA", "/B", "/Metadata", "/PieceInfo", "/Thumb", "/AF", "/PresSteps"))
            except (PyPdfError, RuntimeError, AttributeError, IndexError, KeyError, TypeError) as exc:
                raise ValueError(f"无法可靠复制{path.name}第{page}页，请核对原页和展平的工作件") from exc
            mapping.append({"output_page": len(mapping) + 1, "source_path": str(path.resolve()),
                            "source_sha256": part["sha256"], "source_page": page})
    # A reference outside the normal page tree must not carry an unselected page with it.
    if sum(isinstance(obj, dict) and obj.get("/Type") == "/Page" for obj in writer._objects) != len(mapping):
        raise ValueError("页面资源中另含未选页面，请核对经授权展平的工作副本")
    with storage.publish(destination) as stream:
        try:
            writer.write(stream)
            stream.seek(0)
            if len(PdfReader(stream, strict=True).pages) != len(mapping):
                raise ValueError("装配回读页数与明示选页不一致")
        except PyPdfError as exc:
            raise ValueError("装配稿无法可靠写入或回读，未发布") from exc
        for path, (_, info) in opened.items():
            if sha256(storage.local_path(path)) != info["sha256"]:
                raise ValueError(f"装配期间来源变化：{path.name}")
    return {"path": str(destination.resolve()), "sha256": sha256(destination), "links_removed_pages": links,
            "page_map_sha256": hashlib.sha256(storage.encode(mapping)).hexdigest(),
            "page_count": len(mapping), "page_map": mapping,
            "state": "工作稿", "visual_review": "待核"}


def validate_page_map(item, base):
    """Check an existing candidate against its physical pages and every mapped source PDF."""
    from stamps import _confirmed_pdf, _pdf
    base = Path(base)
    rows = item.get("page_map")
    if not isinstance(rows, list) or not rows or len(rows) != item.get("page_count"):
        raise ValueError("页映射记录数量与候选页数不一致")
    if "page_map_sha256" in item and item["page_map_sha256"] != hashlib.sha256(storage.encode(rows)).hexdigest():
        raise ValueError("装配对应页记录已变，须按实际来源重核")
    output = storage.local_path(base / item["path"])
    _confirmed_pdf(output, item)
    versions, paths = {}, {}
    for number, row in enumerate(rows, 1):
        if (not isinstance(row, dict) or type(row.get("output_page")) is not int
                or row["output_page"] != number or type(row.get("source_page")) is not int
                or not isinstance(row.get("source_path"), str) or not row["source_path"].strip()):
            raise ValueError(f"第{number}页映射不完整或输出页序有误")
        if row["source_path"] not in paths:
            paths[row["source_path"]] = storage.local_path(base / row["source_path"])
        path = paths[row["source_path"]]
        if path == output:
            raise ValueError(f"第{number}页映射不能用候选自身代替上游证明")
        if path not in versions:
            versions[path] = _pdf(path)[1]
        info = versions[path]
        if (not info["eligible"] or row.get("source_sha256") != info["sha256"]
                or not 1 <= row["source_page"] <= info["page_count"]):
            raise ValueError(f"第{number}页来源已变、不可拆改或原页数不符：{path.name}")


def derive_stamp_parts(master, stamp_pages, output_directory, *, base=None):
    """Derive stamp and regular pages from exactly one unchanged master."""
    from stamps import _confirmed_pdf
    output_directory = storage.private_path(output_directory)
    if output_directory.exists():
        raise FileExistsError("派生目录已存在，不能混入旧件")
    if not isinstance(master, dict) or not master.get("path"):
        raise ValueError("母稿记录须列明物理文件、哈希和页数")
    base = Path(base or Path.cwd())
    master = dict(master, path=str(storage.local_path(base / master["path"])))
    if "page_map" in master:
        validate_page_map(master, base)
    else:
        _confirmed_pdf(master["path"], master)
    if not isinstance(stamp_pages, list) or not stamp_pages:
        raise ValueError("用印页列表为空或重复")
    if any(type(p) is not int or p < 1 or p > master["page_count"] for p in stamp_pages):
        raise ValueError("用印页超出母稿")
    selected = set(stamp_pages)
    if len(selected) != len(stamp_pages):
        raise ValueError("用印页列表为空或重复")
    source = {"path": master["path"], "sha256": master["sha256"]}
    stem = Path(master["path"]).stem
    regular_pages = [p for p in range(1, master["page_count"] + 1) if p not in selected]
    with storage.new_directory(output_directory) as folder:
        stamp = assemble_pdf([dict(source, pages=stamp_pages)], folder / f"{stem}_待用印部分.pdf")
        regular = assemble_pdf([dict(source, pages=regular_pages)], folder / f"{stem}_常规部分.pdf") if regular_pages else None
        for part in (stamp, regular):
            if part:
                part["path"] = str(output_directory / Path(part["path"]).name)
    return {"source_sha256": master["sha256"], "stamp": stamp, "regular": regular,
            "state": "待用印抽页已生成；尚未签章"}


def files_digest(files):
    if not isinstance(files, list):
        raise ValueError("files须为当前候选的扁平文件数组；历史材料放reference_files")
    for index, item in enumerate(files):
        if (not isinstance(item, dict) or "files" in item
                or not isinstance(item.get("path"), str) or not item["path"].strip()
                or not isinstance(item.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", item["sha256"])):
            raise ValueError(f"files[{index}]须直接含非空path及实际sha256；嵌套旧件移至reference_files")
    selected = [{key: item[key] for key in ("path", "sha256")} for item in files]
    return hashlib.sha256(json.dumps(selected, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _present(value):
    return isinstance(value, str) and bool(value.strip())


def _version(base, record):
    try:
        path = storage.local_path(base / record["path"])
        return sha256(path) if path.is_file() and path.stat().st_size else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _links(context, ledger, findings):
    """A stage attestation cannot substitute for a missing response or a pending fact."""
    import chapters
    from review import compare_facts
    seen, used = set(), set()
    def flag(code, value, status="阻断"):
        findings.append({"gate":"G3", "result":status, "item":code, "evidence":value})
    for disposition in context.get("requirement_dispositions", []):
        if isinstance(disposition, dict):
            seen.add(disposition.get("requirement_id"))
    ids = [c.get("id") for c in context.get("chapters", [])]
    if len(ids) != len(set(ids)):
        flag("章节编号重复", "请先合并重复的章节入口")
    for cid in ids:
        try:
            packet = chapters.prepare_packet(context, ledger, cid)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            flag("章节引用无效", f"{cid} {exc}")
            continue
        seen.update(packet["dependencies"]["requirement_ids"])
        for key, fact in packet["shared"].items():
            used.add(key)
            gap = chapters._value_gap(fact)
            if gap:
                flag(gap, f"{cid} {key}", "待核" if gap == "fact_pending" else "阻断")
        for check in packet["chapter"].get("material_checks", []):
            record = packet["materials"][check["material_id"]]
            for match in ("person", "subject"):
                key = check.get(match + "_key")
                if key and record.get(match) != packet["shared"][key].get("value"):
                    flag("证明主体或人员不匹配", f"{cid} {check['material_id']} {key}")
            from datetime import date
            for edge in ("period_start", "period_end"):
                key = check.get(edge + "_key")
                if key:
                    try:
                        actual = date.fromisoformat(record[edge])
                        required = date.fromisoformat(packet["shared"][key]["value"])
                        if ((edge == "period_start" and actual > required) or
                                (edge == "period_end" and actual < required)):
                            flag("证明期间不覆盖要求", f"{cid} {key}")
                    except (KeyError, ValueError, TypeError):
                        flag("证明期间待核", f"{cid} {key}", "待核")
    for row in ledger:
        if row["status"] != "已被补遗取代" and row["requirement_id"] not in seen:
            flag("未关联的采购要求", row["requirement_id"])
    valid = [dict(fact, key=k) for k, fact in context.get("shared", {}).items()
             if k in used and isinstance(fact, dict) and fact.get("unit")]
    issues = []
    compare_facts({}, valid, issues)
    for msg in issues:
        flag("共同事实校验", msg)


def _basis_context(context):
    snapshot = deepcopy(context)
    if snapshot:
        control = snapshot.get("work", {}).get("control", {})
        if control.get("substantive_sha256"):
            # desk.drift separately re-reads the live worksheet's business fields.
            control.pop("sha256", None)
    return snapshot


def _check_format(path, item):
    """Opening a candidate and checking native placeholders does not validate its appearance."""
    import zipfile
    from xml.etree import ElementTree
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        try:
            with path.open("rb") as f:
                if not f.read(1024).lstrip().startswith(b"%PDF"):
                    return "不是可识别的 PDF"
            pdf = PdfReader(path)
            if pdf.is_encrypted and not pdf.decrypt(""):
                return "PDF加密，需另核实际文件"
            count = len(pdf.pages)
            if not count or item.get("page_count", count) != count:
                return "PDF页数与候选清单不一致"
        except Exception:
            return "PDF无法读取"
    elif suffix in (".docx", ".xlsx", ".pptx"):
        expected = {".docx":"word/document.xml", ".xlsx":"xl/workbook.xml",
                    ".pptx":"ppt/presentation.xml"}[suffix]
        try:
            with zipfile.ZipFile(path) as z:
                if z.getinfo(expected).file_size > 64 * 1024**2:
                    return "文件主部件过大，请用原生工具核验"
                if suffix != ".docx":
                    return None
                parts = [key for key in z.namelist()
                         if key == expected or re.fullmatch(r"word/(header|footer)\d+\.xml",key)]
                if any(k.startswith("word/comments") for k in z.namelist()):
                    return "Word含批注部件，请核对清洁稿"
                if sum(z.getinfo(k).file_size for k in parts) > 64 * 1024**2:
                    return "Word部件过大，另核原件"
                for key in parts:
                    doc = ElementTree.fromstring(z.read(key))
                    if any(e.tag.endswith(("}ins","}del","}moveFrom","}moveTo")) for e in doc.iter()):
                        return "Word仍含修订，请核对交付用途"
                    text = "".join(e.text or "" for e in doc.iter() if e.tag.endswith("}t"))
                    if "{{" in text or "}}" in text or "【】" in text:
                        return "Word含未填写的模板占位"
        except (ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError, RuntimeError, OSError):
            return "无法读取办公文档"
    return None


def assess_files(files, checks, execution, stage="draft", *, source_project=None, context=None, checklist_dir=None):
    """Separate check results, human handling decisions and observed execution.

    Evidence is supplied by the supervising operator; this is a local record,
    not authentication of signatures, authority, platform acceptance or receipt.
    """
    if stage not in {"draft", "signing", "submission", "submitted"}:
        raise ValueError("未知检查阶段")
    findings = []
    base = Path(checklist_dir or source_project or Path.cwd())
    if not isinstance(checks, list) or not all(isinstance(row, dict) for row in checks):
        raise ValueError("检查记录必须为逐项数组")
    if not isinstance(execution, dict):
        raise ValueError("执行记录必须为对象")
    try:
        digest = files_digest(files)
        current_files = files
    except ValueError as error:
        digest, current_files = None, []
        findings.append({"gate": "G5", "item": "文件清单结构", "result": "阻断", "evidence": str(error)})
    source_digest = None
    if source_project is None or context is None:
        findings.append({"gate": "G1", "item": "检查依据", "result": "待核", "evidence": "需绑定采购项目与当前共用事实/规则时点"})
    else:
        report = check_project(Path(source_project))
        source_digest = report["digest"]
        findings.extend(report["findings"])
        if report["freeze_status"] != "current":
            findings.append({"gate": "G2", "item": "要求冻结", "result": "待核", "evidence": "尚无对应当前来源与要求的真实人工冻结"})
        from chapters import validate_dispositions
        ledger = read_requirements(Path(source_project) / "requirements.csv")
        for finding in validate_dispositions(context.get("requirement_dispositions", []), ledger):
            findings.append({"gate": "G2" if finding["code"] == "requirement_pending" else "G3",
                             "item": finding["code"], "result": finding["status"],
                             "evidence": finding.get("basis") or finding.get("detail") or finding.get("requirement_id"),
                             "requirement_id": finding.get("requirement_id")})
        _links(context, ledger, findings)
    live_materials = {}
    if context and context.get("work"):
        from desk import drift
        work = context["work"]
        for change in drift(checklist_dir or source_project or Path.cwd(), work):
            findings.append({"gate": "G5", "item": change["id"], "result": "阻断",
                             "evidence": change["path"] + " " + change["reason"]})
        for issue in work.get("control", {}).get("pending", []):
            findings.append({"gate": "G3", "item": "控制表映射", "result": "待核", "evidence": issue})
        for key, unit in work.get("units", {}).items():
            if unit.get("issue"):
                findings.append({"gate": "G3", "item": key, "result": "待核", "evidence": unit["issue"]})
    if context:
        selected = {identifier for chapter in context.get("chapters", []) for identifier in chapter.get("material_ids", [])}
        chapter_ids = {chapter["id"] for chapter in context.get("chapters", [])}
        for constraint in context.get("global_constraints", []):
            if "*" in constraint.get("scope", []) or chapter_ids.intersection(constraint.get("scope", [])):
                selected.update(constraint.get("material_ids", []))
        for identifier in sorted(selected):
            material = context.get("materials", {}).get(identifier, {})
            current = _version(base, material)
            live_materials[identifier] = current
            if not current or current != material.get("sha256"):
                findings.append({"gate": "G3", "item": "采用证明版本", "result": "阻断", "evidence": identifier})
                continue
            if material.get("status") != "confirmed":
                findings.append({"gate": "G3", "item": "证明尚未核实", "result": "待核", "evidence": identifier})
            pages = material.get("pages")
            if not isinstance(pages, list) or not pages or any(type(p) is not int or p < 1 for p in pages):
                findings.append({"gate":"G3", "item":"证明页未定位", "result":"待核", "evidence":identifier})
            elif Path(material["path"]).suffix.lower() == ".pdf":
                try:
                    from pypdf import PdfReader
                    if max(pages) > len(PdfReader(base / material["path"]).pages):
                        raise ValueError("超出原件页数")
                except Exception:
                    findings.append({"gate":"G3", "item":"证明页无法核对", "result":"阻断", "evidence":identifier})
    basis_digest = hashlib.sha256(json.dumps({"source": source_digest, "context": _basis_context(context),
        "file_info": [{k:f[k] for k in ("page_count","page_map","purpose","role","map_base") if k in f}
                       for f in current_files],
        "live_materials": live_materials, "checker": sha256(Path(__file__))}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if not current_files:
        findings.append({"gate": "G5", "item": "文件清单", "result": "阻断", "evidence": "没有文件"})
    files_current = bool(current_files)
    seen_files = set()
    for item in current_files:
        valid = _version(base, item) == item["sha256"]
        path = (base / item["path"]).resolve()
        if path in seen_files:
            valid = False
        seen_files.add(path)
        if not valid:
            files_current = False
            findings.append({"gate": "G6", "item": "文件版本", "result": "阻断", "evidence": item["path"]})
        elif (format_error := _check_format(path, item)):
            findings.append({"gate": "G5", "item": "候选文件格式", "result":"阻断",
                             "evidence": item["path"] + " " + format_error})
        elif "page_map" in item:
            try:
                if "map_record" in item:
                    record = item["map_record"]
                    if not record.get("sha256") or _version(base, record) != record["sha256"]:
                        raise ValueError("原装配或回填清单已变化")
                    import stamps
                    from sources import read_json
                    if "kind" in read_json(base / record["path"]):
                        stamps._packet(base / record["path"])
                validate_page_map(dict(item, path=str(path)), base / item.get("map_base", "."))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                findings.append({"gate":"G5", "item":"装配来源或页映射", "result":"阻断", "evidence":str(exc)})
    # Approval follows the precise pre-submission findings, independently of a later receipt.
    approval_rows = [entry for entry in checks if entry.get("stage") == "submission"
                     and entry.get("files_digest") == digest and entry.get("basis_digest") == basis_digest]
    approval_digest = hashlib.sha256(json.dumps([approval_rows, findings], sort_keys=True,
                                                ensure_ascii=False).encode()).hexdigest()
    # Every applicable gate needs explicit evidence bound to this file set and stage.
    for gate in ("G1", "G2", "G3", "G4", "G5", "G6"):
        entries = [entry for entry in checks if entry.get("gate") == gate and entry.get("stage") == stage]
        bound = [entry for entry in entries if entry.get("files_digest") == digest and entry.get("basis_digest") == basis_digest]
        # Historical versions and stages stay visible but cannot satisfy or poison the current check.
        entries = bound or entries
        if not entries:
            findings.append({"gate": gate, "item": "尚未检查", "result": "待核", "evidence": "缺少本阶段检查依据"})
        for entry in entries:
            if (entry.get("files_digest") != digest or entry.get("basis_digest") != basis_digest
                    or entry.get("stage") != stage or not _present(entry.get("evidence"))
                    or entry.get("result") not in {"通过", "不适用"}):
                findings.append({"gate": gate, "item": entry.get("item", "检查未通过或已失效"),
                                 "result": entry.get("result") if entry.get("result") in {"阻断", "待核"} else "待核",
                                 "evidence": entry.get("evidence", "缺少当前依据")})

    def evidence_ok(value, receipt=False):
        if not isinstance(value, dict) or not _present(value.get("confirmed_by")) or not _present(value.get("basis")) or value.get("files_digest") != digest:
            return False
        if receipt:
            actual = _version(base, value)
            return bool(actual and actual == value.get("sha256")
                        and (base / value["path"]).resolve() not in {base.resolve() / name for name in
                            ("chapters.json", "sources.json", "requirements.csv", "freeze.json")}
                        and actual not in {row["sha256"] for row in current_files})
        return value.get("basis_digest") == basis_digest

    passed = not findings
    state = "工作稿"
    if stage == "signing" and files_current:
        if passed:
            state = "待签章／待执行候选版"
        elif execution.get("continue_decision"):
            state = "待签章稿（按人工决定编制，检查缺口保留）"
    approval = execution.get("submission_approval")
    approved = files_current and evidence_ok(approval)
    if approved:
        if "review_digest" in approval:
            approved = approval["review_digest"] == approval_digest
        else:
            approved = (passed and not any(a.get("result") in ("待核","阻断") for a in approval_rows))
    if approval and not approved and stage == "submission":
        findings.append({"gate":"G6", "item":"原批准需要复核", "result":"待核",
                         "evidence":"候选、核查结论或所据版本已变，旧批准仅作历史记录"})
    if stage in {"submission", "submitted"} and approved:
        state = "人工批准可递交" if passed else "人工决定递交（检查缺口保留）"
    submitted = files_current and evidence_ok(execution.get("submission"), receipt=True)
    if stage == "submitted" or "submission" in execution:
        if submitted:
            state = "已递交（依据人员确认与对应凭据，不等于采购人接受）"
        else:
            state = "先核对原递交记录及回执，勿重复办理"
            findings.append({"gate":"G6", "item":"递交凭据缺失、变化或不对应", "result":"待核", "evidence":state})
        if stage == "submitted" and not approved:
            findings.append({"gate":"G6", "item":"批准依据", "result":"待核", "evidence":"缺少与当前文件及依据相符的批准记录"})
    elif stage == "submission" and not approved:
        state = ("原批准待复核" if approval else "待人工批准递交") if passed else "工作稿"
    return {"files_digest": digest, "basis_digest": basis_digest, "stage": stage, "state": state, "all_checks_passed": not findings,
            "findings": findings, "human_decision": execution.get("continue_decision"),
            "review_digest": approval_digest,
            "submission_approved": approved, "submitted": submitted,
            "limit": "文件生成、可见签章、人员确认、递交及采购人接受分别记录；本工具不能鉴定真实性。"}
