"""通知: デスクトップ通知（OS標準）＋ 任意で自分宛てメール（Gmail API）。"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys

log = logging.getLogger(__name__)


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def desktop(title: str, message: str) -> None:
    message = message if len(message) < 240 else message[:237] + "..."
    try:
        if sys.platform == "darwin":
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(["osascript", "-e",
                            f'display notification "{esc(message)}" with title "{esc(title)}"'],
                           check=False, timeout=20)
        elif sys.platform == "win32":
            from xml.sax.saxutils import escape
            xml = (f"<toast><visual><binding template='ToastGeneric'><text>{escape(title)}</text>"
                   f"<text>{escape(message)}</text></binding></visual></toast>")
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null;"
                f"$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml({_ps_quote(xml)});"
                "$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show("
                "[Windows.UI.Notifications.ToastNotification]::new($x))")
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           check=False, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message], check=False, timeout=20)
    except Exception as e:  # 通知の失敗で本処理を止めない
        log.warning("デスクトップ通知に失敗: %s", e)


class Notifier:
    def __init__(self, gmail=None):
        self.gmail = gmail  # Gmail インスタンス（notify_email=true 時）

    def quick(self, title: str, message: str) -> None:
        log.info("[通知] %s: %s", title, message)
        desktop(title, message)

    def full(self, title: str, short: str, body: str) -> None:
        self.quick(title, short)
        if self.gmail:
            try:
                self.gmail.send_to_self(f"[takeout-archiver] {title}", body)
            except Exception as e:
                log.warning("通知メールの送信に失敗: %s", e)
