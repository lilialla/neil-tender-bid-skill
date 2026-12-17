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
    try:
        path = storage.local_path(file)
        return sources.sha256(path) if path.is_file() else "missing"
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return "missing"


def local(base, text):
    p = Path(text)
    return p if p.is_absolute() else base / p


def link(base, path):
    import os
    return os.path.relpath(Path(path).resolve(strict=True), base.resolve())


def _read(project):
    project = storage.local_path(project)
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
    path = storage.local_path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("文件缺失或为空：" + path.name)
    return {"path": link(project, path), "sha256": digest(path)}


def _dependents(units, changed):
    """Follow the adopted paths before replacing them. Each unit is visited at most once."""
    consumers = {}
    for key, unit in units.items():
        for item in unit.get("watch", []):
            consumers.setdefault(item["path"], set()).add(key)
    seen = set(changed)
    todo = list(seen)
    while todo:
        for item in units.get(todo.pop(), {}).get("files", []):
            for key in consumers.get(item["path"], set()) - seen:
                seen.add(key)
                todo.append(key)
    return seen - set(changed)


def _intake_versions(row):
    return sorted({row["sha256"], *row["other_versions"]})


def _review_intake(project, work, args, unit):
    import intake
    if not (args.decision or "").strip():
        raise ValueError("核对同名异版需用 --decision 记录实际取舍与依据")
    conflicts = intake.summary(project).get("version_conflicts", [])
    for ref in args.reviewed_intake:
        name, _, sha = ref.rpartition("=")
        matches = [row for row in conflicts if row["sha256"] == sha and (not name or name == row["name"])]
        if len(matches) != 1:
            raise ValueError("同名异版未定位或已变化，重读 resume，摘要重复时使用 文件名=完整摘要")
        row = matches[0]
        if digest(local(project, row["path"])) != sha:
            raise ValueError("收件归档缺失或已换版，先核对实际文件")
        work.setdefault("reviewed_intake", {})[intake._key(row["name"])] = {
            "versions": _intake_versions(row), "unit": args.id, "owner": args.owner,
            "decision": args.decision, "time": unit["time"]}


def checkpoint(args):
    project = args.project
    current, revision = _read(project)
    if not all(x and x.strip() for x in (args.id, args.owner, args.step)):
        raise ValueError("须写明分项、负责写入者及接下来做什么")
    if args.expect != revision:
        raise ValueError("索引版本已变化，先读 resume 再整合")
    if args.id in UPSTREAM or args.id != args.id.strip() or args.owner != args.owner.strip():
        raise ValueError("分项不得使用保留名称，编号或写入者不得带首尾空格")
    work = current.setdefault("work", {})
    units = work.setdefault("units", {})
    old = units.get(args.id, {})
    control = work.get("control", {})
    owners = control.get("owners", {})
    if control and "owners" not in control:
        table, token = _controls(local(project, control["path"]))
        if token != control["sha256"]:
            raise ValueError("原分工表已变化，先核对后重新绑定")
        owners = {t["id"]: t["owner"] for t in table["tasks"]
                  if t.get("owner") and t["id"] in control.get("tasks", {})}
    assigned = ({owners[args.id]} if args.id in owners else
                {owners[k] for k, c in control.get("tasks", {}).items() if c == args.id and k in owners})
    reassigned = bool(assigned and args.owner not in assigned)
    recorded = old.get("owner") == args.owner and old.get("transferred_from") == sorted(assigned)
    if reassigned and not recorded and not (args.handover or "").strip():
        raise ValueError("写入者与分工表不符，请先核对责任人，实际移交须用 --handover 写明依据")
    if old and old["owner"] != args.owner and not (args.handover or "").strip():
        raise ValueError("已有写入者。先取得交接并用 --handover 写明依据")
    def refs(inputs, fallback):
        return [_record(project, p) for p in inputs] if inputs else old.get(fallback, [])
    files, watch = refs(args.file, "files"), refs(args.watch, "watch")
    if args.state in ("已交接", "已归并") and (not files or not (args.handover or "").strip()):
        raise ValueError("须绑定实际成果并写明接收或归并记录")
    changes = drift(project, work)
    if any(x.get("indirect") and x["id"] == args.id for x in changes):
        raise ValueError("上游分项的实际文件仍有变动，先核对上游采用稿")
    if args.state in ("已交接", "已归并"):
        stale = {x["id"] for x in changes} - {args.id}
        if any(f["path"] == w["path"] for key in stale for f in units.get(key, {}).get("files", [])
               for w in watch):
            raise ValueError("所依赖的分项仍有未核变更，先核对上游采用稿")
    if any(x["id"] in UPSTREAM or x.get("material") and x["id"] in
           (args.id, control.get("tasks", {}).get(args.id)) for x in changes):
        raise ValueError("上游已变化，先核对原件及控制表并预览 bind；不能用旧版本确认进度")
    if args.id in work.get("recheck", []):
        if not (args.decision or "").strip():
            raise ValueError("该分项有上游变更，用 --decision 记录核对结果再登记")
        if args.id in work.get("watch_updates", {}):
            if not args.watch:
                raise ValueError("上游采用稿已更换路径，用 --watch 明确本次采用的整套文件")
            del work["watch_updates"][args.id]
        work["recheck"].remove(args.id)
    if args.state in ("待补件", "待决定") and not (args.issue or "").strip():
        raise ValueError("须明确缺件或待决定事项")
    if any(digest(local(project, item["path"])) != item["sha256"] for item in files + watch):
        raise ValueError("原文件或上游材料已变化，核对后重新指定 --file 和 --watch")
    def identity(path):
        stat = storage.local_path(path).stat()
        return stat.st_dev, stat.st_ino
    identities = {identity(local(project, item["path"])) for item in files}
    if len(identities) != len(files):
        raise ValueError("同一文件重复列为当前稿")
    for other_id, unit in units.items():
        if other_id == args.id:
            continue
        paths = [local(project, item["path"]) for item in unit["files"]]
        if any(path.is_file() and identity(path) in identities for path in paths):
            raise ValueError("同一采用稿已由另一分项维护，改用 --watch 引用：" + other_id)
    decisions = old.get("decisions", []).copy()
    if args.decision and args.decision not in decisions:
        decisions.append(args.decision)
    unit = {"owner": args.owner, "state": args.state, "next": args.step,
            "files": files, "watch": watch, "issue": args.issue, "decisions": decisions,
            "handover": args.handover or old.get("handover"),
            "time": datetime.now().astimezone().isoformat(timespec="seconds")}
    if reassigned:
        unit["transferred_from"] = sorted(assigned)
    if old and old.get("files") != files:
        unit["previous"] = old["files"]
    elif "previous" in old:
        unit["previous"] = old["previous"]
    if old and (old["files"] != files or old["watch"] != watch):
        downstream = _dependents(units, {args.id})
        work["recheck"] = sorted(set(work.get("recheck", [])) | downstream)
        replaced = {item["path"] for item in old["files"]} - {item["path"] for item in files}
        for target in downstream:
            if any(item["path"] in replaced for item in units[target]["watch"]):
                work.setdefault("watch_updates", {}).setdefault(target, {})[args.id] = sorted(replaced)
    units[args.id] = unit
    if getattr(args, "reviewed_intake", None):
        _review_intake(project, work, args, unit)
    return {"status": "ok", "revision": _save(project, current, revision),
            "id": args.id, "current": unit, "recheck": work.get("recheck", []),
            "scope": "工作进度。审批、用印和递交以实际记录为准"}


def _controls(path):
    import workbook
    before = digest(path)
    data = workbook.read_control(path)
    if digest(path) != before:
        raise ValueError("控制表正在变更，请重读")
    return data, before


def _substance(data, old):
    """Receipt updates may follow review. Never infer approval from these administrative fields."""
    records = data.get("execution", [])
    known = set(old.get("execution_ids", ()))
    versions = {(r.get("title"), r.get("version"), (r["id"],))
                for r in data.get("tasks", []) if r.get("version")}
    versions.update((r.get("title"), r["master"], tuple(sorted(r.get("task_ids", []))))
                    for r in records if r["id"] in known and r.get("master"))
    basis = []
    for row in records:
        if row.get("kind") not in ("审批", "递交", "受理", "回收"):
            basis.append(row)
            continue
        if (row["id"] not in known and old.get("substantive_sha256") and row["kind"] != "回收"
                and row.get("status") == "已核实" and row.get("date") and row.get("receipt")
                and row.get("title") and row.get("master")
                and (row["title"], row["master"], tuple(sorted(row.get("task_ids", [])))) in versions
                and not any(row.get(k) for k in ("print_page", "pdf_page", "issue"))):
            continue
        basis.append({k: v for k, v in row.items() if k not in ("status", "date", "receipt")})
    content = {k: data.get(k) for k in ("format", "tasks", "facts", "evidence", "schedule", "issues",
                                      "overview_sha256", "sheets")}
    content["execution"] = basis
    import json
    token = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return token, [r["id"] for r in basis]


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
        if task.get("status") in ("待补件", "待决定") or task.get("issue"):
            pending.append(tid + " " + (task.get("issue") or task["status"]))
        if not cid:
            pending.append("任务待对应章节：" + tid)
            continue
        attach(cid, "requirement_ids", None)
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
    for k in sorted(managed.keys() - facts.keys()):
        if k in shared and shared[k] != managed[k]:
            problems.append("保留人工修改，表内原事实已删除：" + k)
        elif k in shared:
            shared[k] = {**shared[k], "value": "", "status": "pending"}
            facts[k] = shared[k]
            pending.append("原事实已清空或停用，请处理引用：" + k)
    owners = {t["id"]: t["owner"] for t in data["tasks"] if t["id"] in task_map and t.get("owner")}
    return result, {"links": links, "facts": copy.deepcopy(facts), "tasks": task_map, "owners": owners,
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


def _procurement(origin):
    """Fingerprint only the required source set, never the reviewer's progress notes."""
    path = origin / "sources.json"
    if not path.is_file():
        return "missing", []
    required = [row for row in sources.read_json(storage.local_path(path))["sources"]
                if row.get("required") is True and row.get("role") == "procurement"]
    if not required:
        raise ValueError("来源索引缺必要采购原件")
    pairs = sorted((r["name"], r["sha256"]) for r in required)
    return hashlib.sha256(storage.encode(pairs)).hexdigest(), required


def _page_numbers(value):
    """Physical page numbers only. Leave ambiguous or excessively large ranges for review."""
    pages = []
    for token in re.split(r"[,，、;；\s]+", str(value).strip()):
        match = re.fullmatch(r"[pP]?([1-9]\d{0,5})(?:[-–—~至]([1-9]\d{0,5}))?", token)
        if not match:
            return []
        a, b = int(match[1]), int(match[2] or match[1])
        if b < a or b - a + len(pages) >= 4096:
            return []
        pages.extend(range(a, b + 1))
    return list(dict.fromkeys(pages))


def _bind_materials(project, control, result, info, data, conflicts):
    """Only local evidence inside this project may be linked by a cell. Preserve manual entries."""
    import workbook
    root = project.parent.parent if project.parent.name == ".ai_internal" else project
    base = control.parent if control.parent.is_relative_to(root) else root
    chapters_by_id = chapters._chapter_index(result)
    materials = result.setdefault("materials", {})
    managed = result["work"].get("control", {}).get("materials", {})
    info["materials"] = {}
    info["material_refs"] = {}
    pending = info["pending"]
    related = {}
    by_key = {workbook._key(t): t for t in info["tasks"]}
    for task in data["tasks"]:
        if task["id"] in info["tasks"]:
            for item in workbook._ids(task.get("evidence")):
                related.setdefault(workbook._key(item), set()).add(task["id"])
    for row in data.get("evidence", []):
        key = row["id"]
        tids = related.get(workbook._key(key), set())
        tids.update(by_key[workbook._key(t)] for t in row.get("task_ids", []) if workbook._key(t) in by_key)
        cids = sorted({info["tasks"][t] for t in tids} - {""})
        if not cids:
            pending.append(f"证据 {key} 缺有效任务或章节关联")
            continue
        pages = _page_numbers(row.get("pages", ""))
        if not pages:
            pending.append(f"证据 {key} 缺明确证明页，请按原文件物理页填写")
        try:
            path = local(base, row.get("version", ""))
            if ".." in path.parts or not path.is_relative_to(root):
                raise ValueError
            item = _record(project, path)
        except (OSError, ValueError):
            pending.append(f"证据 {key} 文件版本缺可核对的项目内路径，核对文件名和位置")
            continue
        item.update(pages=pages, subject=row.get("subject", ""), status="pending")
        prior_version = managed.get(key, {})
        if row.get("status") == "已核实" and prior_version.get("path") == item["path"] and (
                prior_version.get("sha256") != item["sha256"] or prior_version.get("needs_review")):
            item["needs_review"] = True
            pending.append(f"证据 {key} 同路径文件已换版，先改为待核并绑定，核对新件后再登记已核实")
        elif row.get("status") == "已核实" and pages and not row.get("issue"):
            item["status"] = "confirmed"
        if row.get("disclosure") in ("禁止披露", "先行遮盖", "待核"):
            pending.append(f"证据 {key} 披露范围为{row['disclosure']}，采用前须按授权处理")
        if item["status"] != "confirmed":
            pending.append(f"证据 {key} 待核对证明页、版本及核验状态")
        # Never undo a manual annotation or silently carry verification into a replaced file.
        prior = materials.get(key)
        if prior is not None and prior != managed.get(key):
            if any(prior.get(k) != item[k] for k in ("path", "sha256", "pages")):
                conflicts.append(f"清单中已有人工证据 {key}，先核对路径、摘要及页码")
                continue
        else:
            materials[key] = item
            info["materials"][key] = item.copy()
        info["material_refs"][key] = {"path": item["path"], "sha256": item["sha256"], "chapters": cids}
        for cid in cids:
            ids = chapters_by_id[cid].setdefault("material_ids", [])
            if key not in ids:
                ids.append(key)
                info["links"].setdefault(cid, {}).setdefault("material_ids", []).append(key)
    for key, old in managed.items():
        if key not in info["materials"] and materials.get(key) == old:
            del materials[key]


def _task_delta(data, old, info, impact):
    """Track assignment, adopted version and evidence changes even when no fact changed."""
    import workbook
    important = ("title", "owner", "chapter", "version", "decision", "evidence", "detail",
                 "kind", "source", "requirement_ids")
    proofs = {}
    for proof in data.get("evidence", []):
        for tid in proof.get("task_ids", []):
            proofs.setdefault(workbook._key(tid), {})[proof["id"]] = proof
    hashes = {}
    for task in data["tasks"]:
        tid = task["id"]
        if tid in info["tasks"]:
            related = proofs.get(workbook._key(tid), {})
            fields = [task.get(k) for k in important] + [task.get("status") == "不适用"]
            fields.extend(related[k] for k in sorted(related))
            hashes[tid] = hashlib.sha256(storage.encode(fields)).hexdigest()
    info["task_digests"] = hashes
    prior = old.get("task_digests", {})
    if not old or ("task_digests" not in old and old.get("sha256") == info["sha256"]):
        return set()
    keys = set(old.get("tasks", {})) | set(hashes)
    changed = {k for k in keys if prior.get(k) != hashes.get(k) or k not in prior}
    for origin in (old, info):
        for tid in sorted(changed):
            cid = origin.get("tasks", {}).get(tid)
            if cid and cid in impact["unchanged"]:
                impact["unchanged"].remove(cid)
                impact["affected"].append(cid)
    return changed


def _follow_up(data):
    for label, key in (("证据", "evidence"), ("签章递交", "execution")):
        for row in data.get(key, []):
            state = row.get("status") or "未登记状态"
            if state not in ("已核实", "不适用") or row.get("issue"):
                yield " ".join(filter(None, (label, row["id"], row.get("kind"), row.get("owner"),
                                             state, row.get("issue"))))


def bind(args):
    doc, revision = _read(args.project)
    project = storage.local_path(args.project)
    old = doc.get("work", {}).get("control", {})
    origin = storage.local_path(args.source_project or local(project, old.get("source_project", ".")))
    source = origin / "requirements.csv"
    ledger_hash = digest(source)
    ledger = sources.read_requirements(storage.local_path(source)) if source.is_file() else []
    control = storage.local_path(args.control)
    data, stamp = _controls(control)
    result, info, conflicts = prepare_links(doc, data, ledger)
    signature, required = _procurement(origin)
    source_changed = "sources_sha256" in old and old["sources_sha256"] != signature
    if old.get("has_sources") and not required:
        conflicts.append("已绑定的来源索引缺失，先找回 sources.json 或指定 --source-project")
    if ((old.get("ledger_sha256", "missing") != "missing" and ledger_hash == "missing") or
            (old.get("ledger_rows") and not ledger)):
        conflicts.append("已绑定的原文总账缺失或被清空，须先恢复总账或指定 --source-project")
    if old and any(digest(sources.source_path(origin, rec)) != rec["sha256"] for rec in required):
        conflicts.append("采购原件缺失或与来源索引不同，先核对本次采用的采购依据")
    info.update(path=link(project, control), sha256=stamp, has_sources=bool(required), sources_sha256=signature,
                source_project=link(project, origin), ledger_sha256=ledger_hash)
    info["substantive_sha256"], info["execution_ids"] = _substance(data, old)
    _bind_materials(project, control, result, info, data, conflicts)
    result["work"]["control"] = info
    impact = chapters.impact(doc, result, ledger, ledger)
    _requirements_delta(doc, result, ledger, info, impact)
    changed_tasks = _task_delta(data, old, info, impact)
    unit_ids = set(result["work"].get("units", {}))
    if source_changed:
        impact["issues"].append("必要采购原件已换版，先核对原文、总账及已有采用稿")
        impact["uncertain"].extend(impact["unchanged"])
        impact["unchanged"].clear()
    affected = set(impact["affected"] + impact["uncertain"])
    newly_affected = unit_ids if source_changed or "*" in affected else unit_ids & (affected | changed_tasks)
    for entry in (old, info):
        newly_affected.update(k for k, c in entry.get("tasks", {}).items() if k in unit_ids and c in affected)
    recheck = set(result["work"].get("recheck", [])) | newly_affected
    recheck.update(_dependents(result["work"].get("units", {}), newly_affected))
    result["work"]["recheck"] = sorted(recheck)
    mapped = {rid for section in (*result.get("chapters", []), *result.get("global_constraints", []))
              for rid in section.get("requirement_ids", [])}
    mapped.update(x.get("requirement_id") for x in result.get("requirement_dispositions", []))
    for row in ledger:
        if row["status"] != "已被补遗取代" and row["requirement_id"] not in mapped:
            info["pending"].append("采购要求未关联章节或处置：" + row["requirement_id"])
    info["pending"].extend(data.get("issues", []))
    info["pending"].extend(msg for msg in impact["issues"] if not msg.startswith("必要采购原件已换版"))
    import review
    review.compare_facts({}, data.get("facts", []), info["pending"])
    info["pending"] = list(dict.fromkeys(info["pending"]))
    pending = info["pending"]
    if not ledger:
        pending.append("尚无采购要求。可继续收件和分项草拟，不能据此通过拆标。")
    follow = list(_follow_up(data))
    report = {"status": "failed" if conflicts else ("partial" if pending or recheck or follow or source_changed else "ok"),
              "revision": revision, "control_sha256": stamp, "ledger_sha256": ledger_hash,
              "sources_sha256": signature, "changed_tasks": sorted(changed_tasks), "follow_up": follow,
              "substantive_sha256": info["substantive_sha256"],
              "materials": len(info["material_refs"]),
              "recheck": sorted(recheck), "requirements": len(ledger),
              "task_count": len(info["tasks"]), "chapters": len(result.get("chapters", [])),
              "facts": len(info["facts"]), "impact": impact,
              "conflicts": conflicts, "pending": pending, "applied": False}
    if args.apply and not conflicts:
        expected = getattr(args, "expected_sources", None)
        if (source_changed or expected is not None) and expected != signature:
            raise ValueError("采购原件已换版，核对预览后附 --expected-sources 指定最新 sources_sha256")
        if (args.expect != revision or args.expected_control != stamp or args.expected_ledger != ledger_hash
                or digest(control) != stamp or digest(source) != ledger_hash or _procurement(origin)[0] != signature
                or any(digest(local(project, m["path"])) != m["sha256"] for m in info["material_refs"].values())):
            raise ValueError("清单、控制表或总账已变，请先预览并核对 --expect、--expected-control、--expected-ledger")
        report.update(applied=True, revision=_save(args.project, result, revision))
    return report


def drift(project, work):
    changes = []
    control = work.get("control", {})
    origin = local(project, control.get("source_project", "."))
    if (origin / "sources.json").is_file():
        try:
            signature, required = _procurement(origin)
            if "sources_sha256" in control and signature != control["sources_sha256"]:
                changes.append({"id": "采购原件", "path": "sources.json",
                                "reason": "采购来源范围或原件版本已变，先核对原文及总账再预览 bind"})
            for record in required:
                if digest(sources.source_path(origin, record)) != record["sha256"]:
                    changes.append({"id": "采购原件", "path": record["name"],
                                    "reason": "原件缺失或内容已变，先核最新依据"})
        except (OSError, TypeError, ValueError, KeyError, AttributeError):
            changes.append({"id": "采购原件", "path": "sources.json", "reason": "来源索引有误，先核原件"})
    elif control.get("has_sources"):
        changes.append({"id": "采购原件", "path": "sources.json", "reason": "来源索引缺失"})
    if control:
        for key, material in control.get("material_refs", {}).items():
            if digest(local(project, material["path"])) != material["sha256"]:
                for cid in material["chapters"]:
                    changes.append({"id": cid, "path": material["path"], "material": key,
                                    "reason": "证据 " + key + " 已变或缺失，核对后重新绑定"})
        for path, expected, kind in (
            (local(project, control["path"]), control["sha256"], "控制表"),
            (local(project, control["source_project"]) / "requirements.csv",
             control["ledger_sha256"], "原文总账")):
            if digest(path) != expected:
                if kind == "控制表" and control.get("substantive_sha256"):
                    try:
                        current, _ = _controls(path)
                        if _substance(current, control)[0] == control["substantive_sha256"]:
                            continue
                    except (ValueError, TypeError, KeyError, OSError):
                        pass
                changes.append({"id": kind, "path": str(path), "reason": "版本已变或文件缺失"})
    for cid, unit in work.get("units", {}).items():
        for group in ("files", "watch"):
            for item in unit[group]:
                path = local(project, item["path"])
                if digest(path) != item["sha256"]:
                    changes.append({"id": cid, "path": item["path"],
                                    "reason": ("当前稿" if group == "files" else "上游材料") + "已变或缺失"})
    units = work.get("units", {})
    physical = {item["id"] for item in changes} - UPSTREAM
    physical.update(k for k, cid in control.get("tasks", {}).items() if cid in physical and k in units)
    for key in sorted(_dependents(units, physical) - set(work.get("recheck", []))):
        changes.append({"id": key, "path": INDEX, "indirect": True,
                        "reason": "依赖的上游分项实物已变或缺失，先核对其采用稿"})
    for cid in work.get("recheck", []):
        row = {"id": cid, "path": INDEX, "reason": "上游变更，需核对受影响的采用稿"}
        updates = work.get("watch_updates", {}).get(cid)
        if updates:
            row["reason"] = "上游已更换采用稿，核对原件后重新指定 --watch"
            row["replacements"] = {k: {"previous": v, "current": units[k]["files"]} for k, v in updates.items()}
        changes.append(row)
    return changes


def scan(root):
    """Inventory explicit business root. Never follow symlinks or select the newest file by name."""
    import os
    names, by_size, broken, review = {}, {}, [], []
    if not root.is_dir():
        raise ValueError("扫描范围须为明确目录")
    root = storage.local_path(root)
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
    blockers, ready, rest, completed = [], [], [], []
    report = {"revision": revision, "changes": changes, "work": work.get("units", {}),
              "open": blockers, "ready": ready, "waiting": rest, "completed": completed,
              "schedule": {}, "evidence": [], "execution": [], "control_receipts_changed": False}
    try:
        report["intake"] = intake.summary(project)
        reviews = work.get("reviewed_intake", {})
        report["intake"]["unreviewed_versions"] = unseen = [
            row for row in report["intake"].get("version_conflicts", [])
            if reviews.get(intake._key(row["name"]), {}).get("versions") != _intake_versions(row)]
        for row in unseen:
            blockers.append(f"收件同名异版 {row['name']}（{row['batch']}），核对实际取舍，未自动替换采用稿")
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
            for kind in ("schedule", "evidence", "execution"):
                if kind in data:
                    report[kind] = data[kind]
            blockers.extend(data.get("issues", []))
            blockers.extend(_follow_up(data))
            unchanged = bool(control and path.resolve() == local(project, control["path"]).resolve())
            if unchanged and token != control["sha256"]:
                unchanged = _substance(data, control)[0] == control.get("substantive_sha256")
                if unchanged:
                    report["control_receipts_changed"] = True
                    blockers.append("表内实质内容未变，核对新增办理凭据和实际审批、递交记录")
            if not unchanged:
                blockers.append("控制表未绑定当前版本，运行 bind 预览")
                changed_source = True
            else:
                blockers.extend(control.get("pending", []))
            for task in data["tasks"]:
                if task.get("example") or task.get("scope", "本案") != "本案":
                    continue
                cid = task.get("chapter")
                target = task["id"] if task["id"] in report["work"] else cid
                blocked = task.get("issue") or task.get("status") in ("待决定", "待补件")
                brief = {k: task.get(k) for k in ("id", "title", "owner", "chapter", "status", "issue", "due",
                                                  "detail", "decision", "version", "handoff", "evidence",
                                                  "requirement_ids")}
                if target and target in report["work"]:
                    linked_tasks.setdefault(target, []).append(brief)
                    progress = report["work"][target]
                    writer = progress["owner"]
                    if task.get("owner") in progress.get("transferred_from", []):
                        brief["table_owner"], brief["owner"] = task["owner"], writer
                    elif task.get("owner") and task["owner"] != writer:
                        blockers.append(f"{task['id']} 分工表责任人为{task['owner']}，当前写入者为{writer}，请核对交接")
                        blocked = True
                    if blocked or cid in hold:
                        hold.add(target)
                    continue
                done = task.get("status") in ("已合编", "不适用")
                queue = rest if blocked or cid in hold or changed_source else (completed if done else ready)
                queue.append(brief)
        except (ValueError, TypeError, KeyError, OSError) as error:
            changed_source = True
            blockers.append("控制表不可用，先做不依赖本表的工作：" + str(error))
    for cid, unit in report["work"].items():
        tasks = linked_tasks.get(cid, [])
        done = unit["state"] in ("已归并", "已交接") or (
            tasks and all(t["status"] in ("已合编", "不适用") for t in tasks))
        queue = rest if unit.get("issue") or cid in hold or changed_source else (completed if done else ready)
        queue.append({"id": cid, "owner": unit["owner"], "next": unit["next"], "state": unit["state"],
                      "issue": unit.get("issue"), "tasks": tasks})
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
    blockers[:] = list(dict.fromkeys(blockers))
    report["status"] = "partial" if blockers or rest else "ok"
    focus = getattr(args, "id", None)
    owner = getattr(args, "owner", None)
    if focus or owner:
        def matches(row):
            targets = [row] + row.get("tasks", [])
            return any((not focus or focus in (t.get("id"), t.get("chapter"),
                                               control.get("tasks", {}).get(t.get("id")))) and
                       (not owner or owner == t.get("owner")) for t in targets)
        active = [t for t in ready if matches(t)]
        waiting = [t for t in rest if matches(t)]
        finished = [t for t in completed if matches(t)]
        visible = [*active, *waiting, *finished]
        selected_ids = {key for row in visible for task in [row, *row.get("tasks", [])]
                        for key in (task.get("id"), task.get("chapter")) if key}
        selected = [t for t in changes if t["id"] in UPSTREAM or t["id"] in selected_ids or t["id"] == focus]
        report["scope_filter"] = {"id": focus, "owner": owner}
        report["ready"], report["waiting"], report["completed"] = active, waiting, finished
        for kind in ("evidence", "execution"):
            report[kind] = [r for r in report[kind] if selected_ids.intersection(r.get("task_ids", []))
                            or (not focus and owner and r.get("owner") == owner)]
        report["work"] = {k: v for k, v in report["work"].items()
                          if matches({"id": k, "owner": v["owner"], "tasks": linked_tasks.get(k, [])})}
        if not (visible or report["work"] or report["execution"]):
            report["status"] = "partial"
            blockers.append("未定位指定任务或写入者，请核对分工编号")
        report["first_action"] = (selected or active or waiting or
                                  ["查看已交接或已完成记录" if finished else "核对分工编号和写入者"])[0]
    else:
        report["first_action"] = (ready or changes or rest or blockers or ["核对交接范围及剩余审批"])[0]
    report["scope"] = "只读工作快照，非签章、递交或接受证明"
    import delivery
    delivery.resume_delivery(project, value, report)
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
            p.add_argument("--expected-sources", help="预览返回的 sources_sha256，必要采购原件换版时必填")
        else:
            for key in ("id", "owner", "step"):
                p.add_argument("--" + key, required=True)
            p.add_argument("--state", choices=STATES, required=True)
            for key in ("file", "watch"):
                p.add_argument("--" + key, type=Path, action="append")
            for key in ("decision", "handover", "issue"):
                p.add_argument("--" + key)
            p.add_argument("--reviewed-intake", action="append",
                           help="核对同名异版，填写 unreviewed_versions 中的 sha256，配合 --decision，可重复")
