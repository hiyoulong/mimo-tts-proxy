# MiMo TTS Proxy

> An OpenAI-compatible TTS gateway for Xiaomi MiMo voice clone. MiMo cannot store cloned voices
> server-side, so this proxy keeps the audio samples locally and injects them on every call —
> any OpenAI-compatible client can then use a plain voice name.

本地 OpenAI 兼容 TTS 网关。MiMo 的 `mimo-v2.5-tts-voiceclone` 不支持云端保存克隆音色，每次调用都要内联传样本（mp3/wav，base64 ≤10MB）。本服务把样本存在本地，转发时自动注入，其他设备用普通 OpenAI 客户端即可调用。

```
其他设备 ──OpenAI API──▶ 代理(8800) ──注入样本──▶ api.xiaomimimo.com
                            └─ 样本/注册表在 ./data/
```

## 快速开始

```bash
cp .env.example .env      # 填 MIMO_API_KEY，也可留空，启动后在页面里填
./start.sh                # Windows：双击 start.bat，或 cmd 里跑 start.bat
```

脚本会自动建 `.venv`、装依赖、修正 data 目录，然后前台启动，Ctrl+C 停止。手动启动等价于
`.venv/bin/python server.py`（Windows：`.venv\Scripts\python.exe server.py`）。

打开 `http://127.0.0.1:8800/` 就是控制台：改密钥、上传音色、看音色 ID、在线合成试听。

- 本机（127.0.0.1）打开自动免填服务密钥；用局域网地址打开需要粘贴一次（存浏览器 localStorage）。
- 「密钥设置」保存会写回 `.env` 并立即生效，不用重启。
- 要给别的设备用：页面「调用信息」里有现成的 Base URL、Key 和 SDK 片段。

`.env` 启动时自动加载，环境变量优先于它。Windows 上如果 `.env` 里是 Linux 的绝对 data 路径（`MIMO_PROXY_DATA_DIR=/home/...`），启动脚本会自动换成 `./data`。

## 安全提示（务必读）

- **默认监听 `0.0.0.0`**，方便局域网/反代访问；只想本机用请设 `MIMO_PROXY_HOST=127.0.0.1`。
- **对外监听但没有设置 `MIMO_PROXY_API_KEY` 时，启动会自动生成一把随机密钥**并写回 `.env`，同时在控制台打印出来。调用方必须带 `Authorization: Bearer <密钥>`。
  想显式关闭这个保护（例如完全隔离的内网），设 `MIMO_PROXY_ALLOW_INSECURE=1`。
- 音色样本是**真人声音**，`data/` 与 `.env` 已在 `.gitignore` 里，**不要提交、不要分享**。
- 对外暴露时建议套 HTTPS 反代（nginx/Caddy/Cloudflare），并参考「长文本」一节设置超时。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | Web 控制台 |
| POST | `/v1/audio/speech` | OpenAI TTS：`{model, input, voice, response_format, instructions}`，返回音频 |
| POST | `/v1/chat/completions` | MiMo 原生格式透传，`audio.voice` 可直接填本地音色，支持 `stream` |
| POST | `/v1/voices` | multipart 注册音色：`file`(mp3/wav) + 可选 `name` |
| POST | `/v1/voices/json` | JSON 注册：`audio_data_uri` 或 `audio_base64` + `mime_type` |
| GET | `/v1/voices` | 列出音色 |
| DELETE | `/v1/voices/{id}` | 删除音色与样本 |
| GET | `/v1/models` | 可用模型 |
| GET/POST | `/api/settings` | 读写配置（密钥只回显尾 4 位） |
| GET | `/api/bootstrap` | 仅本机：把服务密钥交给页面，实现免填 |
| POST | `/api/test-connection` | 用一次最小合成验证上游密钥 |
| GET | `/health` | 健康检查（免鉴权） |

`voice` 可填：本地音色 id/name、预置音色（`mimo_default`/`冰糖`/`茉莉`/`苏打`/`白桦`/`Mia`/`Chloe`/`Milo`/`Dean`）或自带 `data:` URI。

`response_format`：`wav`/`pcm` 走 MiMo 原生，`mp3`/`opus`/`flac`/`aac` 由本地 ffmpeg 转码。

**ffmpeg 不用手动装**：`requirements.txt` 里的 `imageio-ffmpeg` 自带一份静态二进制，`pip install -r requirements.txt` 就够了（无需 root，Windows/Linux 通吃）。
查找顺序：`MIMO_PROXY_FFMPEG` 指定的路径 → PATH 里的 `ffmpeg` → `imageio-ffmpeg` 自带的静态版；`GET /health` 里的 `ffmpeg_path` 会告诉你实际用的是哪一个。
如果你更喜欢系统包管理器装的 ffmpeg，`apt install ffmpeg` 之类装上后会自动优先使用它。风格控制用 `instructions`，或直接在文本里写 `(开心)` 这类音频标签。

**长文本**：代理是整段合成后一次性返回（上游一次性给 base64，无法真流式）。经 Cloudflare 反代时单请求上限约 100 秒，**超过 ~500 字的文本请由客户端按句切分、串行请求**；自建 nginx 反代请设置 `proxy_read_timeout 300s; proxy_buffering off;`。

## 调用

```python
from openai import OpenAI
client = OpenAI(base_url="http://<本机IP>:8800/v1", api_key="MIMO_PROXY_API_KEY")
client.audio.speech.create(
    model="mimo-v2.5-tts-voiceclone", voice="音色id或name",
    input="要合成的文本", response_format="wav").stream_to_file("out.wav")
```

## 配置

| 变量 | 说明 |
|---|---|
| `MIMO_API_KEY` | MiMo 官方 Key（必填） |
| `MIMO_PROXY_API_KEY` | 调用方密钥；留空 = 不鉴权 |
| `MIMO_BASE_URL` | 上游地址，默认 `https://api.xiaomimimo.com/v1` |
| `MIMO_PROXY_HOST` | 监听地址，默认 `0.0.0.0`；只本机用设 `127.0.0.1` |
| `MIMO_PROXY_ALLOW_INSECURE` | 设为 `1` 时，对外监听且无密钥也不再自动生成（默认不放行） |
| `MIMO_PROXY_PORT` | 监听端口，默认 8800 |
| `MIMO_PROXY_DATA_DIR` | 样本与注册表目录，默认 `./data` |
| `MIMO_MAX_CONCURRENCY` | 上游并发，默认 1（MiMo 并发 6 起大量 429） |
| `MIMO_PROXY_FFMPEG` | ffmpeg 路径，默认从 PATH 找 |

## 测试

```bash
MOCK_PORT=9099 .venv/bin/python mock_upstream.py &
MIMO_API_KEY=test MIMO_BASE_URL=http://127.0.0.1:9099/v1 \
  MIMO_PROXY_ENV_FILE=/tmp/mimo_test.env .venv/bin/python server.py &
bash tests/test_e2e.sh && python tests/test_web.py
```

`mock_upstream.py` 模拟上游，不消耗额度。`test_web.py` 会改写服务端 `.env` 里的服务密钥，所以测试实例必须用**临时环境文件**启动（如上）；脚本检测到实例指向仓库真实 `.env` 会直接拒绝执行（确认无妨可设 `MIMO_TEST_ALLOW_REAL_ENV=1`）。

## 提交前检查

```bash
git status --short        # 不应出现 .env、data/、任何 mp3/wav
git diff --cached --name-only | grep -E '(^|/)\.env$|^data/' && echo "别提交密钥/样本！"
```

`.env`、`data/`（真人声音样本）、`.venv/` 已在 `.gitignore` 里，不要提交。MiMo TTS 目前限时免费，收费后请到控制台查看用量。

## License

[MIT](LICENSE)
