"""Takeout 完了メールの解析（ネットワーク非依存・テスト可能）。

メールの形式は Google 側で変わり得るため、以下の順で頑健に判定する:
  1. 本文中に各パートの直接リンク (/takeout/download?j=..&i=N) があればそれを使う  → mode=direct
  2. ジョブID (j=) と「N 個のファイル」等のパート数が分かれば URL を組み立てる   → mode=constructed
  3. ジョブIDだけ分かれば i=0 から順に存在確認しながら開く                       → mode=probe
  4. 何も分からなければ管理ページを開いて利用者にクリックしてもらう             → mode=manual
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

URL_RE = re.compile(r"https?://[^\s\"'<>()\]\[]+")
READY_SUBJECT = re.compile(
    r"(ready|download|準備が(でき|完了)|完了しました|ダウンロードできます|ダウンロードの準備)", re.I)
NOT_READY_SUBJECT = re.compile(
    r"(started|requested|in progress|開始|リクエスト|作成中|失敗|failed|could not|できませんでした)", re.I)
PART_COUNT_RE = re.compile(
    r"(\d{1,4})\s*(?:個の|件の)?\s*(?:ファイル|アーカイブ|files?\b|archives?\b)", re.I)


@dataclass
class TakeoutMail:
    is_takeout: bool
    is_ready: bool
    job_id: str | None = None
    user: str | None = None
    part_urls: dict[int, str] = field(default_factory=dict)  # index -> url
    part_count: int | None = None
    manage_url: str | None = None
    mode: str = "manual"
    reason: str = ""


def _unwrap(url: str) -> str:
    url = html.unescape(url).rstrip(".,;")
    p = urlparse(url)
    # Google のリダイレクト (www.google.com/url?q=...) を外す
    if p.netloc.endswith("google.com") and p.path == "/url":
        q = parse_qs(p.query).get("q") or parse_qs(p.query).get("url")
        if q:
            return _unwrap(q[0])
    return url


def extract_urls(text: str) -> list[str]:
    seen, out = set(), []
    for m in URL_RE.finditer(html.unescape(text or "")):
        u = _unwrap(m.group(0))
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def build_part_url(job_id: str, index: int, user: str | None) -> str:
    q = {"j": job_id, "i": str(index)}
    if user:
        q["user"] = user
    return urlunparse(("https", "takeout.google.com", "/settings/takeout/download", "",
                       urlencode(q), ""))


def parse_takeout_mail(subject: str, sender: str, body_html: str, body_text: str) -> TakeoutMail:
    urls = extract_urls(body_html) + extract_urls(body_text)
    takeout = [u for u in urls if urlparse(u).netloc.endswith("takeout.google.com")]
    if not takeout:
        return TakeoutMail(False, False, reason="takeout.google.com へのリンクがない")
    if "google.com" not in (sender or "").lower():
        return TakeoutMail(False, False, reason=f"送信元が Google ではない: {sender}")

    res = TakeoutMail(True, False)
    for u in takeout:
        p = urlparse(u)
        qs = parse_qs(p.query)
        j = (qs.get("j") or [None])[0]
        if j and not res.job_id:
            res.job_id = j
        if qs.get("user") and not res.user:
            res.user = qs["user"][0]
        if "/takeout/download" in p.path and "i" in qs and qs["i"][0].isdigit():
            res.part_urls.setdefault(int(qs["i"][0]), u)
        elif not res.manage_url:
            res.manage_url = u
    if not res.manage_url:
        res.manage_url = "https://takeout.google.com/settings/takeout/downloads"

    plain = re.sub(r"<[^>]+>", " ", html.unescape(body_html or "")) + " " + (body_text or "")
    counts = [int(m.group(1)) for m in PART_COUNT_RE.finditer(plain) if 0 < int(m.group(1)) <= 2000]
    if counts:
        res.part_count = max(counts)

    has_download = bool(res.part_urls)
    if NOT_READY_SUBJECT.search(subject or "") and not has_download:
        res.reason = "完了通知ではない（開始・失敗等）"
        return res
    res.is_ready = has_download or bool(READY_SUBJECT.search(subject or ""))
    if not res.is_ready:
        res.reason = "完了通知と判定できない"
        return res

    if res.part_urls:
        res.mode = "direct"
        if res.part_count and res.job_id:
            for i in range(res.part_count):
                res.part_urls.setdefault(i, build_part_url(res.job_id, i, res.user))
    elif res.job_id and res.part_count:
        res.mode = "constructed"
        res.part_urls = {i: build_part_url(res.job_id, i, res.user) for i in range(res.part_count)}
    elif res.job_id:
        res.mode = "probe"
        res.part_urls = {0: build_part_url(res.job_id, 0, res.user)}
    else:
        res.mode = "manual"
    return res


# takeout-20261218T010203Z-001.zip / takeout-20261218T010203Z-3-001.zip / "... (1).zip"
ARCHIVE_RE = re.compile(
    r"^takeout-(?P<ts>\d{8}T\d{6}Z)(?:-\d+)?-(?P<num>\d{3,})(?: ?\(\d+\))?\.zip$",
    re.I)


def parse_archive_name(name: str) -> tuple[str, int] | None:
    """(タイムスタンプ, 0始まりのパート番号) を返す。"""
    m = ARCHIVE_RE.match(name)
    if not m:
        return None
    return m.group("ts"), int(m.group("num")) - 1
