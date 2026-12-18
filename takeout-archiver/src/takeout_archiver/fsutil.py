"""ファイル操作の安全装置: 上書きしない配置、ハッシュ、空き容量、多重起動ロック。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath

CHUNK = 4 * 1024 * 1024
_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def safe_relpath(member: str) -> Path | None:
    """zip メンバー名を安全な相対パスへ。'..' や絶対パス（zip slip）を除去する。"""
    parts = []
    for p in PurePosixPath(member.replace("\\", "/")).parts:
        if p in ("", ".", "..", "/") or re.fullmatch(r"[A-Za-z]:", p):
            continue
        p = _INVALID.sub("_", p).rstrip(" .") or "_"
        if p.split(".")[0].upper() in _RESERVED:
            p = "_" + p
        parts.append(p)
    return Path(*parts) if parts else None


def noclobber_candidates(target: Path):
    """target, 'name (1).ext', 'name (2).ext', ... を順に返す。"""
    yield target
    stem, suffix = target.stem, target.suffix
    n = 1
    while True:
        yield target.with_name(f"{stem} ({n}){suffix}")
        n += 1


def move_noclobber(src: Path, dst: Path) -> None:
    """src を dst へ移動する。dst が存在する場合は絶対に上書きせず FileExistsError。

    同一ボリューム内: hardlink(失敗時は存在確認+rename) / 別ボリューム: 'xb' で新規作成してコピー。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(dst)
    try:
        os.link(src, dst)          # 既存なら必ず失敗する = 原子的な非上書き
        os.unlink(src)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # 別ボリューム / exFAT 等 hardlink 非対応 → 下の方法へ
    if _same_volume(src, dst):
        if dst.exists():
            raise FileExistsError(dst)
        # Windows の rename は既存先で必ず失敗する。POSIX は多重起動をロックで
        # 防いでいるので、存在確認直後の rename で上書きは起きない。
        os.rename(src, dst)
        return
    with open(src, "rb") as fi, open(dst, "xb") as fo:   # 'x' = 既存なら失敗
        shutil.copyfileobj(fi, fo, CHUNK)
    shutil.copystat(src, dst)
    if os.path.getsize(src) != os.path.getsize(dst):
        os.unlink(dst)
        raise OSError(f"コピー後のサイズ不一致: {dst}")
    os.unlink(src)


def _same_volume(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b.parent).st_dev
    except OSError:
        return False


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


class SingleInstanceLock:
    """OS のファイルロック。プロセスが落ちれば自動で解放される。"""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise RuntimeError("別の takeout-archiver が実行中です") from None
        return self

    def __exit__(self, *exc):
        try:
            if sys.platform == "win32":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()
