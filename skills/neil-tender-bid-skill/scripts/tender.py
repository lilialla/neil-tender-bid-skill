#!/usr/bin/env python3
"""Local entry point. No network, approval, or submission."""
import argparse
import json
import os
import tempfile
from pathlib import Path
import sys

import sources
import desk
import intake
import storage
import forms
import workbook
import stamps
import review
import doctor
import locate
import start
import ledger
import delivery
import zipfile
from xml.etree.ElementTree import ParseError


def output(value, path=None):
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if path:
        storage.write(path, text.encode("utf-8"))
    else:
        print(text, end="")


def _assemble(args):
    """Build both on their destination volumes before exposing the final PDF."""
    import assembly
    target, manifest = storage.private_path(args.out), storage.private_path(args.manifest)
    if (manifest.exists() or target.exists() or target.is_relative_to(manifest)
            or manifest.is_relative_to(target) or target.suffix.lower() != ".pdf"
            or manifest.suffix.lower() != ".json"):
        raise FileExistsError("须使用两个未占用、相互独立的 PDF 和 JSON 输出路径")
    plan = storage.local_path(args.parts)
    signature = sources.sha256(plan)
    parts = sources.read_json(plan)
    if not isinstance(parts, list) or not parts:
        raise ValueError("请列出装配来源和逐页选择")
    for part in parts:
        part["path"] = str(plan.parent / part["path"])
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bid-", dir=target.parent) as tmp:
        staged = Path(tmp) / "candidate.pdf"
        data = assembly.assemble_pdf(parts, staged)
        data["path"] = str(target)
        if sources.sha256(plan) != signature:
            raise ValueError("装配选择已变，请核对工作清单")
        with storage.project_guard(target.parent):
            if target.exists():
                raise FileExistsError("候选路径已占用，原件不变")
            output(data, manifest)
            try:
                storage.private_path(target)
                os.link(staged, target)
            except OSError as error:
                raise ValueError("PDF发布失败，清单不代表完成，请核对实际文件和输出权限") from error


def parser():
    root = argparse.ArgumentParser(description="采购来源、九列总账、限定章节与本地文件集；不执行外部发送")
    sub = root.add_subparsers(dest="command", required=True)
    for module in (start, desk, ledger, intake, locate, forms, workbook, review, stamps, delivery, doctor):
        module.register(sub)
    init = sub.add_parser("init", help="读取本地来源，创建新的来源清单与空要求总账")
    init.add_argument("--project", type=Path, required=True)
    init.add_argument("--source", type=Path, action="append", required=True)
    ocr = sub.add_parser("attach-ocr", help="关联既有MinerU content_list v1；仅支持同一采购原PDF全本")
    ocr.add_argument("--project", type=Path, required=True)
    ocr.add_argument("--source", type=Path, required=True, help="已登记的采购原PDF准确路径")
    ocr.add_argument("--input", type=Path, required=True, help="实际提交OCR的PDF；须与登记原件字节相同")
    ocr.add_argument("--result", type=Path, required=True, help="实际下载的MinerU content_list v1 JSON")
    check = sub.add_parser("check", help="核查G1/G2；全页标记不等于语义无遗漏")
    check.add_argument("--project", type=Path, required=True)
    check.add_argument("--full", action="store_true", help="包含源侧风险行提示")
    freeze = sub.add_parser("freeze", help="登记真实人工冻结；不可编造确认")
    freeze.add_argument("--project", type=Path, required=True)
    freeze.add_argument("--reviewer", required=True)
    freeze.add_argument("--decision-reference", required=True)
    freeze.add_argument("--expected-digest", required=True)
    replay = sub.add_parser("replay", help="比较保留的原始候选与复核总账")
    replay.add_argument("--candidate", type=Path, required=True)
    replay.add_argument("--reviewed", type=Path, required=True)
    packet = sub.add_parser("packet", help="只导出本章需要的完整约束与材料引用")
    packet.add_argument("--checklist", type=Path, required=True)
    packet.add_argument("--requirements", type=Path, required=True)
    packet.add_argument("--chapter", required=True)
    packet.add_argument("--out", type=Path, required=True)
    render = sub.add_parser("render", help="填写显式模板，未定值保持空占位与独立缺口")
    render.add_argument("--packet", type=Path, required=True)
    render.add_argument("--out", type=Path, required=True, help="新的结果JSON路径；正文在content字段")
    validate = sub.add_parser("chapters-check", help="核对映射、共用值与材料；返回问题，不代替语义审阅")
    validate.add_argument("--checklist", type=Path, required=True)
    validate.add_argument("--requirements", type=Path, required=True)
    validate.add_argument("--results", type=Path, required=True, help="以chapter ID为键的结果JSON")
    validate.add_argument("--chapter", action="append", help="只检查这些章节（可重复）；不代表全总账映射完整")
    impact = sub.add_parser("impact", help="只定位实际依赖变化的章节")
    for argument in ("before-checklist", "after-checklist", "before-requirements", "after-requirements"):
        impact.add_argument("--" + argument, type=Path, required=True)
    assemble = sub.add_parser("assemble", help="按明确页列表装配PDF，记录来源页到成稿页映射")
    assemble.add_argument("--parts", type=Path, required=True, help="path/sha256/pages数组JSON")
    assemble.add_argument("--out", type=Path, required=True, help="新的PDF路径")
    assemble.add_argument("--manifest", type=Path, required=True, help="新的装配记录JSON路径")
    derive = sub.add_parser("derive", help="从同一母稿派生待用印和常规部分")
    derive.add_argument("--master", type=Path, required=True, help="母稿装配记录JSON")
    derive.add_argument("--stamp-pages", required=True, help="从1起，用半角逗号分隔")
    derive.add_argument("--out-dir", type=Path, required=True)
    assess = sub.add_parser("status", help="区分检查、人工处理、签章与真实递交依据")
    assess.add_argument("--checklist", type=Path, help="默认当前项目内的 chapters.json")
    assess.add_argument("--project", type=Path, required=True, help="当前来源与要求总账所在目录")
    assess.add_argument("--stage", choices=["draft", "signing", "submission", "submitted"], required=True)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if getattr(args, "project", None) is not None and args.command != "init":
            args.project = start.resolve(args.project)
        if hasattr(args, "handler"):
            value = args.handler(args)
            output(value)
            return 1 if value.get("status") in {"partial", "failed"} or value.get("issues") else 0
        if args.command == "init":
            inventory = sources.initialize(args.project, args.source)
            output({"project": str(args.project.resolve()), "sources": len(inventory["sources"]),
                    "status": "工作版，尚未逐范围阅读或人工冻结"})
        elif args.command == "attach-ocr":
            inventory = sources.attach_ocr(args.project, args.source, args.input, args.result)
            record = next(record for record in inventory["sources"]
                          if sources.source_path(args.project, record).resolve() == args.source.resolve())
            output({"source": record["name"], "pages": len(record["pages"]),
                    "status": "已关联OCR工作文字；各页待原页核对，未确认读取或冻结"})
        elif args.command == "check":
            report = sources.check_project(args.project)
            if not args.full:
                report["risk_hint_count"] = len(report.pop("risk_hints"))
            output(report)
            return 0 if report["can_freeze"] else 1
        elif args.command == "freeze":
            folder = sources.freeze(args.project, args.reviewer, args.decision_reference, args.expected_digest)
            output({"snapshot": str(folder), "status": "已登记人工确认，不证明材料或签章递交完成"})
        elif args.command == "replay":
            output(sources.replay(sources.read_requirements(args.candidate), sources.read_requirements(args.reviewed)))
        elif args.command in {"assemble", "derive", "status"}:
            import assembly
            if args.command == "assemble":
                _assemble(args)
            elif args.command == "derive":
                value = assembly.derive_stamp_parts(sources.read_json(args.master),
                    [int(number.strip()) for number in args.stamp_pages.split(",")], args.out_dir,
                    base=args.master.resolve().parent)
                output(value, args.out_dir / "page_map.json")
            else:
                args.checklist = args.checklist or args.project / "chapters.json"
                value = sources.read_json(args.checklist)
                result = delivery.status(value, args.project, args.stage, base=args.checklist.resolve().parent)
                output(result)
                return 0 if result["all_checks_passed"] else 1
        else:
            import chapters
            if args.command == "packet":
                value = chapters.prepare_packet(sources.read_json(args.checklist),
                    chapters.read_requirements(args.requirements), args.chapter)
                output(value, args.out)
            elif args.command == "render":
                output(chapters.render_chapter(sources.read_json(args.packet)), args.out)
            elif args.command == "chapters-check":
                value = chapters.validate_chapters(sources.read_json(args.checklist),
                    chapters.read_requirements(args.requirements), sources.read_json(args.results), chapter_ids=args.chapter)
                output(value)
                return 1 if value else 0
            elif args.command == "impact":
                changes = chapters.impact(sources.read_json(args.before_checklist), sources.read_json(args.after_checklist),
                    chapters.read_requirements(args.before_requirements), chapters.read_requirements(args.after_requirements))
                output(changes)
                return 1 if changes["issues"] else 0
        return 0
    except (ValueError, OSError, KeyError, TypeError, ImportError, IndexError, AttributeError, OverflowError,
            zipfile.BadZipFile, ParseError) as error:
        print(json.dumps({"error": str(error), "status": "未完成；读取实际错误后修正，勿据此登记通过"}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
