#!/usr/bin/env python3
"""离线断言套件 —— 不起游戏、不起服务器，2 秒内跑完。

    python drive/offline-checks.py            跑全部（Java 断言 + 源码/文档一致性）
    python drive/offline-checks.py --src      只跑源码/文档一致性（不需要 JVM）
    python drive/offline-checks.py --quiet    只打印结论

两类断言：
  1. **纯逻辑断言**（Java，见 drive/checks/OfflineChecks.java）——
     直接调 aiarena 的真代码：JSON 转义、响应信封、审计判定、token、状态码映射。
  2. **源码/文档一致性断言**（Python）——
     把此前靠人手核对的东西变成可回归的检查：端点数量、错误码集合、
     DESIGN 的端点清单、jar 条目数。

为什么要有它（docs/TODO.md §3.5）：这个项目此前所有验证都要起服务器或游戏，
成本高 → 于是"下次再验" → 验证债越滚越大。而这两类断言**一次都不用起游戏**。

退出码：0 全过 / 1 有 FAIL。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Windows 中文控制台默认 GBK，脚本里的 ✓ 和中文会在 print 时抛 UnicodeEncodeError ——
# 表现出来是「断言套件自己崩了」，而不是「哪一项没通过」，而且崩在最后一行，
# 看起来像全过。实测过一次：71 项全过，第 72 项（死参数扫描）因为**子进程**的
# 编码问题被判 FAIL —— 是假红，不是真缺陷。
# 强制 UTF-8，别让控制台编码伪装成功能问题。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:      # 3.6 及更早没有 reconfigure；真崩了也无妨，继续跑
        pass

import os
import shutil

_JDK_ENV = os.environ.get("ARENA_JDK_DIR") or os.environ.get("JAVA_HOME") or ""
_EXE_SFX = ".exe" if sys.platform == "win32" else ""
JAVAC = (
    Path(_JDK_ENV) / "bin" / f"javac{_EXE_SFX}" if _JDK_ENV else
    (Path(shutil.which("javac")) if shutil.which("javac") else
     Path(r"C:\dsh\zulu17\zulu17.68.203-ca-jdk17.0.20.1-win_x64\bin\javac.exe"))
)
JAVA = (
    Path(_JDK_ENV) / "bin" / f"java{_EXE_SFX}" if _JDK_ENV else
    (Path(shutil.which("java")) if shutil.which("java") else
     Path(r"C:\dsh\zulu17\zulu17.68.203-ca-jdk17.0.20.1-win_x64\bin\java.exe"))
)
# 引擎 jar 的路径支持环境变量覆盖，其次按候选顺序找第一个存在的。
_ENV_JAR = os.environ.get("ARENA_MINDUSTRY_JAR", "").strip()
MIND_JAR_CANDIDATES = ([Path(_ENV_JAR)] if _ENV_JAR else []) + [
    ROOT / "server-run" / "server-release.jar",
    Path("/opt/mindustry/server-release.jar"),
    Path(r"C:\dsh\Mindustry-src\desktop\build\libs\Mindustry.jar"),
    Path(r"C:\dsh\Mindustry-src\server\build\libs\server-release.jar"),
    Path(r"C:\dsh\Mindustry-src\core\build\libs\core-release.jar"),
    Path(r"C:\dsh\_dl\mindustry-v160.5\Mindustry.jar"),
    Path(r"C:\dsh\Mindustry-desktop.jar"),
]
MIND_JAR = next((p for p in MIND_JAR_CANDIDATES if p.exists()),
                MIND_JAR_CANDIDATES[0])
MOD_CLASSES = ROOT / "mod" / "classes"
MOD_JAR = ROOT / "mod" / "ai-arena.jar"
CHECK_SRC = ROOT / "drive" / "checks" / "OfflineChecks.java"
BUILD_DIR = ROOT / "_work" / "offline-classes"

# ---- 这几个数字一变就要同步：文档（DESIGN §6.1 / README / SKILL）。
#      收成常量，免得每次加端点都要在好几处改同样的数。----
EXPECTED_ACTIONS = 38        # route() 里 case 的个数（= /v1/<agent>/<action> 端点数）
EXPECTED_JAR_ITEMS = 50      # 1 mod.hjson + 1 MANIFEST.MF + 2 目录项 + 46 class
EXPECTED_CLASSES = 46
# WS 频道。加一个要同时改三处：CHANNELS 集合、channelJson 的实现、API.md 的通道表。
EXPECTED_CHANNELS = {"state", "units", "buildings", "factory",
                     "drill", "events", "rates", "stalls"}

results: list[tuple[str, str, str]] = []   # (name, status, detail)


def rec(name: str, status: str, detail: str = "") -> None:
    results.append((name, status, detail))


def eq(name: str, actual, expect) -> None:
    if actual == expect:
        rec(name, "PASS")
    else:
        rec(name, "FAIL", f"actual={actual!r} expect={expect!r}")


def ok(name: str, cond: bool, detail: str = "") -> None:
    rec(name, "PASS" if cond else "FAIL", "" if cond else detail)


# ----------------------------------------------------------------- java 断言

def java_checks() -> None:
    if not JAVAC.exists() or not JAVA.exists():
        rec("Java 断言", "SKIP", "找不到 JDK：改脚本顶部的 JAVAC / JAVA 路径")
        return
    if not MIND_JAR.exists() or not MOD_CLASSES.is_dir():
        rec("Java 断言", "SKIP", f"缺 {MIND_JAR} 或 {MOD_CLASSES}（先按 DEVELOPING §二 编译一次）")
        return

    cp = f"{MIND_JAR}{';'}{MOD_CLASSES}"
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    for old in BUILD_DIR.glob("*.class"):
        old.unlink()

    c = subprocess.run([str(JAVAC), "-encoding", "UTF-8", "-cp", cp,
                        "-d", str(BUILD_DIR), str(CHECK_SRC)],
                       capture_output=True, text=True, errors="replace")
    if c.returncode != 0:
        rec("Java 断言编译", "FAIL", (c.stderr or c.stdout).strip()[:300])
        return
    rec("Java 断言编译", "PASS")

    r = subprocess.run([str(JAVA), "-cp", f"{BUILD_DIR}{';'}{cp}", "OfflineChecks"],
                       capture_output=True, text=True, errors="replace")
    parsed = 0
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        rec(d.get("name", "?"), d.get("status", "?"), d.get("detail", ""))
        parsed += 1
    if parsed == 0:
        rec("Java 断言输出", "FAIL", (r.stderr or r.stdout).strip()[:300])


# --------------------------------------------------- 源码 / 文档一致性断言

def route_actions(src: str) -> list[str]:
    """只抓 route() 的 switch —— 那些 case 形如 `case "x" -> handleY(ex, agent);`。
    文件里还有别的 switch（handleCommand / handleControl），它们的 case 指向别处。"""
    return re.findall(r'case\s+"(\w+)"\s*->\s*handle\w+\(', src)


def source_checks() -> None:
    http = (ROOT / "mod" / "src" / "aiarena" / "HttpApi.java").read_text(encoding="utf-8")
    api_md = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    design = (ROOT / "docs" / "DESIGN.md").read_text(encoding="utf-8")

    # --- StallWatch 的快照必须是单个引用 ---
    #
    # `/stalls` 的 stalledCount 和 stalls 必须来自同一拍扫描。早先它们各读一个
    # volatile 字段（countByTeam / byTeam），两次读之间主线程完成一次 update()
    # 就会返回「5 条计数、6 条数组」——接口自己和自己矛盾，而 AI 会信那个计数。
    # 修法是合并成一个 volatile 快照 + 读侧一次取齐（viewOf）。
    #
    # 这条规则**在旧代码上是红的**（旧版有 4 个 volatile 字段），也就是它真会命中，
    # 不是写来充数的。
    stall = (ROOT / "mod" / "src" / "aiarena" / "StallWatch.java").read_text(encoding="utf-8")
    eq("StallWatch 只保留一个 volatile 快照引用",
       len(re.findall(r"private static volatile", stall)), 1)
    rec("StallWatch 读侧一次取齐（viewOf）",
        "PASS" if "public static Object[] viewOf(int viewId)" in stall else "FAIL",
        "" if "public static Object[] viewOf(int viewId)" in stall
        else "缺 viewOf —— /stalls 会退回各读一次快照，计数与数组可能不同源")

    # --- 端点数量与清单一致 ---
    actions = route_actions(http)
    eq(f"route 的 action 数量（应为 {EXPECTED_ACTIONS}）", len(actions), EXPECTED_ACTIONS)
    eq("action 无重复", len(set(actions)), len(actions))

    # 裁判段写的是 /v1/{referee}/…，不是 {agentId} —— 两种都要抓
    design_actions = set(re.findall(r"/v1/\{(?:agentId|referee)\}/(\w+)", design))
    got = set(actions)
    ok("DESIGN §6.1 的清单与源码一致",
       design_actions == got,
       f"只在源码: {sorted(got - design_actions)} / 只在文档: {sorted(design_actions - got)}")

    # --- 错误码集合 ---
    src_codes = set(int(m) for m in re.findall(r"Json\.error\((\d{4})", http))
    doc_codes = set(int(m) for m in re.findall(r"^\|\s*`(\d{4})`\s*\|", api_md, re.M))
    # 1008 / 1009 由 Actor 的 r.code 透传，不以字面量出现在 HttpApi 里 —— 这是预期差异
    expected_extra = {1008, 1009}
    ok("API.md 的错误码表覆盖源码用到的码",
       src_codes <= doc_codes,
       f"表里缺: {sorted(src_codes - doc_codes)}")
    ok("表比源码多出的码就是 1008/1009（透传码）",
       (doc_codes - src_codes) == expected_extra,
       f"意外差异: {sorted((doc_codes - src_codes) - expected_extra)}")

    # --- statusFor 未映射的码，靠调用点硬编码状态 ---
    ok("statusFor 不含 1401/1500（它们由调用点硬编码 401/500）",
       not re.search(r"case\s+1401|case\s+1500", http),
       "若哪天加进 statusFor，请同步这条断言与文档说明")

    # --- shape 取值 ---
    # 这条错误消息在源码里是跨行的，所以用 re.S 且限长，避免跨到别处
    m = re.search(r"unknown shape:.{0,200}?\(([a-z|]+)\)", http, re.S)
    if m:
        shapes = set(m.group(1).split("|"))
        eq("shape 取值个数", len(shapes), 7)
        rec("shape 取值清单", "PASS" if shapes == {
            "point", "line", "rect", "area", "outline", "circle", "path"} else "FAIL",
            f"实际: {sorted(shapes)}")
    else:
        rec("shape 取值", "SKIP", "没在源码里找到那条错误消息")

    # --- jar 条目数 ---
    if MOD_JAR.exists():
        jar_exe = JAVAC.parent / "jar.exe"
        if jar_exe.exists():
            t = subprocess.run([str(jar_exe), "tf", str(MOD_JAR)],
                               capture_output=True, text=True, errors="replace")
            items = [x for x in t.stdout.splitlines() if x.strip()]
            eq(f"jar 条目数（应为 {EXPECTED_JAR_ITEMS}）", len(items), EXPECTED_JAR_ITEMS)
            eq(f"jar 里的 class 数（应为 {EXPECTED_CLASSES}）",
               len([x for x in items if x.endswith(".class")]), EXPECTED_CLASSES)
        else:
            rec("jar 条目数", "SKIP", "找不到 jar.exe")
    else:
        rec("jar 条目数", "SKIP", "mod/ai-arena.jar 不存在（尚未打包）")

    # --- 文档里写死的 jar 条目数必须与实际一致 ---
    # AGENTS.md 与 DEVELOPING.md 都写着这个数，加了 Watch.java 后两处一起失真 ——
    # 「清单要双向维护」这条铁律，现在交给断言替人看管。
    for rel in ("AGENTS.md", "docs/DEVELOPING.md"):
        p = ROOT / rel
        if not p.exists():
            rec(f"{rel} 存在", "SKIP", "文件不存在")
            continue
        claims = re.findall(r"条目数\s*(?:固定|应)?\s*是\s*\**\s*(\d+)", p.read_text(encoding="utf-8"))
        if not claims:
            rec(f"{rel} 写了 jar 条目数", "SKIP", "没找到这样的句子（改措辞了？）")
            continue
        for c in claims:
            eq(f"{rel} 写死的 jar 条目数（{c}）", int(c), EXPECTED_JAR_ITEMS)

    # --- WS 频道：集合 / 实现 / 文档三处必须一致 ---
    # 2026-10-20 加 rates、stalls 时踩到的形状：加频道要动三处，而且
    # `hello` 里原本还写死过一份列表（已改为跟着 CHANNELS 走）。
    # 只加进 CHANNELS 不实现 channelJson，客户端会收到 `data: null` 且不知原因。
    ws_src = ROOT / "mod" / "src" / "aiarena" / "WsServer.java"
    if ws_src.exists():
        ws = ws_src.read_text(encoding="utf-8")
        m = re.search(
            r"CHANNELS\s*=\s*\n?\s*new LinkedHashSet<>\(\s*Arrays\.asList\((.*?)\)\s*\)",
            ws, re.S)
        if m:
            chans = set(re.findall(r'"([a-z]+)"', m.group(1)))
            rec("WS 频道集合", "PASS" if chans == EXPECTED_CHANNELS else "FAIL",
                f"实际: {sorted(chans)}")
            body = re.search(r"static String channelJson\(.*?\n    }\n", http, re.S)
            if body:
                cases = set(re.findall(r'case\s+"([a-z]+)"\s*->', body.group(0)))
                missing = sorted(chans - cases)
                rec("每个 WS 频道都有 channelJson 分支",
                    "PASS" if not missing else "FAIL",
                    f"缺: {missing}" if missing else "全有")
            else:
                rec("每个 WS 频道都有 channelJson 分支", "SKIP",
                    "没找到 channelJson 函数体")
            api_p = ROOT / "docs" / "API.md"
            if api_p.exists():
                api = api_p.read_text(encoding="utf-8")
                missing_doc = sorted(c for c in chans if f"| `{c}` |" not in api)
                rec("API.md 写全了 WS 频道", "PASS" if not missing_doc else "FAIL",
                    f"缺: {missing_doc}" if missing_doc else "全有")
        else:
            rec("WS 频道集合", "SKIP", "没找到 CHANNELS 定义（改写法了？）")
    else:
        rec("WS 频道集合", "SKIP", "WsServer.java 不存在")

    # --- 换图必须清空所有「跨局」静态存储（TODO §14.2 新增）---
    # 2026-11-12：`/referee/setup` 里漏了 `RateTracker.clear()`。实测换图后
    # `/rates` 的窗口整段落在**旧局**上（fromTick=28289..35484 而当前 tick 才
    # 4578），返回的是上一局的核心库存。同类的坑还埋着三处：`EventLog.clear()`、
    # `VisionTracker.clear()`、`Commander.clearMoveOrders()` 都是**定义了却从没
    # 被调用过**的死代码 —— 注释写着「换图时清空」，实际没人清。
    #
    # 这类缺陷没有任何运行时信号：不报错、不告警，只是安静地给出上一局的答案。
    # 所以判据做成结构性的：mod 里每个 `public static void clear*()` 都必须在
    # `handleSetup` 里被**带类名**调用一次。例外要写清理由 —— 否则「为什么这个
    # 不用清」下次又得靠人想一遍。
    NOT_PER_MATCH = {
        "clearObserver": "按玩家清（观战者退出），不是按局",
        "clearTeam": "按队伍清（单队情报），不是按局",
    }
    setup_at = http.find("private static void handleSetup(")
    if setup_at < 0:
        rec("换图清空跨局存储", "SKIP", "没找到 handleSetup")
    else:
        nxt = http.find("\n    private static ", setup_at + 10)
        setup_body = http[setup_at: nxt if nxt > 0 else len(http)]
        defined = []        # [(类名, 方法名)]
        for jf in sorted((ROOT / "mod" / "src" / "aiarena").glob("*.java")):
            for m in re.finditer(r"public static void (clear\w*)\s*\(",
                                 jf.read_text(encoding="utf-8")):
                defined.append((jf.stem, m.group(1)))
        missing = []
        for cls, meth in sorted(defined):
            if meth in NOT_PER_MATCH:
                continue
            if f"{cls}.{meth}(" not in setup_body:
                missing.append(f"{cls}.{meth}")
        # 先把规则证明成「能命中」再谈违规 0：定义里必须真的扫到了东西
        if len(defined) < 4:
            rec("换图清空跨局存储", "SKIP",
                f"只扫到 {sorted(defined)} —— 正则失配的话这条断言就是假绿")
        else:
            ok(f"换图清空全部跨局静态存储（扫到 {len(defined)} 个 clear*）",
               not missing,
               f"handleSetup 里没调用: {missing}")

    # --- 策略包能不能 import ---
    # `bots/strategy/*.py` 是「LLM 局内改 bot」的入口：改坏一个缩进，bot 起不来，
    # 而症状是 `bots.run` 抛 ModuleNotFoundError/IndentationError —— 看起来像
    # 运行时坏了。这里在**不起游戏**的前提下把它们各自 import 一遍。
    strat_dir = ROOT / "bots" / "strategy"
    if strat_dir.is_dir():
        mods = sorted(p.stem for p in strat_dir.glob("*.py")
                      if p.stem not in ("__init__", "base"))
        bad = []
        for m in mods:
            r = subprocess.run([sys.executable, "-X", "utf8", "-c",
                                f"import bots.strategy.{m}"],
                               cwd=str(ROOT), capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if r.returncode != 0:
                last = (r.stderr or "").strip().splitlines()
                bad.append(f"{m}: {last[-1] if last else '?'}")
        if not mods:
            rec("bots/strategy 能 import", "SKIP", "一个策略都没有（目录空了？）")
        else:
            ok(f"bots/strategy 能 import（{len(mods)} 个）", not bad,
               " | ".join(bad))

    # --- 成对评估工具必须钉种子 ---
    # `drive/arena-eval.py` 的全部意义建立在「同种子可比」上。`/referee/setup`
    # 不带 `seed=` 的话，官方 PvP 图每次重铺矿与墙，评估就退化成「跑 N 个不同局面
    # 取平均」。这条断言防的就是有人把它改回去。
    ev = ROOT / "drive" / "arena-eval.py"
    if not ev.exists():
        rec("arena-eval 钉住种子", "SKIP", "drive/arena-eval.py 不存在")
    else:
        txt = ev.read_text(encoding="utf-8")
        m = re.search(r'setup\?map=\{[^}]*\}(?:&seed=\{?[A-Za-z_]+)?', txt)
        ok("arena-eval 的 setup 调用带 seed=", bool(m and "seed=" in m.group(0)),
           f"实际: {m.group(0) if m else '找不到 setup 调用'}")

    # --- 改世界的 action 必须是 POST ---
    # 2026-11-19：这一层原本**完全不看 HTTP 方法** —— `GET /v1/alpha/place?...`
    # 一样建方块、`GET /v1/referee/setup?map=...` 一样换图。踩到的第一个症状是
    # `GET /v1/referee/host` 顺手打开游戏端口并清空 Groups.player。
    # 现在 route() 里有一道闸门 + 一张 MUTATING_ACTIONS 表，这三条断言盯着它别退化。
    m = re.search(r"MUTATING_ACTIONS\s*=\s*\n?\s*java\.util\.Set\.of\((.*?)\);", http, re.S)
    if not m:
        rec("改世界的 action 必须是 POST", "SKIP", "没找到 MUTATING_ACTIONS（改写法了？）")
    else:
        acts = set(re.findall(r'"(\w+)"', m.group(1)))
        required = {"place", "break", "batch", "config", "command", "control",
                    "setup", "start", "chat", "fog"}
        ok(f"MUTATING_ACTIONS 覆盖关键写操作（{len(required)} 个）",
           required <= acts, f"缺: {sorted(required - acts)}")
        # 只读的、以及自己按方法分流的，不许进这张表 —— 进了就等于关掉自己
        forbidden = {"state", "map", "buildings", "units", "host", "observe", "ping"}
        ok("MUTATING_ACTIONS 不含只读/自分流 action",
           not (forbidden & acts), f"不该有: {sorted(forbidden & acts)}")
        ok("route() 里真的拦了（1405 + 方法判定）",
           "getRequestMethod" in http and "1405" in http,
           "缺 getRequestMethod 或 1405，闸门可能被删了")

    # --- 死参数扫描（TODO §十一）：读进来但从未使用的请求参数 ---
    # 这类参数不报错、不告警、返回值也正常，只在语义上骗人 —— 只能靠扫。
    dp = ROOT / "drive" / "check-dead-params.py"
    if not dp.exists():
        rec("死参数扫描", "SKIP", "drive/check-dead-params.py 不存在")
    else:
        # 子进程必须显式带 -X utf8：父进程的 reconfigure 不会传下去，
        # 而它自己的 print("… ✓") 在 GBK 控制台下会抛 UnicodeEncodeError，
        # 退出码 1 → 这里判 FAIL。实测过：子进程单独跑报「死参数：0」，
        # 被父进程调起来就报 FAIL —— 假红，不是真缺陷。
        r = subprocess.run([sys.executable, "-X", "utf8", str(dp)],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        passed = r.returncode == 0
        detail = "" if passed else " | ".join(
            (r.stdout or r.stderr).strip().splitlines()[-3:])
        rec("死参数扫描（读进来但没用到的参数）", "PASS" if passed else "FAIL", detail)

    # --- API 1.5 回归断言（B1/B2/B3/B5/B6/C1/control/msch/Recorder）---
    def _slice_method(src: str, sig: str) -> str:
        i = src.find(sig)
        if i < 0:
            return ""
        j = src.find("\n    private static ", i + len(sig))
        k = src.find("\n    public static ", i + len(sig))
        ends = [x for x in (j, k) if x > 0]
        return src[i:min(ends)] if ends else src[i:]

    # B1: /map 暴露 solid / passable（且迷雾已探索格仅暴露静态地形）
    map_body = _slice_method(http, "private static void handleMap(")
    ok("B1: /map 返回 solid 与 passable",
       '.put("solid",' in map_body and '.put("passable",' in map_body
       and "isStatic()" in map_body,
       "handleMap 缺少 solid/passable 或静态地形判定")

    # B2: 规范字段 teamId / teamName / viewTeamId
    b2_missing = []
    for meth in ("handleState", "handleUnits", "handleBuildings", "handleStalls", "handleQueue"):
        body = _slice_method(http, f"private static void {meth}(")
        if '.put("teamId",' not in body or '.put("teamName",' not in body:
            b2_missing.append(meth)
    ok("B2: 读端点统一提供 teamId / teamName", not b2_missing,
       f"缺少规范字段: {b2_missing}")

    # B3: /batch 单一真源 + 无静默 default -> configure
    batch_body = _slice_method(http, "private static void handleBatch(")
    ok("B3: /batch 使用 batchMinArgs 且显式 case \"c\" 拒绝未知 op",
       "batchMinArgs(" in batch_body and 'case "c" ->' in batch_body
       and "unknown batch op" in batch_body,
       "handleBatch 缺少 batchMinArgs 或显式 case \"c\" / default 拒绝")

    # B5: handleMap / handleEvents / handleStream 不重复 Params.of(ex)
    dup_params = []
    for meth in ("handleMap", "handleEvents", "handleStream"):
        body = _slice_method(http, f"private static void {meth}(")
        if body.count("Params.of(ex)") > 1:
            dup_params.append(meth)
    ok("B5: handleMap/Events/Stream 无重复 Params.of(ex)", not dup_params,
       f"重复解析: {dup_params}")

    # B6: 观战者 viewTeamOf 以 pl.spectator / pl.team() 为真源，setup 同步观战者
    aiarena_src = (ROOT / "mod" / "src" / "aiarena" / "AIArena.java").read_text(encoding="utf-8")
    vt_body = _slice_method(aiarena_src, "public static int viewTeamOf(")
    ok("B6: viewTeamOf 以 pl.team() 为真源且 setup 同步观战者",
       "pl.spectator" in vt_body and "Team.derelict" in vt_body
       and "syncObserverView(" in http,
       "viewTeamOf 未校验 pl.spectator/Team.derelict 或 handleSetup 未调用 syncObserverView")

    # C1: WsServer hz >= 60 按 tick 对齐推送
    ws_src = (ROOT / "mod" / "src" / "aiarena" / "WsServer.java").read_text(encoding="utf-8")
    ok("C1: WsServer hz>=60 走 tick 对齐推送",
       "c.hz >= 60" in ws_src and "lastPushTick" in ws_src and "System.nanoTime()" in ws_src,
       "WsServer.tick 缺少 tick 对齐或 nanoTime 相位保持逻辑")

    # §17.12: /control 跨帧接管表与持续开火状态在 clearMoveOrders 一并清空
    cmd_src = (ROOT / "mod" / "src" / "aiarena" / "Commander.java").read_text(encoding="utf-8")
    clr_body = _slice_method(cmd_src, "public static void clearMoveOrders(")
    ok("§17.12: /control 接管表与开火状态持久化且换图清空",
       "controlledUnitOf(" in cmd_src
       and "controlledUnits.clear()" in clr_body
       and "fireOrders.clear()" in clr_body,
       "Commander 缺少 controlledUnitOf 或 clearMoveOrders 未清空 controlledUnits/fireOrders")

    # §2.2: /blueprint 支持 .msch 二进制读取
    bp_body = _slice_method(http, "private static void handleBlueprint(")
    ok("§2.2: /blueprint 支持 .msch 二进制蓝图导入",
       "Schematics.readBase64(" in bp_body and '"msch/1"' in bp_body,
       "handleBlueprint 缺少 Schematics.readBase64 或 msch/1 格式标识")

    # §2.1: Recorder 增量哈希与 builds[].items 序列化
    rec_src = (ROOT / "mod" / "src" / "aiarena" / "Recorder.java").read_text(encoding="utf-8")
    ok("§2.1: Recorder 录制 builds[].items 并按状态哈希增量输出",
       "buildStateHash(" in rec_src and '.putRaw("items",' in rec_src,
       "Recorder 缺少 buildStateHash 或 items 序列化")

    # P0#2: WsServer 有界线程池分发 + HttpApi.isMutatingAction 精确方法路由
    ok("P0#2: WsServer 使用有界线程池且按 HttpApi.isMutatingAction 选 GET/POST",
       "ThreadPoolExecutor(" in ws_src
       and "HttpApi.isMutatingAction(" in ws_src
       and "cmdPool.shutdownNow()" in ws_src
       and "static boolean isMutatingAction(" in http,
       "WsServer 未改为有界线程池或未复用 HttpApi.isMutatingAction")

    # P0#1: bots/run.py 回执回流 on_ack 与 MapFetcher 动态补图
    run_src = (ROOT / "bots" / "run.py").read_text(encoding="utf-8")
    ok("P0#1: bots/run.py 支持 on_ack 回执回流与 MapFetcher 动态补图",
       "world.push_ack(" in run_src and "on_ack(" in run_src and "class MapFetcher" in run_src,
       "bots/run.py 缺少 push_ack / on_ack / MapFetcher")

    # P1#4: arena-eval 支持 --mode pvp 与 Elo 排行榜
    eval_src = (ROOT / "drive" / "arena-eval.py").read_text(encoding="utf-8")
    ok("P1#4: arena-eval 支持 --mode pvp 换边对抗与 Elo 排行",
       "def one_pvp_run(" in eval_src and "def compute_elo(" in eval_src and '"pvp"' in eval_src,
       "arena-eval.py 缺少 PvP 模式或 Elo 计算")

    # Arena 平台增强：Audit 覆盖 blueprint/resign、竞赛隔离锁 bridgePublic、/resign 端点
    audit_src = (ROOT / "mod" / "src" / "aiarena" / "Audit.java").read_text(encoding="utf-8")
    arena_src = (ROOT / "mod" / "src" / "aiarena" / "AIArena.java").read_text(encoding="utf-8")
    ok("Arena#1: Audit.MUTATING 覆盖 blueprint 与 resign",
       '"blueprint"' in audit_src and '"resign"' in audit_src,
       "Audit.MUTATING 遗漏 blueprint 或 resign")
    ok("Arena#2: ARENA_TOURNAMENT_MODE 锁定 /v1/bridge/<agent> 为仅裁判可访问",
       "ARENA_TOURNAMENT_MODE" in arena_src
       and "AIArena.bridgePublic" in http
       and "bridgePublic" in arena_src,
       "缺少竞赛隔离模式 bridgePublic 开关或 HttpApi 鉴权拦截")
    ok("Arena#3: 支持 POST /v1/<agent>/resign 主动认输",
       bool(re.search(r'case\s+"resign"\s*->\s*handleResign\(', http))
       and "private static void handleResign(" in http
       and '"resign"' in http,
       "HttpApi 缺少 /resign 路由或 handleResign 实现")
    ok("Arena#4: 策略 AST 沙箱、选手 Manifest、对称性检验与联赛调度齐全",
       (ROOT / "bots" / "sandbox.py").exists()
       and (ROOT / "bots" / "manifest.py").exists()
       and (ROOT / "arena-maps.json").exists()
       and (ROOT / "drive" / "map-symmetry.py").exists()
       and (ROOT / "drive" / "arena-league.py").exists(),
       "缺少 sandbox / manifest / arena-maps / map-symmetry / arena-league 文件")


def main() -> int:
    ap = argparse.ArgumentParser(description="离线断言套件")
    ap.add_argument("--src", action="store_true", help="只跑源码/文档一致性断言")
    ap.add_argument("--quiet", action="store_true", help="只打印结论")
    args = ap.parse_args()

    if not args.src:
        java_checks()
    source_checks()

    npass = sum(1 for _, s, _ in results if s == "PASS")
    nfail = sum(1 for _, s, _ in results if s == "FAIL")
    nskip = sum(1 for _, s, _ in results if s == "SKIP")

    if not args.quiet:
        for name, status, detail in results:
            if status == "PASS":
                print(f"  ✓ {name}")
            elif status == "SKIP":
                print(f"  – {name}  [{detail}]")
            else:
                print(f"  ✗ {name}  {detail}")
        print()

    print(f"离线断言：{len(results)} 项 —— PASS {npass} / FAIL {nfail} / SKIP {nskip}")
    if nfail:
        print("（全部都不需要起游戏；FAIL 请看上面的明细）")
    return 1 if nfail else 0


if __name__ == "__main__":
    sys.exit(main())
