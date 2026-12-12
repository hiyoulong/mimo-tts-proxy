"""音色注册表的文件层，server.py 与 mimoctl.py 共用。

注册表就是两样东西：
    <data>/voices.json            元数据（id / name / mime / file / bytes / created_at）
    <data>/samples/<id>.<ext>     真人声音样本

所以「服务在不在跑」不该影响音色管理：
- 服务在跑 → CLI 走 HTTP，让服务的内存缓存同步刷新（立即生效）；
- 服务没跑 → CLI 直接读写这两个文件，下次启动自然读到。

读取时会按文件 mtime 自动刷新，服务运行期间有人在外部改了注册表也能看到。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional

MAX_B64_LEN = 10 * 1024 * 1024  # 文档：base64 字符串不超过 10MB
MAX_SAMPLE_BYTES = MAX_B64_LEN * 3 // 4  # base64 膨胀 4/3，反过来算原始字节上限

ALLOWED_MIME = {"audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav"}
MIME_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav"}


# 类里有个叫 list 的方法，会遮住内建名；返回类型先在这层取个别名
VoiceEntries = list[dict[str, Any]]


class StoreError(ValueError):
    """注册表操作失败；status 给出建议的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def sniff_audio_mime(raw: bytes) -> Optional[str]:
    """按文件头判断真实类型，只认 wav 与 mp3。

    只看客户端给的 Content-Type 时，把 .html 改名成 evil.mp3 也能入库；
    这里以字节为准：RIFF....WAVE / ID3 / MPEG 帧同步头。
    """
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw[:3] == b"ID3":
        return "audio/mpeg"
    if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    return None


class VoiceRegistry:
    """data/ 目录上的音色库；没有网络、没有服务依赖。"""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.samples_dir = self.data_dir / "samples"
        self.registry_file = self.data_dir / "voices.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.samples_dir.mkdir(parents=True, exist_ok=True)
        self._voices: dict[str, dict[str, Any]] = {}
        self._mtime: float = -1.0
        self._refresh()

    # -- 读取 ---------------------------------------------------------------

    def _refresh(self) -> None:
        """注册表被外部改过（CLI / 手改）就重新加载。"""
        try:
            mtime = self.registry_file.stat().st_mtime
        except FileNotFoundError:
            if self._voices:
                self._voices = {}
            self._mtime = -1.0
            return
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self.registry_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return  # 文件正被写入或损坏：保留旧内存副本，下次再试
        self._voices = data if isinstance(data, dict) else {}
        self._mtime = mtime

    def list(self) -> VoiceEntries:
        self._refresh()
        return sorted(self._voices.values(), key=lambda v: v.get("created_at", 0))

    def find(self, ref: str) -> Optional[dict[str, Any]]:
        self._refresh()
        if ref in self._voices:
            return self._voices[ref]
        for entry in self._voices.values():
            if entry.get("name") == ref:
                return entry
        return None

    def sample_path(self, entry: dict[str, Any]) -> Path:
        return self.samples_dir / str(entry["file"])

    def read_sample(self, entry: dict[str, Any]) -> bytes:
        try:
            return self.sample_path(entry).read_bytes()
        except OSError as exc:
            raise StoreError(f"样本文件读不到: {exc}", 500) from exc

    def data_uri(self, entry: dict[str, Any]) -> str:
        raw = self.read_sample(entry)
        mime = entry.get("mime_type") or "audio/wav"
        return f"data:{mime};base64,{base64.b64encode(raw).decode()}"

    # -- 写入 ---------------------------------------------------------------

    def _save(self) -> None:
        text = json.dumps(self._voices, ensure_ascii=False, indent=2)
        tmp = self.registry_file.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # Windows 没有 POSIX 权限位
        tmp.replace(self.registry_file)
        self._mtime = self.registry_file.stat().st_mtime

    def add(self, name: Optional[str], mime: str, b64: str) -> dict[str, Any]:
        """落盘一个样本并登记。mime 只作参考，真实类型以文件头为准。"""
        if len(b64) > MAX_B64_LEN:
            raise StoreError("音频样本 base64 超过 10MB 限制")
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise StoreError("音频 base64 解码失败") from exc
        if not raw:
            raise StoreError("音频内容为空")
        sniffed = sniff_audio_mime(raw)
        if sniffed is None:
            raise StoreError("文件头不是有效的 wav/mp3 音频，已拒绝（只收真人声音样本）")

        self._refresh()
        vid = f"v_{secrets.token_hex(6)}"
        ext = MIME_EXT[sniffed]
        path = self.samples_dir / f"{vid}.{ext}"
        try:
            path.write_bytes(raw)
        except OSError as exc:
            raise StoreError(f"写入样本失败: {exc}", 500) from exc
        entry = {
            "id": vid,
            "name": (name or vid).strip(),
            "mime_type": "audio/mpeg" if ext == "mp3" else "audio/wav",
            "file": path.name,
            "bytes": len(raw),
            "created_at": int(time.time()),
        }
        self._voices[vid] = entry
        self._save()
        return entry

    def add_file(self, path: Path | str, name: Optional[str] = None) -> dict[str, Any]:
        """便利方法：从本地音频文件登记（CLI 用）。"""
        path = Path(path)
        if not path.is_file():
            raise StoreError(f"找不到文件：{path}")
        raw = path.read_bytes()
        return self.add(name, "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg",
                        base64.b64encode(raw).decode())

    def delete(self, vid: str) -> dict[str, Any]:
        self._refresh()
        entry = self._voices.pop(vid, None)
        if entry is None:
            raise StoreError(f"音色不存在: {vid}", 404)
        try:
            self.sample_path(entry).unlink(missing_ok=True)
        except OSError:
            pass
        self._save()
        return entry
