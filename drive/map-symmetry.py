#!/usr/bin/env python3
"""地图对称性与开局资源公平性检验器。

支持两种数据源：
1. 离线录像文件（`--file replay/samples/demo-match.jsonl`）
2. 在线服务器观察者接口（`--live`，经 `/v1/observer/mapdata` + `/v1/observer/buildings?view=all`）

检验内容：
- **地形/墙体点对称度**（`(x, y)` ↔ `(w - 1 - x, h - 1 - y)` 与左右镜像 `(w - 1 - x, y)` 取最佳对称轴）；
- **核心位置对称误差**（两队核心距对称映射点的曼哈顿距离）；
- **开局矿脉公平度**（在各队核心半径 R 内统计 copper / lead / coal / sand 矿格数与平均距离，计算两队差异）。

输出 0–100 综合公平分（`symmetryScore`）与可读中文报告，可选 `--json` 输出结构化结果。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def decode_rle(rle: list | None, expected: int) -> list:
    if not rle:
        return [None] * expected
    out = []
    i = 0
    n = len(rle)
    while i < n:
        val = rle[i]
        cnt = rle[i + 1] if i + 1 < n and isinstance(rle[i + 1], int) else 1
        out.extend([val] * cnt)
        i += 2
    if len(out) < expected:
        out.extend([None] * (expected - len(out)))
    return out[:expected]


def _wall_solid(v) -> bool:
    return bool(v) and v != "air"


def _ore_kind(v) -> str | None:
    if not v or v == "air":
        return None
    s = str(v)
    if s.startswith("ore-"):
        return s[4:]
    return s


def analyze_symmetry(
    w: int,
    h: int,
    floors: list,
    ores: list,
    walls: list,
    cores: list[dict],
    radius: int = 18,
    map_name: str = "",
) -> dict:
    total = w * h
    if total <= 0:
        raise ValueError("无效地图尺寸")

    def _axis_scores(mirror_fn):
        wall_same = 0
        ore_same = 0
        ore_cells = 0
        floor_same = 0
        for y in range(h):
            row = y * w
            for x in range(w):
                mx, my = mirror_fn(x, y)
                i1 = row + x
                i2 = my * w + mx
                if _wall_solid(walls[i1]) == _wall_solid(walls[i2]):
                    wall_same += 1
                if floors[i1] == floors[i2]:
                    floor_same += 1
                o1, o2 = _ore_kind(ores[i1]), _ore_kind(ores[i2])
                if o1 or o2:
                    ore_cells += 1
                    if o1 == o2:
                        ore_same += 1
        wall_pct = wall_same / total * 100.0
        floor_pct = floor_same / total * 100.0
        ore_pct = (ore_same / ore_cells * 100.0) if ore_cells else 100.0
        return {
            "wallPct": round(wall_pct, 2),
            "floorPct": round(floor_pct, 2),
            "orePct": round(ore_pct, 2),
            "combined": round(wall_pct * 0.55 + ore_pct * 0.30 + floor_pct * 0.15, 2),
        }

    axes = {
        "point_180": _axis_scores(lambda x, y: (w - 1 - x, h - 1 - y)),
        "mirror_x": _axis_scores(lambda x, y: (w - 1 - x, y)),
        "mirror_y": _axis_scores(lambda x, y: (x, h - 1 - y)),
    }
    best_axis = max(axes, key=lambda k: axes[k]["combined"])
    best = axes[best_axis]

    mirror_map = {
        "point_180": lambda x, y: (w - 1 - x, h - 1 - y),
        "mirror_x": lambda x, y: (w - 1 - x, y),
        "mirror_y": lambda x, y: (x, h - 1 - y),
    }[best_axis]

    core_report = {"teams": [], "coreOffsetTiles": None, "oreParity": {}, "oreParityScore": 100.0}
    by_team: dict[int, dict] = {}
    for c in cores:
        t = int(c.get("team") or 0)
        if t > 0 and t not in by_team:
            by_team[t] = {"team": t, "x": int(c["x"]), "y": int(c["y"])}

    team_ids = sorted(by_team.keys())
    if len(team_ids) >= 2:
        c1, c2 = by_team[team_ids[0]], by_team[team_ids[1]]
        mx, my = mirror_map(c1["x"], c1["y"])
        offset = abs(mx - c2["x"]) + abs(my - c2["y"])
        core_report["coreOffsetTiles"] = offset
        core_report["teams"] = [c1, c2]

        ore_keys = ("copper", "lead", "coal", "sand")
        per_team = {}
        for c in (c1, c2):
            counts = {k: 0 for k in ore_keys}
            dists = {k: [] for k in ore_keys}
            for y in range(max(0, c["y"] - radius), min(h, c["y"] + radius + 1)):
                for x in range(max(0, c["x"] - radius), min(w, c["x"] + radius + 1)):
                    d = math.hypot(x - c["x"], y - c["y"])
                    if d > radius:
                        continue
                    ok = _ore_kind(ores[y * w + x])
                    if ok in counts:
                        counts[ok] += 1
                        dists[ok].append(d)
            per_team[c["team"]] = {
                k: {
                    "tiles": counts[k],
                    "meanDist": round(sum(dists[k]) / len(dists[k]), 2) if dists[k] else None,
                }
                for k in ore_keys
            }

        parities = []
        for k in ore_keys:
            t1_n = per_team[c1["team"]][k]["tiles"]
            t2_n = per_team[c2["team"]][k]["tiles"]
            mx_n = max(t1_n, t2_n)
            ratio = 1.0 if mx_n == 0 else (min(t1_n, t2_n) / mx_n)
            if mx_n > 0:
                parities.append(ratio)
            core_report["oreParity"][k] = {
                f"team{c1['team']}": per_team[c1["team"]][k],
                f"team{c2['team']}": per_team[c2["team"]][k],
                "parityPct": round(ratio * 100.0, 1),
            }
        core_report["oreParityScore"] = round((sum(parities) / len(parities) * 100.0) if parities else 100.0, 2)

    core_penalty = 0.0
    if core_report["coreOffsetTiles"] is not None:
        core_penalty = min(15.0, core_report["coreOffsetTiles"] * 1.5)
    overall = round(max(0.0, min(100.0, best["combined"] * 0.65 + core_report["oreParityScore"] * 0.35 - core_penalty)), 2)

    return {
        "map": map_name,
        "w": w,
        "h": h,
        "bestAxis": best_axis,
        "axes": axes,
        "wallSymmetryPct": best["wallPct"],
        "oreSymmetryPct": best["orePct"],
        "floorSymmetryPct": best["floorPct"],
        "oreParityScore": core_report["oreParityScore"],
        "coreOffsetTiles": core_report["coreOffsetTiles"],
        "cores": core_report["teams"],
        "oreParity": core_report["oreParity"],
        "symmetryScore": overall,
        "fair": overall >= 85.0,
    }


def analyze_recording(path: Path, radius: int = 18) -> dict:
    meta = None
    cores = []
    with path.open(encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            ev = json.loads(line)
            if ev.get("t") == "meta":
                meta = ev
            elif ev.get("t") == "snap" and not cores:
                for b in ev.get("builds") or []:
                    if str(b.get("block", "")).startswith("core"):
                        cores.append(b)
                if cores:
                    break
    if not meta or not meta.get("mapData"):
        raise ValueError(f"录像 {path} 缺少 meta.mapData 字段")
    md = meta["mapData"]
    w, h = int(md["w"]), int(md["h"])
    n = w * h
    return analyze_symmetry(
        w=w,
        h=h,
        floors=decode_rle(md.get("floors"), n),
        ores=decode_rle(md.get("ores"), n),
        walls=decode_rle(md.get("walls"), n),
        cores=cores,
        radius=radius,
        map_name=str(meta.get("map") or path.stem),
    )


def analyze_live(http_url: str, token: str, agent: str = "observer", radius: int = 18) -> dict:
    def _get(p: str):
        req = urllib.request.Request(http_url.rstrip("/") + p)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    md = _get(f"/v1/{agent}/mapdata")["data"]
    bd = _get(f"/v1/{agent}/buildings?view=all")["data"]["buildings"]
    cores = [b for b in bd if str(b.get("block", "")).startswith("core")]
    w, h = int(md["w"]), int(md["h"])
    n = w * h
    return analyze_symmetry(
        w=w,
        h=h,
        floors=decode_rle(md.get("floors"), n),
        ores=decode_rle(md.get("ores"), n),
        walls=decode_rle(md.get("walls"), n),
        cores=cores,
        radius=radius,
        map_name=str(md.get("map") or "live"),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 竞技场地图对称性与矿脉公平性检验")
    ap.add_argument("--file", default=None, help="离线录像 .jsonl 文件路径")
    ap.add_argument("--live", action="store_true", help="从正在运行的服务器读取 mapdata 检验")
    ap.add_argument("--http", default="http://127.0.0.1:7199")
    ap.add_argument("--token", default="")
    ap.add_argument("--agent", default="observer")
    ap.add_argument("--radius", type=int, default=18, help="核心周围统计矿脉公平度的半径（格）")
    ap.add_argument("--min-score", type=float, default=85.0, help="最低公平分阈值（低于则退出码 1）")
    ap.add_argument("--json", action="store_true", help="输出纯 JSON")
    args = ap.parse_args()

    if args.file:
        res = analyze_recording(Path(args.file), radius=args.radius)
    elif args.live:
        res = analyze_live(args.http, args.token, agent=args.agent, radius=args.radius)
    else:
        ap.error("请指定 --file <录像.jsonl> 或 --live")
        return 2

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"地图：{res['map']} ({res['w']}×{res['h']})")
        print(f"最佳对称轴：{res['bestAxis']}  综合公平分：{res['symmetryScore']:.2f} / 100 "
              f"({'PASS' if res['symmetryScore'] >= args.min_score else 'FAIL'})")
        print(f"  墙体对称：{res['wallSymmetryPct']:.1f}%  矿脉对称：{res['oreSymmetryPct']:.1f}%  "
              f"地表对称：{res['floorSymmetryPct']:.1f}%  开局矿量均衡：{res['oreParityScore']:.1f}%")
        if res["coreOffsetTiles"] is not None:
            print(f"  双核对称偏差：{res['coreOffsetTiles']} 格")
        for ore, info in res["oreParity"].items():
            t_keys = [k for k in info if k.startswith("team")]
            if len(t_keys) == 2:
                a, b = info[t_keys[0]], info[t_keys[1]]
                if a["tiles"] or b["tiles"]:
                    print(f"  矿脉 {ore:7s}：{t_keys[0]}={a['tiles']}格(均距{a['meanDist']})  "
                          f"{t_keys[1]}={b['tiles']}格(均距{b['meanDist']})  均衡={info['parityPct']}%")

    return 0 if res["symmetryScore"] >= args.min_score else 1


if __name__ == "__main__":
    sys.exit(main())
