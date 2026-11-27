#!/bin/bash
# Read-only macOS startup audit. No database, credential, process or service writes.
set -uo pipefail

uid="$(id -u)"
errors=0
warnings=0

check_agent() {
  local label="$1" role="$2" output
  output="$(launchctl print "gui/$uid/$label" 2>/dev/null || true)"
  if grep -q $'\tstate = running' <<< "$output"; then
    printf 'OK   %-36s %s\n' "$label" "$role"
  else
    printf 'FAIL %-36s %s (未在用户会话运行)\n' "$label" "$role"
    errors=$((errors+1))
  fi
}

check_http() {
  local port="$1" path="$2" role="$3" actual
  actual="$(curl --noproxy '*' -sS -o /dev/null -w '%{http_code}' \
    --max-time 4 "http://127.0.0.1:$port$path" 2>/dev/null || true)"
  case "$actual" in
    200|301|302|303|307|308|401|403)
      printf 'OK   localhost:%-5s %-28s HTTP %s\n' "$port" "$role" "$actual" ;;
    *)
      printf 'FAIL localhost:%-5s %-28s HTTP %s\n' "$port" "$role" "${actual:-无响应}"
      errors=$((errors+1)) ;;
  esac
}

echo "Mac 重启后服务核验（只读）"
date '+%Y-%m-%d %H:%M:%S %z'
echo
echo "核心 LaunchAgents（需已解锁并登录桌面）："
check_agent com.luoke.customercrm "澜晶正式 CRM"
check_agent com.luoke.customercrm.authgateway "CRM 身份认证"
check_agent com.lanjing.customercrm.langateway "局域网安全网关"
check_agent com.lanjing.email-readonly "Alex 邮件读取"
check_agent com.lanjing.crm.iris.emailmcp "Iris 邮件 MCP"
check_agent com.lanjing.crm.iris.formalreadonly "Iris 正式 CRM"
check_agent ai.openclaw.gateway "OpenClaw"
check_agent com.local.whatsapp-message-scheduler-bridge "WhatsApp 桥接"
echo
echo "其他本地系统："
check_agent com.almostflirting.xmonitor.bridge "X Monitor"
check_agent com.almostflirting.content-ui "X 内容 UI"
check_agent com.almostflirting.v2-preview "X 预览"
check_agent com.almostflirting.autofactory-preview "X AutoFactory"
check_agent com.codex.macd-second-expansion.dashboard "MACD 监控看板"

echo
echo "系统级 Cloudflare："
root_state="$(launchctl print system/com.cloudflare.cloudflared 2>/dev/null || true)"
if grep -q $'\tstate = running' <<< "$root_state"; then
  echo "OK   Cloudflare Tunnel 后台服务运行"
else
  echo "FAIL Cloudflare Tunnel 未运行"
  errors=$((errors+1))
fi

echo
echo "Web 服务实际响应（重启登录后稍等网络连接完成再检查）："
check_http 4180 /api/health "澜晶正式 CRM"
check_http 4181 /health "认证网关"
check_http 4192 /health "Alex 邮箱服务"
check_http 4193 /health "Iris 邮箱服务"
check_http 4290 /health "Iris CRM 后端"
check_http 4291 /health "Iris CRM 网关"
check_http 18789 /health "OpenClaw"
check_http 8781 /health "X 预览"
check_http 8782 /health "X AutoFactory"

echo
echo "WebCodex："
webcodex_agent="$HOME/Library/LaunchAgents/WebCodex Desktop.plist"
if [[ -x '/Applications/WebCodex Desktop.app/Contents/MacOS/WebCodex' ]] \
    && [[ -f "$webcodex_agent" ]]; then
  echo "OK   WebCodex Desktop 固定程序及自启动配置存在（检查应用连接状态）"
else
  echo "WARN WebCodex 程序或自启动配置缺失"
  warnings=$((warnings+1))
fi

echo
echo "磁盘空间："
df -h /System/Volumes/Data | tail -1
available_kb="$(df -k /System/Volumes/Data | awk 'NR==2 {print $4}')"
if [[ "$available_kb" =~ ^[0-9]+$ ]] && (( available_kb < 3145728 )); then
  echo "WARN 可用空间不足 3 GiB，建议优先清理无用旧备份"
  warnings=$((warnings+1))
fi

echo
echo "说明：旧测试服务 4280/4281、停用的洛可旧邮件 MCP 不属于自动重启目标。"
printf '结果：%s 项失败，%s 项提醒\n' "$errors" "$warnings"
if ((errors > 0)); then exit 1; fi
exit 0
