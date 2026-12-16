"""参赛 AI 选手清单（Contender Manifest）加载、校验与跨语言隔离启动协议。

每个参赛选手在 `bots/contenders/<id>.json` 注册一份声明文件：

1. 内置 Python 策略（`kind == "strategy"`）：
   ```json
   {
     "id": "pvp_rush",
     "name": "PvP 快攻手",
     "author": "arena-builtin",
     "kind": "strategy",
     "model": "rule-based/v1",
     "entry": "pvp_rush",
     "sandbox": true,
     "decideTimeoutMs": 200
   }
   ```
   由 `python -m bots.run --sandbox` 托管运行，并在启动前经 `bots.sandbox` 静态审计。

2. 任意外部语言 / LLM Agent（`kind == "command"`）：
   ```json
   {
     "id": "my-rust-bot",
     "name": "Rust Tactician",
     "author": "alice",
     "kind": "command",
     "model": "custom-rust",
     "command": ["./target/release/my-bot", "--fast"],
     "workdir": "."
   }
   ```
   调度器通过环境变量注入连接凭据与对局约束：
   `ARENA_AGENT`, `ARENA_TOKEN`, `ARENA_HOST`, `ARENA_HTTP_PORT`,
   `ARENA_WS_PORT`, `ARENA_SECONDS`, `ARENA_TRACE`（不注入 `ARENA_ADMIN_TOKEN`）。
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from bots.sandbox import audit_strategy_file

ROOT = Path(__file__).resolve().parent.parent
CONTENDERS_DIR = ROOT / "bots" / "contenders"
STRATEGY_DIR = ROOT / "bots" / "strategy"

_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_SENSITIVE_ENV_PREFIXES = ("ARENA_ADMIN", "AWS_", "GCP_", "GOOGLE_", "OPENAI_", "ANTHROPIC_", "GITHUB_")


class ManifestError(ValueError):
    """选手清单格式或安全校验失败。"""


@dataclass
class ContenderManifest:
    id: str
    name: str
    author: str
    kind: str  # "strategy" | "command"
    model: str = "rule-based"
    entry: str = ""
    command: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    workdir: str = "."
    sandbox: bool = True
    decide_timeout_ms: float = 200.0
    description: str = ""
    tags: list[str] = field(default_factory=list)
    source_path: str = ""

    def to_public_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "author": self.author,
            "kind": self.kind,
            "model": self.model,
            "entry": self.entry if self.kind == "strategy" else "",
            "sandbox": self.sandbox,
            "decideTimeoutMs": self.decide_timeout_ms,
            "description": self.description,
            "tags": list(self.tags),
        }


def parse_manifest(data: dict, source_path: str = "") -> ContenderManifest:
    if not isinstance(data, dict):
        raise ManifestError(f"{source_path or '<manifest>'}: 顶层必须是 JSON 对象")
    cid = str(data.get("id") or "").strip()
    if not _ID_RE.match(cid):
        raise ManifestError(f"{source_path}: 非法选手 id {cid!r}（仅允许字母/数字/_/-）")
    kind = str(data.get("kind") or "strategy").strip()
    if kind not in ("strategy", "command"):
        raise ManifestError(f"{cid}: kind 必须是 'strategy' 或 'command'，收到 {kind!r}")
    name = str(data.get("name") or cid).strip()
    author = str(data.get("author") or "unknown").strip()
    model = str(data.get("model") or "rule-based").strip()
    entry = str(data.get("entry") or (cid if kind == "strategy" else "")).strip()
    command = list(data.get("command") or [])
    args = [str(x) for x in (data.get("args") or [])]
    workdir = str(data.get("workdir") or ".").strip()
    sandbox = bool(data.get("sandbox", True))
    timeout_ms = float(data.get("decideTimeoutMs", 200.0))
    if timeout_ms < 0:
        raise ManifestError(f"{cid}: decideTimeoutMs 不能为负")
    if kind == "strategy":
        if not entry or not _ID_RE.match(entry):
            raise ManifestError(f"{cid}: strategy 类型的 entry 非法: {entry!r}")
    else:
        if not command or not all(isinstance(x, str) and x for x in command):
            raise ManifestError(f"{cid}: command 类型必须提供非空字符串数组 command")

    return ContenderManifest(
        id=cid,
        name=name,
        author=author,
        kind=kind,
        model=model,
        entry=entry,
        command=command,
        args=args,
        workdir=workdir,
        sandbox=sandbox,
        decide_timeout_ms=timeout_ms,
        description=str(data.get("description") or "").strip(),
        tags=[str(t) for t in (data.get("tags") or [])],
        source_path=source_path,
    )


def load_manifest(path: Path) -> ContenderManifest:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise ManifestError(f"无法读取清单 {path}: {e}") from e
    return parse_manifest(data, source_path=str(path))


def discover_manifests(directory: Path = CONTENDERS_DIR) -> dict[str, ContenderManifest]:
    """扫描 `bots/contenders/*.json`，按 id 返回清单字典。"""
    found: dict[str, ContenderManifest] = {}
    if not directory.exists():
        return found
    for p in sorted(directory.glob("*.json")):
        m = load_manifest(p)
        if m.id in found:
            raise ManifestError(f"重复的选手 id: {m.id}（{p}）")
        found[m.id] = m
    return found


def resolve_contender(spec: str, directory: Path = CONTENDERS_DIR) -> ContenderManifest:
    """按顺序查找：清单 id → 清单文件路径 → 内置策略名（或 `null` 对照组）。"""
    spec = spec.strip()
    p = Path(spec)
    if p.suffix == ".json" and p.exists():
        return load_manifest(p)
    manifests = discover_manifests(directory)
    if spec in manifests:
        return manifests[spec]
    if spec == "null":
        return ContenderManifest(
            id="null",
            name="Null Baseline (Dry-Run)",
            author="arena-builtin",
            kind="strategy",
            model="baseline",
            entry="miner",
            args=["--dry-run"],
            sandbox=True,
            description="对照组：执行 miner 决策但不发写命令",
            tags=["baseline"],
        )
    strat_path = STRATEGY_DIR / f"{spec}.py"
    if strat_path.exists():
        return ContenderManifest(
            id=spec,
            name=spec,
            author="arena-builtin",
            kind="strategy",
            model="rule-based",
            entry=spec,
            sandbox=True,
            description=f"内置策略 bots.strategy.{spec}",
        )
    raise ManifestError(f"找不到选手清单或内置策略: {spec!r}")


def validate_manifest(m: ContenderManifest) -> list[str]:
    """校验清单可执行性与沙箱合规性；返回错误列表（空列表表示通过）。"""
    errs: list[str] = []
    if m.kind == "strategy":
        strat_file = STRATEGY_DIR / f"{m.entry}.py"
        if not strat_file.exists():
            errs.append(f"找不到策略文件: {strat_file}")
            return errs
        if m.sandbox:
            errs.extend(audit_strategy_file(strat_file))
    else:
        wd = (ROOT / m.workdir).resolve()
        if not wd.exists():
            errs.append(f"workdir 不存在: {wd}")
    return errs


def build_launch_spec(
    m: ContenderManifest,
    *,
    agent: str,
    token: str,
    seconds: float,
    trace_path: Path,
    host: str = "127.0.0.1",
    http_port: int = 7199,
    ws_port: int = 7200,
    enforce_sandbox: bool = True,
) -> tuple[list[str], dict[str, str], Path]:
    """构造子进程启动参数 `(cmd, env, cwd)`，并剥离裁判与宿主敏感环境变量。"""
    if enforce_sandbox and m.kind == "strategy":
        errs = validate_manifest(m)
        if errs:
            raise ManifestError(f"选手 {m.id} 沙箱校验失败: {'; '.join(errs)}")

    # 剥离裁判 token 与宿主云/模型凭据，避免参赛进程越权读取
    env = {
        k: v for k, v in os.environ.items()
        if not any(k.upper().startswith(pref) for pref in _SENSITIVE_ENV_PREFIXES)
    }
    env.update({
        "ARENA_AGENT": agent,
        "ARENA_TOKEN": token,
        "ARENA_HOST": host,
        "ARENA_HTTP_PORT": str(http_port),
        "ARENA_WS_PORT": str(ws_port),
        "ARENA_SECONDS": str(seconds),
        "ARENA_TRACE": str(trace_path),
        "ARENA_CONTENDER_ID": m.id,
        "PYTHONIOENCODING": "utf-8",
    })

    if m.kind == "strategy":
        cmd = [
            sys.executable, "-X", "utf8", "-m", "bots.run",
            "--agent", agent,
            "--strategy", m.entry,
            "--host", host,
            "--port", str(http_port),
            "--ws-port", str(ws_port),
            "--seconds", str(seconds),
            "--trace", str(trace_path),
            "--decide-timeout-ms", str(m.decide_timeout_ms),
            "--quiet",
        ]
        if enforce_sandbox or m.sandbox:
            cmd.append("--sandbox")
        cmd.extend(m.args)
        cwd = ROOT
    else:
        cmd = list(m.command) + list(m.args)
        cwd = (ROOT / m.workdir).resolve()

    return cmd, env, cwd
