#!/bin/bash
# MacroSmith — 源码方式启动（不需要打包，改完代码直接重跑）
#
# 用法：双击本文件；或在终端里执行
#     bash start_macos.command
#
# 首次运行会创建 .venv 并安装运行期依赖（PySide6 + pynput，pynput 会带上
# pyobjc）。之后每次启动直接复用同一个 .venv，几秒就能起来。
#
# 注意：源码方式运行时，系统的「辅助功能」授权对象是**终端应用**
# （Terminal / iTerm），不是 MacroSmith 本身。打包成 .app 之后才是
# 对 MacroSmith.app 授权——这点在测试热键与回放时最容易踩到。
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] 没找到 python3。请先安装 Python 3.11+（https://www.python.org）"
  read -r -p "按回车退出..." _
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "[1/3] 创建虚拟环境 .venv ..."
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

if [ ! -f ".venv/.deps_ok" ]; then
  echo "[2/3] 安装依赖（首次约 1-2 分钟）..."
  python -m pip install --upgrade pip >/dev/null
  python -m pip install "PySide6>=6.8,<6.9" "pynput>=1.7.7"
  touch .venv/.deps_ok
fi

echo "[3/3] 启动 MacroSmith ..."
exec python main.py
