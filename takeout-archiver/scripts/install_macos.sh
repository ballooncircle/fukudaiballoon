#!/bin/bash
# takeout-archiver を macOS にインストールし、launchd（ログイン時＋3時間ごと）に登録する。
#   実行: bash scripts/install_macos.sh
set -euo pipefail
EVERY_SECONDS="${EVERY_SECONDS:-10800}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="$HOME/Library/Application Support/takeout-archiver"
VENV="$APP_DIR/venv"
LABEL="local.takeout-archiver"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

PY="$(command -v python3.13 || command -v python3.12 || command -v python3.11 || true)"
if [ -z "$PY" ]; then
  echo "Python 3.11 以上が必要です（例: brew install python@3.12）" >&2
  exit 1
fi
mkdir -p "$APP_DIR" "$APP_DIR/logs" "$HOME/Library/LaunchAgents"
[ -d "$VENV" ] || "$PY" -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip >/dev/null
"$VENV/bin/python" -m pip install "$SRC"

if [ ! -f "$APP_DIR/config.toml" ]; then
  cp "$SRC/config.example.toml" "$APP_DIR/config.toml"
  echo "設定ファイルを作成しました。編集してください: $APP_DIR/config.toml"
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string><string>-m</string><string>takeout_archiver</string><string>run</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>$EVERY_SECONDS</integer>
  <key>StandardOutPath</key><string>$APP_DIR/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$APP_DIR/logs/launchd.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo
echo "登録しました: $PLIST"
echo "次の手順:"
echo "  1. \"$APP_DIR/config.toml\" を編集（hdd_root 等）"
echo "  2. \"$VENV/bin/takeout-archiver\" auth"
echo "  3. \"$VENV/bin/takeout-archiver\" check"
echo "  ※ 初回実行時に「ダウンロード」フォルダ・リムーバブルボリュームへのアクセス許可を求められたら許可してください。"
