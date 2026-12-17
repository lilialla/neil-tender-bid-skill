"""One action to start a fresh bid in a new, private directory."""
from argparse import Namespace
from datetime import date
from pathlib import Path
import os
import re
import tempfile

import desk
import doctor
import sources
import storage
import workbook

INNER = Path(".ai_internal") / "投标"


def resolve(path):
    path = storage.local_path(path)
    inner = path / INNER
    if inner.is_dir() or inner.is_symlink():
        inner = storage.local_path(inner)
        if any((path / key).exists() for key in ("chapters.json", "sources.json", "requirements.csv")):
            raise ValueError("存在两个工作入口，须明确采用哪一份内部清单")
        if not (inner / "chapters.json").is_file():
            raise ValueError("已有投标内部目录但缺少 chapters.json。先核云盘同步或恢复原索引，不能另起第二套进度")
        return inner
    if (path.name == INNER.name and path.parent.name == INNER.parent.name and
            not (path / "chapters.json").exists() and (path / "sources.json").is_file()):
        raise ValueError("内部工作索引缺失，请先核对原版本")
    if (not (path / "chapters.json").exists() and
            (path / "02_合编及用印_内部").is_dir() and any(path.glob("*_投标分工与交付控制表*.xlsx"))):
        raise ValueError("存在项目工作表但未找到对应内部目录，核对同步或备份后继续")
    return path


def run(args):
    dest = storage.private_path(args.folder)
    if not dest.parent.is_dir() or dest.exists() or dest.is_symlink():
        raise ValueError("请指定已有父目录下未占用的新文件夹，原有项目用 resume")
    if dest.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("业务目录不能置于技能包内")
    if any((parent / ".git").exists() for parent in dest.parents):
        raise ValueError("业务资料请存放在代码仓库以外")
    if args.examples and args.input:
        raise ValueError("已有分工与参考示例不得混入同一份新表")
    preflight = doctor.kickoff()
    match = re.match(r"^(\d{8})_", dest.name)
    prefix = match[1] if match else date.today().strftime("%y%m%d") + "01"
    name = prefix + "_投标分工与交付控制表_工作版.xlsx"
    with tempfile.TemporaryDirectory(prefix=".bid-start-", dir=dest.parent) as staging:
        workspace = Path(staging) / "work"
        project = workspace / INNER
        record = sources.initialize(project, args.source)
        for source in record["sources"]:
            if Path(source["path"]).is_relative_to(dest.parent.resolve()):
                source["path"] = os.path.relpath(source["path"], (dest / INNER).resolve())
        sources.write_json(project / "sources.json", record)
        sheet = workspace / name
        control = workbook.build(sheet, source=args.input, examples=args.examples)
        opts = Namespace(project=project, control=sheet, source_project=project, apply=False)
        preview = desk.bind(opts)
        opts.apply = True
        opts.expect, opts.expected_control, opts.expected_ledger = (
            preview["revision"], preview["control_sha256"], preview["ledger_sha256"])
        linked = desk.bind(opts)
        if not linked["applied"]:
            raise ValueError("初始映射冲突，请先核对既有分工表")
        for stage in ("01_分项工作稿", "02_合编及用印_内部", "03_递交文件及凭据"):
            (workspace / stage).mkdir()
        for source in record["sources"]:
            if desk.digest(sources.source_path(dest / INNER, source).resolve()) != source["sha256"]:
                raise ValueError("开工期间采购来源发生变化，请重新核对采用稿")
        with storage.project_guard(dest.parent):
            if dest.exists() or dest.is_symlink():
                raise FileExistsError("目录已被占用，原有项目用 resume")
            workspace.rename(dest)
    issues = [r["name"] for r in record["sources"] if r["health"] != "readable"
              or any(p["read_status"] == "unreadable" for p in r["pages"])]
    return {"status": "partial" if issues or control.get("issues") else "ok", "preflight": preflight,
            "stage": "已建工作目录，尚未拆标、核定或批准",
            "folder": str(dest), "project": str(dest / INNER), "control": str(dest / name),
            "revision": linked["revision"], "summary": control["summary"],
            "source_issues": issues,
            "pending": linked["pending"], "note": "来源按原路径登记，客户原件不复制。先核对采购要求，独立来件可同步处理。"}


def register(sub):
    p = sub.add_parser("start", help="一次建立新项目、内部依据与唯一可编辑工作表，保留全部原件")
    p.add_argument("--folder", type=Path, required=True)
    p.add_argument("--source", type=Path, action="append", required=True)
    p.add_argument("--input", type=Path, help="已有的本项目分工工作簿")
    p.add_argument("--examples", action="store_true", help="保留选用示例，默认仅建空表")
    p.set_defaults(handler=run)
