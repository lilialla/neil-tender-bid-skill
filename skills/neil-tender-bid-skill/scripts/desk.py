"""Read first, then bind a team sheet or save one unit in the existing chapters index."""
import copy
import hashlib
from datetime import datetime
from pathlib import Path
import re
from urllib.parse import unquote

import chapters
import sources
import storage

STATES = ("进行中", "待补件", "待决定", "待复核", "已交接", "已归并")
UPSTREAM = {"控制表", "原文总账", "采购原件"}
IGNORE = (".", "~$")
INDEX = "chapters.json"


def digest(file):
    return sources.sha256(file) if file.is_file() else "missing"


def local(base, text):
    p = Path(text)
    return p if p.is_absolute() else base / p


def link(base, path):
    import os
    return os.path.relpath(Path(path).resolve(strict=True), base.resolve())


def _read(project):
    if not project.is_dir():
        raise ValueError("请指定已有的本项目内部工作目录")
    path = project / INDEX
    if path.is_symlink():
        raise ValueError("章节清单不应是符号链接")
    stamp = digest(path)
    value = (sources.read_json(path) if stamp != "missing" else
             {"shared": {}, "materials": {}, "chapters": [], "global_constraints": []})
    if not isinstance(value, dict) or not isinstance(value.get("work", {}), dict):
        raise ValueError("章节清单结构异常，不得覆盖")
    if digest(path) != stamp:
        raise ValueError("读取过程中章节清单变化，请重读")
    chapters._chapter_index(value)
    return value, stamp


def _save(project, value, expect):
    path = project / INDEX
    with storage.project_guard(project):
        if not expect or digest(path) != expect or path.is_symlink():
            raise ValueError("章节清单已变化或缺少 --expect，先运行 resume 取当前 revision")
        storage.write(path, storage.encode(value), replace=expect != "missing")
        return digest(path)


def _record(project, path):
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("文件缺失或为空：" + path.name)
    return {"path": link(project, path), "sha256": digest(path)}


def checkpoint(args):
    project = args.project
    current, revision = _read(project)
    if not all(x and x.strip() for x in (args.id, args.owner, args.step)):
        raise ValueError("须写明分项、负责写入者及接下来做什么")
    units = current.setdefault("work", {}).setdefault("units", {})
    old = units.get(args.id, {})
    if old and old["owner"] != args.owner and not (args.handover or "").strip():
        raise ValueError("已有写入者。先取得交接并用 --handover 写明依据")
    def refs(inputs, fallback):
        return [_record(project, p) for p in inputs] if inputs else old.get(fallback, [])
    files, watch = refs(args.file, "files"), refs(args.watch, "watch")
    if args.state in ("已交接", "已归并") and (not files or not (args.handover or "").strip()):
        raise ValueError("须绑定实际成果并写明接收或归并记录")
    work = current["work"]
    if any(x["id"] in UPSTREAM for x in drift(project, work)):
        raise ValueError("上游已变化，先核对原件及控制表并预览 bind；不能用旧版本确认进度")
    if args.id in work.get("recheck", []):
        if not (args.decision or "").strip():
            raise ValueError("该分项有上游变更，用 --decision 记录核对结果再登记")
        work["recheck"].remove(args.id)
    if args.state in ("待补件", "待决定") and not (args.issue or "").strip():
        raise ValueError("须明确缺件或待决定事项")
    if any(digest(local(project, item["path"])) != item["sha256"] for item in files + watch):
        raise ValueError("原文件或上游材料已变化，核对后重新指定 --file 和 --watch")
    for other_id, unit in units.items():
        if other_id == args.id:
            continue
        overlap = {item["path"] for item in unit["files"]} & {item["path"] for item in files}
        if overlap:
            raise ValueError("同一采用稿已由另一分项维护，改用 --watch 引用：" + other_id)
    decisions = old.get("decisions", []).copy()
    if args.decision and args.decision not in decisions:
        decisions.append(args.decision)
    unit = {"owner": args.owner, "state": args.state, "next": args.step,
            "files": files, "watch": watch, "issue": args.issue, "decisions": decisions,
            "handover": args.handover, "time": datetime.now().astimezone().isoformat(timespec="seconds")}
    if old and old.get("files") != files:
        unit["previous"] = old["files"]
    elif "previous" in old:
        unit["previous"] = old["previous"]
    units[args.id] = unit
    if args.expect != revision:
        raise ValueError("索引版本已变化，先读 resume 再整合")
    return {"status": "ok", "revision": _save(project, current, revision),
            "id": args.id, "current": unit, "scope": "工作进度。审批、用印和递交以实际记录为准"}


def _controls(path):
    import workbook
    before = digest(path)
    data = workbook.read_control(path)
    if digest(path) != before:
        raise ValueError("控制表正在变更，请重读")
    return data, before


def prepare_links(value, data, ledger):
    """Project team assignments and common cells into one bounded checklist; preserve hand edits."""
    result = copy.deepcopy(value)
    index = chapters._chapter_index(result)
    shared = result.setdefault("shared", {})
    known = {r["requirement_id"] for r in ledger}
    task_map, problems, pending = {}, [], []
    old = result.setdefault("work", {}).get("control", {})
    previous = old.get("links", {})
    managed = old.get("facts", {})
    facts, links = {}, {}
    for cid, fields in previous.items():
        if cid not in index:
            continue
        for key, values in fields.items():
            row = index[cid]
            row[key] = [x for x in row.get(key, []) if x not in values]
    def attach(cid, key, member):
        if cid not in index:
            row = {"id": cid, "path": cid, "requirement_ids": [], "shared_keys": [], "material_ids": []}
            index[cid] = row
            result.setdefault("chapters", []).append(row)
        if member and member not in index[cid].setdefault(key, []):
            index[cid][key].append(member)
            links.setdefault(cid, {}).setdefault(key, []).append(member)
    for task in data["tasks"]:
        if task.get("example") or task.get("scope", "本案") != "本案":
            continue
        tid, cid = str(task["id"]).strip(), str(task.get("chapter") or "").strip()
        if not tid or tid in task_map:
            problems.append("空白或重复任务编号：" + tid)
            continue
        task_map[tid] = cid
        if not cid:
            pending.append("任务待对应章节：" + tid)
            continue
        attach(cid, "requirement_ids", None)
        if task.get("status") in ("待补件", "待决定") or task.get("issue"):
            pending.append(tid + " " + (task.get("issue") or task["status"]))
        if not task.get("requirement_ids"):
            pending.append("未关联原文要求：" + tid)
        for rid in task.get("requirement_ids", []):
            if rid in known:
                attach(cid, "requirement_ids", rid)
            else:
                pending.append("总账未找到：" + rid)
    for fact in data.get("facts", []):
        k, v = fact["key"], fact.get("value")
        if fact.get("status") == "已停用" or v in (None, ""):
            continue
        if not k or k in facts:
            problems.append("共同事实编号重复或为空：" + str(k))
            continue
        target = {"value": v, "source": fact.get("source") or "",
                  "unit": fact.get("unit") or "", "status": "pending"}
        if (fact.get("status") == "已确认" and target["source"]
                and not any("事实 " + k + " " in msg for msg in data.get("issues", []))):
            target["status"] = "confirmed"
        else:
            pending.append("待确认或缺来源：" + k)
        if k in shared and k in managed and shared[k] != managed[k]:
            problems.append("清单中已有人工修改：" + k)
        elif k in shared and k not in managed:
            if any(shared[k].get(field, "") != target[field] for field in target):
                problems.append("保留人工事实，控制表与清单有差异：" + k)
        else:
            shared[k] = target
            facts[k] = target
        if not fact.get("chapters"):
            pending.append("事实缺引用位置：" + k)
        for cid in fact.get("chapters", []):
            if cid not in index:
                pending.append("事实引用未知章节：" + k + " → " + cid)
            else:
                attach(cid, "shared_keys", k)
    for k in managed.keys() - facts.keys():
        if k in shared and shared[k] != managed[k]:
            problems.append("保留人工修改，表内原事实已删除：" + k)
        elif k in shared:
            shared[k] = {**shared[k], "value": "", "status": "pending"}
            facts[k] = shared[k]
            pending.append("原事实已清空或停用，请处理引用：" + k)
    return result, {"links": links, "facts": copy.deepcopy(facts), "tasks": task_map,
                    "pending": pending}, problems


def _requirements_delta(doc, result, rows, info, impact):
    """Avoid saving previous raw text. Compare every row, including a change under a stable ID."""
    old = doc.get("work", {}).get("control", {})
    prior = old.get("ledger_rows", {})
    hashes = {row["requirement_id"]: hashlib.sha256(storage.encode(row)).hexdigest() for row in rows}
    info["ledger_rows"] = hashes
    if not old or old.get("ledger_sha256") == info["ledger_sha256"]:
        return
    changes = {k for k in hashes.keys() | prior.keys() if hashes.get(k) != prior.get(k)}
    related = set()
    for book in (doc, result):
        for c in book.get("chapters", []):
            ids = set(c.get("requirement_ids", []))
            for rule in book.get("global_constraints", []):
                if "*" in rule.get("scope", []) or c["id"] in rule.get("scope", []):
                    ids.update(rule.get("requirement_ids", []))
            if changes & ids:
                related.update(changes & ids)
                if c["id"] in impact["unchanged"]:
                    impact["unchanged"].remove(c["id"])
                    impact["affected"].append(c["id"])
    if "ledger_rows" not in old or changes - related:
        impact["issues"].append("原总账缺逐项基线或变更要求未映射：" + "、".join(sorted(changes - related)))
        impact["uncertain"].extend(impact["unchanged"])
        impact["unchanged"].clear()


def bind(args):
    doc, revision = _read(args.project)
    origin = args.source_project or args.project
    source = origin / "requirements.csv"
    ledger_hash = digest(source)
    ledger = sources.read_requirements(source) if source.is_file() else []
    control = args.control.resolve(strict=True)
    data, stamp = _controls(control)
    result, info, conflicts = prepare_links(doc, data, ledger)
    info.update(path=link(args.project, control), sha256=stamp, has_sources=(origin / "sources.json").is_file(),
                source_project=link(args.project, origin), ledger_sha256=ledger_hash)
    result["work"]["control"] = info
    impact = chapters.impact(doc, result, ledger, ledger)
    _requirements_delta(doc, result, ledger, info, impact)
    unit_ids = set(result["work"].get("units", {}))
    affected = set(impact["affected"] + impact["uncertain"])
    recheck = set(result["work"].get("recheck", []))
    recheck.update(unit_ids & affected)
    recheck.update(k for k, c in info["tasks"].items() if k in unit_ids and c in affected)
    result["work"]["recheck"] = sorted(recheck)
    info["pending"].extend(data.get("issues", []))
    info["pending"].extend(impact["issues"])
    import review
    review.compare_facts({}, data.get("facts", []), info["pending"])
    info["pending"] = list(dict.fromkeys(info["pending"]))
    pending = info["pending"]
    if not ledger:
        pending.append("尚无采购要求。可继续收件和分项草拟，不能据此通过拆标。")
    report = {"status": "failed" if conflicts else ("partial" if pending or recheck else "ok"),
              "revision": revision, "control_sha256": stamp, "ledger_sha256": ledger_hash,
              "recheck": sorted(recheck), "requirements": len(ledger),
              "task_count": len(info["tasks"]), "chapters": len(result.get("chapters", [])),
              "facts": len(info["facts"]), "impact": impact,
              "conflicts": conflicts, "pending": pending, "applied": False}
    if args.apply and not conflicts:
        if (args.expect != revision or args.expected_control != stamp or args.expected_ledger != ledger_hash
                or digest(control) != stamp or digest(source) != ledger_hash):
            raise ValueError("清单、控制表或总账已变，请先预览并核对 --expect、--expected-control、--expected-ledger")
        report.update(applied=True, revision=_save(args.project, result, revision))
    return report


def drift(project, work):
    changes = []
    for cid in work.get("recheck", []):
        changes.append({"id": cid, "path": INDEX, "reason": "上游变更，需核对受影响的采用稿"})
    control = work.get("control", {})
    origin = local(project, control.get("source_project", "."))
    if (origin / "sources.json").is_file():
        try:
            for record in sources.read_json(origin / "sources.json")["sources"]:
                if record.get("required") is True and record.get("role") == "procurement":
                    if digest(sources.source_path(origin, record)) != record["sha256"]:
                        changes.append({"id": "采购原件", "path": record["name"],
                                        "reason": "原件缺失或内容已变，先核最新依据"})
        except (OSError, TypeError, ValueError, KeyError, AttributeError):
            changes.append({"id": "采购原件", "path": "sources.json", "reason": "来源索引有误，先核原件"})
    elif control.get("has_sources"):
        changes.append({"id": "采购原件", "path": "sources.json", "reason": "来源索引缺失"})
    if control:
        for path, expected, kind in (
            (local(project, control["path"]), control["sha256"], "控制表"),
            (local(project, control["source_project"]) / "requirements.csv",
             control["ledger_sha256"], "原文总账")):
            if digest(path) != expected:
                changes.append({"id": kind, "path": str(path), "reason": "版本已变或文件缺失"})
    for cid, unit in work.get("units", {}).items():
        for group in ("files", "watch"):
            for item in unit[group]:
                path = local(project, item["path"])
                if digest(path) != item["sha256"]:
                    changes.append({"id": cid, "path": item["path"],
                                    "reason": ("当前稿" if group == "files" else "上游材料") + "已变或缺失"})
    return changes


def scan(root):
    """Inventory explicit business root. Never follow symlinks or select the newest file by name."""
    import os
    names, by_size, broken, review = {}, {}, [], []
    if not root.is_dir():
        raise ValueError("扫描范围须为明确目录")
    root = root.resolve()
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [n for n in dirs if not n.startswith(IGNORE) and not (Path(base) / n).is_symlink()]
        for name in files:
            path = Path(base) / name
            if name.startswith(IGNORE) or path.is_symlink() or not path.is_file():
                continue
            rel = str(path.relative_to(root))
            names.setdefault(name.casefold(), []).append(rel)
            by_size.setdefault(path.stat().st_size, []).append(rel)
            if path.suffix.lower() != ".md" or path.stat().st_size > 2_000_000:
                continue
            raw = path.read_text(encoding="utf-8-sig", errors="replace")
            for match in re.finditer(r"\]\(((?:[^()\n]|\([^()\n]*\))*)\)", raw):
                href = unquote(match[1].split("#")[0])
                if not href or href.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]+:", href):
                    continue
                target = (path.parent / href).resolve()
                ref = {"source": rel, "line": raw.count("\n", 0, match.start()) + 1, "target": href}
                if not target.is_relative_to(root):
                    review.append(ref)
                elif not target.exists():
                    broken.append(ref)
    content = {}
    for rows in by_size.values():
        if len(rows) > 1:
            for rel in rows:
                content.setdefault(digest(root / rel), []).append(rel)
    return {"files": sum(map(len, names.values())),
            "identical": [sorted(rows) for rows in content.values() if len(rows) > 1],
            "name_conflicts": [sorted(rows) for rows in names.values() if len(rows) > 1 and
                               len({digest(root / f) for f in rows}) > 1],
            "broken_links": broken, "outside_scope_links": review}


def resume(args):
    import intake
    project = args.project
    value, revision = _read(project)
    work = value.get("work", {})
    control = work.get("control", {})
    changes = drift(project, work)
    blockers, ready, rest = [], [], []
    report = {"revision": revision, "changes": changes, "work": work.get("units", {}),
              "open": blockers, "ready": ready, "waiting": rest}
    try:
        report["intake"] = intake.summary(project)
        incomplete = report["intake"].get("partial_batches", [])
        if incomplete:
            blockers.append("历史收件有失败记录，核对这些批次的补件情况：" + "、".join(incomplete))
    except (KeyError, OSError, TypeError, ValueError):
        blockers.append("收件清单无法读取，勿重置，核对原包")
    for row in changes:
        blockers.append(f"{row['id']} {row['reason']}，先核对差异后接续")
    path = args.control or (local(project, control["path"]) if control else None)
    origin = args.source_project or (local(project, control["source_project"]) if control else project)
    hold = {item["id"] for item in changes}
    changed_source = bool(UPSTREAM & hold)
    linked_tasks = {}
    if path:
        try:
            data, token = _controls(path)
            report.update(control=data.get("summary", {}), control_sha256=token)
            blockers.extend(data.get("issues", []))
            if not control or token != control["sha256"] or path.resolve() != local(project, control["path"]).resolve():
                blockers.append("控制表未绑定当前版本，运行 bind 预览")
                changed_source = True
            else:
                blockers.extend(control.get("pending", []))
            for task in data["tasks"]:
                if (task.get("example") or task.get("scope", "本案") != "本案" or
                        task.get("status") in ("已合编", "不适用")):
                    continue
                cid = task.get("chapter")
                target = task["id"] if task["id"] in report["work"] else cid
                blocked = task.get("issue") or task.get("status") in ("待决定", "待补件")
                brief = {k: task.get(k) for k in ("id", "title", "owner", "chapter", "status", "issue", "due")}
                if target and target in report["work"]:
                    linked_tasks.setdefault(target, []).append(brief)
                    if blocked:
                        hold.add(target)
                    continue
                queue = rest if blocked or cid in hold or changed_source else ready
                queue.append(brief)
        except (ValueError, TypeError, KeyError, OSError) as error:
            changed_source = True
            blockers.append("控制表不可用，先做不依赖本表的工作：" + str(error))
    for cid, unit in report["work"].items():
        if unit["state"] in ("已归并", "已交接") and cid not in hold and cid not in linked_tasks:
            continue
        queue = rest if unit.get("issue") or cid in hold or changed_source else ready
        queue.append({"id": cid, "owner": unit["owner"], "next": unit["next"],
                      "issue": unit.get("issue"), "tasks": linked_tasks.get(cid, [])})
    if (origin / "sources.json").is_file() and (origin / "requirements.csv").is_file():
        try:
            result = sources.check_project(origin)
            report["sources"] = {k: result[k] for k in ("requirement_count", "source_pages", "freeze_status", "gates")}
            if not result["can_freeze"] or result["freeze_status"] != "current":
                blockers.append("采购依据或总账尚未核定，运行 check；可继续独立的整理和工作稿")
        except (KeyError, OSError, TypeError, ValueError) as error:
            blockers.append("采购依据异常，先保留现状：" + str(error))
    else:
        blockers.append("未定位完整来源清单和九列总账，先查已有拆标、分工表及当前稿，不推定无要求")
    if args.scan:
        report["inventory"] = scan(args.scan)
        for tag, label in (("broken_links", "失效链接"), ("name_conflicts", "同名异版")):
            if report["inventory"][tag]:
                blockers.append(f"{label} {len(report['inventory'][tag])} 组，需按实际决定核对")
    if revision != digest(project / INDEX):
        raise ValueError("读取期间工作清单变更，请重读")
    report["status"] = "partial" if blockers or rest else "ok"
    focus = getattr(args, "id", None)
    owner = getattr(args, "owner", None)
    if focus or owner:
        def matches(row):
            targets = [row] + row.get("tasks", [])
            return any((not focus or focus in (t.get("id"), t.get("chapter"))) and
                       (not owner or owner == t.get("owner")) for t in targets)
        active = [t for t in ready if matches(t)]
        waiting = [t for t in rest if matches(t)]
        selected = [t for t in changes if t["id"] in UPSTREAM or t["id"] == focus or
                    (owner and report["work"].get(t["id"], {}).get("owner") == owner)]
        report["scope_filter"] = {"id": focus, "owner": owner}
        report["ready"], report["waiting"] = active, waiting
        report["work"] = {k: v for k, v in report["work"].items()
                          if matches({"id": k, "owner": v["owner"], "tasks": linked_tasks.get(k, [])})}
        if not (active or waiting or report["work"]):
            report["status"] = "partial"
            blockers.append("未定位指定任务或写入者，请核对分工编号")
        report["first_action"] = (selected or active or waiting or
                                  ["查看已交接记录" if report["work"] else "核对分工编号和写入者"])[0]
    else:
        report["first_action"] = (ready or changes or rest or blockers or ["核对交接范围及剩余审批"])[0]
    report["scope"] = "只读工作快照，非签章、递交或接受证明"
    return report


def register(sub):
    for name, action, help_text in (
            ("resume", resume, "从实际文件和团队控制表恢复进度，检查同名异版和失效链接"),
            ("bind", bind, "把团队控制表映射至工作章节，默认只预览"),
            ("checkpoint", checkpoint, "按写入者和版本保存一项工作进度")):
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(handler=action)
        p.add_argument("--project", type=Path, required=True)
        if name != "checkpoint":
            p.add_argument("--control", type=Path, required=name == "bind")
            p.add_argument("--source-project", type=Path)
        if name != "resume":
            p.add_argument("--expect", required=name == "checkpoint", help="resume 返回的 revision")
        if name == "resume":
            p.add_argument("--scan", type=Path, help="仅扫描明确授权的目录，跳过隐藏文件")
            p.add_argument("--id", help="按任务或章节限定接续建议，全局问题仍显示")
            p.add_argument("--owner", help="按责任人限定接续建议")
        elif name == "bind":
            p.add_argument("--apply", action="store_true")
            p.add_argument("--expected-control", help="预览返回的 control_sha256")
            p.add_argument("--expected-ledger", help="预览返回的 ledger_sha256")
        else:
            for key in ("id", "owner", "step"):
                p.add_argument("--" + key, required=True)
            p.add_argument("--state", choices=STATES, required=True)
            for key in ("file", "watch"):
                p.add_argument("--" + key, type=Path, action="append")
            for key in ("decision", "handover", "issue"):
                p.add_argument("--" + key)
