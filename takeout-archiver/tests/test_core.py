import json
import zipfile
from pathlib import Path

import pytest

from takeout_archiver.db import DB
from takeout_archiver.fsutil import move_noclobber, safe_relpath
from takeout_archiver.ingest import ingest_archive, scan_index
from takeout_archiver.mailparse import parse_archive_name, parse_takeout_mail
from takeout_archiver.report import write_delete_candidates


# ---------------- mailparse ----------------
def test_direct_links_with_redirect_and_entities():
    html = """
    <a href="https://www.google.com/url?q=https://takeout.google.com/settings/takeout/download?j%3Dabc%26i%3D0%26user%3D42">1</a>
    <a href="https://takeout.google.com/settings/takeout/download?j=abc&amp;i=1&amp;user=42">2</a>
    <a href="https://takeout.google.com/manage">manage</a>"""
    p = parse_takeout_mail("Google データをダウンロードできます", "Google <noreply@google.com>", html, "")
    assert p.is_ready and p.mode == "direct" and p.job_id == "abc"
    assert sorted(p.part_urls) == [0, 1]
    assert "i=1" in p.part_urls[1]


def test_constructed_from_count():
    html = '<a href="https://takeout.google.com/settings/takeout/downloads?j=xyz&user=7">DL</a> 3 個のファイル'
    p = parse_takeout_mail("Google データのエクスポートが完了しました", "noreply@google.com", html, "")
    assert p.mode == "constructed" and len(p.part_urls) == 3
    assert "j=xyz" in p.part_urls[2] and "i=2" in p.part_urls[2] and "user=7" in p.part_urls[2]


def test_probe_and_not_ready_and_spoof():
    html = '<a href="https://takeout.google.com/settings/takeout/downloads?j=q1">DL</a>'
    assert parse_takeout_mail("Your Google data is ready", "noreply@google.com", html, "").mode == "probe"
    assert not parse_takeout_mail("エクスポートを開始しました", "noreply@google.com", html, "").is_ready
    assert not parse_takeout_mail("ready", "evil@example.com", html, "").is_takeout


def test_archive_name():
    assert parse_archive_name("takeout-20261218T010203Z-001.zip") == ("20261218T010203Z", 0)
    assert parse_archive_name("takeout-20261218T010203Z-3-012.zip") == ("20261218T010203Z", 11)
    assert parse_archive_name("takeout-20261218T010203Z-002 (1).zip") == ("20261218T010203Z", 1)
    assert parse_archive_name("photo.zip") is None


# ---------------- fsutil ----------------
def test_safe_relpath_blocks_zip_slip():
    assert safe_relpath("../../etc/passwd") == Path("etc/passwd")
    assert safe_relpath("/abs/x.jpg") == Path("abs/x.jpg")
    assert safe_relpath("C:/Windows/a.jpg") == Path("Windows/a.jpg")
    assert safe_relpath('Takeout/a:b?.jpg') == Path("Takeout/a_b_.jpg")
    assert safe_relpath("..") is None


def test_move_noclobber_never_overwrites(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("new")
    b.write_text("old")
    with pytest.raises(FileExistsError):
        move_noclobber(a, b)
    assert b.read_text() == "old" and a.exists()


# ---------------- ingest ----------------
def make_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


def sidecar(title, ts, url):
    return json.dumps({"title": title, "photoTakenTime": {"timestamp": str(ts)}, "url": url}).encode()


@pytest.fixture
def env(tmp_path):
    lib, stg = tmp_path / "hdd" / "library", tmp_path / "hdd" / "staging"
    lib.mkdir(parents=True)
    db = DB(tmp_path / "hdd" / "state.db")
    return tmp_path, lib, stg, db


def test_ingest_dedupe_and_no_overwrite(env):
    tmp, lib, stg, db = env
    # 既存: 同名だが中身が違うファイル（上書きされてはいけない）と、別名で同内容のファイル
    (lib / "Google フォト" / "Photos from 2020").mkdir(parents=True)
    existing = lib / "Google フォト" / "Photos from 2020" / "IMG_1.jpg"
    existing.write_bytes(b"OLD-DIFFERENT")
    (lib / "already.jpg").write_bytes(b"PHOTO-2")
    scan_index(db, [(lib, "library")], set())

    z = make_zip(tmp / "takeout-20261218T010203Z-001.zip", {
        "Takeout/Google フォト/Photos from 2020/IMG_1.jpg": b"PHOTO-1",
        "Takeout/Google フォト/Photos from 2020/IMG_1.jpg.supplemental-metadata.json":
            sidecar("IMG_1.jpg", 1600000000, "https://photos.google.com/photo/AAA"),
        "Takeout/Google フォト/Photos from 2020/IMG_2.jpg": b"PHOTO-2",
        "Takeout/Google フォト/Album/IMG_1.jpg": b"PHOTO-1",       # アルバム内の重複
        "Takeout/../../escape.jpg": b"ESC",
    })
    r = ingest_archive(z, db, lib, stg, "m1", 1)
    assert r.ok, r.errors
    assert existing.read_bytes() == b"OLD-DIFFERENT"              # 上書きなし
    renamed = existing.with_name("IMG_1 (1).jpg")
    assert renamed.read_bytes() == b"PHOTO-1"
    assert not (lib / "Google フォト" / "Album" / "IMG_1.jpg").exists()  # 重複は保存しない
    assert not (lib / "Google フォト" / "Photos from 2020" / "IMG_2.jpg").exists()
    assert (lib / "escape.jpg").exists() and not (tmp / "escape.jpg").exists()
    assert r.duplicates == 2
    assert list(stg.iterdir()) == []                               # 一時ファイルが残らない

    # 再実行しても何も増えない
    r2 = ingest_archive(z, db, lib, stg, "m1", 2)
    assert r2.new_files == 0 and r2.duplicates == 0

    csv_path, n, warns = write_delete_candidates(db, ["m1"], tmp / "reports")
    text = csv_path.read_text(encoding="utf-8-sig")
    assert n == 3 and "https://photos.google.com/photo/AAA" in text and "2020-09-13" in text


def test_ingest_corrupt_zip_reports_error(env):
    tmp, lib, stg, db = env
    z = make_zip(tmp / "takeout-20261218T010203Z-002.zip", {"Takeout/x.jpg": b"A" * 100000})
    data = bytearray(z.read_bytes())
    idx = data.find(b"A" * 1000)
    data[idx:idx + 10] = b"B" * 10
    z.write_bytes(bytes(data))
    r = ingest_archive(z, db, lib, stg, None, 1)
    assert not r.ok and not (lib / "x.jpg").exists()


def test_delete_candidates_exclude_missing_files(env):
    tmp, lib, stg, db = env
    z = make_zip(tmp / "t.zip", {"Takeout/a.jpg": b"AAA", "Takeout/b.jpg": b"BBB"})
    ingest_archive(z, db, lib, stg, "m2", 1)
    (lib / "b.jpg").write_bytes(b"CHANGED")                       # HDD側が変化したら候補から外す
    _, n, warns = write_delete_candidates(db, ["m2"], tmp / "r")
    assert n == 1 and warns
