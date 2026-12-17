"""Local writes for new artifacts and guarded updates to the working index."""
from contextlib import contextmanager
from pathlib import Path
import json
import os
import sys
import tempfile


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def local_path(path):
    """Keep explicit local paths, including relative evidence references, off user-created links."""
    path = Path(path).absolute()
    for part in reversed((path, *path.parents)):
        if part.is_symlink():
            # macOS creates temporary directories under these OS-managed aliases.
            if sys.platform == "darwin" and str(part) in ("/tmp", "/var") and part.resolve() == Path("/private") / part.name:
                continue
            raise ValueError("路径包含符号链接")
    return path.resolve()


def private_path(path):
    path = local_path(path)
    if (path.is_relative_to(Path(__file__).resolve().parents[1])
            or any(p.name == ".git" or (p / ".git").exists() for p in (path, *path.parents))):
        raise ValueError("请将业务文件存放在 Skill 和代码仓库以外的内部目录")
    return path


def write(path, data, *, replace=False):
    with publish(path, replace=replace) as target:
        target.write(data)


@contextmanager
def publish(path, *, replace=False):
    """Publish complete bytes only. A concurrently created destination wins."""
    path = private_path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = path.stat() if replace and path.exists() else None
    if previous and not path.is_file():
        raise ValueError("只能更新已有的普通工作文件")
    fd, tmp = tempfile.mkstemp(prefix=".bid-", dir=path.parent)
    try:
        with os.fdopen(fd, "w+b") as target:
            yield target
            target.flush()
            os.fsync(target.fileno())
        private_path(path)
        if previous:
            current = path.stat()
            if not os.path.samestat(previous, current) or previous.st_ctime_ns != current.st_ctime_ns:
                raise ValueError("工作文件在写入前已变化，先重读")
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def new_directory(path):
    """Keep related files together. A failed build publishes no usable-looking subset."""
    dest = private_path(path)
    if dest.exists():
        raise FileExistsError("输出目录已存在，请使用新的内部目录")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".bid-", dir=dest.parent) as temp:
        folder = Path(temp) / "bundle"
        yield folder
        with project_guard(dest.parent):
            if dest.exists() or dest.is_symlink():
                raise FileExistsError("输出目录已存在，停止发布")
            folder.chmod(0o700)
            folder.rename(dest)


@contextmanager
def project_guard(directory):
    """Single-machine lock. Shared-drive users still need a designated editor."""
    try:
        import fcntl
    except ImportError as error:
        raise ValueError("本机不支持工作清单写锁，可继续只读接续") from error
    fd = os.open(private_path(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("另一会话正在更新工作清单，请先重读") from error
        yield
    finally:
        os.close(fd)
