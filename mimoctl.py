#!/usr/bin/env python3
"""mimoctl —— MiMo TTS Proxy 的命令行控制台。

原来那一套 Web 界面（改密钥 / 上传音色 / 在线试听）现在全部收敛到这里：
只在本机跑，直接读写 `.env` 与本地样本目录，不再对外暴露任何管理接口。

用法（在项目目录里）：

    python mimoctl.py status                     # 看配置与运行状态
    python mimoctl.py key set-mimo sk-xxx        # 设置 MiMo 官方 Key
    python mimoctl.py key set-proxy              # 生成一把调用方密钥
    python mimoctl.py key show                   # 脱敏查看
    python mimoctl.py upstream set https://api.xiaomimimo.com/v1
    python mimoctl.py concurrency 2
    python mimoctl.py voices list
    python mimoctl.py voices add dfy.mp3 大肥鱼
    python mimoctl.py voices rm v_89cebd34cbb8
    python mimoctl.py test                       # 花一次额度验证整条链路
    python mimoctl.py say "你好，世界" -v 大肥鱼 -f mp3 -o hello.mp3
    python mimoctl.py doctor                     # 环境自检
    python mimoctl.py restart                    # 尽力重启（systemd）

改 key / upstream / concurrency 只是写 `.env`，需要重启服务才生效；
`status` 会把「磁盘配置」和「进程里正在跑的配置」对比给你看。
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys
from pathlib import Path

import mimoenv
from upstream import validate_url
from voicestore import StoreError, VoiceRegistry

VERSION = "1.2.0"
DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
PRESETS = ["mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"]
MODELS = [
    ("mimo-v2.5-tts-voiceclone", "克隆音色：voice 填本地音色 id 或名字"),
    ("mimo-v2.5-tts", "预置音色：voice 填 mimo_default / 冰糖 / 茉莉 …"),
    ("mimo-v2.5-tts-voicedesign", "文字描述生成音色（voice 填一段描述）"),
]
SERVICE_UNIT = "mimo-tts-proxy"
_MENU_ARGS: argparse.Namespace | None = None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _utf8_stdout() -> None:
    """Windows 控制台默认 GBK，中文输出会直接抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[attr-defined]
        except Exception:
            pass


def mask(secret: str) -> str:
    if not secret:
        return "(未设置)"
    tail = secret[-4:] if len(secret) > 8 else ""
    return "*" * 8 + tail if tail else "*" * len(secret)


def env_path(args) -> Path:
    return mimoenv.env_file_path(args.env_file)


def read_config(args) -> dict[str, str]:
    return mimoenv.read(env_path(args))


def data_dir(args, conf: dict[str, str]) -> Path:
    """音色库目录：相对路径按 .env 所在目录解析（服务端是相对工作目录，标准布局下一致）。"""
    raw = conf.get("MIMO_PROXY_DATA_DIR") or "./data"
    path = Path(raw)
    return path if path.is_absolute() else env_path(args).parent / path


def registry(args) -> VoiceRegistry:
    return VoiceRegistry(data_dir(args, read_config(args)))


def service_url(args, conf: dict[str, str]) -> str:
    if args.service_url:
        return args.service_url.rstrip("/")
    if os.environ.get("MIMO_PROXY_URL"):
        return os.environ["MIMO_PROXY_URL"].rstrip("/")
    port = conf.get("MIMO_PROXY_PORT") or "8800"
    return f"http://127.0.0.1:{port}"


def client(args, conf: dict[str, str]):
    import httpx

    headers = {}
    key = conf.get("MIMO_PROXY_API_KEY", "")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return httpx.Client(base_url=service_url(args, conf) + "/v1", headers=headers, timeout=180.0)


def api_error(exc: Exception) -> str:
    import httpx

    if isinstance(exc, httpx.ConnectError):
        return ("服务没有在跑？先启动它：\n"
                "  Linux/macOS: ./start.sh      或  systemctl --user start " + SERVICE_UNIT + "\n"
                "  Windows:     start.bat")
    if isinstance(exc, httpx.HTTPStatusError):
        detail = exc.response.text.strip()
        try:
            import json
            detail = json.loads(detail).get("detail", detail)
        except Exception:
            pass
        return f"HTTP {exc.response.status_code}：{detail}"
    return f"{type(exc).__name__}: {exc}"


def die(msg: str, code: int = 1) -> None:
    print("✗ " + msg, file=sys.stderr)
    raise SystemExit(code)


def ok(msg: str) -> None:
    print("✓ " + msg)


def fmt_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1048576:.1f} MB"
    return f"{max(1, round(n / 1024))} KB"


def write_conf(args, updates: dict[str, str | None]) -> Path:
    path = env_path(args)
    try:
        mimoenv.write(path, updates)
    except mimoenv.EnvError as exc:
        die(str(exc))
    return path


def hint_restart(args) -> None:
    running = probe_health(args)
    if running is None:
        print("  （服务当前没在跑，下次启动即生效）")
        return
    print("  重启服务后生效：")
    print(f"    systemctl --user restart {SERVICE_UNIT}    # Linux/systemd")
    print("    start.bat 里 Ctrl+C 后重新运行            # Windows")
    print("    或直接：python mimoctl.py restart")


# ---------------------------------------------------------------------------
# 各子命令
# ---------------------------------------------------------------------------


def probe_health(args) -> dict | None:
    import httpx

    conf = read_config(args)
    try:
        r = httpx.get(service_url(args, conf) + "/health", timeout=5.0)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def cmd_status(args) -> None:
    conf = read_config(args)
    health = probe_health(args)
    print(f"MiMo TTS Proxy CLI {VERSION}")
    print("-" * 60)
    print(f"  配置文件      {env_path(args)}")
    print(f"  服务地址      {service_url(args, conf)}")
    print(f"  MiMo Key      {mask(conf.get('MIMO_API_KEY', ''))}")
    print(f"  调用方 Key    {mask(conf.get('MIMO_PROXY_API_KEY', ''))}")
    print(f"  上游          {conf.get('MIMO_BASE_URL') or DEFAULT_BASE_URL}")
    print(f"  并发          {conf.get('MIMO_MAX_CONCURRENCY') or '1'}")
    print(f"  监听          {conf.get('MIMO_PROXY_HOST') or '0.0.0.0'}:{conf.get('MIMO_PROXY_PORT') or '8800'}")
    if not conf.get("MIMO_PROXY_API_KEY"):
        print("  ⚠ 没有调用方 Key：能连上端口的人都能用你的额度")
    print("-" * 60)
    if health is None:
        print("  服务状态      未运行（或端口不通）")
        return
    print(f"  服务状态      正常  v{health.get('version')}  音色 {health.get('voices')} 个")
    print(f"  服务内上游    {health.get('upstream_host')}   并发 {health.get('max_concurrency')}")
    print(f"  ffmpeg        {'可用' if health.get('ffmpeg') else '缺失（只能输出 wav/pcm）'}")
    # 磁盘配置 vs 运行中配置
    drift = []
    want_auth = bool(conf.get("MIMO_PROXY_API_KEY"))
    if want_auth != bool(health.get("auth")):
        drift.append("调用方 Key")
    want_host = (conf.get("MIMO_BASE_URL") or DEFAULT_BASE_URL).split("//")[-1].split("/")[0]
    if want_host and health.get("upstream_host") and want_host != health.get("upstream_host"):
        drift.append("上游")
    if str(conf.get("MIMO_MAX_CONCURRENCY") or "1") != str(health.get("max_concurrency")):
        drift.append("并发")
    if drift:
        print(f"  ⚠ 这些配置改了但还没重启生效：{'、'.join(drift)} → python mimoctl.py restart")


def cmd_key_show(args) -> None:
    conf = read_config(args)
    print(f"MiMo Key      {mask(conf.get('MIMO_API_KEY', ''))}")
    print(f"调用方 Key    {mask(conf.get('MIMO_PROXY_API_KEY', ''))}")


def cmd_key_set_mimo(args) -> None:
    value = (args.value or "").strip()
    if not value:
        die("key 不能为空")
    write_conf(args, {"MIMO_API_KEY": value})
    ok(f"MiMo Key 已写入 {env_path(args)}（{mask(value)}）")
    hint_restart(args)


def cmd_key_set_proxy(args) -> None:
    value = (args.value or "").strip()
    if not value:
        value = "mtpk_" + secrets.token_urlsafe(24)
        generated = True
    else:
        generated = False
        if len(value) < 12:
            print("⚠ 这把 key 太短，建议用 `python mimoctl.py key set-proxy` 让它随机生成")
    write_conf(args, {"MIMO_PROXY_API_KEY": value})
    ok(f"调用方 Key 已写入 {env_path(args)}")
    if generated:
        print(f"  新密钥（只显示这一次，自己存好）：{value}")
    hint_restart(args)


def cmd_key_clear_proxy(args) -> None:
    if not args.yes:
        print("这会关闭鉴权：任何能连上端口的人都能用你的 MiMo 额度。")
        if input("确认？输入 yes 继续：").strip() != "yes":
            die("已取消")
    write_conf(args, {"MIMO_PROXY_API_KEY": None})
    ok("已删除调用方 Key（服务重启后免鉴权）")
    hint_restart(args)


def cmd_upstream_show(args) -> None:
    conf = read_config(args)
    print(f"上游          {conf.get('MIMO_BASE_URL') or DEFAULT_BASE_URL}")
    extra = conf.get("MIMO_ALLOWED_UPSTREAM_HOSTS", "")
    print(f"额外白名单    {extra or '(无，只允许 api.xiaomimimo.com)'}")


def cmd_upstream_set(args) -> None:
    conf = read_config(args)
    conf_hosts = {h.strip().lower() for h in conf.get("MIMO_ALLOWED_UPSTREAM_HOSTS", "").split(",") if h.strip()}
    extra = set(conf_hosts)
    if args.allow_host:
        extra.add(args.allow_host.strip().lower())
    try:
        url = validate_url(args.url, extra)
    except ValueError as exc:
        die(str(exc))
    updates: dict[str, str | None] = {"MIMO_BASE_URL": url}
    if args.allow_host:
        extra.add(args.allow_host.strip().lower())
        updates["MIMO_ALLOWED_UPSTREAM_HOSTS"] = ",".join(sorted(extra))
    write_conf(args, updates)
    ok(f"上游已改为 {url}")
    if args.allow_host:
        print(f"  同时把 {args.allow_host} 加进了 MIMO_ALLOWED_UPSTREAM_HOSTS")
    hint_restart(args)


def cmd_concurrency(args) -> None:
    conf = read_config(args)
    if args.value is None:
        print(f"并发          {conf.get('MIMO_MAX_CONCURRENCY') or '1'}")
        return
    if args.value < 1:
        die("并发必须是正整数")
    write_conf(args, {"MIMO_MAX_CONCURRENCY": str(args.value)})
    ok(f"并发已设为 {args.value}")
    hint_restart(args)


def cmd_voices_list(args) -> None:
    conf = read_config(args)
    if probe_health(args) is None:
        try:
            data = registry(args).list()
        except StoreError as exc:
            die(str(exc))
        print("（服务没在跑，直接读本地音色库）")
    else:
        try:
            with client(args, conf) as c:
                data = c.get("/voices").json().get("data", [])
        except Exception as exc:
            die(api_error(exc))
    if not data:
        print("还没有音色。加一个：python mimoctl.py voices add dfy.mp3 大肥鱼")
    else:
        print(f"{'ID':<16}{'名称':<16}{'大小':>9}  创建时间")
        print("-" * 60)
        for v in data:
            import datetime
            ts = datetime.datetime.fromtimestamp(v.get("created_at", 0)).strftime("%Y-%m-%d %H:%M")
            name = v.get("name") or ""
            width = 16 - sum(2 if ord(ch) > 127 else 1 for ch in name)  # 中文占两格
            print(f"{v.get('id', ''):<16}{name}{' ' * max(1, width)}{fmt_size(v.get('bytes', 0)):>9}  {ts}")
    print(f"\n预置音色（无需注册）：{', '.join(PRESETS)}")


def cmd_voices_add(args) -> None:
    import httpx

    path = Path(args.file)
    if not path.is_file():
        die(f"找不到文件：{path}")
    conf = read_config(args)
    if probe_health(args) is None:
        try:
            entry = registry(args).add_file(path, args.name)
        except StoreError as exc:
            die(str(exc))
        print("（服务没在跑，已直接写入本地音色库，下次启动服务即生效）")
    else:
        mime = "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg"
        try:
            with client(args, conf) as c:
                with path.open("rb") as fh:
                    r = c.post("/voices", files={"file": (path.name, fh, mime)},
                               data={"name": args.name} if args.name else None)
                r.raise_for_status()
                entry = r.json()
        except Exception as exc:
            die(api_error(exc))
    ok(f"已注册音色 {entry['name']}  ({entry['id']}, {fmt_size(entry['bytes'])})")
    print(f"  调用时 voice 填：{entry['name']}   或   {entry['id']}")


def cmd_voices_rm(args) -> None:
    conf = read_config(args)
    if probe_health(args) is None:
        try:
            registry(args).delete(args.voice_id)
        except StoreError as exc:
            die(str(exc))
        print("（服务没在跑，已直接从本地音色库删除）")
    else:
        try:
            with client(args, conf) as c:
                r = c.delete(f"/voices/{args.voice_id}")
                r.raise_for_status()
        except Exception as exc:
            die(api_error(exc))
    ok(f"已删除 {args.voice_id}")


def cmd_test(args) -> None:
    import time

    conf = read_config(args)
    payload = {"model": "mimo-v2.5-tts", "input": "你好，这是连通性测试。",
               "voice": args.voice or "mimo_default", "response_format": "wav"}
    t0 = time.time()
    try:
        with client(args, conf) as c:
            r = c.post("/audio/speech", json=payload)
            r.raise_for_status()
    except Exception as exc:
        die(api_error(exc))
    ms = int((time.time() - t0) * 1000)
    ok(f"整条链路可用：{ms} ms，返回 {fmt_size(len(r.content))} 音频")
    print(f"  上游 {conf.get('MIMO_BASE_URL') or DEFAULT_BASE_URL}")


def cmd_say(args) -> None:
    text = args.text.strip()
    if not text:
        die("文本不能为空")
    fmt = (args.format or "mp3").lower()
    out = Path(args.out or f"mimo_out.{fmt}")
    conf = read_config(args)
    voice = args.voice or "mimo_default"
    # 预置音色走 tts 模型，本地克隆音色走 voiceclone（voiceclone 只吃 data URL）
    payload = {"model": "mimo-v2.5-tts" if voice in PRESETS else "mimo-v2.5-tts-voiceclone",
               "input": text, "voice": voice, "response_format": fmt}
    if args.instructions:
        payload["instructions"] = args.instructions
    try:
        with client(args, conf) as c:
            r = c.post("/audio/speech", json=payload)
            r.raise_for_status()
            out.write_bytes(r.content)
    except Exception as exc:
        die(api_error(exc))
    ok(f"已生成 {out}（{fmt_size(out.stat().st_size)}, {fmt}）")


def _lan_ip() -> str:
    """取本机在局域网里的地址（UDP 连接不发包，只是问内核选了哪块网卡）。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return ""
    finally:
        s.close()


def cmd_info(args) -> None:
    """打印调用方需要的全部信息：base_url、模型、音色、密钥、示例代码。"""
    conf = read_config(args)
    port = conf.get("MIMO_PROXY_PORT") or "8800"

    if args.public_url:
        write_conf(args, {"MIMO_PUBLIC_BASE_URL": args.public_url.rstrip("/")})
        conf = read_config(args)
        ok(f"公网地址已记入 {env_path(args)}：{args.public_url.rstrip('/')}")

    local = f"http://127.0.0.1:{port}/v1"
    lan_ip = _lan_ip()
    lan = f"http://{lan_ip}:{port}/v1" if lan_ip else ""
    public = (conf.get("MIMO_PUBLIC_BASE_URL") or "").rstrip("/")
    key = conf.get("MIMO_PROXY_API_KEY") or ""

    try:
        voices = registry(args).list()
    except Exception:
        voices = []

    lines: list[str] = []
    add = lines.append
    add("MiMo TTS Proxy 调用信息")
    add("=" * 60)
    add("base_url")
    add(f"  本机    {local}")
    if lan:
        add(f"  局域网  {lan}")
    if public:
        add(f"  公网    {public}")
    else:
        add("  公网    （未设置；套了域名/反代时用：python mimoctl.py info --public-url https://你的域名/v1）")
    add("")
    add("鉴权")
    if key:
        add(f"  Authorization: Bearer {key}")
        add(f"  或 OpenAI SDK 的 api_key 填：{key}")
        add("  ⚠ 这是完整密钥，别贴到公开的地方；换密钥：python mimoctl.py key set-proxy")
    else:
        add("  未开启鉴权（能连上端口的人都能调用）→ python mimoctl.py key set-proxy")
    add("")
    add("模型（model 字段）")
    for model, note in MODELS:
        add(f"  {model:<28}{note}")
    add("")
    add("可用音色（voice 字段）")
    add(f"  预置  {', '.join(PRESETS)}")
    if voices:
        add("  本地  " + "、".join(f"{v.get('name')} ({v.get('id')})" for v in voices))
    else:
        add("  本地  （还没有，菜单 5 上传一段 mp3/wav）")
    add("")
    add("示例")
    shown_key = key or "任意"
    target_url = public or lan or local
    example_voice = voices[0].get("name") if voices else "mimo_default"
    add("  curl " + target_url + "/audio/speech \\")
    add('    -H "Authorization: Bearer ' + shown_key + '" -H "Content-Type: application/json" \\')
    add('    -d \'{"model":"mimo-v2.5-tts-voiceclone","input":"\u4f60\u597d",'
        '"voice":"' + example_voice + '","response_format":"mp3"}\' \\')
    add("    -o hello.mp3")
    add("")
    add("  from openai import OpenAI")
    add('  client = OpenAI(base_url="' + target_url + '", api_key="' + shown_key + '")')
    add("  client.audio.speech.create(")
    add('      model="mimo-v2.5-tts-voiceclone", voice="' + example_voice + '",')
    add('      input="\u4f60\u597d\uff0c\u4e16\u754c", response_format="mp3").stream_to_file("out.mp3")')
    add("")
    add("音色管理 / 配置都在本机：python mimoctl.py menu（Windows 双击 setup.bat）")
    text = "\n".join(lines)
    print(text)

    if not args.no_save:
        target = env_path(args).parent / "call-info.txt"
        try:
            target.write_text(text + "\n", encoding="utf-8")
            print(f"\n（已保存到 {target}）")
        except OSError as exc:
            print(f"\n（保存失败：{exc}）")


def cmd_doctor(args) -> None:
    conf = read_config(args)
    problems = 0

    def line(state: str, label: str, detail: str = "") -> None:
        nonlocal problems
        if state == "bad":
            problems += 1
        print(f"  {state:>3}  {label}{('：' + detail) if detail else ''}")

    print("环境自检")
    print("-" * 60)
    line("ok", "Python", sys.version.split()[0])
    path = env_path(args)
    if path.exists():
        mode = oct(path.stat().st_mode & 0o777)
        line("ok" if mode.endswith("600") else "warn", "配置文件", f"{path} ({mode})")
        if not conf.get("MIMO_API_KEY"):
            line("bad", "MiMo Key", "未设置 → python mimoctl.py key set-mimo <KEY>")
    else:
        line("bad", "配置文件", f"{path} 不存在（cp .env.example .env）")
    line("ok" if conf.get("MIMO_PROXY_API_KEY") else "bad", "调用方 Key",
         "已设置" if conf.get("MIMO_PROXY_API_KEY") else "未设置 → python mimoctl.py key set-proxy")
    try:
        url = validate_url(conf.get("MIMO_BASE_URL") or DEFAULT_BASE_URL,
                           {h.strip().lower() for h in conf.get("MIMO_ALLOWED_UPSTREAM_HOSTS", "").split(",") if h.strip()})
        line("ok", "上游", url)
    except ValueError as exc:
        line("bad", "上游", str(exc))
    ff = shutil.which("ffmpeg")
    if not ff:
        try:
            import imageio_ffmpeg  # type: ignore
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff = None
    line("ok" if ff else "warn", "ffmpeg", ff or "缺失 → 只能输出 wav/pcm（pip install imageio-ffmpeg）")
    data_dir = Path(conf.get("MIMO_PROXY_DATA_DIR") or "./data")
    line("ok" if data_dir.exists() else "warn", "样本目录", str(data_dir.resolve()))
    health = probe_health(args)
    if health is None:
        line("warn", "服务", "未运行（这不算故障，只是没法在线测试）")
    else:
        line("ok", "服务", f"v{health.get('version')} 音色 {health.get('voices')} 个 "
                            f"鉴权{'开' if health.get('auth') else '关'}")
        if health.get("auth") != bool(conf.get("MIMO_PROXY_API_KEY")):
            line("bad", "配置一致性", "改过配置没重启 → python mimoctl.py restart")
    print("-" * 60)
    print("全部正常" if problems == 0 else f"{problems} 项需要处理")
    raise SystemExit(0 if problems == 0 else 1)


def cmd_restart(args) -> None:
    import subprocess

    unit = args.unit or SERVICE_UNIT
    systemctl = shutil.which("systemctl")
    if systemctl:
        r = subprocess.run([systemctl, "--user", "restart", unit], capture_output=True, text=True)
        if r.returncode == 0:
            ok(f"已重启 {unit}")
            return
        print((r.stderr or r.stdout).strip())
    die("自动重启失败。手动重启：\n"
        f"  systemctl --user restart {unit}\n"
        "  Windows 上请在跑 start.bat 的窗口 Ctrl+C 后重新运行")


# ---------------------------------------------------------------------------
# 交互菜单：Windows 上双击 setup.bat 就进这里，不用记命令
# ---------------------------------------------------------------------------


def _mk(args, **kw) -> argparse.Namespace:
    """菜单里调用各命令函数时用的参数壳子。"""
    ns = argparse.Namespace(
        env_file=getattr(args, "env_file", None),
        service_url=getattr(args, "service_url", None),
        yes=False,
    )
    for key, value in kw.items():
        setattr(ns, key, value)
    return ns


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise SystemExit(0)


def _run(fn, **kw) -> None:
    """跑一个命令函数；它 die() 退出时不要让整个菜单也退出。"""
    try:
        fn(_mk(_MENU_ARGS, **kw))
    except SystemExit:
        pass
    except Exception as exc:  # 单条命令出错不该炸掉菜单
        print(f"✗ {exc}")


def _banner(args) -> None:
    conf = read_config(args)
    health = probe_health(args)
    if health:
        state = f"运行中 v{health.get('version')}，音色 {health.get('voices')} 个"
        # 端口上可能跑的是另一份实例（比如同时 clone 了两份）：音色数对不上就提醒
        try:
            local = len(registry(args).list())
        except Exception:
            local = None
        if local is not None and local != health.get("voices"):
            state += f"  ⚠ 本目录音色库是 {local} 个，端口上可能是另一份实例"
    else:
        state = "未运行（配好后用 start.sh / start.bat 启动）"
    print("\n" + "=" * 60)
    print(f"  MiMo TTS Proxy 控制台 v{VERSION}")
    print("=" * 60)
    print(f"  MiMo Key    {mask(conf.get('MIMO_API_KEY', ''))}")
    print(f"  调用方 Key  {mask(conf.get('MIMO_PROXY_API_KEY', ''))}")
    print(f"  上游        {conf.get('MIMO_BASE_URL') or DEFAULT_BASE_URL}")
    print(f"  服务        {state}")
    print("-" * 60)


def cmd_serve(args) -> None:
    """前台把服务跑起来（等价于 python server.py）；Ctrl+C 停下来回到菜单。"""
    import subprocess

    root = Path(__file__).resolve().parent
    env = dict(os.environ)
    if getattr(args, "env_file", None):
        env["MIMO_PROXY_ENV_FILE"] = str(Path(args.env_file).resolve())
    print("启动服务中… 这个窗口会一直刷日志；Ctrl+C 停止服务并退出。\n", flush=True)
    try:
        subprocess.call([sys.executable, str(root / "server.py")], cwd=str(root), env=env)
    except KeyboardInterrupt:
        pass
    print("\n服务已停止。")


def cmd_menu(args) -> None:
    global _MENU_ARGS
    _MENU_ARGS = args
    while True:
        _banner(args)
        print("  1) 启动服务（前台运行，Ctrl+C 停止并退出）")
        print("  2) 设置 MiMo 官方 Key（合成要用它）")
        print("  3) 设置调用方 Key（别人调你的服务时用）")
        print("  4) 修改上游地址 / 并发")
        print("  5) 音色：查看列表")
        print("  6) 音色：上传样本注册")
        print("  7) 音色：删除")
        print("  8) 调用信息（base_url / 模型 / 音色 / 密钥 / 示例）")
        print("  9) 环境自检")
        print("  0) 退出")
        choice = _ask("\n请选择 [0-9]: ")

        if choice in ("0", "q", "Q", ""):
            if os.name == "nt":
                print("再见。下次双击 start.bat 继续。")
            else:
                print("再见。下次运行 ./start.sh 继续。")
            return

        if choice == "1":
            print()
            _run(cmd_serve)
            # Ctrl+C 停掉服务后直接退出，跟直接跑 server.py 的手感一致；
            # 想继续配置就重新运行 start.sh / 双击 start.bat。
            return

        if choice == "2":
            print("\n在 MiMo 平台的控制台里复制 API Key，粘贴到这里（输入内容会显示）。")
            value = _ask("MiMo Key: ")
            if value:
                _run(cmd_key_set_mimo, value=value)

        elif choice == "3":
            print("\n调用方 Key 是给别的设备/应用调用这个代理时用的。")
            print("  回车 = 自动生成 32 位随机密钥（推荐）")
            print("  或直接粘贴一把你自己的")
            value = _ask("调用方 Key: ")
            _run(cmd_key_set_proxy, value=value or None)

        elif choice == "4":
            conf = read_config(args)
            print(f"\n当前上游：{conf.get('MIMO_BASE_URL') or DEFAULT_BASE_URL}")
            print("直接回车 = 不改上游，只改并发")
            url = _ask("新的上游地址: ")
            if url:
                _run(cmd_upstream_set, url=url, allow_host=None)
            conc = _ask(f"并发（当前 {conf.get('MIMO_MAX_CONCURRENCY') or '1'}，回车跳过）: ")
            if conc.isdigit():
                _run(cmd_concurrency, value=int(conc))

        elif choice == "5":
            print()
            _run(cmd_voices_list)

        elif choice == "6":
            print("\n把 mp3/wav 文件直接拖进这个窗口回车，或手打完整路径。")
            path = _ask("音频文件: ").strip('"')
            if path:
                name = _ask("音色名字（回车 = 用自动 id）: ")
                _run(cmd_voices_add, file=path, name=name or None)

        elif choice == "7":
            print()
            _run(cmd_voices_list)
            vid = _ask("\n要删除的音色 id（回车取消）: ")
            if vid:
                if _ask(f"确认删除 {vid}？输入 yes 确认: ") == "yes":
                    _run(cmd_voices_rm, voice_id=vid)
                else:
                    print("已取消")

        elif choice == "8":
            print()
            _run(cmd_info, public_url=None, no_save=False)

        elif choice == "9":
            print()
            try:
                cmd_doctor(_mk(args))
            except SystemExit:
                pass

        else:
            print("没有这个选项")
            continue

        _ask("\n回车返回菜单…")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # dest 必须避开 `upstream set` 的位置参数 url，否则 --url 会把上游地址覆盖掉
    common.add_argument("-u", "--url", dest="service_url", help="服务地址，默认 http://127.0.0.1:<端口>")
    common.add_argument("--env-file", help="指定 .env 路径，默认项目目录下的 .env")
    common.add_argument("-y", "--yes", action="store_true", help="跳过确认")

    p = argparse.ArgumentParser(
        prog="mimoctl", description="MiMo TTS Proxy 命令行控制台（替代原来的 Web 界面）",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--version", action="version", version=f"mimoctl {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("status", parents=[common], help="查看配置与运行状态").set_defaults(func=cmd_status)

    key = sub.add_parser("key", parents=[common], help="密钥管理").add_subparsers(dest="sub", required=True)
    key.add_parser("show", parents=[common], help="脱敏查看").set_defaults(func=cmd_key_show)
    k = key.add_parser("set-mimo", parents=[common], help="设置 MiMo 官方 Key")
    k.add_argument("value")
    k.set_defaults(func=cmd_key_set_mimo)
    k = key.add_parser("set-proxy", parents=[common], help="设置调用方 Key（不填则随机生成）")
    k.add_argument("value", nargs="?")
    k.set_defaults(func=cmd_key_set_proxy)
    key.add_parser("clear-proxy", parents=[common], help="删除调用方 Key（= 关闭鉴权）").set_defaults(func=cmd_key_clear_proxy)

    up = sub.add_parser("upstream", parents=[common], help="上游地址").add_subparsers(dest="sub", required=True)
    up.add_parser("show", parents=[common], help="查看").set_defaults(func=cmd_upstream_show)
    u = up.add_parser("set", parents=[common], help="修改（白名单校验）")
    u.add_argument("url")
    u.add_argument("--allow-host", help="同时把该主机加进白名单")
    u.set_defaults(func=cmd_upstream_set)

    c = sub.add_parser("concurrency", parents=[common], help="上游并发（不填=查看）")
    c.add_argument("value", nargs="?", type=int)
    c.set_defaults(func=cmd_concurrency)

    v = sub.add_parser("voices", parents=[common], help="音色管理").add_subparsers(dest="sub", required=True)
    v.add_parser("list", parents=[common], help="列出音色").set_defaults(func=cmd_voices_list)
    a = v.add_parser("add", parents=[common], help="上传样本注册音色")
    a.add_argument("file")
    a.add_argument("name", nargs="?")
    a.set_defaults(func=cmd_voices_add)
    r = v.add_parser("rm", parents=[common], help="删除音色")
    r.add_argument("voice_id")
    r.set_defaults(func=cmd_voices_rm)

    t = sub.add_parser("test", parents=[common], help="用一次最小合成验证整条链路")
    t.add_argument("-v", "--voice", help=f"音色，默认 mimo_default；可用 {', '.join(PRESETS[:3])}…")
    t.set_defaults(func=cmd_test)

    s = sub.add_parser("say", parents=[common], help="命令行合成到文件")
    s.add_argument("text")
    s.add_argument("-v", "--voice", help="音色 id/name，默认 mimo_default")
    s.add_argument("-f", "--format", default="mp3", help="wav/pcm/mp3/opus/flac/aac，默认 mp3")
    s.add_argument("-o", "--out", help="输出文件，默认 mimo_out.<格式>")
    s.add_argument("-i", "--instructions", help="风格指令，例如「用平静的语气说」")
    s.set_defaults(func=cmd_say)

    sub.add_parser("menu", parents=[common], help="交互菜单（Windows 上双击 setup.bat 就是它）").set_defaults(func=cmd_menu)
    inf = sub.add_parser("info", parents=[common], help="打印调用信息（base_url / 模型 / 音色 / 密钥 / 示例）")
    inf.add_argument("--public-url", help="顺便记下公网 base_url，例如 https://tts.example.com/v1")
    inf.add_argument("--no-save", action="store_true", help="只打印，不写 call-info.txt")
    inf.set_defaults(func=cmd_info)
    sub.add_parser("serve", parents=[common], help="前台启动服务（Ctrl+C 停止）").set_defaults(func=cmd_serve)
    sub.add_parser("doctor", parents=[common], help="环境自检").set_defaults(func=cmd_doctor)
    rr = sub.add_parser("restart", parents=[common], help="重启服务（systemd）")
    rr.add_argument("--unit", default=SERVICE_UNIT)
    rr.set_defaults(func=cmd_restart)
    return p


def main(argv: list[str] | None = None) -> None:
    _utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        raise SystemExit(0)
    args.func(args)


if __name__ == "__main__":
    main()
