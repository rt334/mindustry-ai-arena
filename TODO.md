# TODO — `surge_macro` & Arena Follow-ups

## 已完成（本次提交包含）
- [x] `server.js`：Windows 下自动使用 `python`（而非 `python3`）并移除 `/api/match/run` 中不兼容的 `--json` 参数。
- [x] `replay/index.html`：补充宏观科技方块渲染与提示（`laser-drill`、`surge-smelter`、`titanium-conveyor`、`unloader` 的 `BLOCK_SIZE_HINT`、`drawBlockIcon`、`POWER_NEED` 与回放/实时悬停信息）。
- [x] `bots/strategy/surge_macro.py`：
  - 修复 `actions.command` 参数顺序与 `_link_power` 电力图连线重复问题（`cmd_err == 0`）。
  - 新增单 tick 只读空间缓存 `_build_tick_ctx`（`buildable_set`、`b_at`、`conn_cache`、`strict_rings`、`haz_rings`）与失败路由节流，900s 对局 `decide_p50_ms` 降至 `3.33ms`、`decide_p95_ms` 降至 `27.15ms`、`decide_max_ms` 降至 `71.99ms`。
  - 修复 `_core_trunk_conveyors` 支持穿透 `junction` 跨线立交反溯主干道，`_bfs_belt_junction` 支持最多 2 次跨带，`_belt_route` 严格保留 `bay_reserved | spine_reserved`。
  - 新增 `_find_si_spot` 沙煤双路连通预验证选址，以及 Stage 0 实时自愈（清混料堵带、清异物堵口、破死锁 `junction` 并重连主干带、煤电过载减载、长期停产硅厂迁址）。
- [x] 全部离线校验通过：`bots.sandbox.audit_strategy_file('bots/strategy/surge_macro.py')` 返回 `[]`；`offline-checks.py --src`（40/40）、`check-boundary.py --selftest`、`check-boundary.py`、`test-bots-offline.py`、`map-symmetry.py`、`verify-player.js --selftest`、`verify-player.js --file replay/samples/demo-match.jsonl` 均退出 0。

---

## 待完成（TODO）

### 1. 修复 `surge_macro.py` 石墨压机缺煤死锁（P0）
- **现状（`SIM-20261216-153330-surge_macro-vs-tactical_siege-s1`，900s）**：
  - `graphite-press`（`(8, 16)`、`(8, 18)`）整局未接到煤线（`graphite=0`、`pneumatic-drill=0`、`titanium-conveyor=0`、`laser-drill=0`），导致后续全科技链无法启动、900s 平局。
  - 根因定位（tick `6000` 实测）：`_belt_route_or_cross` 能找到 `50~52` 格的煤线路径，但当时核心仅余 `copper=1`、`lead=100`，`_place_belt_path` 因铜不足 `50` 无法下单（返回 `[]`），且石墨压机选址距煤矿过远。
- **待做修改**：
  1. 为 `graphite-press` 增加类似 `_find_si_spot` 的近煤选址或优先紧邻煤矿空闲位建造，使煤线缩短至几格以内，避免 50 格长带被铜库存卡死。
  2. 当存在 0 煤连接的 `graphite-press` 且建造队列空闲时，保障其煤线所需的少量铜预算（或允许分步/就近补煤钻）。
  3. 同步检查 `silicon-smelter` 早期产线与 `power_spine` 发电矩阵对铜、煤的分配优先级，避免早期抢料。

### 2. 验证完整科技树与稳定获胜（P0）
- [ ] `python drive/sim-match.py --alpha surge_macro --beta tactical_siege --seed 1 --seconds 900 --no-leaderboard`：验证解锁并产通 `pneumatic-drill`、`titanium-conveyor`、`laser-drill`、`thorium > 0`、`unloader`、`surge-smelter`（`surge-alloy > 0`）、`ground-factory >= 2`，且 `early_end=True`、`winner == "alpha"`、`decide_p95_ms < 50`。
- [ ] 交叉验证：`surge_macro` vs `fortress_counter`（`--seed 1 --seconds 900`）与换边 `tactical_siege` vs `surge_macro`（`--seed 1 --seconds 900`）均稳定获胜。

### 3. 完整复跑与实盘观战验证（P1）
- [ ] 最终改完 `bots/strategy/surge_macro.py` 后，复跑全套离线检查与 `audit_strategy_file`。
- [ ] 启动 `node server.js` 并在 `http://127.0.0.1:3000/` 发起 `surge_macro` vs `tactical_siege` 实盘观战，确认前端正常渲染宏科技建筑与流畅推进胜局。
