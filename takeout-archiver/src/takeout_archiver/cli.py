"""コマンドライン入口。

  takeout-archiver auth      Gmail の OAuth 認証（初回・失効時）
  takeout-archiver check     設定・HDD・Gmail 接続の確認
  takeout-archiver inspect   Takeout メールの解析結果を表示（ダウンロードはしない）
  takeout-archiver run       本処理（スケジューラから起動）
  takeout-archiver scan      HDD 既存ファイルのハッシュ索引を作り直す
  takeout-archiver ingest Z  手元の zip を取り込む（元の zip は削除しない）
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
import time
from pathlib import Path

from .config import Config, default_config_path, load_config


def _setup_logging(cfg: Config | None, verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if cfg:
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            cfg.log_dir / "takeout-archiver.log", maxBytes=5_000_000, backupCount=5,
            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("googleapiclient").setLevel(logging.WARNING)


def cmd_auth(cfg: Config, _args) -> int:
    from .gmail import authorize
    authorize(cfg.client_secret_file, cfg.notify_email)
    print("認証しました。リフレッシュトークンは OS の資格情報ストアに保存されています。")
    return 0


def cmd_check(cfg: Config, _args) -> int:
    from .fsutil import free_bytes, human
    from .gmail import AuthRequired, Gmail, load_credentials
    rc = 0
    print(f"保存先     : {cfg.hdd_root}")
    if cfg.hdd_root.is_dir():
        print(f"  空き容量 : {human(free_bytes(cfg.hdd_root))}")
    else:
        print("  ✗ 見つかりません（HDD 接続とフォルダ作成を確認してください）")
        rc = 1
    print(f"ダウンロード: {cfg.downloads_dir} {'✓' if cfg.downloads_dir.is_dir() else '✗'}")
    for d in cfg.existing_dirs:
        print(f"既存参照   : {d} {'✓' if d.is_dir() else '✗'}")
    try:
        g = Gmail(load_credentials(cfg.client_secret_file, cfg.notify_email))
        prof = g.svc.users().getProfile(userId="me").execute()
        print(f"Gmail      : ✓ 接続OK（メッセージ数 {prof.get('messagesTotal')}）")
    except AuthRequired as e:
        print(f"Gmail      : ✗ {e}")
        rc = 1
    return rc


def cmd_inspect(cfg: Config, args) -> int:
    from .gmail import Gmail, load_credentials
    from .pipeline import fetch_takeout_mails
    g = Gmail(load_credentials(cfg.client_secret_file, cfg.notify_email))
    mails = fetch_takeout_mails(g, cfg)
    if not mails:
        print(f"該当メールなし（検索条件: {cfg.gmail_query}）")
    for mail, p in mails:
        print("=" * 70)
        print(f"件名   : {mail.subject}")
        print(f"受信   : {time.strftime('%Y-%m-%d %H:%M', time.localtime(mail.received_at))}"
              f"（期限 {time.strftime('%Y-%m-%d %H:%M', time.localtime(mail.received_at + cfg.link_valid_days * 86400))}）")
        print(f"判定   : takeout={p.is_takeout} 完了通知={p.is_ready} {p.reason}")
        print(f"方式   : {p.mode}  ジョブID={p.job_id}  パート数={p.part_count or '不明'}")
        for i, u in sorted(p.part_urls.items())[: args.limit]:
            print(f"  part {i + 1:03d}: {u}")
        if len(p.part_urls) > args.limit:
            print(f"  ...他 {len(p.part_urls) - args.limit} 件")
        print(f"管理ページ: {p.manage_url}")
    return 0


def cmd_run(cfg: Config, _args) -> int:
    from .pipeline import Pipeline
    try:
        return Pipeline(cfg).run()
    except Exception as e:  # 想定外のエラーも必ず通知する
        logging.exception("予期しないエラー")
        from .notify import desktop
        desktop("Takeout取り込み: エラー", f"{type(e).__name__}: {e}")
        return 1


def cmd_scan(cfg: Config, _args) -> int:
    from .db import DB
    from .fsutil import SingleInstanceLock
    from .ingest import scan_index
    if not cfg.hdd_root.is_dir():
        print(f"保存先が見つかりません: {cfg.hdd_root}")
        return 1
    cfg.ensure_hdd_layout()
    with SingleInstanceLock(cfg.state_dir / "lock"):
        db = DB(cfg.db_path)
        roots = [(cfg.library_dir, "library")] + [(d, "existing") for d in cfg.existing_dirs]
        added, seen = scan_index(db, roots, {cfg.state_dir},
                                 progress=lambda a, s: print(f"  索引 {a} / 走査 {s}", flush=True))
        (cfg.state_dir / "indexed").write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        print(f"完了: 新規索引 {added} / 走査 {seen}")
    return 0


def cmd_ingest(cfg: Config, args) -> int:
    from .db import DB
    from .fsutil import SingleInstanceLock, human
    from .ingest import ingest_archive
    if not cfg.hdd_root.is_dir():
        print(f"保存先が見つかりません: {cfg.hdd_root}")
        return 1
    cfg.ensure_hdd_layout()
    rc = 0
    with SingleInstanceLock(cfg.state_dir / "lock"):
        db = DB(cfg.db_path)
        run_id = db.start_run()
        for z in args.zips:
            res = ingest_archive(Path(z), db, cfg.library_dir, cfg.staging_dir, None, run_id,
                                 verify=cfg.verify_after_write)
            print(f"{res.archive}: 新規 {res.new_files} ({human(res.new_bytes)}) / 重複 {res.duplicates}")
            for e in res.errors:
                print(f"  ✗ {e}")
                rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="takeout-archiver", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=None, help=f"設定ファイル（既定: {default_config_path()}）")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth")
    sub.add_parser("check")
    sp = sub.add_parser("inspect")
    sp.add_argument("--limit", type=int, default=10)
    sub.add_parser("run")
    sub.add_parser("scan")
    sp = sub.add_parser("ingest")
    sp.add_argument("zips", nargs="+")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (FileNotFoundError, ValueError) as e:
        print(e, file=sys.stderr)
        return 2
    _setup_logging(cfg, args.verbose)
    return {"auth": cmd_auth, "check": cmd_check, "inspect": cmd_inspect, "run": cmd_run,
            "scan": cmd_scan, "ingest": cmd_ingest}[args.cmd](cfg, args)
