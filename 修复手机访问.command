#!/bin/bash
# 修复「手机访问不了」——把本系统用的 Python 加入 macOS 应用防火墙白名单
#
# 为什么需要：
#   macOS 应用防火墙对未授权的进程会先放行 TCP 握手、再丢弃数据。
#   于是手机浏览器/curl 表现为「连上了但一直没有响应」，非常难查。
#   本系统的 Python 是独立安装的（不在系统自带白名单里），必须手动授权一次。
#
# 只需要运行一次。以后换 Python 版本或换机器才需要重跑。

cd "$(dirname "$0")" || exit 1
FW=/usr/libexec/ApplicationFirewall/socketfilterfw

PY=$(./.venv/bin/python -c 'import sys; print(sys.executable)' 2>/dev/null)
if [ -z "$PY" ]; then
  echo "取不到 venv 里的 Python 路径，确认 .venv 存在且完整。"
  read -r -p "按回车退出…" _
  exit 1
fi
# 解析到真实可执行文件（.venv/bin/python 是符号链接）
REAL=$(readlink -f "$PY" 2>/dev/null || python3 -c "import os,sys;print(os.path.realpath('$PY'))" 2>/dev/null)
[ -z "$REAL" ] && REAL="$PY"

echo "──────────────────────────────────────────────"
echo " 将把以下 Python 加入防火墙白名单："
echo "   $REAL"
echo
echo " 防火墙当前状态：$($FW --getglobalstate)"
echo "──────────────────────────────────────────────"
echo " 需要输入你的开机密码（sudo）。"
echo

for TARGET in "$REAL" "$PY"; do
  [ -e "$TARGET" ] || continue
  echo "▶ 添加 $TARGET"
  sudo "$FW" --add "$TARGET"
  echo "▶ 允许其接受传入连接"
  sudo "$FW" --unblockapp "$TARGET"
  echo
done

echo "──────────────────────────────────────────────"
echo " 白名单中的相关条目："
sudo "$FW" --listapps | grep -iE "python" -A1 || echo "  （未找到）"
echo "──────────────────────────────────────────────"

read -r -p "完成。按回车关闭此窗口。" _
