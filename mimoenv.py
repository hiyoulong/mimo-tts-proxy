"""`.env` 的读写助手，供 server.py 与 mimoctl.py 共用。

规则：
- 是给 shell / systemd EnvironmentFile 用的极简 KEY=VALUE 格式，不是 dotenv 全家桶。
- 已存在的环境变量优先于文件内容（与 systemd 的 EnvironmentFile 一致）。
- 写入一律走「临时文件 + 原子替换」，权限 0600；值里出现换行直接拒绝，
  否则可以把额外变量偷偷写进配置文件（历史上 Web 界面就踩过这个坑）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class EnvError(ValueError):
    """配置值不合法（含换行、key 名非法等）。"""


def env_file_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    """解析 .env 路径：显式参数 > MIMO_PROXY_ENV_FILE > 项目根目录 .env。"""
    if explicit:
        return Path(explicit)
    from_env = os.environ.get("MIMO_PROXY_ENV_FILE")
    if from_env:
        return Path(from_env)
    return Path(__file__).with_name(".env")


def parse(text: str) -> dict[str, str]:
    """把 .env 文本解析成 dict（后出现的覆盖先出现的）。"""
    out: dict[str, str] = {}
    for raw in text.splitlines():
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
        if key:
            out[key] = val
    return out


def load(path: Path) -> None:
    """把文件里的键写进 os.environ；已存在的环境变量不被覆盖。"""
    if not path.exists():
        return
    for key, val in parse(path.read_text(encoding="utf-8")).items():
        os.environ.setdefault(key, val)


def read(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return parse(path.read_text(encoding="utf-8"))


def quote(value: str) -> str:
    """按需加引号。含换行/回车一律报错——那是在往配置文件里注入新行。"""
    if "\n" in value or "\r" in value:
        raise EnvError("配置值不能包含换行")
    if value == "" or re.search(r"[\s#'\"]", value):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def write(path: Path, updates: dict[str, str | None]) -> list[str]:
    """就地更新若干变量，保留注释与其它行。

    updates 里值为 None 或 "" 表示「删掉这一行」（空值 = 不生效该配置）。
    返回实际改动的键名，便于调用方打印。
    """
    cleaned: dict[str, str] = {}
    for key, val in updates.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise EnvError(f"非法的变量名: {key}")
        if val is None or val == "":
            continue
        cleaned[key] = quote(str(val))

    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        m = ENV_KEY_RE.match(line)
        key = m.group(1) if m else None
        if key in updates:
            seen.add(key)
            if key in cleaned:
                out.append(f"{key}={cleaned[key]}")
            continue  # 值为空 = 删行
        out.append(line)
    for key, val in cleaned.items():
        if key not in seen:
            out.append(f"{key}={val}")

    text = "\n".join(out).rstrip("\n") + "\n"
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # Windows 上没有 POSIX 权限位
        tmp.replace(path)
    except OSError as exc:
        raise EnvError(f"写入 {path} 失败：{exc}") from exc
    return sorted(updates)
