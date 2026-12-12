# MiMo TTS Proxy

> An OpenAI-compatible TTS gateway for Xiaomi MiMo voice clone. MiMo cannot store cloned voices
> server-side, so this proxy keeps the audio samples locally and injects them on every call —
> any OpenAI-compatible client can then use a plain voice name.

本地 OpenAI 兼容 TTS 网关。MiMo 的 `mimo-v2.5-tts-voiceclone` 不支持云端保存克隆音色，每次调用都要内联传样本（mp3/wav，base64 ≤10MB）。本服务把样本存在本地，转发时自动注入，其他设备用普通 OpenAI 客户端即可调用。

```
其他设备 ──OpenAI API──▶ 代理(8800) ──注入样本──▶ api.xiaomimimo.com
                            └─ 样本/注册表在 ./data/
```

服务本身**只有 API，没有 Web 界面**：配置、音色管理、连通性测试、命令行合成都由同目录的
`mimoctl.py` 完成（只在本机跑，直接读写 `.env` 与 `./data/`）。这样对外暴露的就只剩必须的那个
端口，没有任何管理入口可以被扫到或打。

## 快速开始

**Windows：双击 `setup.bat` 就行**——第一次会自动建 `.venv`、装依赖（默认 PyPI 不通时自动切清华镜像），
然后进入中文菜单：填 MiMo Key、生成调用方 Key、上传音色、测试、合成，全是数字选项，不用记命令。
菜单里按 `s` 会另开一个窗口把服务跑起来，然后回来继续操作。

**Linux / macOS：`./setup.sh`**（等价于 Windows 的 `setup.bat`）——同样会自动建 `.venv`、装依赖、
生成 `.env`，然后进同一个中文菜单。`./start.sh` 只负责把服务跑起来（前台阻塞）。

```bash
./setup.sh                # 配置：密钥 / 音色 / 调用信息 / 自检
./start.sh                # 跑服务（Ctrl+C 停止）

# 另开一个终端，做一次配置与自检
python mimoctl.py doctor
python mimoctl.py key set-mimo sk-xxxx        # 填 MiMo 官方 Key
python mimoctl.py key set-proxy               # 生成调用方密钥（只打印一次）
python mimoctl.py restart                     # 让新配置生效（systemd；Windows 就重启 start.bat）
python mimoctl.py test                        # 花一次额度，验证整条链路
```

`start.sh` / `start.bat` 会自动建 `.venv`、装依赖、修正 data 目录，然后前台启动，Ctrl+C 停止。
手动启动等价于 `.venv/bin/python server.py`（Windows：`.venv\Scripts\python.exe server.py`）。

`.env` 启动时自动加载，环境变量优先于它。Windows 上如果 `.env` 里是 Linux 的绝对 data 路径
（`MIMO_PROXY_DATA_DIR=/home/...`），启动脚本会自动换成 `./data`。

## 命令行（替代原来的 Web 界面）

所有命令都在项目目录里执行。改配置类命令只是写 `.env`，**重启服务后生效**
（`python mimoctl.py status` 会把「磁盘配置」和「进程里跑着的配置」对比给你看）。

| 命令 | 作用 |
|---|---|
| `python mimoctl.py status` | 配置 + 运行状态总览 |
| `python mimoctl.py key show` | 脱敏查看两把密钥 |
| `python mimoctl.py key set-mimo <KEY>` | 设置 MiMo 官方 Key |
| `python mimoctl.py key set-proxy [KEY]` | 设置/随机生成调用方密钥 |
| `python mimoctl.py key clear-proxy` | 删除调用方密钥（= 关闭鉴权，需确认） |
| `python mimoctl.py upstream show` | 查看上游与白名单 |
| `python mimoctl.py upstream set <URL> [--allow-host HOST]` | 改上游（默认只允许官方域名） |
| `python mimoctl.py concurrency [N]` | 查看/设置上游并发 |
| `python mimoctl.py voices list` | 列出音色（服务没跑也能用） |
| `python mimoctl.py voices add <文件> [名称]` | 上传样本注册音色（服务没跑也能用） |
| `python mimoctl.py voices rm <ID>` | 删除音色与样本（服务没跑也能用） |
| `python mimoctl.py test` | 用一次最小合成验证上游 key |
| `python mimoctl.py say "文本" [-v 音色] [-f mp3] [-o 文件]` | 命令行合成到文件 |
| `python mimoctl.py info` | 打印调用信息：base_url（本机/局域网/公网）、模型、可用音色、密钥、curl 与 SDK 示例（存 `call-info.txt`，已 gitignore） |
| `python mimoctl.py doctor` | 环境自检（没配 key、没重启、ffmpeg 缺失都会点出来） |
| `python mimoctl.py menu` | 交互菜单（Windows 双击 `setup.bat` 就是它） |
| `python mimoctl.py restart` | 尽力重启（systemd user unit） |

通用参数：`-u/--url` 指定服务地址（默认 `http://127.0.0.1:<端口>`），`--env-file` 指定别的 `.env`。

**音色管理不依赖服务**：音色库就是 `data/voices.json` + `data/samples/` 两个文件，CLI 和服务共用同一份
`voicestore.py`。服务在跑时 CLI 走 HTTP（立刻生效、内存缓存同步）；服务没跑时 CLI 直接读写文件，
下次启动自然读到。`test` 和 `say` 是真的要打上游，才必须先把服务起来。

## 安全提示（务必读）

- **默认监听 `0.0.0.0`**，方便局域网/反代访问；只想本机用请设 `MIMO_PROXY_HOST=127.0.0.1`。
- **对外监听但没有设置 `MIMO_PROXY_API_KEY` 时，启动会自动生成一把随机密钥**并写回 `.env`，
  同时在控制台打印出来。调用方必须带 `Authorization: Bearer <该密钥>`。
  想显式关闭这个保护（例如完全隔离的内网），设 `MIMO_PROXY_ALLOW_INSECURE=1`。
- **上游地址有白名单**：默认只允许 `api.xiaomimimo.com`。因为代理会用你的 `MIMO_API_KEY`
  去请求上游，随便改 base_url 等于把官方 key 送给对方；要换主机必须显式
  `upstream set ... --allow-host <host>`（写进 `MIMO_ALLOWED_UPSTREAM_HOSTS`）。
- 上传的样本**按文件头校验**（RIFF/WAVE、ID3/MPEG 帧同步），改名成 `.mp3` 的 HTML 进不来；
  单请求体超过 12MB 会在读进内存前就被拒。
- 音色样本是**真人声音**，`data/` 与 `.env` 已在 `.gitignore` 里，**不要提交、不要分享**。
- 对外暴露时请套 HTTPS 反代（nginx/Caddy/Cloudflare），让调用方密钥不要明文过公网；
  参考 `deploy/nginx.conf.example`。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/audio/speech` | OpenAI TTS：`{model, input, voice, response_format, instructions}`，返回音频 |
| POST | `/v1/chat/completions` | MiMo 原生格式透传，`audio.voice` 可直接填本地音色，支持 `stream` |
| POST | `/v1/voices` | multipart 注册音色：`file`(mp3/wav) + 可选 `name` |
| POST | `/v1/voices/json` | JSON 注册：`audio_data_uri` 或 `audio_base64` + `mime_type` |
| GET | `/v1/voices` | 列出音色 |
| DELETE | `/v1/voices/{id}` | 删除音色与样本 |
| GET | `/v1/models` | 可用模型 |
| GET | `/health` | 健康检查（免鉴权，只回版本/音色数/上游主机名） |

`/`、`/docs`、`/openapi.json` 都已关闭：没有页面可看，也没有接口清单可扫。

`voice` 可填：本地音色 id/name、预置音色（`mimo_default`/`冰糖`/`茉莉`/`苏打`/`白桦`/`Mia`/`Chloe`/`Milo`/`Dean`）或自带 `data:` URI。

`response_format`：`wav`/`pcm` 走 MiMo 原生，`mp3`/`opus`/`flac`/`aac` 由本地 ffmpeg 转码。

**ffmpeg 不用手动装**：`requirements.txt` 里的 `imageio-ffmpeg` 自带一份静态二进制，`pip install -r requirements.txt` 就够了（无需 root，Windows/Linux 通吃）。
查找顺序：`MIMO_PROXY_FFMPEG` 指定的路径 → PATH 里的 `ffmpeg` → `imageio-ffmpeg` 自带的静态版；启动横幅和 `python mimoctl.py doctor` 都会打印实际用的是哪一个。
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
| `MIMO_ALLOWED_UPSTREAM_HOSTS` | 白名单之外额外允许的上游主机名，逗号分隔 |
| `MIMO_PROXY_HOST` | 监听地址，默认 `0.0.0.0`；只本机用设 `127.0.0.1` |
| `MIMO_PROXY_ALLOW_INSECURE` | 设为 `1` 时，对外监听且无密钥也不再自动生成（默认不放行） |
| `MIMO_PROXY_PORT` | 监听端口，默认 8800 |
| `MIMO_PROXY_DATA_DIR` | 样本与注册表目录，默认 `./data` |
| `MIMO_MAX_CONCURRENCY` | 上游并发，默认 1（MiMo 并发 6 起大量 429） |
| `MIMO_PROXY_FFMPEG` | ffmpeg 路径，默认从 PATH 找 |

## 测试

```bash
python tests/test_cli.py    # 自己起 mock 上游 + 临时实例，跑完自清理，不消耗额度
```

另有一套纯 HTTP 的端到端脚本（需要手动起实例）：

```bash
MOCK_PORT=9099 .venv/bin/python mock_upstream.py &
MIMO_API_KEY=test MIMO_BASE_URL=http://127.0.0.1:9099/v1 \
  MIMO_ALLOWED_UPSTREAM_HOSTS=127.0.0.1 \
  MIMO_PROXY_ENV_FILE=/tmp/mimo_test.env .venv/bin/python server.py &
KEY=<测试实例的 MIMO_PROXY_API_KEY> bash tests/test_e2e.sh
```

`mock_upstream.py` 模拟上游，不消耗额度。测试实例请用**临时环境文件与临时 data 目录**，
别指向仓库真实的 `.env` / `data/`。

## 提交前检查

```bash
git status --short        # 不应出现 .env、data/、任何 mp3/wav
git diff --cached --name-only | grep -E '(^|/)\.env$|^data/' && echo "别提交密钥/样本！"
```

`.env`、`data/`（真人声音样本）、`.venv/` 已在 `.gitignore` 里，不要提交。

## License

[MIT](LICENSE)
