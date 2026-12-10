#!/bin/bash
# 启动国内版（feat/domestic-cn）的四个服务：生成、礼物线、营销素材线、中台入口。
# 端口上已经是本副本就跳过，是别的程序就停下来报错，不结束它。
# 不使用 8765、8790、8791、8792、8793（那些是原来的实例）。
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
GIFT_AGENT_PORT="${GIFT_AGENT_PORT:-8795}"
GIFTOPS_PORT="${GIFTOPS_PORT:-8794}"
ADLOOP_PORT="${ADLOOP_PORT:-8797}"
PORTAL_PORT="${PORTAL_PORT:-8796}"
LOG_DIR="$ROOT/portal/run"
mkdir -p "$LOG_DIR"

reserved() {
  case "$1" in
    8765|8790|8791|8792|8793) return 0 ;;
    *) return 1 ;;
  esac
}

die() { echo "$1" >&2; exit 1; }

for pair in "生成:$GIFT_AGENT_PORT" "礼物线:$GIFTOPS_PORT" "营销素材线:$ADLOOP_PORT" "中台:$PORTAL_PORT"; do
  name="${pair%%:*}"
  port="${pair##*:}"
  reserved "$port" && die "$name 不能用 $port。这个端口留给原来的实例，请换一个。"
done

ports="$GIFT_AGENT_PORT $GIFTOPS_PORT $ADLOOP_PORT $PORTAL_PORT"
[ "$(echo "$ports" | tr ' ' '\n' | sort | uniq | wc -l | tr -d ' ')" = "4" ] || die "四个端口必须各不相同。"

cwd_of() {
  local pid="$1"
  lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | awk '/^n/{print substr($0,2); exit}'
}

# 端口空着就启动；已经是本副本就跳过；是别的程序就停下，绝不结束它。
ensure() {
  local name="$1" port="$2" log="$3"
  shift 3
  local pid cwd
  pid="$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
  if [ -n "$pid" ]; then
    cwd="$(cwd_of "$pid")"
    case "$cwd" in
      "$ROOT"|"$ROOT"/*) echo "$name 已在 http://127.0.0.1:$port 运行，保持不动。"; return 0 ;;
      *) die "$name 的端口 $port 被别的程序占用了（$cwd）。没有结束它。请换一个端口再运行。" ;;
    esac
  fi
  perl -MPOSIX -e 'fork and wait,exit;setsid;fork and exit;exec @ARGV' "$@" >"$log" 2>&1 </dev/null
  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
      echo "$name 已启动：http://127.0.0.1:$port"
      return 0
    fi
    sleep 0.3
  done
  echo "$name 没有听上端口 $port。日志：$log" >&2
  tail -n 30 "$log" >&2 || true
  exit 1
}

if [ ! -f "$ROOT/adloop-mvp/data/adloop.db" ]; then
  (cd "$ROOT/adloop-mvp" && python3 -c "import seed; seed.ensure_demo_db()") || die "营销素材的模拟库没有写进去。"
  echo "营销素材线还没有数据库，已写入一份模拟素材。原有文件没有删。"
fi

ensure "生成" "$GIFT_AGENT_PORT" "$LOG_DIR/gift-agent.log" \
  /usr/bin/env python3 "$ROOT/gift-agent-mvp/server.py" "$GIFT_AGENT_PORT"

ensure "礼物线" "$GIFTOPS_PORT" "$LOG_DIR/giftops.log" \
  /usr/bin/env PORT="$GIFTOPS_PORT" GIFT_AGENT_URL="http://127.0.0.1:$GIFT_AGENT_PORT" \
  python3 "$ROOT/giftops-mvp/server.py"

ensure "营销素材线" "$ADLOOP_PORT" "$LOG_DIR/adloop.log" \
  /usr/bin/env PORT="$ADLOOP_PORT" python3 "$ROOT/adloop-mvp/server.py"

ensure "中台" "$PORTAL_PORT" "$LOG_DIR/portal.log" \
  /usr/bin/env PORTAL_PORT="$PORTAL_PORT" \
  GIFT_AGENT_URL="http://127.0.0.1:$GIFT_AGENT_PORT" \
  GIFTOPS_URL="http://127.0.0.1:$GIFTOPS_PORT" \
  ADLOOP_URL="http://127.0.0.1:$ADLOOP_PORT" \
  python3 "$ROOT/portal/server.py"

echo "入口：http://127.0.0.1:$PORTAL_PORT"
