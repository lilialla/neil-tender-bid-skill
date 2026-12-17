"""Offline, content-addressed receipts. Never unpack into sender-selected paths."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import unicodedata
import zipfile
import zlib

import sources
import storage

MAX_BYTES = 512 * 1024**2
MAX_EXPANDED = 1024**3
MAX_ENTRIES = 4096
MAX_DEPTH = 3
MAX_RATIO = 250
CHUNK = 1024**2
OFFICE = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
SUFFIXES = {".pdf", ".zip", ".txt", ".md", ".rtf", ".csv", ".tsv", ".png", ".jpg", ".jpeg", ".tif",
            ".tiff", ".heic", ".webp", ".doc", ".xls", ".ppt", ".eml", ".m4a", ".mp3", ".bin", *OFFICE}


class ArchiveError(ValueError):
    """An existing receipt or its private storage is unsafe. Stop the write."""


def register(subparsers):
    command = subparsers.add_parser("intake", help="预览或按内容归档指定来件，不修改原件")
    command.add_argument("--project", type=Path, required=True, help="仓库外的项目内部工作目录")
    command.add_argument("--source", type=Path, action="append", default=[], help="指定文件或目录，可重复")
    command.add_argument("--batch", help="收件批次标签，省略时按本次内容生成")
    action = command.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="按哈希归档并原子更新清单")
    action.add_argument("--verify", action="store_true", help="只读逐项核对归档字节")
    command.add_argument("--expect", help="与 --apply 一起核对上次预览返回的 preview_digest")
    command.set_defaults(handler=lambda a: run(a.project, a.source, batch=a.batch, apply=a.apply,
                                               verify=a.verify, expect=a.expect))


_local = storage.local_path


@contextmanager
def _writer(directory):
    directory = storage.private_path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with storage.project_guard(directory):
        yield


def _save_manifest(directory, data):
    record = {**data, "checksum": hashlib.sha256(storage.encode(data)).hexdigest()}
    storage.write(directory / "manifest.json", storage.encode(record), replace=True)


def _new_blob(path, data):
    # Stream large objects to disk, publish atomically, never replace a different file.
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        data.seek(0)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as tmp:
            try:
                shutil.copyfileobj(data, tmp, CHUNK)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.link(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    except OSError as exc:
        raise ArchiveError("无法完整保存归档内容，原清单未更新") from exc


def _key(text):
    return unicodedata.normalize("NFC", text).casefold()


def _object_path(digest, suffix):
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or suffix not in SUFFIXES:
        raise ArchiveError("归档清单的哈希或后缀无效")
    return f"intake/objects/{digest}{suffix}"


def _load(directory):
    file = directory / "manifest.json"
    if file.is_symlink() or (directory / "objects").is_symlink():
        raise ArchiveError("归档路径含符号链接")
    if not file.exists():
        return {"schema": 1, "objects": {}, "batches": []}
    if not file.is_file():
        raise ArchiveError("归档清单须为普通文件")
    try:
        data = sources.read_json(file)
        if not isinstance(data, dict):
            raise ArchiveError("归档清单格式不符")
        if data.pop("checksum") != hashlib.sha256(storage.encode(data)).hexdigest():
            raise ArchiveError("归档清单已变，先核对版本")
        if data["schema"] != 1 or not isinstance(data["batches"], list):
            raise ArchiveError("归档清单格式不符")
        for digest, obj in data["objects"].items():
            if obj["path"] != _object_path(digest, Path(obj["path"]).suffix) or obj["size"] <= 0:
                raise ArchiveError("归档清单的路径或长度无效")
        for batch in data["batches"]:
            for row in batch["entries"] + batch["packages"]:
                if row["path"] != data["objects"][row["sha256"]]["path"]:
                    raise ArchiveError("归档清单来源与文件不符")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ArchiveError("归档清单不完整") from exc
    return data


def document_suffix(path, aliases=None):
    """Use a checked receipt alias without changing the first stored path or guessing by bytes."""
    path = Path(path)
    original = path.suffix.lower()
    if (original in (".pdf", ".docx") or path.parent.name != "objects"
            or path.parent.parent.name != "intake" or not re.fullmatch(r"[a-f0-9]{64}", path.stem)):
        return original
    if aliases is None:
        path = _local(path)
        history = _load(path.parent.parent)
        record = history["objects"].get(path.stem)
        if (not record or record["path"] != "intake/objects/" + path.name
                or not _matches(path, path.stem, record["size"])):
            return original
        aliases = (row for batch in history["batches"] for row in batch["entries"] if row["sha256"] == path.stem)
    suffixes = {Path(a["name"]).suffix.lower() for a in aliases}
    return next((s for s in (".pdf", ".docx", ".txt", ".md", ".csv", ".tsv") if s in suffixes), original)


def summary(project):
    history = _load(_local(Path(project) / "intake"))
    batches = history["batches"]
    # Last observed is only a locator. A resubmitted old copy never decides adoption.
    versions, last = defaultdict(set), {}
    for batch in batches:
        for row in batch["entries"]:
            key = _key(row["name"])
            versions[key].add(row["sha256"])
            last[key] = {"batch": batch["batch"], **{k: row[k] for k in ("name", "sha256", "path")}}
    conflicts = [{**row, "other_versions": sorted(versions[key] - {row["sha256"]})}
                 for key, row in last.items() if len(versions[key]) > 1]
    return {"present": bool(batches), "batches": len(batches), "objects": len(history["objects"]),
            "members": sum(b["counts"]["members"] for b in batches),
            "version_conflicts": conflicts,
            "partial_batches": [b["batch"] for b in batches if b["status"] == "partial"],
            "last": {k: batches[-1][k] for k in ("batch", "status", "counts")} if batches else None}


def _matches(path, digest, size):
    return (not path.is_symlink() and path.is_file() and path.stat().st_size == size
            and sources.sha256(path) == digest)


def _verify(directory, history):
    if not history["batches"]:
        raise ArchiveError("没有已归档批次")
    errors = []
    for digest, obj in history["objects"].items():
        try:
            valid = _matches(directory.parent / obj["path"], digest, obj["size"])
        except OSError:
            valid = False
        if not valid:
            errors.append({"location": obj["path"], "error": "文件缺失、链接或内容改变"})
    return {"status": "failed" if errors else "ok", "applied": False, "verified": len(history["objects"]) - len(errors),
            "errors": errors, "counts": {"objects": len(history["objects"]), "errors": len(errors)}}


def _ignore(name):
    return (_key(name) in {".ds_store", "__macosx", "thumbs.db", "desktop.ini", ".git"}
            or name.startswith(("._", "~$")))


def _member_name(info):
    name = info.orig_filename
    if not info.flag_bits & 0x800 and not name.isascii() and name == info.filename:
        # Older Windows archives often store unflagged Chinese names as GBK.
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            raw = None
        if raw:
            for encoding in ("utf-8", "gb18030"):
                try:
                    name = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    pass
    name = name.removesuffix("/") if info.is_dir() else name
    if ("\\" in name or ":" in name or any(ord(c) < 32 for c in name)
            or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in name.split("/"))):
        raise ValueError("ZIP 内路径不安全")
    if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG):
        raise ValueError("ZIP 内链接或特殊文件")
    if info.flag_bits & 1:
        raise ValueError("ZIP 内含加密文件")
    return name


def _bounded_zip(stream):
    # Reject excessive central directories before ZipFile allocates a ZipInfo per member.
    end = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, end - 65557))
    tail = stream.read()
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or at + 22 > len(tail):
        raise ValueError("ZIP 尾部损坏")
    _, disk, start, local, count, size, _, comment = struct.unpack_from("<4s4H2IH", tail, at)
    if (disk or start or local != count or count > MAX_ENTRIES or size > 8 * 1024**2
            or at + 22 + comment != len(tail) or (at >= 20 and tail[at-20:at-16] == b"PK\x06\x07")):
        raise ValueError("ZIP 超出目录限制、分卷或 ZIP64")
    stream.seek(0)
    archive = zipfile.ZipFile(stream)
    if len(archive.infolist()) != count:
        archive.close()
        raise ValueError("ZIP 条目数不符")
    return archive


def _inspect(stream, suffix):
    if suffix in OFFICE:
        with _bounded_zip(stream) as office:
            required = {"[Content_Types].xml", OFFICE[suffix]}
            names = [_key(_member_name(x)) for x in office.infolist()]
            if len(set(names)) != len(names) or not required.issubset(office.namelist()):
                raise ValueError("Office 文件组件缺失或重复")
            for part in required:
                info = office.getinfo(part)
                if (info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or info.file_size > 64 * CHUNK or info.file_size > MAX_RATIO * max(1, info.compress_size)
                        or not office.read(part).strip(b"\x00 \t\r\n")):
                    raise ValueError("Office 必要组件为空或超出读取限制")
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ValueError("缺少本地 PDF 读取依赖 pypdf") from exc
        try:
            if b"%PDF-" not in stream.read(1024):
                raise ValueError
            stream.seek(0)
            pdf = PdfReader(stream, strict=True)
            if pdf.is_encrypted and not pdf.decrypt(""):
                raise ValueError
            pages = len(pdf.pages)
            if not pages:
                raise ValueError
            return pages
        except Exception as exc:
            raise ValueError("PDF 加密、损坏或无可定位页面") from exc
    elif suffix in (".txt", ".md", ".csv", ".tsv") and not any(chunk.strip() for chunk in iter(lambda: stream.read(CHUNK), b"")):
        raise ValueError("空白文本")
    return None


def _read(stream, output):
    digest = hashlib.sha256()
    nonzero = False
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        if output.tell() + len(chunk) > MAX_BYTES:
            raise ValueError("单文件超过安全上限")
        nonzero = nonzero or bool(chunk.strip(b"\0"))
        output.write(chunk)
        digest.update(chunk)
    if not nonzero:
        raise ValueError("空文件或全部为零字节")
    size = output.tell()
    output.seek(0)
    return digest.hexdigest(), size


class _Intake:
    def __init__(self, directory, history, apply):
        self.directory = directory
        self.objects = history["objects"]
        self.apply = apply
        self.entries, self.packages, self.errors = [], [], []
        self.hashed = set()
        self.current = set()
        self.names = defaultdict(set)
        self.seen = set()
        for batch in history["batches"]:
            for row in batch["entries"]:
                self.names[_key(row["name"])].add(row["sha256"])
                self.seen.add(row["sha256"])

    def error(self, location, message):
        self.errors.append({"source": self.index, "location": location, "error": str(message)})

    @contextmanager
    def guard(self, location):
        try:
            yield
        except ArchiveError:
            raise
        except (ValueError, OSError, RuntimeError, zipfile.BadZipFile, EOFError, IndexError, OverflowError,
                zlib.error, struct.error) as exc:
            self.error(location, exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc))

    def store(self, data, digest, size, suffix):
        obj = self.objects.get(digest, {"path": _object_path(digest, suffix), "size": size})
        if digest not in self.hashed:
            try:
                path = _local(self.directory.parent / obj["path"])
            except ValueError as exc:
                raise ArchiveError("归档内容路径包含符号链接，停止写入") from exc
            if path.exists() or path.is_symlink():
                if not _matches(path, digest, size):
                    raise ArchiveError(f"已存档内容异常，停止写入：{obj['path']}")
            elif self.apply:
                _new_blob(path, data)
                if not _matches(path, digest, size):
                    raise ArchiveError("新归档文件回读失败")
            self.objects[digest] = obj
            self.hashed.add(digest)
        return obj["path"]

    def receive(self, stream, name, location, depth, source=None):
        with tempfile.SpooledTemporaryFile(max_size=4 * CHUNK) as data:
            before = os.fstat(stream.fileno()) if source else None
            digest, size = _read(stream, data)
            if source:
                after = source.lstat()
                if (not os.path.samestat(before, after) or before.st_size != size
                        or after.st_size != size or before.st_mtime_ns != after.st_mtime_ns):
                    raise ValueError("收件期间文件发生变化，待写入完成后重新读取")
            suffix = Path(name).suffix.lower()
            suffix = suffix if suffix in SUFFIXES else ".bin"
            row = {"source": self.index, "location": location, "name": name, "sha256": digest, "size": size}
            if suffix == ".zip":
                if depth >= MAX_DEPTH:
                    raise ValueError("嵌套 ZIP 超过层数上限")
                with _bounded_zip(data) as archive:
                    before = len(self.entries), len(self.errors)
                    self.unpack(archive, location, depth + 1)
                    if before == (len(self.entries), len(self.errors)):
                        raise ValueError("ZIP 中没有可接收文件")
                if len(self.entries) > before[0]:
                    row["partial"] = len(self.errors) != before[1]
                    row["path"] = self.store(data, digest, size, ".bin" if row["partial"] else suffix)
                    self.packages.append(row)
                return
            # Reuse metadata only when the same bytes were checked as the same file type.
            obj = self.objects.get(digest, {})
            row["pages"] = obj["pages"] if (suffix == ".pdf" and "pages" in obj) else _inspect(data, suffix)
            row["path"] = self.store(data, digest, size, suffix)
            if row["pages"]:
                self.objects[digest]["pages"] = row["pages"]
            same_name = self.names[_key(name)]
            if digest in same_name or digest in self.current:
                row["kind"] = "duplicate"
            elif digest in self.seen:
                row["kind"] = "renamed"
            else:
                row["kind"] = "changed" if same_name else "new"
            row["other_versions"] = sorted(same_name - {digest})
            same_name.add(digest)
            self.current.add(digest)
            self.entries.append(row)

    def unpack(self, archive, location, depth):
        members = []
        if len(archive.infolist()) > self.left:
            raise ValueError("来源内 ZIP 条目数超限")
        self.left -= len(archive.infolist())
        for info in archive.infolist():
            with self.guard(location + "!/" + info.filename):
                name = _member_name(info)
                if not info.is_dir() and not any(_ignore(p) for p in name.split("/")):
                    members.append((info, name))
        names = Counter(_key(n) for _, n in members)
        for info, name in members:
            current = location + "!/" + name
            with self.guard(current):
                if names[_key(name)] > 1:
                    raise ValueError("ZIP 内路径重复或规范化冲突")
                if (info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or info.file_size > MAX_BYTES or info.file_size > MAX_RATIO * max(1, info.compress_size)):
                    raise ValueError("ZIP 压缩方式、大小或压缩比超出限制")
                if info.file_size > self.remaining:
                    raise ValueError("来源内解压总量超限")
                self.remaining -= info.file_size
                with archive.open(info) as member:
                    self.receive(member, Path(name).name, current, depth)

    def visit(self, path, location):
        with self.guard(location):
            path = _local(path)
            if path.is_relative_to(self.directory) or self.directory.is_relative_to(path):
                raise ValueError("来源与收件归档范围重叠")
            if _ignore(path.name):
                raise ValueError("元数据或临时文件不可单独入库")
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                self.left -= 1
                children = sorted((x for x in path.iterdir() if not _ignore(x.name)), key=lambda x: x.name)
                keys = Counter(_key(x.name) for x in children)
                for child in children:
                    if self.left <= 0:
                        raise ValueError("文件夹内条目数量超限")
                    place = location + "/" + child.name
                    if keys[_key(child.name)] > 1:
                        self.error(place, "文件夹内路径规范化冲突")
                    else:
                        self.visit(child, place)
                return
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError("只接收限制以内的普通文件")
            self.left -= 1
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                self.receive(stream, path.name, location, 0, source=path)

    def scan(self, files, label):
        for self.index, source in enumerate(files, 1):
            self.remaining, self.left = MAX_EXPANDED, MAX_ENTRIES
            before = len(self.entries), len(self.errors)
            self.visit(Path(source), Path(source).name)
            if before == (len(self.entries), len(self.errors)):
                self.error(Path(source).name, "没有可接收文件")
        received = Counter(item["kind"] for item in self.entries)
        counts = {"members": len(self.entries), **{k: received[k] for k in ("new", "changed", "renamed", "duplicate")},
                  "errors": len(self.errors)}
        fingerprint = [(r["source"], r["location"], r["sha256"]) for r in self.entries + self.packages]
        digest = sources.text_sha256(json.dumps([fingerprint, self.errors], sort_keys=True))
        return {"batch": label or ("batch-" + digest[:12]), "digest": digest,
                "status": "failed" if not self.entries else ("partial" if self.errors else "ok"),
                "counts": counts, "entries": self.entries, "packages": self.packages, "errors": self.errors}


def run(project, files=(), *, batch=None, apply=False, verify=False, expect=None):
    if expect and not apply:
        raise ValueError("--expect 只用于将预览中的来件归档")
    if (verify and (batch or apply or files)) or (not verify and not files):
        raise ValueError("指定至少一个 --source，或仅用 --verify 检查归档")
    if batch is not None and (not batch.strip() or len(batch) > 120 or not batch.replace("　", " ").isprintable()):
        raise ValueError("请使用简短明确的批次标签")
    directory = _local(Path(project) / "intake")
    if apply:
        for source in files:
            try:
                original = _local(source)
            except (ValueError, OSError, RuntimeError):
                continue  # visit() will report this source and retain the independent ones.
            if directory.is_relative_to(original):
                raise ValueError("收件目录不能建在所选来源内部，请改用另一工作位置")
    with _writer(directory) if apply else nullcontext():
        manifest = directory / "manifest.json"
        initial = sources.sha256(_local(manifest)) if manifest.is_file() else None
        history = _load(directory)
        if verify:
            return _verify(directory, history)
        def preview_token(result):
            return hashlib.sha256(storage.encode([initial, result["batch"], result["digest"],
                                                  result["counts"]])).hexdigest()
        if expect and preview_token(_Intake(directory, history, False).scan(files, batch)) != expect:
            raise ArchiveError("来件或归档记录已变化，请先按新内容预览")
        result = _Intake(directory, history, apply).scan(files, batch)
        token = preview_token(result)
        if expect and expect != token:
            raise ArchiveError("归档期间输入变化，清单未更新，请先核对来源")
        replayed = any((b["batch"], b["digest"]) == (result["batch"], result["digest"]) for b in history["batches"])
        accepted = apply and bool(result["entries"])
        if accepted and not replayed:
            current = sources.sha256(_local(manifest)) if manifest.is_file() else None
            if initial != current:
                raise ArchiveError("收件期间归档清单已变化，保留现有记录，请重读后再试")
            history["batches"].append({**result, "received_at": datetime.now(timezone.utc).isoformat()})
            _save_manifest(directory, history)
        return {**result, "applied": accepted, "replayed": replayed, "preview_digest": token}
