"""Bind actual candidates, individual review decisions and real receipt evidence to the working copy."""
from datetime import datetime
import hashlib
from pathlib import Path
import re

import assembly
import desk
import sources
import storage

CONTEXT = ("shared", "materials", "chapters", "global_constraints", "requirement_dispositions",
           "as_of", "rules_version", "work", "checks_spec")
STAGES = ("draft", "signing", "submission", "submitted")


def _possible_submission(value, base, rows=()):
    """A clerk's entry warrants a duplicate-submission warning even outside its own section."""
    if value.get("submission_record_pending") or "submission" in value.get("execution", {}):
        return True
    def observed(items):
        return any(row.get("kind") in ("递交", "提交", "受理")
                   and (row.get("receipt") or row.get("date") or row.get("status") == "已核实")
                   for row in items)
    if observed(rows):
        return True
    control = value.get("work", {}).get("control", {})
    if not control.get("path"):
        return False
    try:
        sheet, _ = desk._controls(desk.local(base, control["path"]))
        return observed(sheet.get("execution", []))
    except (ValueError, OSError, TypeError, KeyError):
        # An unreadable sheet is a separate drift finding, not evidence of a filing.
        return False


def status(value, project, stage, *, base=None):
    base = base or project
    control_dir = value.get("work", {}).get("control", {}).get("source_project")
    origin = desk.local(base, control_dir) if control_dir and project.resolve() == base.resolve() else project
    result = assembly.assess_files(
        value.get("files", []), value.get("checks", []), value.get("execution", {}), stage,
        source_project=origin, context={k: value[k] for k in CONTEXT if k in value}, checklist_dir=base)
    if control_dir and desk.local(base, control_dir).resolve() != origin.resolve():
        result["findings"].append({"gate": "G1", "item": "来源目录不符", "result": "阻断",
                                   "evidence": "清单已绑定另一份采购来源，请核当前项目"})
        result["all_checks_passed"] = result["submission_approved"] = False
        if not result["submitted"]:
            result["state"] = "需核上游来源，暂停递交"
    if not result["submitted"] and _possible_submission(value, base):
        result["state"] = "有递交线索，先核原记录和回执，勿重复办理"
        result["all_checks_passed"] = False
        if not any("递交凭据" in f["item"] for f in result["findings"]):
            result["findings"].append({"gate":"G6","item":"递交凭据待核","result":"待核",
                                       "evidence":result["state"]})
    return result


def resume_delivery(project, value, report):
    """Preserve the historical fact of a submission even when the current draft or evidence changed."""
    execution = value.get("execution", {})
    if not isinstance(execution, dict):
        raise ValueError("执行记录格式错误")
    attempted = _possible_submission(value, project, report.get("execution", []))
    if not attempted and "submission_approval" not in execution:
        return
    stage = "submitted" if attempted else "submission"
    try:
        result = status(value, project, stage)
        info = {k: result[k] for k in ("state", "submission_approved", "submitted", "all_checks_passed", "files_digest")}
        info["issues"] = [f["item"] for f in result["findings"]]
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError):
        info = {"state": "原记录暂无法复核", "submitted": False, "submission_approved": False,
                "all_checks_passed": False, "issues": ["检查来源和回执路径"]}
    if attempted:
        info["next"] = ("已登记递交，保留凭据，不重复办理" if info["submitted"] else
                        "有递交或受理线索，先核对原记录及回执，勿重复递交")
        if info["submitted"] and not info["all_checks_passed"]:
            info["next"] = "已有递交凭据，另核文件、复核和审批差异，勿重复办理"
        if not info["submitted"]:
            info["state"] = "待核原递交记录"
        report["first_action"] = info["next"]
    else:
        info["next"] = ("已有人工批准，办理前先确认实际递交状态" if info["submission_approved"]
                        else "旧批准与当前依据不符，先核实采用稿和批准记录")
        if not info["submission_approved"]:
            info["state"] = "旧批准待核"
        if not report.get("scope_filter"):
            report["first_action"] = info["next"]
    if not info["all_checks_passed"] or (not attempted and not info["submission_approved"]):
        report["status"] = "partial"
        report["open"].insert(0, info["next"])
    report["delivery"] = info


def _candidates(project, paths, manifests):
    manifests_by_digest = {}
    for name in manifests or []:
        name = storage.local_path(name)
        raw = sources.read_json(name)
        if "kind" in raw:
            import stamps
            raw = stamps._packet(name)
            if raw["kind"] != "return_draft":
                raise ValueError("用印抽页包不能直接登记为拟递交稿")
            raw = raw["draft"]
        if not raw.get("page_map") or raw["sha256"] in manifests_by_digest:
            raise ValueError("装配记录缺页映射或重复")
        assembly.validate_page_map(raw, name.parent)
        manifests_by_digest[raw["sha256"]] = (name, raw)
    result, seen = [], set()
    for file in paths:
        path = storage.local_path(file)
        if path in seen or not path.is_file() or path.stat().st_size == 0 or path.name.startswith((".", "~$")):
            raise ValueError("候选重复、为空、缺失或为临时文件")
        if path.suffix.lower() in {".json", ".py", ".command", ".log", ".md"}:
            raise ValueError("内部记录或脚本不能作为本命令的候选文件")
        seen.add(path)
        row = desk._record(project, path)
        if row["sha256"] in manifests_by_digest:
            name, raw = manifests_by_digest.pop(row["sha256"])
            for key in ("page_map", "page_count", "page_map_sha256"):
                if key in raw:
                    row[key] = raw[key]
            row["map_base"] = desk.link(project, name.parent)
            row["map_record"] = desk._record(project, name)
        result.append(row)
    if manifests_by_digest:
        raise ValueError("合编或回填记录与当前文件不匹配")
    return result


def _note(args):
    if not (args.by or "").strip() or not (args.basis or "").strip():
        raise ValueError("请给出本次实际人员及依据，不用文件名代替批准")
    return {"confirmed_by": args.by.strip(), "basis": args.basis.strip(),
            "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds")}


def _gate_notes(args, identity):
    if not (args.by or "").strip():
        raise ValueError("复核须注明实际核对人")
    notes = {}
    for text in args.gate:
        fields = text.split("=", 2)
        if (len(fields) != 3 or not re.fullmatch(r"G[1-6]", fields[0]) or fields[0] in notes
                or fields[1] not in ("通过", "不适用", "待核", "阻断") or not fields[2].strip()):
            raise ValueError("每项写明 G1=通过=核对依据 等，各项单列，不得重复或留空")
        gate, result, basis = fields
        notes[gate] = {**identity, "gate": gate, "stage": args.stage, "result": result,
                       "evidence": basis, "reviewer": args.by.strip()}
    return notes


def update(args):
    project = args.project
    value, revision = desk._read(project)
    existing = value.get("execution", {})
    if revision == "missing":
        raise ValueError("未找到工作清单，请先接续既有项目")
    if not args.file and args.manifest:
        raise ValueError("清单须与 --file 指定的实际文件同时登记")
    if args.file:
        if _possible_submission(value, project):
            raise ValueError("已登记过递交，先核原记录，不能用新稿覆盖已办历史")
        candidates = _candidates(project, args.file, args.manifest)
        if candidates == value.get("files", []):
            raise ValueError("这些文件已是登记版本，无需再次写入")
        value.setdefault("reference_files", []).extend(value.get("files", []))
        value["files"] = candidates
        if existing.get("submission_approval"):
            value.setdefault("execution_history", []).append(existing)
            value["execution"] = {}
    if not value.get("files"):
        raise ValueError("请先用 --file 指定本次完整候选文件集")
    stage = args.stage or ("submitted" if args.receipt else "submission" if args.approve else "draft")
    if (args.receipt and stage != "submitted") or (args.approve and stage != "submission") or (args.gate and not args.stage):
        raise ValueError("逐项核查须指定阶段，批准选 submission，凭证选 submitted")
    previous_approval = None
    if args.approve:
        if _possible_submission(value, project):
            raise ValueError("有递交线索，先核实原记录，不重新批准")
        previous_approval = existing.pop("submission_approval", None)
        if previous_approval:
            value.setdefault("execution_history", []).append({"submission_approval": previous_approval})
    before = status(value, project, stage)
    identity = {k:before[k] for k in ("files_digest", "basis_digest")}
    if not identity["files_digest"]:
        raise ValueError("当前文件集无效")
    if args.gate:
        notes = _gate_notes(args, identity)
        if (any(n["result"] in ("通过","不适用") for n in notes.values()) and
                any(f["item"] in ("文件版本","候选文件格式","装配来源或页映射","文件清单结构")
                    for f in before["findings"])):
            raise ValueError("采用稿或装配依据失效，请先核对版本，不能给旧摘要登记通过")
        current, history = [], []
        for entry in value.get("checks", []):
            if (entry.get("stage") == stage and entry.get("gate") in notes and
                    all(entry.get(k) == v for k, v in identity.items())):
                history.append(entry)
            else:
                current.append(entry)
        value.setdefault("check_history", []).extend(history)
        value["checks"] = current + list(notes.values())
    elif args.approve or args.receipt:
        if "submission" in existing:
            if not args.receipt or not (args.correct_receipt or "").strip():
                raise ValueError("已有递交记录，先核原凭证，不覆盖也不重复办理")
            prior = existing["submission"]
            if not isinstance(prior, dict) or prior.get("files_digest") != identity["files_digest"]:
                raise ValueError("原记录的文件集不一致，请先对照实际已递交文件，不能以新件代替")
            value.setdefault("execution_history", []).append({"submission":prior,
                                                               "correction":args.correct_receipt})
        if any(f["item"] in ("文件版本", "文件清单结构") for f in before["findings"]):
            raise ValueError("实际文件与记录不一致，请先核定候选版本")
        attestation = {**_note(args), **identity}
        if args.receipt:
            actual = storage.local_path(args.receipt)
            forbidden = {project / k for k in ("chapters.json", "sources.json", "requirements.csv", "freeze.json")}
            control = value.get("work", {}).get("control", {})
            if control.get("path"):
                forbidden.add(desk.local(project, control["path"]).resolve())
            if any(path.is_file() and actual.samefile(path) for path in forbidden):
                raise ValueError("索引、控制表和内部账册不能作为递交回执")
            receipt = desk._record(project, actual)
            if args.correct_receipt:
                if not existing.get("submission"):
                    raise ValueError("无原回执登记，无需更正")
                attestation["correction"] = args.correct_receipt.strip()
            if receipt["sha256"] in {f["sha256"] for f in value["files"]}:
                raise ValueError("不能把候选文件本身登记为回执")
            attestation.update(receipt)
            key = "submission"
        else:
            if not before["all_checks_passed"] and not (args.exception or "").strip():
                raise ValueError("存在检查缺口，如已有明确继续决定请用 --exception 另记依据，不可伪造通过")
            attestation["review_digest"] = before["review_digest"]
            if args.exception:
                attestation["exception"] = args.exception
            if previous_approval and all(previous_approval.get(k) == v for k, v in attestation.items()
                                         if k != "recorded_at"):
                raise ValueError("同一审批依据已登记，无需重复写入")
            key = "submission_approval"
        value.setdefault("execution", {})[key] = attestation
    report = status(value, project, stage)
    if any(report.get(k) != v for k, v in identity.items()):
        raise ValueError("核对期间文件或依据变化，先重新预览")
    if args.receipt and not report["submitted"]:
        raise ValueError("未验证凭据版本，未登记")
    token = hashlib.sha256(storage.encode({"revision":revision, "value":value, "stage":stage,
                                          "identity":identity, "issues":report["findings"]})).hexdigest()
    # A new wall-clock timestamp is not part of the user's choice.
    if args.receipt or args.approve:
        timeless = dict(attestation)
        timeless.pop("recorded_at")
        token = hashlib.sha256(storage.encode([revision, stage, timeless, report["findings"]])).hexdigest()
    if args.apply:
        if args.expect != token:
            raise ValueError("预览与本次登记不一致，核实实际内容后使用新 preview_digest")
        revision = desk._save(project, value, revision)
    return {"status": "ok" if report["all_checks_passed"] else "partial",
            "preview_digest":token, "applied":args.apply, "revision":revision, "stage":stage,
            "files":[{"path":f["path"], "sha256":f["sha256"]} for f in value["files"]],
            "preview_only":not args.apply, "would_record":report if not args.apply else None,
            "recorded":report if args.apply else None, "scope":"仅登记内部记录，未执行任何外部操作"}


def register(sub):
    p = sub.add_parser("record", help="在同一工作清单登记候选、逐项核对、实际审批或递交凭据。只预览，不发出")
    p.add_argument("--project", required=True, type=Path)
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--file", action="append", type=Path, help="本轮完整候选文件，可重复")
    action.add_argument("--gate", action="append", help="G1=通过=实际核对依据，逐项提供，可重复")
    action.add_argument("--approve", action="store_true", help="仅登记有权人已作出的批准")
    action.add_argument("--receipt", type=Path, help="已办事项的独立凭据")
    p.add_argument("--manifest", type=Path, action="append", help="装配或回填的原页清单，可重复")
    p.add_argument("--stage", choices=STAGES)
    p.add_argument("--by", help="作出决定、核对或经办的人员")
    p.add_argument("--basis", help="真实批准或办理依据")
    p.add_argument("--correct-receipt", help="仅更正同一已递交文件集的回执定位或记录。注明依据，另存原记录")
    p.add_argument("--exception", help="存在缺口但有权人仍决定继续的原始依据")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect", help="原命令预览返回的 preview_digest")
    p.set_defaults(handler=update)
