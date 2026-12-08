"""派单和守卫共用的私有目录、文件锁和原子更新。"""

import fcntl
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


def data_root():
    for name in ("PLUGIN_DATA", "COMMANDER_DATA_DIR"):
        if value := os.environ.get(name):
            return Path(value).expanduser().resolve()
    return Path.home() / ".local" / "state" / "antigravity-commander"


def private_directory(path):
    """逐级创建缺失目录，已有目标目录必须属于当前用户且不可供他人访问。"""
    if not path.parent.exists():
        private_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f"数据目录须由当前用户拥有且不能是符号链接：{path}")
    if info.st_mode & 0o077:
        raise PermissionError(f"数据目录须为私有目录，请选用权限为 0700 的新目录：{path}")
    path.chmod(0o700)
    return path


@contextmanager
def exclusive_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def atomic_text(path, content):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
    ) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
