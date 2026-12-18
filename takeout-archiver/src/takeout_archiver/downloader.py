"""ダウンロード: 利用者の普段のブラウザで公式のダウンロードリンクを開き、
ダウンロードフォルダに完成した zip を HDD へ移して取り込む。

ブラウザ自動操作（Playwright 等）やセッションCookieの抜き出しは使わない。
Google の再認証（パスワード確認）が出た場合は利用者がそのブラウザで応じる。
"""
from __future__ import annotations

import calendar
import logging
import subprocess
import sys
import time
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .db import DB
from .fsutil import move_noclobber, noclobber_candidates
from .mailparse import parse_archive_name

log = logging.getLogger(__name__)
PARTIAL_SUFFIXES = (".crdownload", ".part", ".download", ".partial", ".tmp")
POLL_SECONDS = 15


def open_in_browser(url: str, browser: str = "") -> None:
    log.info("ブラウザで開く: %s", url)
    if browser and sys.platform == "darwin":
        names = {"chrome": "Google Chrome", "firefox": "Firefox", "safari": "Safari",
                 "edge": "Microsoft Edge"}
        subprocess.run(["open", "-a", names.get(browser.lower(), browser), url], check=False)
        return
    if browser and sys.platform == "win32":
        exe = {"chrome": "chrome", "firefox": "firefox", "edge": "msedge"}.get(browser.lower(), browser)
        subprocess.run(["cmd", "/c", "start", "", exe, url], check=False)
        return
    webbrowser.open(url, new=2)


def downloads_in_progress(downloads: Path, within_seconds: float = 300) -> bool:
    """ブラウザの書きかけファイルが最近更新されていれば True（タイムアウトを延長する）。"""
    now = time.time()
    try:
        for p in downloads.iterdir():
            if p.name.lower().endswith(PARTIAL_SUFFIXES):
                try:
                    if now - p.stat().st_mtime < within_seconds:
                        return True
                except OSError:
                    pass
    except OSError:
        pass
    return False


def completed_archives(folder: Path, newer_than: float | None = None) -> list[Path]:
    """完成済みの takeout-*.zip（サイズが安定し zip として開ける）を返す。"""
    out = []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return out
    for p in entries:
        if not p.is_file() or not parse_archive_name(p.name):
            continue
        try:
            st1 = p.stat()
            if newer_than and st1.st_mtime < newer_than:
                continue  # 今回の処理より前からあったファイルには触れない
            if time.time() - st1.st_mtime < 10:
                continue
            time.sleep(1)
            if p.stat().st_size != st1.st_size:
                continue
            if not zipfile.is_zipfile(p):
                continue
        except OSError:
            continue
        out.append(p)
    return sorted(out)


def move_to_archives(src: Path, archives_dir: Path) -> Path:
    for cand in noclobber_candidates(archives_dir / src.name):
        if not cand.exists():
            move_noclobber(src, cand)
            return cand
    raise AssertionError


@dataclass
class DownloadEvents:
    arrived: list[tuple[str, int, Path]] = field(default_factory=list)  # (msg_id, index, path)
    failed: list[tuple[str, int, str]] = field(default_factory=list)


def match_job(db: DB, ts: str) -> str | None:
    """アーカイブ名のタイムスタンプから対応するメール（ジョブ）を特定する。"""
    row = db.one("SELECT msg_id FROM jobs WHERE archive_ts=?", (ts,))
    if row:
        return row["msg_id"]
    t = calendar.timegm(time.strptime(ts, "%Y%m%dT%H%M%SZ"))
    # エクスポート開始時刻 ≦ 完了メール受信時刻。その差が最小で未確定のジョブを選ぶ
    row = db.one("SELECT msg_id FROM jobs WHERE archive_ts IS NULL AND received_at >= ? "
                 "AND received_at <= ? ORDER BY received_at ASC LIMIT 1",
                 (t - 3600, t + 10 * 86400))
    if row:
        db.x("UPDATE jobs SET archive_ts=? WHERE msg_id=?", (ts, row["msg_id"]))
        return row["msg_id"]
    return None


class DownloadManager:
    def __init__(self, cfg: Config, db: DB, notify):
        self.cfg, self.db, self.notify = cfg, db, notify

    # ---- パートの状態遷移 ----
    def _active_parts(self):
        return self.db.q(
            "SELECT p.*, j.expires_at FROM parts p JOIN jobs j USING(msg_id) "
            "WHERE p.status IN ('pending','opened') AND j.status='pending' "
            "ORDER BY j.received_at, p.part_index")

    def _expire(self) -> None:
        now = time.time()
        for j in self.db.q("SELECT msg_id FROM jobs WHERE status='pending' AND expires_at < ?", (now,)):
            self.db.x("UPDATE parts SET status='expired' WHERE msg_id=? AND status IN ('pending','opened')",
                      (j["msg_id"],))

    def _open(self, part) -> None:
        open_in_browser(part["url"], self.cfg.browser)
        self.db.x("UPDATE parts SET status='opened', opened_at=?, attempts=attempts+1 "
                  "WHERE msg_id=? AND part_index=?",
                  (time.time(), part["msg_id"], part["part_index"]))

    def _check_timeouts(self, ev: DownloadEvents) -> None:
        if downloads_in_progress(self.cfg.downloads_dir):
            return
        now = time.time()
        for p in self.db.q("SELECT * FROM parts WHERE status='opened'"):
            limit = (self.cfg.probe_timeout_minutes if p["probe"] else self.cfg.part_timeout_minutes) * 60
            if now - (p["opened_at"] or now) < limit:
                continue
            if p["probe"]:
                # パート数不明時の存在確認: 前のパートが届いていて、この番号が来ない → 終端とみなす
                self.db.x("UPDATE parts SET status='not_exist' WHERE msg_id=? AND part_index=?",
                          (p["msg_id"], p["part_index"]))
                continue
            if p["attempts"] <= self.cfg.max_retries:
                log.warning("パート %d がタイムアウト。開き直します (%d回目)", p["part_index"] + 1, p["attempts"])
                self.db.x("UPDATE parts SET status='pending' WHERE msg_id=? AND part_index=?",
                          (p["msg_id"], p["part_index"]))
            else:
                err = f"{p['attempts']}回試行してもダウンロードされませんでした"
                self.db.x("UPDATE parts SET status='failed', error=? WHERE msg_id=? AND part_index=?",
                          (err, p["msg_id"], p["part_index"]))
                ev.failed.append((p["msg_id"], p["part_index"], err))

    def _collect(self, ev: DownloadEvents, on_archive) -> None:
        # 対象メールの受信以降に完成したファイルだけを扱う（それ以前からあるファイルには触れない）
        row = self.db.one("SELECT MIN(received_at) AS t FROM jobs WHERE status='pending'")
        if not row or row["t"] is None:
            return
        for src in completed_archives(self.cfg.downloads_dir, newer_than=row["t"]):
            ts, idx = parse_archive_name(src.name)
            msg_id = match_job(self.db, ts)
            if not msg_id:
                log.info("対応するメールが無い Takeout ファイルは触りません: %s", src)
                continue
            dst = move_to_archives(src, self.cfg.archives_dir)
            log.info("HDD へ移動: %s", dst)
            self.db.x("INSERT OR IGNORE INTO parts(msg_id,part_index,status,probe) VALUES (?,?, 'opened',0)",
                      (msg_id, idx))
            self.db.x("UPDATE parts SET status='downloaded', archive_path=? WHERE msg_id=? AND part_index=?",
                      (str(dst), msg_id, idx))
            ev.arrived.append((msg_id, idx, dst))
            self._extend_probe(msg_id, idx)
            on_archive(msg_id, idx, dst)

    def _extend_probe(self, msg_id: str, idx: int) -> None:
        job = self.db.one("SELECT * FROM jobs WHERE msg_id=?", (msg_id,))
        if not job or job["mode"] != "probe" or not job["job_id"]:
            return
        from .mailparse import build_part_url
        nxt = idx + 1
        user = self.db.one("SELECT url FROM parts WHERE msg_id=? AND part_index=0", (msg_id,))
        from urllib.parse import parse_qs, urlparse
        u = parse_qs(urlparse(user["url"]).query).get("user", [None])[0] if user and user["url"] else None
        self.db.x("INSERT OR IGNORE INTO parts(msg_id,part_index,url,probe,status) VALUES (?,?,?,1,'pending')",
                  (msg_id, nxt, build_part_url(job["job_id"], nxt, u)))

    def run(self, on_archive) -> DownloadEvents:
        """未完了パートが無くなるまで: ブラウザで開く → 到着を待つ → 取り込む。"""
        ev = DownloadEvents()
        deadline = time.time() + self.cfg.max_wait_hours * 3600
        announced = False
        last_activity, last_seen = time.time(), None
        while time.time() < deadline:
            self._expire()
            self._collect(ev, on_archive)
            self._check_timeouts(ev)
            active = self._active_parts()
            if ev.arrived and ev.arrived[-1][2] != last_seen:
                last_seen, last_activity = ev.arrived[-1][2], time.time()
            if downloads_in_progress(self.cfg.downloads_dir):
                last_activity = time.time()
            if not active:
                # 手動モードのジョブは、利用者のクリックで届くファイルをしばらく待つ
                manual = self.db.one("SELECT 1 FROM jobs WHERE status='pending' AND mode='manual'")
                if manual and time.time() - last_activity < self.cfg.part_timeout_minutes * 60:
                    time.sleep(POLL_SECONDS)
                    continue
                break
            opened = sum(1 for p in active if p["status"] == "opened")
            for p in active:
                if opened >= self.cfg.open_parallel:
                    break
                if p["status"] == "pending" and p["url"]:
                    self._open(p)
                    opened += 1
                    if not announced:
                        self.notify("Takeout のダウンロードを開始しました",
                                    "ブラウザでダウンロードが始まらない場合は、表示された Google の"
                                    "本人確認（パスワード入力）に応じてください。")
                        announced = True
            time.sleep(POLL_SECONDS)
        else:
            for p in self._active_parts():
                ev.failed.append((p["msg_id"], p["part_index"], "全体の待ち時間上限に達しました（次回起動時に再開）"))
        # 処理が終わる前に到着した分も拾う
        self._collect(ev, on_archive)
        return ev
