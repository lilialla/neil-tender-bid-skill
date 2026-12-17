"""Locate candidate material in explicitly selected local sources. Never approve a version."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path
import stat
from xml.etree import ElementTree as ET

import intake
import storage

MAX_BYTES = 128 * 1024**2
MAX_XML = 16 * 1024**2
MAX_HITS = 100
SUPPORTED = {".txt", ".md", ".csv", ".tsv", ".pdf", ".docx"}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SPECIAL = {W + k for k in ("drawing", "pict", "object", "ins", "del", "sdt", "altChunk")}


def _path(value):
    if not value.strip() or "://" in value or value.startswith(("//", "\\\\")):
        raise ValueError("请明确指定本地路径")
    return Path(value)


def register(sub):
    p = sub.add_parser("locate", help="按来源顺序查找已有材料、原表和证明页，只返回候选位置")
    p.add_argument("--source", action="append", required=True, type=_path,
                   help="明确授权的文件、目录或收件归档 intake 目录，可按优先级重复")
    p.add_argument("--query", action="append", required=True, help="关键词，可重复，任一命中")
    p.add_argument("--content", action="store_true", help="另查 DOCX 正文、PDF 文字层和 UTF-8 文本")
    p.add_argument("--out", type=_path, help="可选，仅新建仓库外的内部 JSON，不保存正文")
    p.set_defaults(handler=run)


def _files(root, gaps):
    """Only an explicitly named intake root enables original-name lookup."""
    root = intake._local(root)
    manifest = root / "manifest.json"
    if root.name == "intake" and (manifest.is_symlink() or (root / "objects").is_symlink()):
        raise ValueError("收件归档含符号链接")
    if root.name == "intake" and (manifest.exists() or (root / "objects").exists()):
        if not manifest.is_file() or manifest.stat().st_size > MAX_XML:
            raise ValueError("收件清单缺失或过大，请先检查归档")
        history = intake._load(root)
        aliases = defaultdict(list)
        for batch in history["batches"]:
            if batch["status"] != "ok":
                gaps.append({"path": str(root), "batch": batch["batch"], "reason": "该批收件有缺口，另查收件记录"})
            for row in batch["entries"]:
                aliases[row["path"]].append({"name": row["name"], "batch": batch["batch"],
                                             "location": row["location"], "expected": row["sha256"]})
        for rel, names in aliases.items():
            # intake._load validates every object path against its SHA-256.
            yield root.parent / rel, names
        return

    def visit(path):
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                for child in sorted(path.iterdir(), key=lambda p: p.name):
                    if not _temporary(child):
                        yield from visit(child)
            elif stat.S_ISREG(info.st_mode):
                yield path, [{"name": path.name}]
            else:
                gaps.append({"path": str(path), "reason": "跳过链接或特殊文件"})
        except OSError as exc:
            gaps.append({"path": str(path), "reason": exc.strerror})

    if _temporary(root) and not (root.name.startswith(".") and root.is_dir() and root.name != ".git"):
        raise ValueError("临时文件或系统目录")
    yield from visit(root)


def _temporary(path):
    return (intake._ignore(path.name) or path.name.startswith(".")
            or path.name.lower().endswith(("~", ".tmp", ".part", ".crdownload")))


def _word(stream, gaps):
    with intake._bounded_zip(stream) as package:
        body_name = "word/document.xml"
        if package.namelist().count(body_name) != 1 or "[Content_Types].xml" not in package.namelist():
            raise ValueError("DOCX 正文部件缺失或重复")
        if package.getinfo(body_name).file_size > MAX_XML:
            raise ValueError("DOCX 正文过大")
        xml = package.read(body_name)
    if b"\0" in xml or b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        raise ValueError("无法安全读取 DOCX 正文")
    body = ET.fromstring(xml).find(W + "body")
    if body is None:
        raise ValueError("无 DOCX 正文")
    if any(n.tag in SPECIAL for n in body.iter()):
        gaps.append({"reason": "含图片、嵌入内容、控件或修订，另核原件"})
    # Match forms.precedent: count only direct paragraphs and tables, including empty ones.
    table = paragraph = 0
    blocks = [node for node in body if node.tag in (W + "p", W + "tbl")]
    for block, node in enumerate(blocks, 1):
        if node.tag == W + "tbl":
            table += 1
            pos = {"block": block, "table": table}
        else:
            paragraph += 1
            pos = {"block": block, "paragraph": paragraph}
            if block < len(blocks) and blocks[block].tag == W + "tbl":
                pos["following_table"] = table + 1
        yield "\n".join("".join(t.text or "" for t in p.iter(W + "t")) for p in node.iter(W + "p")), pos


def _units(stream, suffix, gaps):
    if suffix == ".docx":
        yield from _word(stream, gaps)
    elif suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(stream, strict=True)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("PDF 加密")
        for index, page in enumerate(reader.pages, 1):
            try:
                text = page.extract_text() or ""
            except Exception:
                gaps.append({"page": index, "reason": "本页文字读取失败"})
                continue
            if not text.strip():
                gaps.append({"page": index, "reason": "无文字层，核对扫描或空白页"})
            yield text, {"page": index}
    else:
        for index, line in enumerate(iter(lambda: stream.readline(MAX_XML + 1), b""), 1):
            if len(line) > MAX_XML:
                gaps.append({"line": index, "reason": "文本单行过长，从此行起未读取"})
                break
            yield line.decode("utf-8-sig"), {"line": index}


def _find(stream, suffix, match):
    hits, gaps = [], []
    try:
        seen = False
        for text, pos in _units(stream, suffix, gaps):
            seen = seen or bool(text.strip())
            terms = match(text)
            if terms:
                if len(hits) == MAX_HITS:
                    gaps.append({"reason": f"仅列前 {MAX_HITS} 处，请缩小关键词"})
                    break
                hits.append({**pos, "queries": terms})
        if not seen and not gaps:
            gaps.append({"reason": "未读到正文文字"})
    except ImportError:
        gaps.append({"reason": "缺少本地 pypdf 依赖"})
    except UnicodeDecodeError:
        gaps.append({"reason": "非 UTF-8 文本，未完整读取"})
    except Exception as exc:
        # A broken document must not suppress other sources or leak parser excerpts.
        gaps.append({"reason": "正文损坏、加密、编码不符或超限", "error": type(exc).__name__})
    return hits, gaps


def _read(path, aliases, content, match, cache):
    path = intake._local(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not before.st_size:
        raise ValueError("非普通文件或空文件")
    if before.st_size > MAX_BYTES:
        raise ValueError("文件超过单件上限，未校验哈希和正文")
    suffix = path.suffix.lower()
    hits, gaps = [], []
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
            if stream.tell() > before.st_size:
                raise ValueError("检索期间文件变大，须重查")
        if stream.tell() != before.st_size:
            raise ValueError("未能完整读取文件，须重查")
        sha = digest.hexdigest()
        if any(a.get("expected", sha) != sha for a in aliases):
            raise ValueError("归档对象与收件哈希不符")
        if content:
            if (sha, suffix) in cache:
                hits, gaps = cache[sha, suffix]
            else:
                stream.seek(0)
                hits, gaps = _find(stream, suffix, match)
        after = path.lstat()
        if (not os.path.samestat(before, os.fstat(stream.fileno())) or not os.path.samestat(before, after)
                or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
            raise ValueError("检索期间文件发生变化，须重查")
        if content:
            cache[sha, suffix] = hits, gaps
    return sha, hits, gaps


def _destination(path):
    dest = intake._local(path)
    if (dest.suffix.lower() != ".json" or dest.is_relative_to(Path(__file__).resolve().parents[1])
            or any((p / ".git").exists() for p in dest.parents)):
        raise ValueError("请指定 Skill 和代码仓库以外的私有 JSON 路径")
    if dest.exists():
        raise ValueError("不覆盖已有文件，请指定新路径")
    return dest


def run(args):
    dest = _destination(args.out) if args.out else None
    terms = {q.strip(): intake._key(q.strip()) for q in args.query}
    if "" in terms:
        raise ValueError("关键词不能为空")

    def match(text):
        value = intake._key(text)
        return [q for q, key in terms.items() if key in value]

    results, cache, gaps = {}, {}, []
    names = defaultdict(dict)
    scanned = checked = 0
    for order, root in enumerate(args.source, 1):
        try:
            for path, aliases in _files(root, gaps):
                scanned += 1
                by_name = [{"filename": a["name"], "queries": qs} for a in aliases if (qs := match(a["name"]))]
                content = args.content and path.suffix.lower() in SUPPORTED
                if args.content and not content:
                    gaps.append({"path": str(path), "reason": "只查文件名，不展开压缩包或解析此格式"})
                if not by_name and not content:
                    checked += 1
                    continue
                try:
                    sha, hits, issues = _read(path, aliases, content, match, cache)
                except (OSError, ValueError) as exc:
                    gaps.append({"path": str(path), "reason": str(exc)})
                    continue
                checked += 1
                gaps.extend({"path": str(path), **item} for item in issues)
                for alias in aliases:
                    names[intake._key(alias["name"])].setdefault(sha, str(path))
                if by_name or hits:
                    item = results.setdefault(sha, {"path": str(path), "sha256": sha, "origins": [], "hits": []})
                    item["origins"].extend({"source": order, "path": str(path), **a} for a in aliases)
                    for hit in by_name + hits:
                        if hit not in item["hits"]:
                            item["hits"].append(hit)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            gaps.append({"source": order, "path": str(root), "reason": str(exc)})
    conflicts = [{"name": name, "versions": [{"sha256": sha, "path": p} for sha, p in values.items()]}
                 for name, values in names.items() if len(values) > 1 and results.keys() & values.keys()]
    found = {q for row in results.values() for hit in row["hits"] for q in hit["queries"]}
    missing = [q for q in terms if q not in found]
    status = "failed" if not checked and gaps else "partial" if gaps or conflicts or missing else "ok"
    report = {"status": status, "sources": [str(p.absolute()) for p in args.source],
              "content": args.content, "scanned": scanned, "candidates": list(results.values()),
              "name_conflicts": conflicts, "unmatched": missing, "gaps": gaps,
              "scope": "仅列候选位置，顺序不代表最新或适用。须回看原件、版本、主体、期限及签章。"}
    if dest:
        storage.write(dest, storage.encode(report))
    return report
