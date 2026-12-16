#!/usr/bin/env python3
"""ai-arena 跨平台上手入口（支持 Windows / Linux / macOS）。

    python start.py            菜单
    python start.py check      只做前置检查
    python start.py play       起局（服务端 + AI）
    python start.py watch      起局 + 观战端
    python start.py hall       启动 Web 竞技大厅（天梯/对局/实时观战/回放）
    python start.py replay     打开单文件回放页（replay/index.html）
    python start.py status     查当前局面
    python start.py stop       停掉 java 服务端

环境变量覆盖（无需改代码，见 .env.example）：
    ARENA_JDK_DIR         JDK 17 根目录（默认自动检测 JAVA_HOME / PATH）
    ARENA_MINDUSTRY_JAR   Mindustry 服务端/客户端 jar 路径
    ARENA_HTTP_PORT       HTTP API 端口（默认 7199）
    ARENA_WS_PORT         WebSocket 端口（默认 7200）
    ARENA_TOURNAMENT_MODE 设为 1 开启竞赛隔离模式（锁定 /v1/bridge/*）
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IS_WIN = platform.system() == "Windows"
HTTP_PORT = int(os.environ.get("ARENA_HTTP_PORT", "7199"))
WS_PORT = int(os.environ.get("ARENA_WS_PORT", "7200"))


def _resolve_java() -> Path | None:
    exe = "java.exe" if IS_WIN else "java"
    for env_key in ("ARENA_JDK_DIR", "JAVA_HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            cand = Path(val) / "bin" / exe
            if cand.exists():
                return cand
    found = shutil.which("java")
    if found:
        return Path(found)
    if IS_WIN:
        legacy = Path(r"C:\dsh\zulu17\zulu17.68.203-ca-jdk17.0.20.1-win_x64\bin\java.exe")
        if legacy.exists():
            return legacy
    return None


def _resolve_jar() -> Path:
    env_jar = os.environ.get("ARENA_MINDUSTRY_JAR", "").strip()
    if env_jar:
        return Path(env_jar)
    candidates = [
        ROOT / "server-run" / "server-release.jar",
        ROOT / "server-release.jar",
        Path("/opt/mindustry/server-release.jar"),
    ]
    if IS_WIN:
        candidates.extend([
            Path(r"C:\dsh\Mindustry-src\server\build\libs\server-release.jar"),
            Path(r"C:\dsh\Mindustry-src\desktop\build\libs\Mindustry.jar"),
        ])
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


MOD_DST = ROOT / "server-run" / "config" / "mods" / "ai-arena.jar"
CONFIG = ROOT / "server-run" / "config" / "ai-arena.json"
REPLAY = ROOT / "replay" / "index.html"
TOKENS = Path.home() / ".ai-arena" / "tokens.json"


def ok(s):
    return f"  [OK]   {s}"


def bad(s):
    return f"  [缺]   {s}"


def info(s):
    return f"  --     {s}"


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def running():
    """返回正在监听的 HTTP/WS 端口列表（跨平台 TCP 探测）。"""
    return [p for p in (HTTP_PORT, WS_PORT) if _port_open(p)]


def java_count():
    try:
        if IS_WIN:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-Process -Name java -ErrorAction SilentlyContinue | Measure-Object).Count"],
                capture_output=True, text=True, timeout=15,
            ).stdout
            return int(out.strip() or 0)
        out = subprocess.run(["pgrep", "-fc", "java"], capture_output=True, text=True, timeout=10).stdout
        return int(out.strip() or 0)
    except Exception:
        return -1


def check(verbose=True):
    """返回 (是否具备起局条件, 报告行列表)。"""
    lines, ready = [], True

    jc = _resolve_java()
    if jc and jc.exists():
        try:
            proc = subprocess.run([str(jc), "-version"], capture_output=True, text=True, timeout=20)
            v = (proc.stderr or proc.stdout).splitlines()[0]
        except Exception as e:
            v = f"运行失败: {e}"
        lines.append(ok(f"JDK  {jc}  ({v.strip()[:52]})"))
    else:
        lines.append(bad("JDK 17 未找到 —— 请设置 ARENA_JDK_DIR / JAVA_HOME 或安装 OpenJDK 17"))
        ready = False

    jar = _resolve_jar()
    if jar.exists():
        lines.append(ok(f"引擎 jar  {jar}  ({jar.stat().st_size // 1024 // 1024} MB)"))
    else:
        lines.append(bad(f"引擎 jar  {jar}  —— 请设置 ARENA_MINDUSTRY_JAR"))
        ready = False

    if MOD_DST.exists():
        lines.append(ok(f"mod  {MOD_DST}  ({MOD_DST.stat().st_size // 1024} KB)"))
    else:
        lines.append(bad(f"mod  {MOD_DST}  —— 需先编译（见 docs/DEVELOPING.md）"))
        ready = False

    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
            ags = cfg.get("agents") or []
            lines.append(ok(f"agent 配置  {len(ags)} 个: " + ", ".join(a.get("id", "?") for a in ags)))
        except Exception as e:
            lines.append(bad(f"agent 配置解析失败: {e}"))
            ready = False
    else:
        lines.append(bad(f"agent 配置  {CONFIG}"))
        ready = False

    if REPLAY.exists():
        lines.append(ok(f"竞技大厅 / 回放页  {REPLAY}"))
    else:
        lines.append(bad(f"回放页  {REPLAY}"))

    if TOKENS.exists():
        lines.append(ok(f"agent token  {TOKENS}"))
    else:
        lines.append(info(f"agent token  {TOKENS} 不存在 —— 起局后第一次连会自动写"))

    return ready, lines


def cmd_check(_):
    ready, lines = check()
    print("\n".join(lines))
    ports = running()
    print(info(f"端口 {HTTP_PORT}/{WS_PORT}: " + ("空闲" if not ports else f"已监听 {ports}")))
    print(info(f"java 进程: {java_count()}"))
    print()
    print("  可以起局" if ready else "  **还差东西**，先补上面标 [缺] 的")
    return 0 if ready else 1


def cmd_status(_):
    ports = running()
    print(info("端口: " + ("空闲" if not ports else f"已监听 {ports}")))
    print(info(f"java 进程: {java_count()}"))
    if HTTP_PORT not in ports:
        print(info("服务端没在跑 —— 用 `python start.py play`"))
        return 0
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{HTTP_PORT}/ping", timeout=5) as r:
            d = json.loads(r.read().decode("utf-8")).get("data") or {}
        print(ok(f"服务端在线  tick={d.get('tick')}  agents={d.get('agents')}"
                 f"  apiVersion={d.get('apiVersion')}"))
    except Exception as e:
        print(bad(f"{HTTP_PORT} 被占但 /ping 不通: {e}"))
    return 0


def cmd_play(args):
    ready, lines = check()
    print("\n".join(lines))
    if not ready:
        print("\n  **还差东西**，先补上面标 [缺] 的")
        return 1
    if HTTP_PORT in running():
        print(bad(f"{HTTP_PORT} 已被占 —— 先 `python start.py stop`"))
        return 1
    if IS_WIN:
        script = ROOT / "start-arena.ps1"
        cmd = ["powershell", "-NoProfile", "-File", str(script),
               "-Agents", str(args.agents), "-Map", args.map, "-KeepRunning"]
        print(info("起局: " + " ".join(cmd[3:])))
        subprocess.Popen(cmd, cwd=str(ROOT))
    else:
        jc = _resolve_java()
        jar = _resolve_jar()
        run_dir = ROOT / "server-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(jc), "-Xmx1G", "-jar", str(jar)]
        print(info("Linux/macOS 无头起服: " + " ".join(cmd)))
        subprocess.Popen(cmd, cwd=str(run_dir))
    print(info("已在后台启动。等约 15-30 秒后 `python start.py status` 查"))
    return 0


def cmd_watch(args):
    r = cmd_play(args)
    if r != 0:
        return r
    jc = _resolve_java()
    jar = _resolve_jar()
    if not jc:
        print(bad("未找到 java"))
        return 1
    print(info("起观战端"))
    subprocess.Popen([str(jc), "-Xmx2G",
                      "-Djava.net.preferIPv4Stack=true",
                      "-Dmindustry.autoreconnect=true",
                      "-jar", str(jar)], cwd=str(ROOT))
    return 0


def cmd_hall(_):
    node = shutil.which("node")
    if not node:
        print(bad("未找到 node，改用单文件回放页"))
        return cmd_replay(None)
    print(info("启动 Web 竞技大厅：http://127.0.0.1:3000"))
    return subprocess.call([node, str(ROOT / "server.js")], cwd=str(ROOT))


def cmd_replay(_):
    if not REPLAY.exists():
        print(bad(f"找不到 {REPLAY}"))
        return 1
    print(info("回放页支持单文件离线拖入 .jsonl，也支持通过 `node server.js` 浏览天梯与实时观战"))
    webbrowser.open(REPLAY.as_uri())
    print(ok(f"已在浏览器打开 {REPLAY}"))
    return 0


def cmd_stop(_):
    n = java_count()
    if IS_WIN:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-Process -Name java -ErrorAction SilentlyContinue |"
                        " ForEach-Object { Stop-Process -Id $_.Id -Force }"],
                       capture_output=True, text=True, timeout=60)
    else:
        subprocess.run(["pkill", "-f", "server-release.jar"], capture_output=True, text=True, timeout=15)
    ports = running()
    print(info(f"已发送停止信号（原 java 进程={n}）；端口 " + ("已释放" if not ports else f"仍监听 {ports}")))
    return 0


MENU = """
ai-arena

  1  起局（服务端 + AI）
  2  起局 + 观战端
  3  启动 Web 竞技大厅（天梯/实时观战/回放）
  4  查当前局面
  5  停掉 java 服务端
  6  只做前置检查
  q  退出
"""


def menu():
    while True:
        print(MENU)
        try:
            c = input("选: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if c == "q":
            return 0
        if c == "1":
            cmd_play(argparse.Namespace(agents=2, map="veins"))
        elif c == "2":
            cmd_watch(argparse.Namespace(agents=2, map="veins"))
        elif c == "3":
            cmd_hall(None)
        elif c == "4":
            cmd_status(None)
        elif c == "5":
            cmd_stop(None)
        elif c == "6":
            cmd_check(None)
        else:
            print(info("没这个选项"))


def main():
    ap = argparse.ArgumentParser(description="ai-arena 跨平台入口")
    sub = ap.add_subparsers(dest="cmd")
    for name, fn, helptext in (
        ("check", cmd_check, "只做前置检查"),
        ("status", cmd_status, "查当前局面"),
        ("hall", cmd_hall, "启动 Web 竞技大厅"),
        ("replay", cmd_replay, "打开回放页"),
        ("stop", cmd_stop, "停掉 java 服务端"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.set_defaults(fn=fn)
    for name, fn, helptext in (
        ("play", cmd_play, "起局"),
        ("watch", cmd_watch, "起局 + 观战端"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("-Agents", "--agents", type=int, default=2)
        p.add_argument("-Map", "--map", default="veins")
        p.set_defaults(fn=fn)
    args = ap.parse_args()
    if args.cmd:
        return args.fn(args)
    return menu()


if __name__ == "__main__":
    sys.exit(main())
