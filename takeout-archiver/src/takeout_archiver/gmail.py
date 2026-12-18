"""Gmail API（公式）: OAuth 認証、Takeout メールの取得、結果メールの送信。

トークンはコードにも設定ファイルにも書かず、OS の資格情報ストア
（Windows 資格情報マネージャー / macOS キーチェーン）に keyring 経由で保存する。
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from email.mime.text import MIMEText
from pathlib import Path

from . import APP_NAME

log = logging.getLogger(__name__)

SCOPE_READ = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_SEND = "https://www.googleapis.com/auth/gmail.send"
KEYRING_USER = "gmail-refresh-token"


class AuthRequired(RuntimeError):
    pass


def scopes(notify_email: bool) -> list[str]:
    return [SCOPE_READ, SCOPE_SEND] if notify_email else [SCOPE_READ]


def _client_info(client_secret_file: Path) -> dict:
    if not client_secret_file.exists():
        raise AuthRequired(f"OAuth クライアントJSONがありません: {client_secret_file}")
    data = json.loads(client_secret_file.read_text(encoding="utf-8"))
    return data.get("installed") or data.get("web") or data


def authorize(client_secret_file: Path, notify_email: bool) -> None:
    """ブラウザで同意画面を開き、リフレッシュトークンを OS 資格情報ストアへ保存する。"""
    import keyring
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_file),
                                                     scopes(notify_email))
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        raise AuthRequired("リフレッシュトークンを取得できませんでした。もう一度 auth を実行してください。")
    keyring.set_password(APP_NAME, KEYRING_USER, creds.refresh_token)


def load_credentials(client_secret_file: Path, notify_email: bool):
    import keyring
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token = keyring.get_password(APP_NAME, KEYRING_USER)
    if not token:
        raise AuthRequired("Gmail 未認証です。`takeout-archiver auth` を実行してください。")
    info = _client_info(client_secret_file)
    creds = Credentials(None, refresh_token=token, token_uri=info.get(
        "token_uri", "https://oauth2.googleapis.com/token"),
        client_id=info["client_id"], client_secret=info.get("client_secret"),
        scopes=scopes(notify_email))
    try:
        creds.refresh(Request())
    except RefreshError as e:
        raise AuthRequired(f"Gmail の認証が失効しました（{e}）。`takeout-archiver auth` を再実行してください。") from e
    return creds


@dataclass
class Mail:
    msg_id: str
    received_at: float
    subject: str
    sender: str
    body_html: str
    body_text: str


class Gmail:
    def __init__(self, creds):
        from googleapiclient.discovery import build
        self.svc = build("gmail", "v1", credentials=creds, cache_discovery=False)

    def search(self, query: str) -> list[str]:
        ids, token = [], None
        while True:
            resp = self.svc.users().messages().list(
                userId="me", q=query, pageToken=token, maxResults=100).execute(num_retries=3)
            ids += [m["id"] for m in resp.get("messages", [])]
            token = resp.get("nextPageToken")
            if not token:
                return ids

    def get(self, msg_id: str) -> Mail:
        m = self.svc.users().messages().get(userId="me", id=msg_id,
                                            format="full").execute(num_retries=3)
        headers = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
        html_parts, text_parts = [], []

        def walk(part):
            mime = part.get("mimeType", "")
            data = part.get("body", {}).get("data")
            if data and mime in ("text/html", "text/plain"):
                raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
                text = raw.decode("utf-8", errors="replace")
                (html_parts if mime == "text/html" else text_parts).append(text)
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(m["payload"])
        return Mail(msg_id=msg_id, received_at=int(m["internalDate"]) / 1000,
                    subject=headers.get("subject", ""), sender=headers.get("from", ""),
                    body_html="\n".join(html_parts), body_text="\n".join(text_parts))

    def send_to_self(self, subject: str, body: str) -> None:
        me = self.svc.users().getProfile(userId="me").execute()["emailAddress"]
        msg = MIMEText(body, "plain", "utf-8")
        msg["To"] = me
        msg["From"] = me
        msg["Subject"] = subject
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        self.svc.users().messages().send(userId="me", body={"raw": raw}).execute(num_retries=3)
