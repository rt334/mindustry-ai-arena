#!/usr/bin/env python3
"""参赛策略静态沙箱审查与运行时决策超时/性能画像。

竞技场公平底线：
1. 参赛策略（`bots/strategy/*.py`）只允许读 `world` 快照与 `mem`，
   不允许读本地文件（`docs/ENGINE-NOTES.md`、`admin-token.txt`）、
   不允许直连网络或启动子进程、不允许利用反射逃逸。
2. 决策函数 `decide(world, mem)` 必须在时限内返回，防止死循环或
   `sleep()` 拖垮对局节拍；同时统计 P50/P95/Max 耗时用于结算画像。
"""
from __future__ import annotations

import ast
from pathlib import Path

FORBIDDEN_MODULES = frozenset({
    "os", "sys", "subprocess", "socket", "urllib", "http", "requests",
    "httpx", "aiohttp", "pathlib", "shutil", "ctypes", "importlib",
    "multiprocessing", "threading", "concurrent", "pickle", "marshal",
    "inspect", "builtins", "io", "tempfile", "glob", "fcntl", "signal",
    "pty", "resource", "webbrowser", "ftplib", "smtplib", "ssl", "asyncio",
})

FORBIDDEN_CALLS = frozenset({
    "open", "eval", "exec", "compile", "__import__", "breakpoint",
    "input", "globals", "locals", "vars", "getattr", "setattr", "delattr",
})

FORBIDDEN_ATTRS = frozenset({
    "__subclasses__", "__globals__", "__builtins__", "__import__",
    "__loader__", "__spec__", "__code__", "__closure__", "__mro__",
    "__bases__", "__base__", "__class__",
})


def audit_strategy_source(source: str, filename: str = "<strategy>") -> list[str]:
    """对策略源码做 AST 静态合规审查。返回违规列表（空列表 = 通过）。"""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as e:
        return [f"语法错误 line {e.lineno}: {e.msg}"]

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in FORBIDDEN_MODULES:
                    violations.append(f"line {node.lineno}: 禁止导入模块 '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            # 允许相对导入本包内的 actions / base 等，禁止导入外部敏感模块
            if node.level == 0 and node.module:
                root_mod = node.module.split(".")[0]
                if root_mod in FORBIDDEN_MODULES:
                    violations.append(f"line {node.lineno}: 禁止从敏感模块导入 '{node.module}'")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                violations.append(f"line {node.lineno}: 禁止调用内置函数 '{node.func.id}()'")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                violations.append(f"line {node.lineno}: 禁止访问反射属性 '.{node.attr}'")
        elif isinstance(node, ast.Name):
            if node.id in ("__builtins__", "__import__"):
                violations.append(f"line {node.lineno}: 禁止引用 '{node.id}'")
    return violations


def audit_strategy_file(path: Path | str) -> list[str]:
    p = Path(path)
    if not p.exists():
        return [f"策略文件不存在: {p}"]
    return audit_strategy_source(p.read_text(encoding="utf-8-sig"), str(p))


class LatencyTracker:
    """记录每拍 `decide()` 的耗时分布与连续超时熔断计数。"""

    def __init__(self, limit_ms: float = 200.0, max_strikes: int = 10, cap: int = 512):
        self.limit_ms = max(10.0, float(limit_ms))
        self.max_strikes = max(1, int(max_strikes))
        self.cap = cap
        self.samples: list[float] = []
        self.total_over = 0
        self.consecutive_over = 0
        self.max_seen = 0.0

    def record(self, ms: float) -> bool:
        """记录单拍耗时（毫秒）。若本次触发熔断返回 True。"""
        v = max(0.0, float(ms))
        self.samples.append(v)
        if len(self.samples) > self.cap:
            del self.samples[:-self.cap]
        if v > self.max_seen:
            self.max_seen = v
        if v > self.limit_ms:
            self.total_over += 1
            self.consecutive_over += 1
        else:
            self.consecutive_over = 0
        return self.consecutive_over >= self.max_strikes

    def percentile(self, q: float) -> float:
        if not self.samples:
            return 0.0
        s = sorted(self.samples)
        idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
        return round(s[idx], 2)

    def summary(self) -> dict:
        return {
            "decide_p50_ms": self.percentile(0.50),
            "decide_p95_ms": self.percentile(0.95),
            "decide_max_ms": round(self.max_seen, 2),
            "timeout_over_count": self.total_over,
        }
