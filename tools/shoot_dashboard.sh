#!/usr/bin/env bash
# 按深链抓 README 用的三张看板截图。改了页面就重跑一遍，不用手点。
#   ./tools/shoot_dashboard.sh
# 依赖：macOS 的 Google Chrome（无头）+ python3。只读不写现有代码。
set -euo pipefail
cd "$(dirname "$0")/.."

PORT=8778
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
[ -x "$CHROME" ] || { echo "找不到 Chrome：$CHROME" >&2; exit 1; }

python3 tools/build_dashboard.py

# 必须走 http：file:// 下 history.replaceState 会被 Chrome 拦掉，深链用不了
python3 -m http.server "$PORT" --bind 127.0.0.1 >/dev/null 2>&1 &
SRV=$!
trap 'kill "$SRV" 2>/dev/null || true' EXIT
sleep 1.5

shoot() {   # shoot <输出名> <hash>
  "$CHROME" --headless --disable-gpu --hide-scrollbars \
    --window-size=1440,980 --virtual-time-budget=3000 \
    --screenshot="docs/$1.png" "http://127.0.0.1:$PORT/dashboard.html#$2" >/dev/null 2>&1
  echo "  docs/$1.png  $(du -h "docs/$1.png" | cut -f1)"
}

shoot dashboard-trace "tab=trace&run=as7343-bringup-01&theme=light"
shoot dashboard-cost  "tab=cost&theme=light"
shoot dashboard-flow  "tab=flow&run=demo-window-fix&step=7&theme=light"
