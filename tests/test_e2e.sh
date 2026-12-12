#!/usr/bin/env bash
# 端到端测试（从仓库根目录运行）。前置：
#   MOCK_PORT=9099 python mock_upstream.py &
#   MIMO_API_KEY=test MIMO_BASE_URL=http://127.0.0.1:9099/v1 python server.py &
#   PYTHON=python bash tests/test_e2e.sh
set -e
BASE=${BASE:-http://127.0.0.1:8800}
TDIR="${TMPDIR:-/tmp}"          # Windows/git-bash 上 TMPDIR 不是 /tmp
mkdir -p "$TDIR" 2>/dev/null || TDIR="$PWD"
TDIR="$(cd "$TDIR" && { pwd -W 2>/dev/null || pwd; })"   # 统一成原生可读路径（msys 下 '/tmp' -> 'C:/.../Temp'）
export TDIR
PY="${PYTHON:-python3}"
export PY
# 服务开了鉴权时用 KEY=... 传服务密钥；不传就按免鉴权跑
AUTH=()
[ -n "${KEY:-}" ] && AUTH=(-H "Authorization: Bearer $KEY")
# 中文一律经 UTF-8 文件传递：Windows 的 shell 参数编码会把中文变成 GBK，直接 -d 会 400
"$PY" - <<'EOF'
import io, json, os, pathlib, struct, wave

tdir = pathlib.Path(os.environ["TDIR"])
frames = b"".join(struct.pack("<h", 8000*(i % 32 < 16) - 4000*(i % 32 >= 16)) for i in range(4800))
buf = io.BytesIO()
with wave.open(buf, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
    w.writeframes(frames)
(tdir / "test_voice.wav").write_bytes(buf.getvalue())

def dump(name, body):
    (tdir / f"req_{name}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

dump("speech", {"model": "mimo-v2.5-tts-voiceclone", "input": "你好，世界。", "voice": "@VID@",
                "response_format": "wav", "instructions": "用平静的语气说"})
dump("chat", {"model": "mimo-v2.5-tts-voiceclone",
              "messages": [{"role": "assistant", "content": "你好。"}],
              "audio": {"format": "pcm16", "voice": "@VID@"}})
dump("stream", {"model": "mimo-v2.5-tts-voiceclone", "stream": True,
                "messages": [{"role": "assistant", "content": "流式测试。"}],
                "audio": {"format": "pcm16", "voice": "@VID@"}})
dump("bad", {"model": "mimo-v2.5-tts-voiceclone", "input": "x", "voice": "不存在", "response_format": "wav"})
print("样本与请求体已生成：", tdir)
EOF

echo "== 1. health =="
curl -sf "${AUTH[@]}" "$BASE/health"; echo

echo "== 2. 注册音色（multipart）=="
RESP=$(curl -sf "${AUTH[@]}" -F "file=@$TDIR/test_voice.wav" -F "name=test-voice" "$BASE/v1/voices")
echo "$RESP"
VID=$(echo "$RESP" | "$PY" -c "import sys,json;print(json.load(sys.stdin)['id'])")
export VID
"$PY" - <<'EOF'
import os, pathlib
tdir = pathlib.Path(os.environ["TDIR"]); vid = os.environ["VID"]
for p in tdir.glob("req_*.json"):
    p.write_text(p.read_text(encoding="utf-8").replace("@VID@", vid), encoding="utf-8")
EOF

echo "== 3. 列出音色 =="
curl -sf "${AUTH[@]}" "$BASE/v1/voices"; echo

echo "== 4. /v1/audio/speech 用本地音色（wav）=="
curl -sf "${AUTH[@]}" "$BASE/v1/audio/speech" -H 'Content-Type: application/json' \
  --data-binary "@$TDIR/req_speech.json" \
  -o "$TDIR/out_speech.wav" -w "HTTP %{http_code} type=%{content_type} size=%{size_download}\n"
file "$TDIR/out_speech.wav"

echo "== 5. chat/completions 透传（非流式）=="
curl -sf "${AUTH[@]}" "$BASE/v1/chat/completions" -H 'Content-Type: application/json' \
  --data-binary "@$TDIR/req_chat.json" \
  -o "$TDIR/out_chat.json" -w "HTTP %{http_code}\n"
"$PY" -c "import json,os,pathlib;d=json.loads((pathlib.Path(os.environ['TDIR'])/'out_chat.json').read_text());print('audio.data len:',len(d['choices'][0]['message']['audio']['data']))"

echo "== 6. chat/completions 流式 =="
curl -sfN "${AUTH[@]}" "$BASE/v1/chat/completions" -H 'Content-Type: application/json' \
  --data-binary "@$TDIR/req_stream.json" | head -c 160; echo

echo "== 7. 未注册音色应 404 =="
curl -s "${AUTH[@]}" -o "$TDIR/probe.out" -w "HTTP %{http_code}\n" "$BASE/v1/audio/speech" -H 'Content-Type: application/json' \
  --data-binary "@$TDIR/req_bad.json"

echo "== 8. 删除音色 =="
curl -sf "${AUTH[@]}" -X DELETE "$BASE/v1/voices/$VID"; echo
curl -s "${AUTH[@]}" -o "$TDIR/probe.out" -w "删除后再查: HTTP %{http_code}\n" "$BASE/v1/voices/$VID" -X DELETE
echo "全部测试完成"
