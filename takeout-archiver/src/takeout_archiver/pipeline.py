"""1回分の処理: メール検知 → ダウンロード → 展開・重複排除 → レポート・通知。

PC が常時起動でなくても、起動のたびに「直近30日のTakeoutメールのうち未処理のもの」を
拾い直すので取りこぼさない（処理状態は HDD 上の SQLite に記録）。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from .config import Config
from .db import DB
from .downloader import DownloadManager, match_job, open_in_browser
from .fsutil import SingleInstanceLock, free_bytes, human
from .gmail import AuthRequired, Gmail, load_credentials
from .ingest import ingest_archive, scan_index
from .mailparse import parse_archive_name, parse_takeout_mail
from .notify import Notifier
from .report import RunSummary, write_delete_candidates

log = logging.getLogger(__name__)
DAY = 86400


def fetch_takeout_mails(gmail: Gmail, cfg: Config):
    out = []
    for mid in gmail.search(cfg.gmail_query):
        mail = gmail.get(mid)
        parsed = parse_takeout_mail(mail.subject, mail.sender, mail.body_html, mail.body_text)
        out.append((mail, parsed))
    return out


def _hdd_available(cfg: Config) -> bool:
    # 保存先フォルダ自体が存在することを条件にする（未接続時に内蔵ディスクへ作ってしまう事故を防ぐ）
    return cfg.hdd_root.is_dir()


class Pipeline:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.notifier = Notifier()
        self.summary = RunSummary()
        self.db: DB | None = None
        self.run_id = 0

    # ------------------------------------------------------------------
    def run(self) -> int:
        cfg = self.cfg
        try:
            creds = load_credentials(cfg.client_secret_file, cfg.notify_email)
        except AuthRequired as e:
            self.notifier.quick("Takeout取り込み: 要再認証", str(e))
            return 2
        gmail = Gmail(creds)
        if cfg.notify_email:
            self.notifier.gmail = gmail

        mails = [(m, p) for m, p in fetch_takeout_mails(gmail, cfg) if p.is_ready]
        log.info("Takeout 完了メール: %d 通", len(mails))

        if not _hdd_available(cfg):
            self._warn_hdd_missing(mails)
            return 3

        cfg.ensure_hdd_layout()
        with SingleInstanceLock(cfg.state_dir / "lock"):
            self.db = DB(cfg.db_path)
            self.run_id = self.db.start_run()
            try:
                return self._run_locked(mails)
            finally:
                self.db.finish_run(self.run_id, self.summary.text())
                self.db.close()

    # ------------------------------------------------------------------
    def _warn_hdd_missing(self, mails) -> None:
        now = time.time()
        soon = [m for m, _ in mails if now < m.received_at + self.cfg.link_valid_days * DAY]
        if soon:
            left = min(m.received_at + self.cfg.link_valid_days * DAY - now for m in soon) / DAY
            self.notifier.full("外付けHDDが見つかりません",
                               f"Takeout のリンク期限まで残り約 {left:.1f} 日です。HDDを接続してください。",
                               f"保存先 {self.cfg.hdd_root} が見つかりません。\n"
                               f"未処理の可能性がある Takeout メールが {len(soon)} 通あります。\n"
                               f"リンク期限まで残り約 {left:.1f} 日。HDDを接続してPCを再起動するか、"
                               f"`takeout-archiver run` を実行してください。")
        else:
            log.info("HDD 未接続（処理対象のメールなし）")

    def _run_locked(self, mails) -> int:
        cfg, db = self.cfg, self.db
        self._first_time_index()
        new_jobs = self._register_jobs(mails)
        self._ingest_inbox()
        self._resume_downloaded()

        pending = db.q("SELECT * FROM jobs WHERE status='pending'")
        if pending:
            free = free_bytes(cfg.hdd_root)
            if free < cfg.min_free_gb * 1024 ** 3:
                self.summary.failures.append(
                    f"HDD の空き容量不足（{human(free)}）。ダウンロードを中止しました")
            else:
                for j in pending:
                    if j["mode"] == "manual" and j["msg_id"] in new_jobs:
                        open_in_browser(j["manage_url"], cfg.browser)
                        self.notifier.quick(
                            "Takeout: 手動クリックが必要です",
                            "メールからパート一覧を特定できませんでした。開いたページで各ダウンロード"
                            "ボタンを押してください。完了したファイルは自動で取り込みます。")
                ev = DownloadManager(cfg, db, self.notifier.quick).run(self._on_archive)
                for msg_id, idx, err in ev.failed:
                    self.summary.failures.append(f"パート {idx + 1:03d} のダウンロード失敗: {err}")

        finished = self._finalize_jobs()
        if finished:
            path, count, warns = write_delete_candidates(db, finished, cfg.reports_dir)
            self.summary.delete_csv, self.summary.delete_count = path, count
            self.summary.warnings += warns
        self._expiry_warnings()
        self._report()
        return 1 if self.summary.failures else 0

    # ------------------------------------------------------------------
    def _first_time_index(self) -> None:
        marker = self.cfg.state_dir / "indexed"
        if marker.exists():
            return
        self.notifier.quick("Takeout取り込み", "初回のみ、HDD上の既存ファイルのハッシュ索引を作成します（時間がかかります）")
        roots = [(self.cfg.library_dir, "library")] + [(d, "existing") for d in self.cfg.existing_dirs]
        added, seen = scan_index(self.db, roots, skip_dirs={self.cfg.state_dir})
        log.info("索引作成: %d / %d ファイル", added, seen)
        marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))

    def _register_jobs(self, mails) -> set[str]:
        db, cfg, now = self.db, self.cfg, time.time()
        new = set()
        for mail, p in mails:
            if db.one("SELECT 1 FROM jobs WHERE msg_id=?", (mail.msg_id,)):
                continue
            expires = mail.received_at + cfg.link_valid_days * DAY
            status = "pending" if now < expires else "expired"
            db.x("INSERT INTO jobs(msg_id,received_at,expires_at,subject,job_id,mode,manage_url,"
                 "status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (mail.msg_id, mail.received_at, expires, mail.subject, p.job_id, p.mode,
                  p.manage_url, status, now))
            for idx, url in p.part_urls.items():
                db.x("INSERT OR IGNORE INTO parts(msg_id,part_index,url,probe,status) VALUES (?,?,?,?,?)",
                     (mail.msg_id, idx, url, 1 if (p.mode == "probe" and idx > 0) else 0,
                      "pending" if status == "pending" else "expired"))
            new.add(mail.msg_id)
            log.info("新しい Takeout ジョブ: %s mode=%s parts=%s", mail.subject, p.mode,
                     len(p.part_urls) or "不明")
            if status == "expired":
                self.summary.failures.append(
                    f"「{mail.subject}」はリンク期限（受信から{cfg.link_valid_days}日）を過ぎていたため取得できません")
        return new

    def _ingest_inbox(self) -> None:
        """inbox/ に手動で置かれた zip を取り込む（元ファイルは削除しない）。"""
        for z in sorted(self.cfg.inbox_dir.glob("*.zip")):
            size = z.stat().st_size
            if self.db.one("SELECT 1 FROM archives WHERE name=? AND size=? AND status='ingested'",
                           (z.name, size)):
                continue
            parsed = parse_archive_name(z.name)
            msg_id = match_job(self.db, parsed[0]) if parsed else None
            ok = self._ingest(z, msg_id)
            if ok and parsed and msg_id:
                self.db.x("INSERT OR REPLACE INTO parts(msg_id,part_index,status,archive_path,attempts) "
                          "VALUES (?,?,'ingested',?,0)", (msg_id, parsed[1], str(z)))

    def _resume_downloaded(self) -> None:
        """前回、ダウンロード済みで展開前に終了したパートを取り込む。"""
        for p in self.db.q("SELECT * FROM parts WHERE status='downloaded'"):
            path = Path(p["archive_path"] or "")
            if path.is_file():
                self._on_archive(p["msg_id"], p["part_index"], path)
            else:
                self.db.x("UPDATE parts SET status='pending' WHERE msg_id=? AND part_index=?",
                          (p["msg_id"], p["part_index"]))

    def _ingest(self, zip_path: Path, msg_id: str | None) -> bool:
        size = zip_path.stat().st_size
        if free_bytes(self.cfg.hdd_root) < size * 1.05 + 1024 ** 3:  # 写真は圧縮が効かないため展開後≒zipサイズ
            self.summary.failures.append(f"{zip_path.name}: 展開に必要な空き容量が足りません")
            return False
        log.info("展開・重複チェック: %s (%s)", zip_path.name, human(size))
        res = ingest_archive(zip_path, self.db, self.cfg.library_dir, self.cfg.staging_dir,
                             msg_id, self.run_id, verify=self.cfg.verify_after_write)
        s = self.summary
        s.new_files += res.new_files
        s.new_bytes += res.new_bytes
        s.duplicates += res.duplicates
        s.dup_bytes += res.dup_bytes
        status = "ingested" if res.ok else "failed"
        self.db.x("INSERT OR REPLACE INTO archives(name,size,msg_id,status,error,processed_at) "
                  "VALUES (?,?,?,?,?,?)", (zip_path.name, size, msg_id, status,
                                           "\n".join(res.errors[:20]) or None, time.time()))
        if res.ok:
            s.archives_ok.append(zip_path.name)
        else:
            s.failures += [f"{zip_path.name}: {e}" for e in res.errors[:20]]
            if len(res.errors) > 20:
                s.failures.append(f"{zip_path.name}: ...他 {len(res.errors) - 20} 件")
        return res.ok

    def _on_archive(self, msg_id: str, idx: int, path: Path) -> None:
        ok = self._ingest(path, msg_id)
        db = self.db
        if ok:
            db.x("UPDATE parts SET status='ingested', error=NULL WHERE msg_id=? AND part_index=?",
                 (msg_id, idx))
            if not self.cfg.keep_archives:
                # 全メンバーの保存・照合が済んだ、今回ダウンロードした zip のみ削除する
                path.unlink()
                log.info("検証済みのため zip を削除: %s", path.name)
            return
        part = db.one("SELECT * FROM parts WHERE msg_id=? AND part_index=?", (msg_id, idx))
        if part and part["url"] and part["attempts"] <= self.cfg.max_retries:
            # 壊れた zip（CRC エラー等）は再ダウンロード。壊れたファイルは archives/ に残す
            bad = path.with_name(path.name + ".broken")
            if not bad.exists():
                path.rename(bad)
            db.x("UPDATE parts SET status='pending' WHERE msg_id=? AND part_index=?", (msg_id, idx))
            log.warning("パート %d を再ダウンロードします", idx + 1)
        else:
            db.x("UPDATE parts SET status='failed', error='展開に失敗' WHERE msg_id=? AND part_index=?",
                 (msg_id, idx))

    def _finalize_jobs(self) -> list[str]:
        db, now, finished = self.db, time.time(), []
        for j in db.q("SELECT * FROM jobs WHERE status='pending'"):
            parts = db.q("SELECT status FROM parts WHERE msg_id=?", (j["msg_id"],))
            st = [p["status"] for p in parts]
            got = st.count("ingested")
            if j["mode"] == "manual":
                if now < j["expires_at"]:
                    continue  # 手動ジョブは期限まで到着を待つ
                new = "done" if got else "expired"
            elif any(s in ("pending", "opened", "downloaded") for s in st):
                continue
            elif st and all(s in ("ingested", "not_exist") for s in st) and got:
                new = "done"
            elif got:
                new = "partial"
            elif "expired" in st:
                new = "expired"
            else:
                new = "failed"
            db.x("UPDATE jobs SET status=? WHERE msg_id=?", (new, j["msg_id"]))
            log.info("ジョブ %s → %s (%d パート取り込み)", j["subject"], new, got)
            if new == "expired":
                self.summary.failures.append(f"「{j['subject']}」: リンク期限切れで一部/全部を取得できませんでした")
            if got:
                finished.append(j["msg_id"])
        return finished

    def _expiry_warnings(self) -> None:
        now = time.time()
        for j in self.db.q("SELECT * FROM jobs WHERE status='pending'"):
            left = (j["expires_at"] - now) / DAY
            self.summary.warnings.append(
                f"「{j['subject']}」は未完了です（リンク期限まで残り約 {left:.1f} 日）。"
                "PC と HDD を接続したままにするか `takeout-archiver run` を実行してください。")

    def _report(self) -> None:
        s = self.summary
        nothing = not (s.new_files or s.duplicates or s.failures or s.warnings)
        if nothing:
            log.info("処理対象なし")
            return
        body = s.text()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (self.cfg.reports_dir / f"run_{stamp}.txt").write_text(body, encoding="utf-8")
        title = "Takeout取り込み: 失敗あり" if s.failures else "Takeout取り込み完了"
        short = f"新規 {s.new_files} 件 / {human(s.new_bytes)}" + (
            f"、失敗 {len(s.failures)} 件" if s.failures else "")
        self.notifier.full(title, short, body)
