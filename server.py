"""MiMo TTS Proxy — OpenAI 兼容的本地语音合成网关。

MiMo 官方 `mimo-v2.5-tts-voiceclone` 不支持把克隆音色保存到云端，
每次调用都要内联传音频样本。本服务把样本存在本地，对外暴露
OpenAI 兼容接口（/v1/audio/speech、/v1/chat/completions），
在转发时自动注入样本，调用方只需用普通 voice 名称即可。

环境变量：
  MIMO_API_KEY        MiMo 平台 API Key（必填，仅保存在本地服务端）
  MIMO_BASE_URL       默认 https://api.xiaomimimo.com/v1
  MIMO_PROXY_API_KEY  可选；设置后所有接口要求 Bearer 认证
  MIMO_PROXY_DATA_DIR 默认 ./data
  MIMO_PROXY_ENV_FILE 默认同目录 .env（Web 界面保存时写回这里）
  MIMO_PROXY_FFMPEG   ffmpeg 路径（默认从 PATH 找，用于 mp3/opus/flac/aac 转码）
  MIMO_PROXY_PORT     默认 8800

Web 控制台：http://<host>:8800/ （改密钥、上传音色、在线合成试听）
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
# 密钥落盘文件：Web 界面保存后写回这里，systemd 的 EnvironmentFile 指向同一个文件
ENV_FILE = Path(os.environ.get("MIMO_PROXY_ENV_FILE") or Path(__file__).with_name(".env"))
WEB_DIR = Path(__file__).with_name("web")


def _load_env_file(path: Path) -> None:
    """把 .env 读进 os.environ；已存在的环境变量优先（与 systemd 的 EnvironmentFile 一致）。

    这样直接 `python server.py` 也能用 Web 界面里保存过的密钥，不必依赖 systemd。
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, val = line.partition("=")
        if not sep:
            continue
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key, val)


_load_env_file(ENV_FILE)

DATA_DIR = Path(os.environ.get("MIMO_PROXY_DATA_DIR", "./data"))
SAMPLES_DIR = DATA_DIR / "samples"
REGISTRY_FILE = DATA_DIR / "voices.json"

# MiMo 文档允许的样本 MIME
ALLOWED_MIME = {"audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav"}
MIME_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav"}
# 对外返回格式。MiMo 上游只输出 wav/pcm16，其余格式在本地用 ffmpeg 从 wav 转码。
UPSTREAM_FORMATS = {"wav": "wav", "pcm": "pcm16", "pcm16": "pcm16"}
FFMPEG_CODECS = {
    "mp3": ["-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3"],
    "opus": ["-c:a", "libopus", "-b:a", "48k", "-f", "ogg"],
    "flac": ["-c:a", "flac", "-f", "flac"],
    "aac": ["-c:a", "aac", "-b:a", "128k", "-f", "adts"],
}
SUPPORTED_FORMATS = set(UPSTREAM_FORMATS) | set(FFMPEG_CODECS)
MIME_OUT = {
    "wav": "audio/wav",
    "pcm": "audio/pcm;rate=24000", "pcm16": "audio/pcm;rate=24000",
    "mp3": "audio/mpeg", "opus": "audio/ogg;codecs=opus",
    "flac": "audio/flac", "aac": "audio/aac",
}
FFMPEG_CANDIDATES = tuple(c for c in (os.environ.get("MIMO_PROXY_FFMPEG"), "ffmpeg") if c)


def _ffmpeg_bin() -> str:
    """按顺序找 ffmpeg：显式配置 -> PATH -> imageio-ffmpeg 自带的静态二进制。"""
    import shutil
    for cand in FFMPEG_CANDIDATES:
        found = shutil.which(cand) if "/" not in cand else (cand if Path(cand).exists() else None)
        if found:
            return found
    # pip 装的 imageio-ffmpeg 自带一份静态 ffmpeg，无需 root、无需系统包管理器
    try:
        import imageio_ffmpeg  # type: ignore
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    raise HTTPException(
        500,
        "服务端未找到 ffmpeg，无法输出 mp3/opus/flac/aac。"
        "请运行 pip install -r requirements.txt（含 imageio-ffmpeg），"
        "或用 MIMO_PROXY_FFMPEG 指定 ffmpeg 路径。",
    )


def _ffmpeg_available() -> bool:
    try:
        _ffmpeg_bin()
        return True
    except HTTPException:
        return False


def _ffmpeg_path() -> str:
    try:
        return _ffmpeg_bin()
    except HTTPException:
        return ""


async def _transcode(wav: bytes, target: str) -> bytes:
    """把 MiMo 返回的 wav 用 ffmpeg 转码为目标格式（opus 为 ogg 容器）。"""
    proc = await asyncio.create_subprocess_exec(
        _ffmpeg_bin(), "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0", *FFMPEG_CODECS[target], "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(wav)
    if proc.returncode != 0 or not out:
        raise HTTPException(502, f"ffmpeg 转码 {target} 失败: {err.decode()[:200]}")
    return out


MAX_B64_LEN = 10 * 1024 * 1024  # 文档：base64 字符串不超过 10MB

TTS_MODELS = ["mimo-v2.5-tts", "mimo-v2.5-tts-voicedesign", "mimo-v2.5-tts-voiceclone"]
# MiMo 预置音色（voiceclone 模型不支持，但代理不做硬限制，由上游报错）
PRESET_VOICES = {"mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"}


def _mask(secret: str) -> str:
    """只回显尾 4 位，避免把密钥整串送到浏览器。"""
    if not secret:
        return ""
    return "*" * 6 + secret[-4:] if len(secret) > 8 else "*" * len(secret)


def _env_quote(value: str) -> str:
    if value == "" or re.search(r"[\s#'\"]", value):
        return '"' + value.replace('"', '\\"') + '"'
    return value


ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class Settings:
    """运行时可改的配置：保存即写回 .env 并立刻生效（端口除外）。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.mimo_api_key = os.environ.get("MIMO_API_KEY", "")
        self.proxy_api_key = os.environ.get("MIMO_PROXY_API_KEY", "")
        self.base_url = (os.environ.get("MIMO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.max_concurrency = max(1, int(os.environ.get("MIMO_MAX_CONCURRENCY") or 1))
        self.port = int(os.environ.get("MIMO_PROXY_PORT", "8800"))
        # 绑定地址：默认 0.0.0.0 保持向后兼容；只想本机访问就设 127.0.0.1
        self.host = (os.environ.get("MIMO_PROXY_HOST") or "0.0.0.0").strip() or "0.0.0.0"

    def public(self) -> dict[str, Any]:
        return {
            "mimo_api_key": _mask(self.mimo_api_key),
            "mimo_api_key_set": bool(self.mimo_api_key),
            "proxy_api_key": _mask(self.proxy_api_key),
            "proxy_api_key_set": bool(self.proxy_api_key),
            "base_url": self.base_url,
            "max_concurrency": self.max_concurrency,
            "port": self.port,
            "host": self.host,
            "env_file": str(ENV_FILE),
        }

    def _render_env(self) -> str:
        """在保留注释和其他变量的前提下，覆盖/补齐本服务管理的四项。"""
        values = {
            "MIMO_API_KEY": self.mimo_api_key,
            "MIMO_PROXY_API_KEY": self.proxy_api_key,
            "MIMO_BASE_URL": self.base_url,
            "MIMO_MAX_CONCURRENCY": str(self.max_concurrency),
        }
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
        seen: set[str] = set()
        out: list[str] = []
        for line in lines:
            m = ENV_KEY_RE.match(line)
            key = m.group(1) if m else None
            if key in values:
                seen.add(key)
                if values[key] == "":
                    continue  # 空密钥 = 不写该行（等于关闭鉴权）
                out.append(f"{key}={_env_quote(values[key])}")
            else:
                out.append(line)
        for key, val in values.items():
            if key not in seen and val != "":
                out.append(f"{key}={_env_quote(val)}")
        return "\n".join(out).rstrip("\n") + "\n"

    async def save(self, data: dict[str, Any]) -> None:
        global UPSTREAM_SEM
        async with self._lock:
            if "mimo_api_key" in data:
                self.mimo_api_key = str(data["mimo_api_key"] or "").strip()
            if "proxy_api_key" in data:
                self.proxy_api_key = str(data["proxy_api_key"] or "").strip()
            if "base_url" in data:
                base = str(data["base_url"] or "").strip().rstrip("/")
                if base and not base.startswith(("http://", "https://")):
                    raise HTTPException(400, "上游地址必须以 http:// 或 https:// 开头")
                self.base_url = base or DEFAULT_BASE_URL
            if data.get("max_concurrency") is not None:
                try:
                    self.max_concurrency = max(1, int(data["max_concurrency"]))
                except (TypeError, ValueError):
                    raise HTTPException(400, "并发数必须是正整数")
            text = self._render_env()
            tmp = ENV_FILE.with_suffix(".env.tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass  # Windows 上无 POSIX 权限位
                tmp.replace(ENV_FILE)
            except OSError as exc:
                raise HTTPException(500, f"写入 {ENV_FILE} 失败，请检查目录权限：{exc}")
            # 并发闸门按新值重建（对之后进来的请求生效）
            UPSTREAM_SEM = asyncio.Semaphore(self.max_concurrency)
            os.environ.update({
                "MIMO_API_KEY": self.mimo_api_key,
                "MIMO_PROXY_API_KEY": self.proxy_api_key,
                "MIMO_BASE_URL": self.base_url,
                "MIMO_MAX_CONCURRENCY": str(self.max_concurrency),
            })


settings = Settings()

app = FastAPI(title="MiMo TTS Proxy", version="1.1.1")

# ---------------------------------------------------------------------------
# 音色注册表（本地持久化）
# ---------------------------------------------------------------------------


class VoiceStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._cache: dict[str, str] = {}  # id -> data uri
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
        self._voices: dict[str, dict[str, Any]] = {}
        if REGISTRY_FILE.exists():
            self._voices = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))

    def _save(self) -> None:
        tmp = REGISTRY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._voices, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(REGISTRY_FILE)

    async def add(self, name: Optional[str], mime: str, b64: str) -> dict[str, Any]:
        if mime not in ALLOWED_MIME:
            raise HTTPException(400, f"不支持的音频格式 {mime}，MiMo 仅接受 mp3/wav")
        if len(b64) > MAX_B64_LEN:
            raise HTTPException(400, "音频样本 base64 超过 10MB 限制")
        try:
            raw = base64.b64decode(b64)
        except Exception:
            raise HTTPException(400, "音频 base64 解码失败")
        if not raw:
            raise HTTPException(400, "音频内容为空")
        async with self._lock:
            vid = f"v_{secrets.token_hex(6)}"
            ext = MIME_EXT[mime]
            path = SAMPLES_DIR / f"{vid}.{ext}"
            path.write_bytes(raw)
            entry = {
                "id": vid,
                "name": (name or vid).strip(),
                "mime_type": "audio/mpeg" if ext == "mp3" else "audio/wav",
                "file": path.name,
                "bytes": len(raw),
                "created_at": int(time.time()),
            }
            self._voices[vid] = entry
            self._cache[vid] = f"data:{entry['mime_type']};base64,{b64}"
            self._save()
            return entry

    def find(self, ref: str) -> Optional[dict[str, Any]]:
        """按 id 或 name 查找音色。"""
        if ref in self._voices:
            return self._voices[ref]
        for v in self._voices.values():
            if v["name"] == ref:
                return v
        return None

    async def data_uri(self, entry: dict[str, Any]) -> str:
        vid = entry["id"]
        cached = self._cache.get(vid)
        if cached:
            return cached
        raw = (SAMPLES_DIR / entry["file"]).read_bytes()
        uri = f"data:{entry['mime_type']};base64,{base64.b64encode(raw).decode()}"
        self._cache[vid] = uri
        return uri

    async def delete(self, vid: str) -> None:
        async with self._lock:
            entry = self._voices.pop(vid, None)
            if entry is None:
                raise HTTPException(404, f"音色不存在: {vid}")
            (SAMPLES_DIR / entry["file"]).unlink(missing_ok=True)
            self._cache.pop(vid, None)
            self._save()

    def list(self) -> list[dict[str, Any]]:
        return sorted(self._voices.values(), key=lambda v: v["created_at"])


store = VoiceStore()

# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


async def require_auth(request: Request) -> None:
    if not settings.proxy_api_key:
        return
    auth = request.headers.get("authorization", "")
    expected = f"Bearer {settings.proxy_api_key}"
    if not secrets.compare_digest(auth, expected):
        raise HTTPException(401, "无效的 API Key")


# ---------------------------------------------------------------------------
# MiMo 上游调用
# ---------------------------------------------------------------------------

client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=15.0))
# 上游 MiMo 对并发极敏感：并发 6 时 5 个 429。这里排队而非失败。
UPSTREAM_SEM = asyncio.Semaphore(settings.max_concurrency)
RETRY_STATUS = {429, 500, 502, 503, 504}


async def upstream_post(url: str, headers: dict[str, str], json_body: dict[str, Any],
                        retries: int = 3) -> httpx.Response:
    """带并发闸门与指数退避重试的上游调用（429/5xx 重试）。"""
    async with UPSTREAM_SEM:
        last: Optional[httpx.Response] = None
        for attempt in range(retries + 1):
            last = await client.post(url, headers=headers, json=json_body)
            if last.status_code not in RETRY_STATUS:
                return last
            if attempt < retries:
                await asyncio.sleep(0.8 * (2 ** attempt))
        assert last is not None
        if last.status_code in RETRY_STATUS:
            retry_after = "3"
            raise HTTPException(
                503, f"上游限流/繁忙，已重试 {retries} 次仍未成功，请稍后重试（Retry-After: {retry_after}s）")
        return last


def upstream_headers() -> dict[str, str]:
    if not settings.mimo_api_key:
        raise HTTPException(500, "服务端未配置 MIMO_API_KEY，请在 Web 界面「密钥设置」里填写")
    return {"Authorization": f"Bearer {settings.mimo_api_key}", "Content-Type": "application/json"}


async def resolve_voice_data_uri(voice: str) -> str:
    """把 voice 参数解析为可直接发给 MiMo 的值。"""
    if not voice:
        raise HTTPException(400, "缺少 voice 参数")
    if voice.startswith("data:"):
        if len(voice) > MAX_B64_LEN:
            raise HTTPException(400, f"内联音频样本过大：base64 长度 {len(voice)} 超过 10MB 限制")
        return voice  # 调用方自己带了样本，直接透传
    if voice in PRESET_VOICES:
        return voice  # 预置音色名原样透传
    entry = store.find(voice)
    if entry is None:
        raise HTTPException(
            404, f"本地未注册该音色: {voice}。请先 POST /v1/voices 上传音频样本，或使用预置音色 {sorted(PRESET_VOICES)}"
        )
    return await store.data_uri(entry)


def upstream_error(e: httpx.HTTPStatusError) -> HTTPException:
    try:
        detail = e.response.json()
    except Exception:
        detail = e.response.text[:500]
    return HTTPException(e.response.status_code, f"MiMo 上游错误: {detail}")


# ---------------------------------------------------------------------------
# OpenAI 兼容接口
# ---------------------------------------------------------------------------


class SpeechRequest(BaseModel):
    model: str = "mimo-v2.5-tts-voiceclone"
    input: str
    voice: str
    response_format: str = "wav"
    instructions: Optional[str] = None
    speed: Optional[float] = None  # 兼容 OpenAI 客户端字段；MiMo 走自然语言风格控制，此参数被忽略


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "voices": len(store.list()),
        "upstream": settings.base_url,
        "auth": bool(settings.proxy_api_key),
        "ffmpeg": _ffmpeg_available(),
        "ffmpeg_path": _ffmpeg_path(),
        "max_concurrency": settings.max_concurrency,
        "version": app.version,
    }


@app.get("/v1/models", dependencies=[Depends(require_auth)])
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "owned_by": "mimo-tts-proxy"} for m in TTS_MODELS
        ],
    }


@app.post("/v1/audio/speech", dependencies=[Depends(require_auth)])
async def audio_speech(req: SpeechRequest) -> Response:
    """OpenAI /v1/audio/speech 兼容端点。

    voice 可以是：本地注册的音色 id/name、MiMo 预置音色名、
    或 data:audio/...;base64,... 数据 URI。
    """
    fmt = req.response_format.lower()
    if fmt == "pcm16":
        fmt = "pcm"
    if fmt not in SUPPORTED_FORMATS:
        raise HTTPException(400, f"response_format 仅支持 {sorted(SUPPORTED_FORMATS)}（wav/pcm 走 MiMo 原生，其余本地 ffmpeg 转码），收到: {req.response_format}")
    voice_uri = await resolve_voice_data_uri(req.voice)
    # 空 user 消息会让模型把开头几个字"吃掉"，没有指令时干脆不发这一步
    messages: list[dict[str, str]] = []
    if req.instructions and req.instructions.strip():
        messages.append({"role": "user", "content": req.instructions})
    messages.append({"role": "assistant", "content": req.input})
    payload = {
        "model": req.model,
        "messages": messages,
        "audio": {"format": UPSTREAM_FORMATS.get(fmt, "wav"), "voice": voice_uri},
    }
    r = await upstream_post(f"{settings.base_url}/chat/completions", upstream_headers(), payload)
    if r.status_code != 200:
        raise upstream_error(httpx.HTTPStatusError("", request=r.request, response=r))
    try:
        data_uri_b64 = r.json()["choices"][0]["message"]["audio"]["data"]
    except (KeyError, IndexError, TypeError, ValueError):
        raise HTTPException(502, "MiMo 返回中缺少 audio.data 字段")
    audio_bytes = base64.b64decode(data_uri_b64)
    if fmt not in UPSTREAM_FORMATS:
        audio_bytes = await _transcode(audio_bytes, fmt)
    return Response(content=audio_bytes, media_type=MIME_OUT[fmt])


@app.post("/v1/chat/completions", dependencies=[Depends(require_auth)])
async def chat_completions(request: Request) -> Response:
    """OpenAI chat/completions 兼容端点（透传 MiMo TTS）。

    转发前把 audio.voice 中的本地音色名替换为存储的样本数据 URI；
    stream=true 时以 SSE 流式透传。
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求体必须是 JSON")
    model = str(body.get("model", ""))
    if not model.startswith("mimo-v2.5-tts"):
        raise HTTPException(400, f"本代理仅支持 MiMo TTS 模型 {TTS_MODELS}，收到: {model}")
    audio = body.get("audio")
    if not isinstance(audio, dict) or "voice" not in audio:
        raise HTTPException(400, "chat/completions 调用 TTS 需要 audio.voice 参数")
    audio["voice"] = await resolve_voice_data_uri(str(audio["voice"]))
    body["audio"] = audio

    headers = upstream_headers()
    if body.get("stream"):
        async def sse_stream():
            # 流式同样要过并发闸门（上游并发 6 就 429），且在拿到 200 之前允许重试
            async with UPSTREAM_SEM:
                for attempt in range(3 + 1):
                    async with client.stream("POST", f"{settings.base_url}/chat/completions",
                                             headers=headers, json=body) as r:
                        if r.status_code == 200:
                            async for chunk in r.aiter_bytes():
                                yield chunk
                            return
                        await r.aread()
                        if r.status_code not in RETRY_STATUS or attempt == 3:
                            raise upstream_error(httpx.HTTPStatusError("", request=r.request, response=r))
                    await asyncio.sleep(0.8 * (2 ** attempt))
        return StreamingResponse(sse_stream(), media_type="text/event-stream")

    r = await upstream_post(f"{settings.base_url}/chat/completions", headers, body)
    if r.status_code != 200:
        raise upstream_error(httpx.HTTPStatusError("", request=r.request, response=r))
    return Response(content=r.content, media_type="application/json")


# ---------------------------------------------------------------------------
# 音色管理接口
# ---------------------------------------------------------------------------


class VoiceCreateJSON(BaseModel):
    name: Optional[str] = None
    audio_base64: Optional[str] = None  # 纯 base64，不含前缀
    audio_data_uri: Optional[str] = None  # 或完整 data:{mime};base64,... 前缀
    mime_type: Optional[str] = None  # 与 audio_base64 搭配使用


DATA_URI_RE = re.compile(r"^data:([\w/+.-]+);base64,(.+)$", re.DOTALL)


def _parse_data_uri(uri: str) -> tuple[str, str]:
    m = DATA_URI_RE.match(uri.strip())
    if not m:
        raise HTTPException(400, "audio_data_uri 格式必须为 data:{mime};base64,{b64}")
    mime, b64 = m.group(1).lower(), m.group(2)
    if mime == "audio/mp3":
        mime = "audio/mpeg"
    return mime, b64


async def _create_voice(name: Optional[str], mime: Optional[str], b64: Optional[str]) -> JSONResponse:
    if not b64:
        raise HTTPException(400, "缺少音频内容（file 或 audio_base64/audio_data_uri）")
    entry = await store.add(name, mime or "audio/wav", b64)
    return JSONResponse({"id": entry["id"], "name": entry["name"], "bytes": entry["bytes"], "created_at": entry["created_at"]}, status_code=201)


@app.post("/v1/voices", dependencies=[Depends(require_auth)])
async def create_voice_multipart(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
) -> JSONResponse:
    """上传音频样本注册克隆音色（multipart：file + 可选 name）。"""
    raw = await file.read()
    mime = (file.content_type or "").split(";")[0].lower()
    if mime not in ALLOWED_MIME:
        # 部分客户端对 .wav 上传给 application/octet-stream，尝试按文件名推断
        fname = (file.filename or "").lower()
        if fname.endswith(".wav"):
            mime = "audio/wav"
        elif fname.endswith(".mp3"):
            mime = "audio/mpeg"
        else:
            raise HTTPException(400, f"不支持的音频类型 {mime or file.content_type}，MiMo 仅接受 mp3/wav")
    if len(raw) * 4 / 3 > MAX_B64_LEN:
        raise HTTPException(400, "音频样本 base64 后超过 10MB 限制")
    b64 = base64.b64encode(raw).decode()
    return await _create_voice(name, mime, b64)


@app.post("/v1/voices/json", dependencies=[Depends(require_auth)])
async def create_voice_json(req: VoiceCreateJSON) -> JSONResponse:
    """以 JSON 注册音色：传 audio_data_uri，或 audio_base64 + mime_type。"""
    if req.audio_data_uri:
        mime, b64 = _parse_data_uri(req.audio_data_uri)
    elif req.audio_base64:
        b64 = req.audio_base64.strip()
        mime = (req.mime_type or "audio/wav").lower()
        if mime == "audio/mp3":
            mime = "audio/mpeg"
    else:
        raise HTTPException(400, "需要 audio_data_uri 或 audio_base64")
    return await _create_voice(req.name, mime, b64)


@app.get("/v1/voices", dependencies=[Depends(require_auth)])
async def list_voices() -> dict[str, Any]:
    return {"object": "list", "data": store.list()}


@app.get("/v1/audio/voices", dependencies=[Depends(require_auth)])
async def list_voices_alias() -> dict[str, Any]:
    """兼容别名：部分 OpenAI 兼容客户端（阅读/TTS 类 App）用此路径拉音色清单。

    同时给 data / voices 两种包装，条目带 id 和 name，尽量适配不同解析器。
    """
    items = [{"id": v["id"], "name": v["name"]} for v in store.list()]
    return {"object": "list", "data": items, "voices": items}


@app.delete("/v1/voices/{voice_id}", dependencies=[Depends(require_auth)])
async def delete_voice(voice_id: str) -> dict[str, Any]:
    await store.delete(voice_id)
    return {"deleted": True, "id": voice_id}


# ---------------------------------------------------------------------------
# Web 管理界面 + 配置接口
# ---------------------------------------------------------------------------

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"}


def _is_loopback_request(request: Request) -> bool:
    """判断请求是否真的来自本机。

    两道关：TCP 对端必须是回环地址，Host 头也必须是回环名。
    只看 client.host 会被 DNS rebinding 绕过——攻击者域名解析到 127.0.0.1 时，
    浏览器发出的请求对端就是回环，但 Host 头仍是 evil.example。
    """
    peer = (request.client.host if request.client else "") or ""
    if peer.startswith("::ffff:"):
        peer = peer[7:]
    if peer not in LOOPBACK_HOSTS:
        return False
    host_name = (urlsplit(f"//{request.headers.get('host', '')}").hostname or "").lower()
    return host_name in LOOPBACK_HOSTS


@app.get("/api/bootstrap", include_in_schema=False)
async def bootstrap(request: Request) -> JSONResponse:
    """仅本机可用：把服务密钥交给本机页面，省掉首次打开时的手填。

    局域网/IPv6 外部地址一律 403；返回体带 no-store，避免被中间缓存留存。
    这是明确的取舍：本机上任何能读 HTTP 的进程都能拿到这把 key。
    """
    if not _is_loopback_request(request):
        raise HTTPException(403, "该接口仅允许本机（127.0.0.1）访问")
    return JSONResponse(
        {"proxy_api_key": settings.proxy_api_key, "auth": bool(settings.proxy_api_key)},
        headers={"Cache-Control": "no-store"},
    )


class SettingsUpdate(BaseModel):
    mimo_api_key: Optional[str] = None       # 传 "" 表示清除
    proxy_api_key: Optional[str] = None      # 传 "" 表示关闭鉴权
    base_url: Optional[str] = None
    max_concurrency: Optional[int] = None


@app.get("/api/settings", dependencies=[Depends(require_auth)])
async def get_settings() -> dict[str, Any]:
    return settings.public()


@app.post("/api/settings", dependencies=[Depends(require_auth)])
async def update_settings(req: SettingsUpdate) -> dict[str, Any]:
    await settings.save(req.model_dump(exclude_none=True))
    return settings.public()


@app.post("/api/test-connection", dependencies=[Depends(require_auth)])
async def test_connection() -> dict[str, Any]:
    """用一次最小合成验证 MiMo 密钥/上游地址是否可用（会计一次调用）。"""
    payload = {
        "model": "mimo-v2.5-tts",
        "messages": [{"role": "assistant", "content": "你好。"}],
        "audio": {"format": "wav", "voice": "mimo_default"},
    }
    t0 = time.time()
    r = await upstream_post(f"{settings.base_url}/chat/completions", upstream_headers(), payload)
    latency = int((time.time() - t0) * 1000)
    if r.status_code != 200:
        raise upstream_error(httpx.HTTPStatusError("", request=r.request, response=r))
    try:
        size = len(base64.b64decode(r.json()["choices"][0]["message"]["audio"]["data"]))
    except (KeyError, IndexError, TypeError, ValueError):
        size = 0
    return {"ok": True, "latency_ms": latency, "audio_bytes": size, "upstream": settings.base_url}


@app.get("/", include_in_schema=False)
async def index_page() -> Response:
    page = WEB_DIR / "index.html"
    if not page.exists():
        raise HTTPException(503, "缺少 web/index.html")
    return FileResponse(page, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


def _ensure_safe_bind() -> None:
    """对外监听但没有服务密钥时，自动生成一把并写回 .env。

    否则任何能连上端口的人都能用你的 MiMo 额度，还能改 /api/settings。
    仅本机监听（127.0.0.1 / localhost / ::1）时保持免鉴权的便利。
    """
    host = settings.host
    loopback = host in LOOPBACK_HOSTS or host.startswith("127.")
    if loopback or settings.proxy_api_key:
        return
    if os.environ.get("MIMO_PROXY_ALLOW_INSECURE") == "1":
        print("\n[警告] 正在对外监听且未设置 MIMO_PROXY_API_KEY，任何能访问该端口的人"
              "都能调用并修改配置（已由 MIMO_PROXY_ALLOW_INSECURE=1 放行）\n")
        return
    token = "mtpk_" + secrets.token_urlsafe(24)
    settings.proxy_api_key = token
    os.environ["MIMO_PROXY_API_KEY"] = token
    try:
        asyncio.run(settings.save({}))
        saved = "已写入 " + str(ENV_FILE)
    except Exception as exc:  # 写盘失败也不阻断启动，至少本次运行是带鉴权的
        saved = "写回 .env 失败（%s），仅在本次运行生效" % exc
    bar = "=" * 68
    print("\n" + bar)
    print("[安全] 监听 " + host + " 但没有设置 MIMO_PROXY_API_KEY，已自动生成服务密钥：")
    print("        " + token)
    print("        " + saved)
    print("        调用方需带 Authorization: Bearer <上面的密钥>；"
          "想关闭鉴权请仅监听 127.0.0.1")
    print(bar + "\n")


if __name__ == "__main__":
    import uvicorn

    _ensure_safe_bind()
    uvicorn.run(app, host=settings.host, port=settings.port)
