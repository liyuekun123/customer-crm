#!/bin/bash
# Iris read-only pilot: store secrets in dedicated macOS Keychain entries.
# On macOS, 'security ... -w' with -w LAST prompts interactively and
# avoids password arguments in process lists or files.
set -euo pipefail

IRIS="iris@lanjingchemical.com"
LOGIN_SERVICE="com.lanjing.crm.pilot.login"
SESSION_SERVICE="com.lanjing.crm.pilot.session"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "请在 Mac 终端中执行此脚本。" >&2
  exit 1
fi

echo "Iris 只读试用登录邮箱：$IRIS"
echo "仅配置试用的独立 Keychain，绝不修改正式 Alex 密码。"
echo "建议登录密码至少 12 位；会话密钥至少 32 位、不同于登录密码。"
echo
echo "1/2 设置 Iris 试用登录密码："
/usr/bin/security add-generic-password \
  -U -a "$IRIS" -s "$LOGIN_SERVICE" \
  -l "Lanjing Iris Pilot Login" -w

echo
echo "2/2 设置独立试用会话签名密钥："
/usr/bin/security add-generic-password \
  -U -a "session" -s "$SESSION_SERVICE" \
  -l "Lanjing Iris Pilot Session" -w

# Only verify metadata; never print actual secrets.
/usr/bin/security find-generic-password -a "$IRIS" -s "$LOGIN_SERVICE" >/dev/null
/usr/bin/security find-generic-password -a session -s "$SESSION_SERVICE" >/dev/null
echo
echo "两个独立 Keychain 项已经建立，后续可进行本机登录验收。"
