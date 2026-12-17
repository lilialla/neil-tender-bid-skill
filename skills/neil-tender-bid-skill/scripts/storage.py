"""Local writes for new artifacts and guarded updates to the working index."""
from contextlib import contextmanager
from pathlib import Path
import json
import os
import tempfile


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def write(path, data, *, replace=False):
    with publish(path, replace=replace) as target:
        target.write(data)


@contextmanager
def publish(path, *, replace=False):
    """Publish complete bytes only. A concurrently created destination wins."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bid-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            yield target
            target.flush()
            os.fsync(target.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def project_guard(directory):
    """Single-machine lock. Shared-drive users still need a designated editor."""
    try:
        import fcntl
    except ImportError as error:
        raise ValueError("本机不支持工作清单写锁，可继续只读接续") from error
    fd = os.open(directory, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("另一会话正在更新工作清单，请先重读") from error
        yield
    finally:
        os.close(fd)
