"""設定ファイル（TOML）の読み込み。認証情報はここに置かない。"""
from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import APP_NAME


def default_config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / APP_NAME


def default_config_path() -> Path:
    env = os.environ.get("TAKEOUT_ARCHIVER_CONFIG")
    return Path(env) if env else default_config_dir() / "config.toml"


def _p(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value)))


@dataclass
class Config:
    hdd_root: Path
    downloads_dir: Path
    existing_dirs: list[Path] = field(default_factory=list)

    client_secret_file: Path = Path("client_secret.json")
    gmail_query: str = 'from:noreply@google.com (takeout OR "Google データ" OR "Google data") newer_than:30d'
    link_valid_days: int = 7
    notify_email: bool = True

    open_parallel: int = 2
    part_timeout_minutes: int = 90
    max_retries: int = 3
    probe_timeout_minutes: int = 20
    browser: str = ""
    max_wait_hours: float = 12

    keep_archives: bool = False
    verify_after_write: bool = True
    min_free_gb: float = 20

    # HDD 上のレイアウト
    @property
    def library_dir(self) -> Path:
        return self.hdd_root / "library"

    @property
    def archives_dir(self) -> Path:
        return self.hdd_root / "archives"

    @property
    def inbox_dir(self) -> Path:
        return self.hdd_root / "inbox"

    @property
    def reports_dir(self) -> Path:
        return self.hdd_root / "reports"

    @property
    def state_dir(self) -> Path:
        return self.hdd_root / ".takeout-archiver"

    @property
    def staging_dir(self) -> Path:
        return self.state_dir / "staging"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.sqlite3"

    @property
    def log_dir(self) -> Path:
        # ログはHDD未接続時にも書けるようPC側に置く
        return default_config_dir() / "logs"

    def ensure_hdd_layout(self) -> None:
        for d in (self.library_dir, self.archives_dir, self.inbox_dir,
                  self.reports_dir, self.state_dir, self.staging_dir):
            d.mkdir(parents=True, exist_ok=True)


def load_config(path: Path | None = None) -> Config:
    path = path or default_config_path()
    if not path.exists():
        raise FileNotFoundError(
            f"設定ファイルがありません: {path}\n"
            "config.example.toml をコピーして編集してください。")
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    paths = raw.get("paths", {})
    gmail = raw.get("gmail", {})
    dl = raw.get("download", {})
    ing = raw.get("ingest", {})

    if not paths.get("hdd_root"):
        raise ValueError("[paths] hdd_root を設定してください")
    downloads = paths.get("downloads_dir") or str(Path.home() / "Downloads")

    cfg = Config(
        hdd_root=_p(paths["hdd_root"]),
        downloads_dir=_p(downloads),
        existing_dirs=[_p(p) for p in paths.get("existing_dirs", [])],
    )
    if "client_secret_file" in gmail:
        cfg.client_secret_file = _p(gmail["client_secret_file"])
    for key, attr in (("query", "gmail_query"), ("link_valid_days", "link_valid_days"),
                      ("notify_email", "notify_email")):
        if key in gmail:
            setattr(cfg, attr, gmail[key])
    for key in ("open_parallel", "part_timeout_minutes", "max_retries",
                "probe_timeout_minutes", "browser", "max_wait_hours"):
        if key in dl:
            setattr(cfg, key, dl[key])
    for key in ("keep_archives", "verify_after_write", "min_free_gb"):
        if key in ing:
            setattr(cfg, key, ing[key])
    return cfg
