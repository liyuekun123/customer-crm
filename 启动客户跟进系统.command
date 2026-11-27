#!/bin/bash
# 启动客户跟进系统
# 默认监听所有网卡（手机 / 局域网可直接访问）。
cd "$(dirname "$0")" || exit 1
PORT="${CRM_PORT:-4180}"

# 默认 0.0.0.0 = 本机 + 局域网 + Tailscale 全部可访问（手机端默认开启）。
# 只想本机访问：CRM_HOST=127.0.0.1 ./启动客户跟进系统.command
HOST="${CRM_HOST:-0.0.0.0}"
LAUNCHD_LABEL="com.luoke.customercrm"
LAUNCHD_SERVICE="gui/$(id -u)/$LAUNCHD_LABEL"

# 正式环境由 launchd KeepAlive 托管。检测到已安装后不再起第二个 4180。
# 需要开发态 --reload 时可显式：CRM_FORCE_MANUAL=1 ./启动客户跟进系统.command
if [ "${CRM_FORCE_MANUAL:-0}" != "1" ] && launchctl print "$LAUNCHD_SERVICE" >/dev/null 2>&1; then
  echo "→ CRM 已由 launchd 托管：$LAUNCHD_LABEL"
  launchctl kickstart "$LAUNCHD_SERVICE" >/dev/null 2>&1 || true
  CODE=""
  for i in $(seq 1 20); do
    CODE=$(curl -s --noproxy "*" --max-time 2 -o /dev/null -w "%{http_code}" "http://127.0.0.1:$PORT/api/health" || true)
    [ "$CODE" = "200" ] && break
    sleep 0.5
  done
  if [ "$CODE" = "200" ]; then
    echo "✅ CRM 服务在线：http://127.0.0.1:$PORT"
  else
    echo "⚠️ launchd 已接管，但健康检查暂未返回 200；请查看 server/data/launchd-crm.err.log"
  fi
  if [ -z "${CRM_NO_OPEN:-}" ]; then open "http://127.0.0.1:$PORT"; fi
  exit 0
fi
GRACEFUL_SHUTDOWN_TIMEOUT="${CRM_GRACEFUL_SHUTDOWN_TIMEOUT:-5}"

if [ ! -x ./.venv/bin/python ]; then
  echo "未找到 .venv，请先创建虚拟环境并安装依赖（fastapi uvicorn openpyxl）。"
  read -r -p "按回车退出…" _
  exit 1
fi

# ── 每次启动：先杀掉上一次的服务，再起新的 ─────────────────────
# 判「是不是本系统自己的进程」用三级判据（前两级只依赖 lsof，不怕 ps 被限制）：
#   ① 进程工作目录 == 本项目目录（启动脚本一定会 cd 到脚本所在目录）
#   ② 进程加载了本项目 .venv 里的模块
#   ③ 命令行里带 `uvicorn server.app:app`（ps 可用时的兜底）
# 占着端口但三条都不满足 → 判定为「别人的进程」，只提示、不杀，避免误杀。
PROJ_DIR="$(pwd -P)"

# 当前占着本端口的全部 PID
port_pids() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | sort -u; }

is_ours() {
  local pid="$1" cwd cmd
  cwd=$(lsof -p "$pid" -a -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)
  [ -n "$cwd" ] && [ "$cwd" = "$PROJ_DIR" ] && return 0
  lsof -p "$pid" -a -d txt -Fn 2>/dev/null | grep -q "$PROJ_DIR/.venv/" && return 0
  cmd=$(ps -o command= -p "$pid" 2>/dev/null || true)
  case "$cmd" in *"uvicorn server.app:app"*) return 0 ;; esac
  return 1
}

# 还没退干净（仍占着端口）的 PID —— 用「是否还监听」而不是 kill -0，
# 因为被 SIGTERM 的进程可能先变成僵尸，kill -0 对僵尸仍返回存活。
still_listening() {
  local pid now; now="$(port_pids)"
  for pid in $1; do
    printf '%s\n' "$now" | grep -qx "$pid" && printf '%s ' "$pid"
  done
}

kill_old_service() {
  local pids pid cmd mine others still i
  pids="$(port_pids)"
  [ -z "$pids" ] && return 0

  mine=""; others=""
  for pid in $pids; do
    if is_ours "$pid"; then
      mine="$mine $pid"
    else
      cmd=$(ps -o command= -p "$pid" 2>/dev/null || true)
      if [ -z "$cmd" ]; then       # ps 不可用时，用 lsof 拼一个可读描述
        local pexe pcwd
        pexe=$(lsof -p "$pid" -a -d txt -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)
        pcwd=$(lsof -p "$pid" -a -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)
        cmd="占用者 PID $pid"
        [ -n "$pexe" ] && cmd="$cmd  程序 $pexe"
        [ -n "$pcwd" ] && cmd="$cmd  工作目录 $pcwd"
      fi
      others="$others
     $cmd"
    fi
  done

  if [ -n "$mine" ]; then
    echo "→ 上一次的服务还在跑（PID：$(echo $mine | xargs)），先停掉…"
    kill $mine 2>/dev/null                     # 先 SIGTERM，让它把连接关干净
    i=0
    while [ $i -lt 50 ]; do                    # 最多等 5 秒优雅退出
      [ -z "$(still_listening "$mine")" ] && break
      sleep 0.1; i=$((i+1))
    done
    still="$(still_listening "$mine")"
    if [ -n "$still" ]; then
      echo "  优雅退出超时，强制结束：$(echo $still | xargs)"
      kill -9 $still 2>/dev/null
      sleep 0.3
      # 强杀后再确认，仍不放就报错退出
      still="$(still_listening "$mine")"
      if [ -n "$still" ]; then
        echo "❌ 无法结束 PID $(echo $still | xargs)（可能需要 sudo）"
        read -r -p "按回车退出…" _
        exit 1
      fi
    fi
    echo "  ✅ 旧进程已停止"
  fi

  if [ -n "$others" ]; then
    echo "❌ 端口 $PORT 被「非本系统」的进程占用，已中止启动（不误杀）：$others"
    echo
    echo "   确认可以占用就换端口：CRM_PORT=4181 ./启动客户跟进系统.command"
    read -r -p "按回车退出…" _
    exit 1
  fi

  # 收尾确认端口真的释放了（上一段已覆盖，这里兜一层极端情况）
  i=0
  while [ $i -lt 30 ] && [ -n "$(port_pids)" ]; do
    sleep 0.1; i=$((i+1))
  done
  if [ -n "$(port_pids)" ]; then
    echo "❌ 旧进程已结束，但端口 $PORT 仍被占用："
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN
    read -r -p "按回车退出…" _
    exit 1
  fi
  return 0
}

kill_old_service || exit 1

if [ ! -f server/data/luoke_crm.db ]; then
  echo "未发现数据库，先执行导入…"
  ./.venv/bin/python server/import_all.py || { read -r -p "导入失败，按回车退出…" _; exit 1; }
fi

echo "──────────────────────────────────────────────"
echo " 客户跟进系统 · Qingdao Luoke Chemical"
echo "──────────────────────────────────────────────"
echo " 本机访问： http://127.0.0.1:$PORT"

if [ "$HOST" = "0.0.0.0" ]; then
  # 列出所有可用的 IPv4 地址（en0/en7 是 Wi-Fi/有线，utun 是隧道如 Tailscale）
  FOUND=0
  LAN_IP=""
  for IF in $(ifconfig -l); do
    IP=$(ipconfig getifaddr "$IF" 2>/dev/null)
    [ -z "$IP" ] && continue
    case "$IP" in
      127.*) continue ;;
      169.254.*) continue ;;
    esac
    FOUND=1
    case "$IF" in
      utun*)  echo " 手机访问： http://$IP:$PORT   （$IF · 隧道/VPN，Tailscale 等）" ;;
      *)      echo " 手机访问： http://$IP:$PORT   （$IF · 需与手机同一 Wi-Fi）"
              [ -z "$LAN_IP" ] && LAN_IP="$IP" ;;
    esac
  done
  if [ "$FOUND" = "0" ]; then
    echo " 手机访问： 未检测到可用的局域网地址（检查是否连上 Wi-Fi）"
  fi
  echo
  echo " ⚠️  本服务没有登录鉴权，同网络内任何设备都能看到全部客户资料。"
  echo "     在咖啡厅 / 酒店等不可信 Wi-Fi 上，请改用："
  echo "       CRM_HOST=127.0.0.1 ./启动客户跟进系统.command"
fi
echo "──────────────────────────────────────────────"
echo " 停止：在本窗口按 Control-C"
echo

(
  sleep 5
  [ -z "$LAN_IP" ] && exit 0
  CODE=$(curl -s --noproxy '*' --max-time 5 -o /dev/null -w '%{http_code}' \
         "http://$LAN_IP:$PORT/api/health")
  if [ "$CODE" = "200" ]; then
    printf '\n ✅ 手机访问自检通过：http://%s:%s\n\n' "$LAN_IP" "$PORT"
  else
    cat <<MSG

 ❌ 手机访问自检失败（http://$LAN_IP:$PORT 返回 $CODE）

    macOS 应用防火墙对未授权进程会「放行握手但丢掉数据」，
    所以浏览器表现为连上了却一直转圈。修复方法（只需做一次）：

      双击运行： 修复手机访问.command

    或者手动执行：

      sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add "$(cd "$(dirname "$0")" && pwd)/.venv/bin/python"
      sudo /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp "$(cd "$(dirname "$0")" && pwd)/.venv/bin/python"

    修好后重启本服务即可。

MSG
  fi
) &

# 自动打开浏览器；不想开就 CRM_NO_OPEN=1 ./启动客户跟进系统.command
if [ -z "$CRM_NO_OPEN" ]; then
  ( sleep 2 && open "http://127.0.0.1:$PORT" ) &
fi
# 永久退信：官方启动入口默认自动扫描 INBOX，逐地址写 CRM 并触发站内信。
# 如需临时停用可显式 EMAIL_BOUNCE_SYNC_ENABLED=0 启动。
export EMAIL_BOUNCE_SYNC_ENABLED="${EMAIL_BOUNCE_SYNC_ENABLED:-1}"
export EMAIL_BOUNCE_SYNC_INTERVAL="${EMAIL_BOUNCE_SYNC_INTERVAL:-60}"
export EMAIL_BOUNCE_SYNC_LIMIT="${EMAIL_BOUNCE_SYNC_LIMIT:-20}"
export EMAIL_BOUNCE_BOOTSTRAP_LOOKBACK="${EMAIL_BOUNCE_BOOTSTRAP_LOOKBACK:-20}"

# 客户回复：后台定时扫描 INBOX。只做收件、去重、匹配和入库，不自动发送。
export EMAIL_REPLY_SYNC_ENABLED="${EMAIL_REPLY_SYNC_ENABLED:-1}"
export EMAIL_REPLY_SYNC_INTERVAL="${EMAIL_REPLY_SYNC_INTERVAL:-600}"
export EMAIL_REPLY_SYNC_LIMIT="${EMAIL_REPLY_SYNC_LIMIT:-20}"

# AI Provider：复用 ChatGPT.app 内置 Codex CLI 的当前用户登录态，不依赖 PATH/API Key。
export EMAIL_AI_MODE="${EMAIL_AI_MODE:-codex}"
export CODEX_BIN="${CODEX_BIN:-/Applications/ChatGPT.app/Contents/Resources/codex}"
export CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
export EMAIL_AI_CODEX_CWD="${EMAIL_AI_CODEX_CWD:-$PROJ_DIR}"
export EMAIL_AI_CODEX_MAX_OUTPUT="${EMAIL_AI_CODEX_MAX_OUTPUT:-65536}"

# 已匹配真实客户回复：正式启动时自动做 AI 分析；安全结果最多生成 awaiting_approval，绝不自动批准/排程/发送。
export EMAIL_AI_SYNC_ENABLED="${EMAIL_AI_SYNC_ENABLED:-1}"
export EMAIL_AI_SYNC_INTERVAL="${EMAIL_AI_SYNC_INTERVAL:-120}"
export EMAIL_AI_SYNC_LIMIT="${EMAIL_AI_SYNC_LIMIT:-20}"

# 统一后台维护调度器。默认启用；需要临时回退旧独立 Worker 时可显式：
# CRM_ORCHESTRATOR_ENABLED=0 ./启动客户跟进系统.command
export CRM_ORCHESTRATOR_ENABLED="${CRM_ORCHESTRATOR_ENABLED:-1}"
export CRM_ORCHESTRATOR_INTERVAL_SECONDS="${CRM_ORCHESTRATOR_INTERVAL_SECONDS:-600}"
export CRM_ORCHESTRATOR_BATCH_LIMIT="${CRM_ORCHESTRATOR_BATCH_LIMIT:-5}"

# 后台自动草稿统一待审批预算；手工创建草稿不受此后台预算限制。
export CRM_TOTAL_PENDING_APPROVAL_CAP="${CRM_TOTAL_PENDING_APPROVAL_CAP:-15}"
export CRM_EMAIL_PENDING_APPROVAL_CAP="${CRM_EMAIL_PENDING_APPROVAL_CAP:-10}"
export CRM_WHATSAPP_PENDING_APPROVAL_CAP="${CRM_WHATSAPP_PENDING_APPROVAL_CAP:-8}"

# General Task Worker：后台只允许确定性 Safe Write。
# 临时回退只读：CRM_TASK_WORK_ORCHESTRATOR_MODE=shadow ./启动客户跟进系统.command
export CRM_TASK_WORK_ORCHESTRATOR_MODE="${CRM_TASK_WORK_ORCHESTRATOR_MODE:-safe_write}"

export CRM_PORT="$PORT"
exec ./.venv/bin/python -m uvicorn server.app:app --host "$HOST" --port "$PORT" --reload --timeout-graceful-shutdown "$GRACEFUL_SHUTDOWN_TIMEOUT"
