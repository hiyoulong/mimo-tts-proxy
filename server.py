"""MiMo TTS Proxy — OpenAI 兼容的本地语音合成网关。

MiMo 官方 `mimo-v2.5-tts-voiceclone` 不支持把克隆音色保存到云端，
每次调用都要内联传音频样本。本服务把样本存在本地，对外暴露
OpenAI 兼容接口（/v1/audio/speech、/v1/chat/completions），
在转发时自动注入样本，调用方只需用普通 voice 名称即可。

本服务只提供 API，不带任何 Web 界面：
配置、音色管理、连通性测试、命令行合成都走同目录的 mimoctl.py
（`python mimoctl.py --help`）。

环境变量：
  MIMO_API_KEY              MiMo 平台 API Key（必填，仅保存在本地服务端）
  MIMO_BASE_URL             默认 https://api.xiaomimimo.com/v1
  MIMO_ALLOWED_UPSTREAM_HOSTS  额外允许的上游主机名，逗号分隔（默认只允许 api.xiaomimimo.com）
  MIMO_PROXY_API_KEY        可选；设置后所有接口要求 Bearer 认证
  MIMO_PROXY_DATA_DIR       默认 ./data
  MIMO_PROXY_ENV_FILE       默认同目录 .env（mimoctl.py 读写它）
  MIMO_PROXY_FFMPEG         ffmpeg 路径（默认从 PATH 找，用于 mp3/opus/flac/aac 转码）
  MIMO_PROXY_PORT           默认 8800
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
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

import mimoenv  # 同目录模块：.env 读写

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
# 配置落盘文件：mimoctl.py 读写它，systemd 的 EnvironmentFile 也指向同一个文件
ENV_FILE = mimoenv.env_file_path()

mimoenv.load(ENV_FILE)

# 上游白名单：只允许官方域名，其余需显式追加（实现见 upstream.py，CLI 共用）
from upstream import validate_url as validate_base_url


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
MAX_SAMPLE_BYTES = MAX_B64_LEN * 3 // 4  # base64 膨胀 4/3，反过来算原始字节上限


def sniff_audio_mime(raw: bytes) -> Optional[str]:
    """按文件头判断真实类型，只认 wav 与 mp3。

    以前只看客户端给的 Content-Type，把一个 .html 改名成 evil.mp3 也能入库。
    现在以字节为准：RIFF....WAVE / ID3 或 MPEG 帧同步头。
    """
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw[:3] == b"ID3":
        return "audio/mpeg"
    if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    return None


async def _read_upload_limited(file: UploadFile, limit: int) -> bytes:
    """分块读上传内容，超限立刻放弃——不要先把 50MB 读进内存再判断。"""
    declared = getattr(file, "size", None)
    if isinstance(declared, int) and declared > limit:
        raise HTTPException(400, f"音频样本超过 {limit // (1024 * 1024)}MB 上限")
    buf = bytearray()
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(400, f"音频样本超过 {limit // (1024 * 1024)}MB 上限")
    return bytes(buf)


TTS_MODELS = ["mimo-v2.5-tts", "mimo-v2.5-tts-voicedesign", "mimo-v2.5-tts-voiceclone"]
# MiMo 预置音色（voiceclone 模型不支持，但代理不做硬限制，由上游报错）
PRESET_VOICES = {"mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"}


class Settings:
    """启动时从环境变量（含 .env）读一次的配置。

    改配置不再有 HTTP 入口：用 `python mimoctl.py key/upstream/concurrency`
    写回 .env，然后重启服务生效。
    """

    def __init__(self) -> None:
        self.mimo_api_key = os.environ.get("MIMO_API_KEY", "").strip()
        self.proxy_api_key = os.environ.get("MIMO_PROXY_API_KEY", "").strip()
        try:
            self.base_url = validate_base_url(os.environ.get("MIMO_BASE_URL") or DEFAULT_BASE_URL)
        except ValueError as exc:
            raise SystemExit(f"[配置错误] {exc}") from exc
        self.max_concurrency = max(1, int(os.environ.get("MIMO_MAX_CONCURRENCY") or 1))
        self.port = int(os.environ.get("MIMO_PROXY_PORT", "8800"))
        # 绑定地址：默认 0.0.0.0 保持向后兼容；只想本机访问就设 127.0.0.1
        self.host = (os.environ.get("MIMO_PROXY_HOST") or "0.0.0.0").strip() or "0.0.0.0"

    @property
    def upstream_host(self) -> str:
        return urlsplit(self.base_url).hostname or ""


settings = Settings()

app = FastAPI(
    title="MiMo TTS Proxy",
    version="1.2.0",
    # 没有 Web 界面，也不再对外暴露接口清单：能省掉一轮「先扫路径再打点」
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# 单请求体上限：音频样本 base64 后 10MB，留点余量给 multipart 边界与 JSON 包装
MAX_REQUEST_BYTES = 12 * 1024 * 1024


@app.middleware("http")
async def limit_request_body(request: Request, call_next):
    """在读进内存之前就挡掉超大请求（默认 nginx 会放到 50MB）。"""
    raw = request.headers.get("content-length")
    if raw and raw.isdigit() and int(raw) > MAX_REQUEST_BYTES:
        return JSONResponse(
            {"detail": f"请求体超过 {MAX_REQUEST_BYTES // (1024 * 1024)}MB 上限"}, status_code=413
        )
    return await call_next(request)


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
        if len(b64) > MAX_B64_LEN:
            raise HTTPException(400, "音频样本 base64 超过 10MB 限制")
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            raise HTTPException(400, "音频 base64 解码失败")
        if not raw:
            raise HTTPException(400, "音频内容为空")
        sniffed = sniff_audio_mime(raw)
        if sniffed is None:
            raise HTTPException(400, "文件头不是有效的 wav/mp3 音频，已拒绝（本接口只收真人声音样本）")
        mime = sniffed  # 以真实字节为准，忽略调用方声明的类型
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
    """免鉴权探针：只说「活着吗 / 几个音色 / 什么版本」，不暴露路径与密钥。"""
    return {
        "status": "ok",
        "version": app.version,
        "voices": len(store.list()),
        "auth": bool(settings.proxy_api_key),
        "ffmpeg": _ffmpeg_available(),
        "upstream_host": settings.upstream_host,
        "max_concurrency": settings.max_concurrency,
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
    raw = await _read_upload_limited(file, MAX_SAMPLE_BYTES)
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
# 启动自检
# ---------------------------------------------------------------------------

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"}


def _ensure_safe_bind() -> None:
    """对外监听但没有服务密钥时，自动生成一把并写回 .env。

    否则任何能连上端口的人都能用你的 MiMo 额度。
    仅本机监听（127.0.0.1 / localhost / ::1）时保持免鉴权的便利。
    """
    host = settings.host
    loopback = host in LOOPBACK_HOSTS or host.startswith("127.")
    if loopback or settings.proxy_api_key:
        return
    if os.environ.get("MIMO_PROXY_ALLOW_INSECURE") == "1":
        print("\n[警告] 正在对外监听且未设置 MIMO_PROXY_API_KEY，任何能访问该端口的人"
              "都能调用你的额度（已由 MIMO_PROXY_ALLOW_INSECURE=1 放行）\n")
        return
    token = "mtpk_" + secrets.token_urlsafe(24)
    settings.proxy_api_key = token
    os.environ["MIMO_PROXY_API_KEY"] = token
    try:
        mimoenv.write(ENV_FILE, {"MIMO_PROXY_API_KEY": token})
        saved = "已写入 " + str(ENV_FILE)
    except Exception as exc:  # 写盘失败也不阻断启动，至少本次运行是带鉴权的
        saved = "写回 .env 失败（%s），仅在本次运行生效" % exc
    bar = "=" * 68
    print("\n" + bar)
    print("[安全] 监听 " + host + " 但没有设置 MIMO_PROXY_API_KEY，已自动生成服务密钥：")
    print("        " + token)
    print("        " + saved)
    print("        调用方需带 Authorization: Bearer <该密钥>；想关闭鉴权请仅监听 127.0.0.1")
    print(bar + "\n")



if __name__ == "__main__":
    import uvicorn

    _ensure_safe_bind()
    bar = "-" * 68
    print(bar)
    print("MiMo TTS Proxy " + app.version + "  （无 Web 界面，管理用 python mimoctl.py）")
    print("  监听        http://" + settings.host + ":" + str(settings.port))
    print("  上游        " + settings.base_url)
    print("  鉴权        " + ("已开启（Bearer）" if settings.proxy_api_key else "未开启（建议仅监听 127.0.0.1）"))
    print("  并发        " + str(settings.max_concurrency))
    print("  ffmpeg      " + (_ffmpeg_path() or "未找到（只能输出 wav/pcm）"))
    print("  配置        " + str(ENV_FILE))
    print(bar)
    uvicorn.run(app, host=settings.host, port=settings.port)

