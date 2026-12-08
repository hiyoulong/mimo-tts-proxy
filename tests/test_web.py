"""Web 控制台 + 配置接口端到端测试（从仓库根目录运行）。

前置：mock_upstream.py 起在 9099，server.py 起在 8800 且 MIMO_BASE_URL 指向 mock：

    MOCK_PORT=9099 python mock_upstream.py &
    MIMO_API_KEY=test MIMO_BASE_URL=http://127.0.0.1:9099/v1 python server.py &
    python tests/test_web.py

测试会改写仓库根目录 .env 里的 MIMO_PROXY_API_KEY / MIMO_MAX_CONCURRENCY —— 请务必在
指向 mock 的测试实例上跑，不要在线上实例上执行。
"""
import io
import os
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

import httpx

BASE = os.environ.get("MIMO_TEST_BASE", "http://127.0.0.1:8800")
ENV = Path(__file__).resolve().parent.parent / ".env"
TMP_WAV = Path(tempfile.gettempdir()) / "mimo_test_voice.wav"
fails = 0


def check(name, cond, extra=""):
    global fails
    if not cond:
        fails += 1
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {str(extra)[:200]}")


def make_wav(path: Path) -> bytes:
    frames = b"".join(struct.pack("<h", 8000 * (i % 32 < 16) - 4000 * (i % 32 >= 16)) for i in range(4800))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(frames)
    path.write_bytes(buf.getvalue())
    return buf.getvalue()


c = httpx.Client(timeout=90, base_url=BASE)

# 0. 前置检查
try:
    health = c.get("/health").json()
except Exception as exc:  # noqa: BLE001
    sys.exit(f"代理未启动（{BASE}/health 不通）：{exc}")
if health.get("auth"):
    sys.exit("当前实例已开启鉴权，测试会改写它的 .env；请改在测试实例上运行（或先在页面里关闭鉴权）")
if not str(health.get("upstream", "")).startswith(("http://127.0.0.1", "http://localhost")):
    sys.exit(f"上游不是 mock（{health.get('upstream')}），为避免消耗额度已中止")

# 0.5 隔离检查：本测试会改写服务端 .env，绝不能在仓库真实 .env 上跑。
# 启动测试实例时应显式指定临时环境文件：
#     MIMO_PROXY_ENV_FILE=$(mktemp -u /tmp/mimo_test_env.XXXX).env python server.py
try:
    env_file = str(c.get("/api/settings").json().get("env_file") or "")
except Exception:  # noqa: BLE001
    env_file = ""
# 后续断言要读服务端真正使用的环境文件，而不是仓库里的
if env_file:
    ENV = Path(env_file)
# 测试用的临时 env 先铺一份模板，才能验证「保存时保留注释与其他变量」
try:
    if not ENV.exists() or "MIMO_PROXY_PORT" not in ENV.read_text(encoding="utf-8"):
        example = Path(__file__).resolve().parent.parent / ".env.example"
        if example.exists():
            ENV.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
except OSError:
    pass

if env_file and Path(env_file).resolve() == (Path(__file__).resolve().parent.parent / ".env").resolve():
    sys.exit(
        "拒绝执行：测试实例正在使用仓库真实 .env（" + env_file + "）。\n"
        "请用临时环境文件启动测试实例，例如：\n"
        "  MIMO_PROXY_ENV_FILE=/tmp/mimo_test.env python server.py\n"
        "如确需在真实 .env 上跑，设置 MIMO_TEST_ALLOW_REAL_ENV=1。"
    ) if os.environ.get("MIMO_TEST_ALLOW_REAL_ENV") != "1" else None

# 1. 页面与状态
r = c.get("/")
check("GET / 返回控制台页面", r.status_code == 200 and "MiMo TTS 网关" in r.text and "在线测试" in r.text,
      f"{r.status_code} {r.headers.get('content-type')} {len(r.text)}B")
check("health 带 ffmpeg/鉴权/并发字段", "ffmpeg" in health and "auth" in health and "max_concurrency" in health, health)

# 2. 设置读取（密钥掩码）
s = c.get("/api/settings").json()
check("/api/settings 可读", "mimo_api_key" in s, s)
check("密钥只回显尾 4 位", s["mimo_api_key"].startswith("*") and len(s["mimo_api_key"]) <= 10, s["mimo_api_key"])

# 2b. 本机引导接口（无 key 时应报告 auth=false）
r = c.get("/api/bootstrap")
check("bootstrap 本机可达", r.status_code == 200 and r.json()["auth"] is False, r.text[:80])
check("bootstrap 禁止缓存", "no-store" in r.headers.get("cache-control", ""), r.headers.get("cache-control"))
check("bootstrap 伪造 Host 被拒", c.get("/api/bootstrap", headers={"Host": "evil.example"}).status_code == 403)

# 3. 保存密钥 + 并发，检查 .env 落盘
r = c.post("/api/settings", json={"proxy_api_key": "mtpk_webtest", "max_concurrency": 2})
check("保存代理密钥", r.status_code == 200 and r.json()["proxy_api_key_set"], r.text[:120])
env_text = ENV.read_text(encoding="utf-8")
check(".env 写入密钥", "MIMO_PROXY_API_KEY=mtpk_webtest" in env_text)
check(".env 保留注释/其他变量", "MIMO_PROXY_PORT" in env_text and "MIMO_PROXY_DATA_DIR" in env_text)
check(".env 写入并发数", "MIMO_MAX_CONCURRENCY=2" in env_text)
check("health 立即反映鉴权开启", c.get("/health").json()["auth"] is True)

# 4. 鉴权生效
AK = {"Authorization": "Bearer mtpk_webtest"}
check("无 key 401", c.get("/v1/voices").status_code == 401)
check("错误 key 401", c.get("/v1/voices", headers={"Authorization": "Bearer nope"}).status_code == 401)
check("正确 key 200", c.get("/v1/voices", headers=AK).status_code == 200)
check("无 key 改配置 401", c.post("/api/settings", json={"max_concurrency": 1}).status_code == 401)

# 4b. 引导接口把同一把 key 交给本机页面
r = c.get("/api/bootstrap")
check("bootstrap 返回当前密钥", r.status_code == 200 and r.json()["proxy_api_key"] == "mtpk_webtest", r.text[:80])
check("bootstrap 仍拒外部 Host", c.get("/api/bootstrap", headers={"Host": "attacker.test"}).status_code == 403)

# 5. 非法上游地址
r = c.post("/api/settings", headers=AK, json={"base_url": "ftp://x"})
check("非法 base_url 被拒", r.status_code == 400, r.text[:100])
check("被拒时不写 .env", "ftp://x" not in ENV.read_text(encoding="utf-8"))

# 6. 连通性测试
r = c.post("/api/test-connection", headers=AK)
check("测试连通性", r.status_code == 200 and r.json().get("audio_bytes", 0) > 0, r.text[:120])

# 7. 上传 + 合成
wav = make_wav(TMP_WAV)
r = c.post("/v1/voices", headers=AK, files={"file": ("_test_voice.wav", wav, "audio/wav")},
           data={"name": "网页上传的音色"})
check("上传音色", r.status_code == 201, r.text[:120])
vid = r.json()["id"] if r.status_code == 201 else ""

r = c.post("/v1/audio/speech", headers=AK,
           json={"model": "mimo-v2.5-tts-voiceclone", "input": "今天天气真不错。", "voice": vid,
                 "response_format": "mp3", "instructions": "用轻快的语气说"})
check("合成 mp3（含风格指令）", r.status_code == 200 and r.content[:3] == b"ID3", f"{r.status_code} {len(r.content)}B")

with c.stream("POST", "/v1/chat/completions", headers=AK,
              json={"model": "mimo-v2.5-tts-voiceclone", "stream": True,
                    "messages": [{"role": "assistant", "content": "流式"}],
                    "audio": {"format": "pcm16", "voice": vid}}) as resp:
    got = "".join(resp.iter_text())
check("流式 SSE 仍可用", resp.status_code == 200 and "[DONE]" in got, f"{len(got)}B")

# 8. 关闭鉴权
r = c.post("/api/settings", headers=AK, json={"proxy_api_key": ""})
check("关闭鉴权", r.status_code == 200 and r.json()["proxy_api_key_set"] is False, r.text[:100])
check(".env 移除密钥行", "MIMO_PROXY_API_KEY=" not in ENV.read_text(encoding="utf-8"))
check("恢复免鉴权访问", c.get("/v1/voices").status_code == 200)

# 9. 清理
if vid:
    c.delete(f"/v1/voices/{vid}")
Path(TMP_WAV).unlink(missing_ok=True)

print("\nFAILURES:", fails)
sys.exit(1 if fails else 0)
