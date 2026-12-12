#!/usr/bin/env bash
# MiMo TTS 代理一键启动
#   ./start.sh    自动建 .venv、装依赖、修正 data 目录，然后前台启动
# 停止：Ctrl+C
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\033[36m›\033[0m %s\n' "$*"; }
die() { printf '\033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

find_py() {
  for c in .venv/Scripts/python.exe .venv/bin/python; do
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

if ! "$PY" -c "import fastapi, uvicorn, httpx, multipart" >/dev/null 2>&1; then
  say "安装依赖 …"
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$PY" -r requirements.txt
  else
    "$PY" -m pip install -q -r requirements.txt
  fi
fi

# ffmpeg 是系统级二进制，pip 装不了；requirements 里的 imageio-ffmpeg 自带静态版
if command -v ffmpeg >/dev/null 2>&1; then
  say "ffmpeg: $(command -v ffmpeg)"
elif "$PY" -c "import imageio_ffmpeg" >/dev/null 2>&1; then
  say "ffmpeg: 使用 imageio-ffmpeg 自带的静态二进制（系统未装 ffmpeg）"
else
  say "警告：未找到 ffmpeg，只能输出 wav/pcm。安装方法："
  say "  Debian/Ubuntu: sudo apt-get install -y ffmpeg"
  say "  RHEL/Fedora:   sudo dnf install -y ffmpeg"
  say "  或直接: pip install imageio-ffmpeg"
fi

if [ ! -f .env ]; then
  cp .env.example .env
  say "已从 .env.example 生成 .env —— 用 python mimoctl.py key set-mimo <KEY> 填密钥，或直接编辑 .env"
fi

# .env 里若配的是别的系统上的绝对路径（例如 /home/xxx/data），本机跑会解析错目录
if [ -z "${MIMO_PROXY_DATA_DIR:-}" ]; then
  data_env="$(sed -n 's/^MIMO_PROXY_DATA_DIR=//p' .env 2>/dev/null | tr -d '"' | tail -1)"
  case "$data_env" in
    /*) case "$(uname -s)" in
          MINGW*|MSYS*|CYGWIN*)
            export MIMO_PROXY_DATA_DIR=./data
            say ".env 里 data 目录是 Linux 路径（$data_env），本机改用 ./data" ;;
        esac ;;
  esac
fi

port="${MIMO_PROXY_PORT:-$(sed -n 's/^MIMO_PROXY_PORT=//p' .env 2>/dev/null | tr -d '"' | tail -1)}"
port="${port:-8800}"
say "服务 http://127.0.0.1:$port/v1 （只有 API，无 Web 界面）  停止：Ctrl+C"
say "改配置 / 管音色 / 看调用信息：另开一个终端跑 ./setup.sh"
exec "$PY" server.py
