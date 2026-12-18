"""処理結果のレポートと、Googleフォト側の削除候補リスト（CSV）の出力。

削除候補に載せるのは「HDD 上の実体が存在し、記録済みハッシュと一致した写真・動画」だけ。
Googleフォト上の削除は行わない（このツールは一切の削除 API を呼ばない）。
"""
from __future__ import annotations

import csv
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .db import DB
from .fsutil import human, sha256_file
from .ingest import is_media

_DUP_SUFFIX = re.compile(r"\(\d+\)(?=\.[^.]+$)")
_EDITED = re.compile(r"-(edited|編集済み)(?=\.[^.]+$)", re.I)


@dataclass
class RunSummary:
    new_files: int = 0
    new_bytes: int = 0
    duplicates: int = 0
    dup_bytes: int = 0
    archives_ok: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    delete_csv: Path | None = None
    delete_count: int = 0

    def text(self) -> str:
        lines = [
            f"新規保存: {self.new_files} ファイル / {human(self.new_bytes)}",
            f"重複のため保存しなかった: {self.duplicates} ファイル / {human(self.dup_bytes)}",
            f"処理したアーカイブ: {len(self.archives_ok)} 個",
        ]
        if self.delete_csv:
            lines.append(f"Googleフォト削除候補: {self.delete_count} 件 → {self.delete_csv}")
        if self.failures:
            lines.append("")
            lines.append(f"■ 失敗 {len(self.failures)} 件")
            lines += [f"  - {f}" for f in self.failures]
        if self.warnings:
            lines.append("")
            lines.append("■ 注意")
            lines += [f"  - {w}" for w in self.warnings]
        return "\n".join(lines)


def _lookup_sidecar(db: DB, member_dir: str, name: str):
    candidates = [name, _DUP_SUFFIX.sub("", name), _EDITED.sub("", name)]
    for title in dict.fromkeys(candidates):
        row = db.one("SELECT url, taken_ts FROM sidecars WHERE member_dir=? AND title=? "
                     "ORDER BY (url IS NULL) LIMIT 1", (member_dir, title))
        if row:
            return row
    return None


def write_delete_candidates(db: DB, msg_ids: list[str], out_dir: Path,
                            reverify: bool = True) -> tuple[Path | None, int, list[str]]:
    if not msg_ids:
        return None, 0, []
    ph = ",".join("?" * len(msg_ids))
    rows = db.q(f"SELECT * FROM occurrences WHERE msg_id IN ({ph}) ORDER BY member_dir, member_name",
                msg_ids)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"delete_candidates_{stamp}.csv"
    by_year = defaultdict(lambda: [0, 0])
    verified_cache: dict[str, bool] = {}
    warnings, count = [], 0
    # 同じ写真がアルバムと「Photos from YYYY」に重複して入るため、内容(SHA)ごとに1行にまとめ、
    # メタデータ（撮影日時・リンク）が見つかる出現箇所を優先する
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        if is_media(r["member_name"]):
            groups[r["sha256"]].append(r)

    with open(path, "x", newline="", encoding="utf-8-sig") as f:   # Excel で文字化けしない BOM 付き
        w = csv.writer(f)
        w.writerow(["撮影日時(UTC)", "ファイル名", "Takeout内フォルダ", "Googleフォトのリンク",
                    "HDD上の保存先", "サイズ(byte)", "SHA-256", "状態"])
        for sha, occ in groups.items():
            r = occ[0]
            stored = Path(r["stored_path"])
            key = r["stored_path"]
            if key not in verified_cache:
                ok = stored.exists() and stored.stat().st_size == r["size"]
                if ok and reverify:
                    ok = sha256_file(stored) == r["sha256"]
                verified_cache[key] = ok
            if not verified_cache[key]:
                warnings.append(f"HDD上で確認できないため削除候補から除外: {r['member']}")
                continue
            sc = None
            for o in sorted(occ, key=lambda o: not o["member_dir"].split("/")[-1].startswith("Photos from")):
                found = _lookup_sidecar(db, o["member_dir"], o["member_name"])
                if found and (sc is None or (found["url"] and not sc["url"])):
                    sc, r = found, o
                if sc and sc["url"]:
                    break
            outcome = "今回HDDへ保存" if any(o["outcome"] == "new" for o in occ) else "HDDに既に存在"
            taken = ""
            year = "不明"
            if sc and sc["taken_ts"]:
                dt = datetime.fromtimestamp(sc["taken_ts"], tz=timezone.utc)
                taken, year = dt.strftime("%Y-%m-%d %H:%M:%S"), str(dt.year)
            elif m := re.search(r"(19|20)\d{2}", r["member_dir"]):
                year = m.group(0)
            w.writerow([taken, r["member_name"], r["member_dir"], (sc["url"] if sc else "") or "",
                        str(stored), r["size"], sha, outcome])
            by_year[year][0] += 1
            by_year[year][1] += r["size"]
            count += 1

    summary = out_dir / f"delete_candidates_{stamp}_by_year.txt"
    with open(summary, "x", encoding="utf-8") as f:
        f.write("Googleフォト削除候補（HDDでハッシュ照合済み）年別集計\n")
        f.write("※ このツールは Googleフォトから何も削除しません。削除は手動で行ってください。\n\n")
        for y in sorted(by_year):
            n, b = by_year[y]
            f.write(f"{y}: {n} 件 / {human(b)}\n")
        f.write(f"\n合計: {count} 件 / {human(sum(v[1] for v in by_year.values()))}\n")
    return path, count, warnings[:50] + ([f"...他 {len(warnings) - 50} 件"] if len(warnings) > 50 else [])
