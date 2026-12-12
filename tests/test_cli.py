#!/usr/bin/env python3
"""CLI 替代 Web 界面后的端到端测试（从仓库根目录运行）。

    python tests/test_cli.py

脚本自己起 mock 上游 + 代理实例（临时 .env、临时 data 目录、独立端口），
跑完即清理，不碰仓库里的 .env / data，也不消耗 MiMo 额度。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return
        except urllib.error.HTTPError:
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"服务没起来: {url}")


def make_wav(path: Path) -> None:
    frames = b"".join(struct.pack("<h", 6000 * (i % 32 < 16) - 3000 * (i % 32 >= 16)) for i in range(4800))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(frames)


def status_of(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


class Runner:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.tmp = Path(tempfile.mkdtemp(prefix="mimo-cli-test-"))

    def case(self, name: str, ok: bool, detail: str = "") -> None:
        print(("  ✓ " if ok else "  ✗ ") + name + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            self.failures.append(name)


def kill_tree(proc: subprocess.Popen) -> None:
    """serve 会拉起子进程，跨平台连子进程一起杀掉。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()


def cli(argv: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    # mimoctl 强制 UTF-8 输出，Windows 默认 cp936 会解码失败，这里显式指定
    return subprocess.run([PY, str(ROOT / "mimoctl.py"), *argv], cwd=str(ROOT),
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows 控制台默认 GBK，✓/✗ 会直接抛异常
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    runner = Runner()
    tmp = runner.tmp
    mock_port, proxy_port = free_port(), free_port()
    env_file = tmp / "test.env"
    data_dir = tmp / "data"
    wav = tmp / "sample.wav"
    make_wav(wav)

    env_file.write_text(
        "# 测试用配置\n"
        "MIMO_API_KEY=test-mimo-key\n"
        "MIMO_PROXY_API_KEY=mtpk_test_0123456789abcdef\n"
        f"MIMO_BASE_URL=http://127.0.0.1:{mock_port}/v1\n"
        "MIMO_ALLOWED_UPSTREAM_HOSTS=127.0.0.1\n"
        "MIMO_MAX_CONCURRENCY=1\n"
        f"MIMO_PROXY_DATA_DIR={data_dir}\n"
        f"MIMO_PROXY_PORT={proxy_port}\n"
        "MIMO_PROXY_HOST=127.0.0.1\n",
        encoding="utf-8",
    )
    env = {**os.environ, "MIMO_PROXY_ENV_FILE": str(env_file), "PYTHONUNBUFFERED": "1"}

    procs: list[subprocess.Popen] = []
    try:
        procs.append(subprocess.Popen([PY, "mock_upstream.py"], cwd=str(ROOT),
                                      env={**env, "MOCK_PORT": str(mock_port)},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        wait_http(f"http://127.0.0.1:{mock_port}/v1/models")
        procs.append(subprocess.Popen([PY, "server.py"], cwd=str(ROOT), env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        base = f"http://127.0.0.1:{proxy_port}"
        wait_http(base + "/health")
        common = ["--env-file", str(env_file), "--url", base]

        print("\n== 1. Web 界面与管理接口必须已经消失 ==")
        runner.case("GET / 不再是控制台", status_of(base + "/") == 404)
        runner.case("/api/settings 已删除", status_of(base + "/api/settings") == 404)
        runner.case("/api/bootstrap 已删除", status_of(base + "/api/bootstrap") == 404)
        runner.case("/openapi.json 已关闭", status_of(base + "/openapi.json") == 404)
        runner.case("/docs 已关闭", status_of(base + "/docs") == 404)

        print("\n== 2. /health 不再泄漏内部路径 ==")
        health = json.loads(urllib.request.urlopen(base + "/health", timeout=5).read())
        runner.case("health 无 ffmpeg_path", "ffmpeg_path" not in health, str(health))
        runner.case("health 报版本 1.2.0", health.get("version") == "1.2.0", str(health))

        print("\n== 3. CLI 只读命令 ==")
        r = cli(["status", *common])
        runner.case("status 正常", r.returncode == 0 and "服务状态      正常" in r.stdout, r.stdout + r.stderr)
        r = cli(["key", "show", *common])
        runner.case("key show 脱敏", r.returncode == 0 and "test-mimo-key" not in r.stdout, r.stdout)
        r = cli(["upstream", "show", *common])
        runner.case("upstream show", r.returncode == 0 and f"127.0.0.1:{mock_port}" in r.stdout, r.stdout)
        r = cli(["voices", "list", *common])
        runner.case("voices list 空表", r.returncode == 0 and "预置音色" in r.stdout, r.stdout)

        print("\n== 4. 音色：上传 / 列表 / 删除 ==")
        r = cli(["voices", "add", str(wav), "测试音色", *common])
        runner.case("voices add", r.returncode == 0 and "已注册音色" in r.stdout, r.stdout + r.stderr)
        vid = ""
        for token in r.stdout.replace(",", " ").split():
            if token.startswith("v_"):
                vid = token.strip("()")
        runner.case("拿到音色 id", bool(vid), r.stdout)
        r = cli(["voices", "list", *common])
        runner.case("列表里有该音色", "测试音色" in r.stdout, r.stdout)

        print("\n== 5. 假音频（改名的 HTML）必须被文件头校验挡住 ==")
        fake = tmp / "evil.mp3"
        fake.write_bytes(b"<html><script>alert(1)</script></html>")
        r = cli(["voices", "add", str(fake), "假音色", *common])
        runner.case("假 mp3 被拒", r.returncode != 0 and "wav/mp3" in (r.stdout + r.stderr), r.stdout + r.stderr)

        print("\n== 6. 合成：say 与 test ==")
        out = tmp / "out.mp3"
        r = cli(["say", "你好，这是命令行合成。", "-v", vid or "mimo_default", "-f", "mp3",
                 "-o", str(out), *common])
        runner.case("say 生成 mp3", r.returncode == 0 and out.exists() and out.stat().st_size > 1000,
                    r.stdout + r.stderr)
        r = cli(["test", *common])
        runner.case("test 连通性", r.returncode == 0 and "整条链路可用" in r.stdout, r.stdout + r.stderr)
        preset_out = tmp / "preset.mp3"
        r = cli(["say", "预置音色也要能直接用。", "-o", str(preset_out), *common])
        runner.case("say 默认音色（tts 模型）", r.returncode == 0 and preset_out.exists(),
                    r.stdout + r.stderr)

        print("\n== 7. 删除音色（在改 key 之前，服务仍用旧 key）==")
        if vid:
            r = cli(["voices", "rm", vid, *common])
            runner.case("voices rm", r.returncode == 0, r.stdout + r.stderr)
            r = cli(["voices", "list", *common])
            runner.case("删除后列表为空", "测试音色" not in r.stdout, r.stdout)

        print("\n== 8. 配置写入 .env（重启生效）==")
        r = cli(["concurrency", "3", *common])
        conf = env_file.read_text(encoding="utf-8")
        runner.case("concurrency 写入", r.returncode == 0 and "MIMO_MAX_CONCURRENCY=3" in conf, conf)
        runner.case("注释保留", "# 测试用配置" in conf, conf)
        r = cli(["key", "set-proxy", *common])
        runner.case("set-proxy 生成新 key", r.returncode == 0 and "mtpk_" in r.stdout, r.stdout)
        runner.case("老 key 已被替换", "mtpk_test_0123456789abcdef" not in env_file.read_text(encoding="utf-8"))
        r = cli(["upstream", "set", "https://evil.example.com/v1", *common])
        runner.case("白名单拦住陌生上游", r.returncode != 0 and "不在白名单" in (r.stdout + r.stderr),
                    r.stdout + r.stderr)
        r = cli(["upstream", "set", f"http://127.0.0.1:{mock_port}/v1", *common])
        runner.case("白名单内可以设置", r.returncode == 0, r.stdout + r.stderr)

        print("\n== 9. 换行注入 .env 被拒 ==")
        r = cli(["key", "set-mimo", "abc\nMIMO_PROXY_ALLOW_INSECURE=1", *common])
        runner.case("拒绝换行注入", r.returncode != 0 and "换行" in (r.stdout + r.stderr), r.stdout + r.stderr)
        runner.case("注入未落盘", "ALLOW_INSECURE" not in env_file.read_text(encoding="utf-8"))

        print("\n== 10. 语音接口鉴权 ==")
        req = urllib.request.Request(base + "/v1/voices", method="GET")
        try:
            urllib.request.urlopen(req, timeout=5)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        runner.case("无 key 访问 /v1/voices 401", code == 401, str(code))

        print("\n== 11. 超大请求体被前置拦截 ==")
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        conn.putrequest("POST", "/v1/voices/json")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Authorization", "Bearer x")
        conn.putheader("Content-Length", str(13 * 1024 * 1024))
        conn.endheaders()
        code = conn.getresponse().status
        conn.close()
        runner.case("413 命中上限", code == 413, str(code))

        print("\n== 12. 服务停掉后，音色库照样能查看/上传/删除 ==")
        procs[1].terminate()
        procs[1].wait(timeout=15)
        offline = ["--env-file", str(env_file), "--url", "http://127.0.0.1:1"]  # 指向没人监听的端口
        data_root = Path(data_dir)
        r = cli(["voices", "add", str(wav), "离线音色", *offline])
        runner.case("离线 add 成功", r.returncode == 0 and "已注册音色" in r.stdout, r.stdout + r.stderr)
        reg = json.loads((data_root / "voices.json").read_text(encoding="utf-8"))
        runner.case("注册表已落盘", len(reg) == 1, str(reg))
        saved = list(reg.values())[0]
        runner.case("样本文件已落盘", (data_root / "samples" / saved["file"]).exists())
        r = cli(["voices", "list", *offline])
        runner.case("离线 list 能看到", "离线音色" in r.stdout, r.stdout)
        r = cli(["voices", "rm", saved["id"], *offline])
        runner.case("离线 rm 成功", r.returncode == 0, r.stdout + r.stderr)
        runner.case("注册表已清空",
                    json.loads((data_root / "voices.json").read_text(encoding="utf-8")) == {})
        runner.case("样本文件已删", not (data_root / "samples" / saved["file"]).exists())

        print("\n== 13. mimoctl serve 能直接把服务跑起来 ==")
        serve_port = free_port()
        serve_env = tmp / "serve.env"
        serve_env.write_text(
            f"MIMO_API_KEY=test\nMIMO_PROXY_DATA_DIR={tmp / 'serve-data'}\n"
            f"MIMO_PROXY_PORT={serve_port}\nMIMO_PROXY_HOST=127.0.0.1\n",
            encoding="utf-8")
        kw = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
              else {"start_new_session": True})
        serve = subprocess.Popen([PY, "mimoctl.py", "serve", "--env-file", str(serve_env)],
                                 cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        alive = False
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{serve_port}/health", timeout=1).read()
                alive = True
                break
            except Exception:
                time.sleep(0.3)
        runner.case("serve 起来后 /health 可达", alive)
        kill_tree(serve)
        serve.wait(timeout=15)

        if os.name != "nt":  # 只有 POSIX 能可靠地把 SIGINT 发给整个进程组
            print("\n== 14. 菜单里启动服务后按 Ctrl+C 应直接退出，不回菜单 ==")
            menu_port = free_port()
            menu_env = tmp / "menu.env"
            menu_env.write_text(
                f"MIMO_API_KEY=test\nMIMO_PROXY_DATA_DIR={tmp / 'menu-data'}\n"
                f"MIMO_PROXY_PORT={menu_port}\nMIMO_PROXY_HOST=127.0.0.1\n",
                encoding="utf-8")
            menu = subprocess.Popen([PY, "mimoctl.py", "menu", "--env-file", str(menu_env)],
                                    cwd=str(ROOT), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace",
                                    start_new_session=True)
            assert menu.stdin is not None
            menu.stdin.write("1\n")
            menu.stdin.flush()
            started = False
            for _ in range(50):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{menu_port}/health", timeout=1).read()
                    started = True
                    break
                except Exception:
                    time.sleep(0.3)
            runner.case("菜单 1) 确实把服务拉起来了", started)
            os.killpg(os.getpgid(menu.pid), signal.SIGINT)
            try:
                out, _ = menu.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                kill_tree(menu)
                out = ""
            tail = (out or "").split("服务已停止")[-1]
            runner.case("Ctrl+C 后进程退出", menu.returncode is not None)
            runner.case("没有退回到菜单", "请选择" not in tail, tail[-120:])
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + ("全部通过" if not runner.failures else f"失败 {len(runner.failures)} 项：" + "、".join(runner.failures)))
    return 0 if not runner.failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
