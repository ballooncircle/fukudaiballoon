"""zip の展開・ハッシュ重複排除・HDD への非上書き配置。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .db import DB
from .fsutil import CHUNK, move_noclobber, noclobber_candidates, safe_relpath, sha256_file

log = logging.getLogger(__name__)

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".bmp", ".tif",
             ".tiff", ".dng", ".raw", ".cr2", ".nef", ".arw", ".mp4", ".mov", ".m4v",
             ".3gp", ".avi", ".mkv", ".mts", ".wmv", ".webm", ".mpg"}


@dataclass
class IngestResult:
    archive: str
    new_files: int = 0
    new_bytes: int = 0
    duplicates: int = 0
    dup_bytes: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _strip_takeout_root(rel: Path) -> Path:
    # "Takeout/Google フォト/..." → "Google フォト/..."（エクスポート毎のルートは不要）
    parts = rel.parts
    if len(parts) > 1 and parts[0].lower() == "takeout":
        return Path(*parts[1:])
    return rel


def _parse_sidecar(data: bytes) -> dict | None:
    try:
        j = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(j, dict) or "title" not in j:
        return None
    ts = None
    for key in ("photoTakenTime", "creationTime"):
        v = j.get(key)
        if isinstance(v, dict) and str(v.get("timestamp", "")).isdigit():
            ts = int(v["timestamp"])
            break
    return {"title": str(j["title"]), "url": j.get("url"), "taken_ts": ts}


def _place(db: DB, tmp: Path, target: Path, sha: str, size: int) -> tuple[Path, bool]:
    """tmp を target（衝突時は 'name (n)'）に置く。同内容の既存ファイルがあればそれを使う。

    戻り値: (実体のパス, 新規に置いたか)
    """
    for cand in noclobber_candidates(target):
        if not cand.exists():
            move_noclobber(tmp, cand)
            return cand, True
        # 既存ファイル: 中身が同じなら（前回中断時など）索引に登録し直すだけ。上書きはしない
        if cand.stat().st_size == size:
            rec = db.file_by_path(cand)
            existing_sha = rec["sha256"] if rec else sha256_file(cand)
            if existing_sha == sha:
                if not rec:
                    db.add_file(sha, size, cand, cand.stat().st_mtime, "library")
                tmp.unlink()
                return cand, False
    raise AssertionError("unreachable")


def ingest_archive(zip_path: Path, db: DB, library: Path, staging: Path,
                   msg_id: str | None, run_id: int, verify: bool = True) -> IngestResult:
    res = IngestResult(archive=zip_path.name)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        res.errors.append(f"zip を開けません: {e}")
        return res

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            done = db.one("SELECT 1 FROM occurrences WHERE archive=? AND member=?",
                          (zip_path.name, info.filename))
            if done:
                continue  # 中断後の再実行
            rel = safe_relpath(info.filename)
            if rel is None:
                continue
            rel = _strip_takeout_root(rel)
            tmp = staging / f"{uuid.uuid4().hex}.part"
            h = hashlib.sha256()
            sidecar_buf = bytearray() if rel.suffix.lower() == ".json" and info.file_size < 1_000_000 else None
            try:
                with zf.open(info) as src, open(tmp, "xb") as dst:   # zipfile が CRC を検証する
                    while chunk := src.read(CHUNK):
                        h.update(chunk)
                        dst.write(chunk)
                        if sidecar_buf is not None:
                            sidecar_buf += chunk
            except (zipfile.BadZipFile, OSError, EOFError) as e:
                tmp.unlink(missing_ok=True)
                res.errors.append(f"{info.filename}: 展開失敗 ({e})")
                continue
            sha, size = h.hexdigest(), info.file_size

            if sidecar_buf is not None and (meta := _parse_sidecar(bytes(sidecar_buf))):
                db.x("INSERT OR REPLACE INTO sidecars(msg_id,member_dir,title,url,taken_ts) "
                     "VALUES (?,?,?,?,?)", (msg_id or "", rel.parent.as_posix(),
                                            meta["title"], meta["url"], meta["taken_ts"]),
                     commit=False)

            try:
                hits = [r for r in db.find_by_hash(sha) if Path(r["path"]).exists()]
                if hits:
                    tmp.unlink()
                    stored, outcome = Path(hits[0]["path"]), "duplicate"
                else:
                    stored, placed = _place(db, tmp, library / rel, sha, size)
                    if placed:
                        if verify and sha256_file(stored) != sha:
                            # 自分が今置いたファイルだけを撤去（既存ファイルには触れない）
                            os.unlink(stored)
                            raise OSError("書き込み後のハッシュ照合に失敗")
                        db.add_file(sha, size, stored, stored.stat().st_mtime, "library")
                        outcome = "new"
                    else:
                        outcome = "duplicate"
            except OSError as e:
                tmp.unlink(missing_ok=True)
                res.errors.append(f"{info.filename}: 保存失敗 ({e})")
                continue

            db.x("INSERT OR IGNORE INTO occurrences(msg_id,archive,member,member_dir,member_name,"
                 "sha256,size,stored_path,outcome,run_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (msg_id, zip_path.name, info.filename, rel.parent.as_posix(), rel.name,
                  sha, size, str(stored), outcome, run_id))
            if outcome == "new":
                res.new_files += 1
                res.new_bytes += size
            else:
                res.duplicates += 1
                res.dup_bytes += size
    return res


def scan_index(db: DB, roots: list[tuple[Path, str]], skip_dirs: set[Path],
               progress=None) -> tuple[int, int]:
    """既存ファイルのハッシュ索引を作る（読み取りのみ）。(新規索引数, 走査数) を返す。"""
    added = seen = 0
    skip = {p.resolve() for p in skip_dirs}
    for root, source in roots:
        if not root.exists():
            log.warning("索引対象が見つかりません: %s", root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and (dp / d).resolve() not in skip]
            for fn in filenames:
                p = dp / fn
                try:
                    st = p.stat()
                except OSError:
                    continue
                seen += 1
                rec = db.file_by_path(p)
                if rec and rec["size"] == st.st_size and rec["mtime"] == st.st_mtime:
                    continue
                try:
                    sha = sha256_file(p)
                except OSError as e:
                    log.warning("読めないファイル: %s (%s)", p, e)
                    continue
                db.add_file(sha, st.st_size, p, st.st_mtime, source)
                added += 1
                if progress and added % 500 == 0:
                    progress(added, seen)
    return added, seen


def is_media(name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in MEDIA_EXT


def now() -> float:
    return time.time()
