"""Gmail とブラウザを偽物に差し替えた通し試験。"""
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from takeout_archiver import downloader, pipeline
from takeout_archiver.config import Config
from takeout_archiver.gmail import Mail


class FakeGmail:
    sent: list = []

    def __init__(self, mails):
        self.mails = {m.msg_id: m for m in mails}

    def search(self, q):
        return list(self.mails)

    def get(self, mid):
        return self.mails[mid]

    def send_to_self(self, subject, body):
        FakeGmail.sent.append((subject, body))


def _zip(path: Path, files):
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    hdd = tmp_path / "HDD" / "Archive"
    hdd.mkdir(parents=True)
    dl = tmp_path / "Downloads"
    dl.mkdir()
    # 利用者が以前から持っている無関係な Takeout ファイル（触ってはいけない）
    old = dl / "takeout-20200101T000000Z-001.zip"
    _zip(old, {"Takeout/old.jpg": b"old"})
    t_old = time.time() - 400 * 86400
    import os
    os.utime(old, (t_old, t_old))

    cfg = Config(hdd_root=hdd, downloads_dir=dl, client_secret_file=tmp_path / "cs.json",
                 notify_email=True, part_timeout_minutes=1, max_retries=1, max_wait_hours=0.05)
    received = time.time() - 3600
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(received - 7200))
    html = ('<a href="https://takeout.google.com/settings/takeout/downloads?j=JOB&user=1">DL</a>'
            " 2 個のファイル")
    mail = Mail("msg1", received, "Google データのエクスポートが完了しました",
                "Google <noreply@google.com>", html, "")
    fake = FakeGmail([mail])
    FakeGmail.sent = []
    monkeypatch.setattr(pipeline, "load_credentials", lambda *a: object())
    monkeypatch.setattr(pipeline, "Gmail", lambda creds: fake)
    monkeypatch.setattr(downloader, "POLL_SECONDS", 0.1)
    monkeypatch.setattr("takeout_archiver.notify.desktop", lambda *a: None)

    contents = {
        0: {"Takeout/Google フォト/Photos from 2025/a.jpg": b"A",
            "Takeout/Google フォト/Photos from 2025/a.jpg.supplemental-metadata.json":
                b'{"title":"a.jpg","photoTakenTime":{"timestamp":"1735689600"},"url":"https://photos.google.com/photo/a"}'},
        1: {"Takeout/Google フォト/Photos from 2025/b.jpg": b"B",
            "Takeout/Google フォト/Album/a.jpg": b"A"},
    }

    def fake_browser(url, browser=""):
        q = parse_qs(urlparse(url).query)
        i = int(q["i"][0])
        target = dl / f"takeout-{ts}-{i + 1:03d}.zip"
        _zip(target, contents[i])
        past = time.time() - 30
        os.utime(target, (past, past))

    monkeypatch.setattr(downloader, "open_in_browser", fake_browser)
    monkeypatch.setattr(pipeline, "open_in_browser", fake_browser)
    return cfg, hdd, dl, old


def test_full_run(setup):
    cfg, hdd, dl, old = setup
    rc = pipeline.Pipeline(cfg).run()
    assert rc == 0, FakeGmail.sent
    lib = hdd / "library" / "Google フォト"
    assert (lib / "Photos from 2025" / "a.jpg").read_bytes() == b"A"
    assert (lib / "Photos from 2025" / "b.jpg").read_bytes() == b"B"
    assert not (lib / "Album" / "a.jpg").exists()
    assert old.exists()                                    # 無関係な既存ファイルは残る
    assert list((hdd / "archives").iterdir()) == []        # 検証済み zip は削除
    subject, body = FakeGmail.sent[-1]
    assert "完了" in subject and "新規保存: 3 ファイル" in body and "削除候補: 2 件" in body
    csvs = list((hdd / "reports").glob("delete_candidates_*.csv"))
    assert len(csvs) == 1 and "photos.google.com/photo/a" in csvs[0].read_text(encoding="utf-8-sig")

    # 2回目: 同じメールは処理済みなので何もしない
    FakeGmail.sent = []
    assert pipeline.Pipeline(cfg).run() == 0
    assert FakeGmail.sent == []


def test_download_failure_is_retried_then_reported(setup, monkeypatch):
    cfg, hdd, dl, old = setup
    calls = []
    monkeypatch.setattr(downloader, "open_in_browser", lambda url, b="": calls.append(url))
    monkeypatch.setattr(cfg, "part_timeout_minutes", 0.002)
    rc = pipeline.Pipeline(cfg).run()
    assert rc == 1
    assert len(calls) == 4                                  # 2パート × (初回 + リトライ1回)
    subject, body = FakeGmail.sent[-1]
    assert "失敗" in subject and "ダウンロード失敗" in body


def test_hdd_missing_notifies(setup):
    cfg, hdd, dl, old = setup
    cfg.hdd_root = hdd.parent / "NotConnected"
    assert pipeline.Pipeline(cfg).run() == 3
    assert "HDD" in FakeGmail.sent[-1][0]
    assert not cfg.hdd_root.exists()                       # 内蔵ディスク側に勝手に作らない
