#!/usr/bin/env bash
# MiMo TTS 代理设置入口（Linux / macOS）
#   ./setup.sh    自动建 .venv、装依赖、生成 .env，然后进交互菜单
# 与 Windows 的 setup.bat 等价；菜单里改配置、管音色、看调用信息。
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\033[36m›\033[0m %s\n' "$*"; }
die() { printf '\033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

find_py() {
  for c in .venv/bin/python .venv/Scripts/python.exe; do
    [ -x "$c" ] && { echo "$c"; return 0; }
  done
  return 1
}

PY="$(find_py || true)"
if [ -z "$PY" ]; then
  say "没有虚拟环境，正在创建 .venv …"
  if command -v uv >/dev/null 2>&1; then
    uv venv .venv
  elif command -v python3 >/dev/null 2>&1; then
    python3 -m venv .venv
  elif command -v python >/dev/null 2>&1; then
    python -m venv .venv
  else
    die "找不到 Python，请先安装 3.10 及以上版本"
  fi
  PY="$(find_py || true)"
  [ -n "$PY" ] || die "创建虚拟环境失败"
fi

if ! "$PY" -c "import fastapi, uvicorn, httpx, multipart, imageio_ffmpeg" >/dev/null 2>&1; then
  say "安装依赖 …"
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$PY" -r requirements.txt
  else
    "$PY" -m pip install -q -r requirements.txt || {
      say "默认源装不上，改用清华镜像重试 …"
      "$PY" -m pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
    }
  fi
fi

if [ ! -f .env ]; then
  cp .env.example .env
  say "已从 .env.example 生成 .env（文件权限已按 600 处理，菜单里填密钥即可）"
fi

exec "$PY" mimoctl.py menu
