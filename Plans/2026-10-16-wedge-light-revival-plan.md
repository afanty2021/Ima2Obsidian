# AX 脱落轻量复活实施计划（wedge light-revival）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 AX 脱落（wedge）的自愈从「每次重启 ima（30–50s）」改造为「梯级轻量复活（秒级）优先、重启兜底」，消除每运行日 14–32 次重启的机时开销与「中止本库提取→run 退出 1→17:10 门控全量重跑」的连锁浪费。

**Architecture:** 三段式——Phase 1 先用独立实验脚本 `wedge_lab.py` 判定 wedge 载体（driver session 缓存 / 窗口合成状态 / 系统级 app 状态），跑复活梯级 R0（换新 cua session）→R1（hide+show）→R2（AXMinimized 往返），以 R4（重启，已知有效）为对照 + System Events 差分读数定位根因；Phase 2 按胜出 rung 接入 `_heal_wedge`（原位续走、同设窄宽限防无进展假停、双预算）；Phase 3 测试 + 实跑验收。**Phase 1 结论直接裁剪 Phase 2 的梯级组成——先做实验，后动生产码。**

**Tech Stack:** Python 3.9（launchd 环境，禁 3.10+ 语法）/ stdlib subprocess/json/osascript，cua-driver 0.31 CLI，无新依赖

---

## 背景与病理模型（评审用事实基线）

| 事实 | 出处 |
|---|---|
| wedge 在文章标签页开合后 ~2s 内复发，主窗 AX 树变空/仅菜单栏，持续不自愈 | tests/test_ax_wedge_guard.py 模块 docstring；10/2 实证 |
| 唯一已知解法 = `restart_ima`（quit 5s + sleep 4s + 拉起轮询 + AX 等待，30–50s）+ `navigate_to_kb` 回库顶 + grace 重走 | ima_incremental_update.py:178-189, ima_ax_extractor.py:853-878 |
| 预算 `MAX_WEDGE_RESTARTS_PER_KB=5`/库，每个运行日全库打满 | ima_ax_extractor.py:52；10/9–10/15 日志：自愈 14–32 次/日、滚动全败 14–36 页/日、`screenshot_context_missing` 140–360 次/日 |
| 烧完预算 →「中止本库提取」→ `_parse_extractor_stats` 强制 kb_failed≥1 → run 退出 1 → 17:10 门控全量重跑 | ima_ax_extractor.py:910-933, ima_incremental_update.py:979-982 |
| **从未尝试过比重启更轻的复活手段**；wedge 载体（driver 缓存 vs 系统级）未做差分诊断 | 代码检索确认：`_heal_wedge` 直达 restart |
| ima 非 Electron（ImSDK/MMKV/YYModel 原生栈），Chromium 的 `AXManualAccessibility` 开关不适用；bundle id `com.tencent.imamac` 已确认，现有 `NSAppSleepDisabled` 写对域 | /Applications/ima.copilot.app/Contents/Frameworks/ + Info.plist |
| 10/14 16:10 run 显示器全程亮着重度复发、10/15 14:33 重启后当天照样复发 → 与息屏/uptime 无关（10/2 结论再证） | pmset 日志 + 增量日志交叉 |

**经济学**：5 库 × 5 次重启 × ~40s ≈ 17 分钟/日纯重启，每次只买 1–2 张卡进度（10/15 自愈间隔 ~50s = 重启 40s + 1 卡 10s）。轻量复活若命中，单次成本降至 1–5s 且**保留滚动位置**、原位续走——不再需要重启后的「回库顶 + 多页 grace 重走」，但仍设 `page+1` 窄宽限：复活后重解析的页多为本轮已处理（`processed_titles` 静默跳过、`db_titles` 是走库前快照），grace==0 时零页计数会触发「本页无进展」假停，假停不抬 kb_failed、静默绕过 17:10 补扫，是净倒退（评审 C1）。另注：梯级全败的 wedge 双记账（1 轻 + 1 重）——全败即应退重启，成本与测试期望按此定稿（评审 I3）。

---

## Global Constraints

- **Python 3.9 兼容**（launchd 用 `/usr/bin/python3` 3.9）：禁 match 语句、`X | Y` union、f-string 嵌套；测试可用 pytest 跑
- **分支**：先提交当前工作区遗留的 plist 排期改动（单独一个 commit，内容=周二/周四 16:10+17:10 + 周日 18:10），再切 `git checkout -b fix/wedge-light-revival`（用户规则：主分支不直接 commit）
- **提交规则**：每个 Task 末尾 commit 前必须请示用户批准；不得 push
- **TDD**：Phase 2 可测试逻辑先写失败测试 → 实现 → 通过；Phase 1 实验脚本不进 TDD（一次性诊断工具）
- **Phase 1 需占用机器** 上限 ~1 小时（开合 ima 标签页 + 重启 ima；脱落态 cua 读可挂满默认 30s 超时，wedge_lab 自备 2s 短超时读后总时长仍不可精确预估，评审 I5），期间勿动键鼠；只读 DB、不写库、不 save_article
- **不改 cua-driver 本体、不动 saver/Chrome 链路、不动 plist/排期**

## File Structure

```
wedge_lab.py                (新建, Phase 1) 一次性诊断实验脚本，不进生产路径
ima_ax_extractor.py         (修改, Phase 2) _heal_wedge 梯级化 + 滚动全败提前探测 + 新常量
ima_common.py               (修改, Phase 2) 轻量复活辅助：session 标签轮换/清缓存封装
tests/test_ax_wedge_guard.py        (修改, Phase 3) 轻量复活用例扩展
tests/test_light_revive.py          (新建, Phase 3) 梯级/预算/联动单元测试
tests/test_extractor_pagination_overlap.py (修改, Phase 3) 滚动失败提前探测用例
wedge_lab.log               (生成, Phase 1) 实验记录，供评审与 Phase 2 裁剪
```

---

## Task 0: 工作区收尾 + 切分支

**Files:** 无代码改动

- [ ] **Step 1: 确认工作区仅剩 plist 改动**（`git status --short` → 只有 ` M com.ima2obsidian.update.plist`）
- [ ] **Step 2: 请示用户后提交 plist**（commit message 提排期变更：周二/周四双槽 + 周日 18:10 单槽）
- [ ] **Step 3: 切分支** `git checkout -b fix/wedge-light-revival`

---

## Task 1 (Phase 1): wedge_lab.py 诊断实验

**Files:**
- Create: `wedge_lab.py`（repo 根目录，独立可运行：`python3 wedge_lab.py --kb AI --cycles 3`）

**Interfaces:**
- Consumes: `launch_ima`/`navigate_to_kb`（ima_incremental_update）、`get_ima_main_window`/`get_window_state`/`run_cua`/`CUA_SESSION`（ima_common）、`click_element`/`extract_url_ax`/`cmd_w_close`/`parse_articles_from_tree`/`ax_tree_menu_bar_only`（ima_ax_extractor）
- Produces: `wedge_lab.log`（逐事件时间线）+ stdout 摘要（每 wedge 周期：触发延迟、形态、各 rung 成败与耗时、System Events 差分读数）

**实验协议（评审重点）：**

- [ ] **Step 1: 环境**——`CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &`（若未运行）；`launch_ima()` + `navigate_to_kb("AI")`；记录健康基线 `element_count` 与形态。daemon 由脚本拉起则实验结束收尾退出（复用 cleanup 语义，避免占机器）。
- [ ] **Step 2: 诱发循环**——复用走库的卡循环（`click_element` 首卡 → `extract_url_ax` 读 URL（仅读，不入库）→ `cmd_w_close` 关标签页）；关页后每 0.5s 轮询主窗 state 共 10s，记录 wedge 发生延迟与形态（空树=element_count 0 / 仅菜单栏=`ax_tree_menu_bar_only`）。**轮询必须走 wedge_lab 自备短超时读 `_state(pid, window_id)`**——包一层 `cua_call("get_window_state", {"pid": …, "window_id": …, "include_screenshot": False}, timeout=2)`（形状照抄 `get_window_state`，ima_ax_extractor.py:316-327）：生产版无 timeout 参数、默认 30s，脱落态单次读挂满是常态，「0.5s 间隔」若走生产读法会变 5 分钟级（评审 I5）。**每周期只处理已有库内标题的卡（预检跳过新卡），保证零写库。**
- [ ] **Step 3: 复活梯级（每个 wedge 周期依次试，任一成功即停止本轮梯级）**——每级后每 1s 轮询 state 共 10s（同 Step 2 的 `_state` 短超时读；各级标注的 ~1s/~3s 为健康态下限，脱落态读时延另计，评审 I5）；成功判据 = `element_count>100` 且非仅菜单栏形态 且 `parse_articles_from_tree` 能识别出文章：
  - **R0 换新 session**：`run_cua(["call","start_session", {"session": f"lab-{n}"}])` 新标签 → `get_ima_main_window()` 重新枚举 → 新 pid/window_id 读 state。~1s。**直接检验 driver session 缓存假说**（fab34eb 证明 driver 按 session 缓存窗口/元素快照）。
  - **R1 hide+show**：`osascript -e 'tell application "System Events" to tell process "ima.copilot" to set visible to false'` → 1s → `set visible to true` → 1s。~3s。强制窗口卸载/重映射。（osascript 仅限交互式实验语境；生产通道见 Step 6 门槛——launchd 下 System Events 无辅助功能权限，评审 I1）
  - **R2 最小化往返**：System Events `set value of attribute "AXMinimized" of window 1 to true` → 1s → `false` → 1s。~3s。（同 R1：osascript 仅限交互式实验语境，生产通道见 Step 6 门槛，评审 I1）
  - **R4 重启（对照组）**：`restart_ima()` + `navigate_to_kb`，已知有效，兼作下一周期的健康恢复手段。~30-50s。
  - **观测项（每 rung）**：复活前后各记录首卡标题（`parse_articles_from_tree` 首结果对照）——验证滚动位置「真保留」还是「R1/R2 重置回顶」，直接校准 Phase 2 宽限策略的验证口径（评审建议，服务 C1）。
- [ ] **Step 4: 差分诊断**——每级执行前后各做一次 System Events 浅层读数：`osascript -e 'tell application "System Events" to tell process "ima.copilot" to count UI elements of window 1'`。**System Events 有数而 driver 读 0/仅菜单栏 → driver 缓存问题（R0 应有效）；两者一致为死 → 系统级（R1/R2 方向）**。注：System Events AX 走独立通道不受 cua session 影响，是合法对照。
- [ ] **Step 5: 重复 ≥3 个 wedge 周期**（R4 恢复健康后继续诱发），输出汇总表。
- [ ] **Step 6: 结论裁剪 Phase 2**（写入 wedge_lab.log 尾部）：
  - 若 R0 命中 ≥2/3 周期：生产梯级 = [R0]（+R1 备用）
  - 若 R1/R2 命中：生产梯级 = [R1 或 R2, R0]（按胜出排序）**且过通道门槛**——R1/R2 生产实现必须改走 cliclick 键（Cmd+H 隐藏 / Cmd+M 最小化，与生产 cmd-W 同通道）或先在 launchd 语境验证 osascript 可用：交互式实验通过 ≠ launchd 通过（osascript 回退代码自述仅交互式可用 ima_ax_extractor.py:637-638，launchd 读 AX 有 -25211 实证 :458，评审 I1）
  - 若全部失败仅 R4 有效：触发**退守方案**（见 Task 4 末尾），Phase 2 只做滚动探测 + restart 提速
- [ ] **Step 7: 实验脚本不入 commit**（或经用户同意后单独 commit 打标 `experiment/wedge-lab`，留档复现用）

> ⚠️ 实验期间用户勿动键鼠；脚本异常退出要保证 ima 处于可用态（finally 里 R4 兜底重启 + 回库）。

---

## Task 2 (Phase 2): 轻量复活接入 _heal_wedge

**Files:**
- Modify: `ima_ax_extractor.py`（:52 常量区、:845-878 `_heal_wedge` 及其外层状态、:902/:923/:1051 三调用点微调）
- Modify: `ima_common.py`（新增 `rotate_cua_session(new_label)` 封装）

**Interfaces:**
- Produces: `_light_revive(pid, window_id) -> Optional[dict]`（成功返回新 `{"pid","window_id","rung","elapsed"}`——`elapsed` 为该次复活耗时秒数，Step 3 日志与 Task 4 验收观测都消费它（评审 I2）；失败 None）
- Produces: `rotate_cua_session(label)`——start_session + 清 `_ELEMENT_TOKENS` + 写回全局 `CUA_SESSION`（复用 ima_common.py:95-128 fab34eb 复活语义：清缓存防 stale token 空转）

- [ ] **Step 1: ima_common.py 新增 `rotate_cua_session`**（放 `cua_call` 之后）：

```python
def rotate_cua_session(new_label: str) -> None:
    """主动轮换 cua session 标签并清元素缓存（wedge 轻量复活 R0 用）。

    与 cua_call 的被动复活（同标签）不同：这里是主动换标签——驱动端按
    session 缓存窗口/元素快照（fab34eb 语义），换标签强制下一读全量重建。
    旧标签由驱动端空闲回收自然消亡。缓存必须清：旧 session 的 token 已全废。
    """
    global CUA_SESSION
    run_cua(["call", "start_session", json.dumps({"session": new_label})])
    CUA_SESSION = new_label
    _ELEMENT_TOKENS.clear()
```

- [ ] **Step 2: ima_ax_extractor.py 常量区加**（:52 旁）：

```python
# 单库轻量复活（换 session / hide+show / 最小化往返，秒级、原位续走）次数上限；
# 与上面的重启自愈双轨记账——轻量便宜可宽，重启昂贵保持收紧
MAX_LIGHT_REVIVES_PER_KB = 20
# 复活梯级 rung 列表（Phase 1 实验结论排序后定稿；元素为函数名列表）
```

- [ ] **Step 3: `_heal_wedge` 改造为梯级**（签名不变 `-> bool`，内部先轻后重）：

```python
def _heal_wedge() -> bool:
    nonlocal wedge_restarts, light_revives, heal_resume_grace, pid, window_id
    # ① 轻量梯级：原位复活，保留滚动位置，不动 app 进程
    if light_revives < MAX_LIGHT_REVIVES_PER_KB:
        light_revives += 1
        revived = _light_revive(pid, window_id)   # 内部按实验胜出顺序跑 rung
        if revived:
            pid, window_id = revived["pid"], revived["window_id"]
            print(f"  🩹 轻量复活 [{revived['rung']}] {revived['elapsed']:.1f}s"
                  f"（{light_revives}/{MAX_LIGHT_REVIVES_PER_KB}，原位续走）")
            # 同设窄宽限（与重启路径同款 page+1，现行 ima_ax_extractor.py:874
            # 语义）：重解析页的卡多为本轮已处理——processed_titles 静默跳过、
            # db_titles 是走库前快照，grace==0 时零页计数触发 :1180「本页无
            # 进展」假停，且假停不抬 kb_failed、静默绕过 17:10 补扫（评审
            # C1）；成本仅几页推迟停止，:1219-1226 走回新增立即解除
            heal_resume_grace = page + 1
            return True
        print("  ⚠️  轻量复活梯级全部无效，回落重启自愈")
    # ② 原有重启路径（原样保留，含 grace 设定）
    ...
```

`_light_revive` 每 rung 的成功校验（缺一不可）：新读 state 健康（element_count>100 且非仅菜单栏）+ **KB 漂移守卫**（`_kb_visible_in_any_window(kb_name)`，防复活到别的窗口/库）+ `parse_articles_from_tree` 非空。R0 内部调 `rotate_cua_session(f"ima-{os.getpid()}-{seq}")`（seq 递增防复用）。

- [ ] **Step 4: 三调用点适配**——:902/:923 页起点与 :1051 卡中点在 `_heal_wedge()` 返回 True 后**统一走**现有的「刷新句柄 + 重解析当前页」路径（轻量复活 pid/window_id 可能变也可能不变，`get_ima_main_window()` 刷新逻辑通用；卡中点 `healed_mid_page=True` 路径不变——重解析当前页对轻量复活是保守安全选择，滚动位置虽保留但重解析零成本）。**轻量与重启统一设 `heal_resume_grace = page + 1`，无行为差异**——评审 C1：复活后重解析的当前页卡多为本轮已处理（`processed_titles` 静默跳过、`db_titles` 是走库前快照），grace==0 时零页计数触发 :1180「本页无进展」假停，假停不抬 kb_failed、静默绕过 17:10 补扫，比现状净倒退；窄宽限成本仅几页推迟停止，:1219-1226「走回新增立即解除」防过度宽限。
- [ ] **Step 5: 滚动全败提前探测**（:1210-1215 burst 失败分支后）：

```python
if burst_failures >= 5:
    # 滚动连败多为 AX 已死的下游症状：立即探测主窗形态，wedge 则直接进自愈，
    # 避免走完「重解析同页 → 无进展停止」的弯路把死树误判成「列表已走完」。
    # 直读循环现句柄（与页首 :886 同读法、scroll_down 同款传参）——
    # get_ima_main_window 会对每个候选窗各做一次默认 30s 超时的 state 读，
    # 脱落态单次可挂满 30s，「提前探测」反而最贵（评审 I4）
    st = get_window_state(pid, window_id)
    if st and (st.get("element_count", 0) == 0
               or ax_tree_menu_bar_only(st.get("tree_markdown", ""))):
        print("  🩹 滚动连败探测到 AX 脱落，提前进入自愈")
        if _heal_wedge():
            pid, window_id = ...  # 同调用点刷新逻辑
```

（实施时把「刷新句柄 + continue」抽成 `_heal_and_refresh()` 局部函数，三调用点 + 此处共用，防四处复制漂移。）

- [ ] **Step 6: 兼容性自查**——0.8 旧驱动回滚态：`rotate_cua_session` 的 start_session 对未知参数宽容（cua_call 注入先例，ima_common.py:82-86 注释），失败抛异常由 `_light_revive` 的 try 捕获 → 梯级自然跳过 R0 → R1/R2 不依赖 driver 新特性 → 兜底仍是重启。**回滚安全性不劣于现状。**

---

## Task 3 (Phase 3): 测试扩展

**Files:**
- Modify: `tests/test_ax_wedge_guard.py`（既有自愈/宽限用例适配「轻量优先」路径，按需归组新用例）
- Create: `tests/test_light_revive.py`（+8 用例：清单 1/2/3/4/5/8/9/10）
- Modify: `tests/test_extractor_pagination_overlap.py`（+3 用例：清单 6/7/11）

- [ ] **Step 1: 写失败测试**（复用 `states.pop(0)` 队列 + `_patch_common` 桩模式；conftest 的 `_stub_ima_restart` autouse 已默认 `restart_ima=False`，轻量用例须显式覆盖 `ima_ax_extractor` 侧新桩）：
   1. `test_light_revive_success_in_place`——R0 桩返回健康窗：断言无 `restart_ima` 调用、走库继续、`light_revives` 记账 1，且 **`heal_resume_grace` 已设（page+1）**——「轻量同设窄宽限」是评审 C1 的修复本体，必须钉死（旧稿「无宽限日志」断言作废）
  2. `test_light_revive_fail_falls_back_to_restart`——梯级全 None：断言 `restart_ima` 被调、`heal_resume_grace` 照设、双预算各自 +1
   3. `test_light_revive_budget_independent`——20 次轻量全成功后第 21 次 wedge 直接走重启路径：**计入重启预算**（`wedge_restarts +1`）、不再烧轻量预算；并钉死梯级全败的双记账语义（同一 wedge = 1 轻 + 1 重，评审 I3）
  4. `test_light_revive_kb_drift_guard`——复活后窗口不在目标 KB：判失败，落到下一 rung
  5. `test_rotate_cua_session`——标签写回全局 `CUA_SESSION` + `_ELEMENT_TOKENS` 清空 + start_session 命令形状
  6. `test_scroll_burst_probe_triggers_heal`——burst 失败 ≥5 且 state 队列下一形态为空树：断言出现「提前进入自愈」且未走到无进展停止
  7. `test_scroll_burst_no_probe_when_healthy`——滚动失败但树健康：不触发 heal（防误报）
  8. 梯级顺序用例：胜出顺序列表驱动，rung 依次尝试、中途成功即止
  9. 0.8 回滚态用例：`rotate_cua_session` 抛异常 → R0 跳过不炸
   10. 复活日志含 rung 名与耗时（可观测性钉死）
   11. `test_light_revive_no_false_stop_on_reparsed_page`——轻量复活成功后重解析的当前页全为本轮已处理卡（健康树 + 标题全在 processed/db 集合）：断言不触发「本页无进展，停止继续滚动」假停（宽限抑制生效）、走库继续推进（评审 C1 钉死；落位 `test_extractor_pagination_overlap.py`）
- [ ] **Step 2: 实现至通过**（红→绿）
- [ ] **Step 3: 全套件** `/usr/bin/python3 -m pytest tests/ -v` 全绿（552 + 11 新增）
- [ ] **Step 4: Commit（请示用户批准）**

---

## Task 4: 实跑验收 + 收尾

- [ ] **Step 1: 交互式实跑** `python3 ima_ax_extractor.py --src AI`（需机器 ~10 分钟，勿动键鼠），对照 10/9–15 基线：
  - 成功标准：轻量复活命中 ≥80%（日志 `轻量复活 [...]` 占比）、无「中止本库提取」、`滚动失败` 次数显著下降（基线 14–36 页/日）
  - 观察项：轻量复活后首卡成功率（原位续走 vs 重启后 grace 重走的弃卡补试差异）
- [ ] **Step 2: 次日定时任务观察**（周二/周四 16:10）——增量日志确认：`轻量复活` 行出现、`自愈 5/5` 不再打满、run 退出码为 0 时 17:10 门控空转
- [ ] **Step 3: 汇报对比数据**（重生效日起 3 个运行日的自愈/滚动失败/中止计数 vs 基线），更新记忆档案 [[display-sleep-wedges-ima-ax]]
- [ ] **Step 4: 合并回 main（请示用户批准）**

**退守方案（仅当 Phase 1 证明轻量全无效时启用）：**
- `restart_ima` 提速：sleep 4s→2s、拉起轮询 30×1s→20×0.5s（10/2 后重启必成，可收紧）
- `MAX_WEDGE_RESTARTS_PER_KB` 5→8（配合提速后的成本）
- 滚动探测（Task 2 Step 5）照做
- driver 侧 session 缓存排查立为后续独立任务（涉及 cua-driver 本体，超本次范围）

---

## Self-Review

### 风险清单

| 风险 | 缓解 |
|---|---|
| R1/R2 在 launchd 无人值守环境被 TCC 拦截（osascript System Events 无辅助功能权限） | 如实评估：该通道**未**在生产验证——`send_cmd_w` 的 osascript 回退代码自述仅交互式可用（ima_ax_extractor.py:637-638），launchd 下读 AX 有 -25211 实证（:458）；生产验证过的是 cliclick（CGEventPost，已在辅助功能白名单）。缓解：R1/R2 胜出则生产实现改走 cliclick 键（Cmd+H/Cmd+M）或先过 launchd 通道验证门槛（Task 1 Step 6）；梯级失败有 try 兜底落 R4，最坏=现状（评审 I1） |
| 轻量复活后重解析全已处理页 → 零页计数「无进展」假停（静默绕过 17:10 补扫） | 轻量路径与重启路径统一设 `heal_resume_grace = page + 1`；Phase 3 用例 11 钉死（评审 C1） |
| 轻量复活「假阳性」——树看似恢复但元素 token 全 stale | 成功校验含 `parse_articles_from_tree` 非空 + 后续动作走重读快照，stale token 有 index 回退 + 「点击失败→刷新状态重试」既有链路 |
| 换 session 标签后 `_SCROLL_AREA` 缓存 key 仍是旧 (pid,window_id) | R0 成功即重枚举窗口（key 变化自然失配）；不变时 scroll 失败也只弹缓存重试（既有自愈） |
| 轻量预算 20 次/库被高频复发磨穿 | 磨穿后回落重启路径（预算 5），既有「耗尽即中止」防磨死卡语义不变 |
| 实验脚本意外写库 | 协议明确只用库内已知标题的卡（预检跳过）、不调 `save_article`；`url_exists` 只读 |
| Phase 1 结论与 Phase 2 假设不符（如 R0 恒败但 R1 恒成） | 梯级顺序由 wedge_lab.log 结论定稿，Task 2 Step 2 预留「实验胜出排序」插槽 |

### Placeholder scan

`_light_revive` 内部 rung 顺序与 R1/R2 具体实现留待 Phase 1 结论定稿（刻意的设计门，非疏漏）；R1/R2 的**生产通道形态**（cliclick 键 vs 已过 launchd 验证的 osascript）同属该门，按 Task 1 Step 6 门槛定（评审 I1）；其余代码步骤均含完整锚点。

### Type consistency

- `_heal_wedge() -> bool`：签名不变，三调用点零适配成本
- `_light_revive(pid, window_id) -> Optional[dict]`：Task 2 定义与消费一致
- `rotate_cua_session(new_label: str) -> None`：定义与 R0 调用一致
- 日志锚点：`轻量复活 [rung] Xs（n/20，原位续走）`、`滚动连败探测到 AX 脱落`（供验收 grep 与测试断言）

### 依赖顺序

Task 0 → Task 1（实验）→ Task 2（按结论裁剪）→ Task 3（测试）→ Task 4（验收）。Task 1 与 Task 2 的常量/rung 骨架可并行准备，但**梯级顺序定稿阻塞于 Task 1 结论**。
