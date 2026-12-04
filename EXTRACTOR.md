# 提取器详细文档 — IndexedDB 快速提取 + AX 提取器

## 功能说明

从 IMA 知识库批量提取文章 URL，保存到 SQLite 数据库。

2026-12-04 起提取分两级：

| 路径 | 模块 | 作用 | 实测耗时（单库） |
|------|------|------|------|
| **IDB 快速提取**（主路径） | `ima_idb_extractor.py` + `ima_idb_decoder.py` | 读 IMA 本地 IndexedDB 缓存，零 UI 交互 | 读盘 0.1s（含导航约 26–32s） |
| **AX 提取**（回落 / 补扫） | `ima_ax_extractor.py` | 逐卡点击读 URL | 每卡 ~40s，5 库 20–40 分钟 |

调度入口 `ima_incremental_update.py` 恒为「IDB 优先，必要时回落 AX」，见下文「回落与补扫」。

---

## IDB 快速提取（主路径）

### 数据源

IMA（`com.tencent.imamac`，内嵌 Chromium）把每个知识库的条目列表明文缓存在：

```
~/Library/Application Support/com.tencent.imamac/Default/IndexedDB/
  chrome-extension_<id>_0.indexeddb.blob/<n>/<xx>/<递增序号>
```

- 格式：3 字节头 `FF 11 02` + Snappy 块 + V8 结构化克隆；外层一层缓存信封
  `{"value": {"folders": {...}}, "expiresAt": null}`。纯标准库解码
  （`ima_idb_decoder.py`），零依赖。目录按 `chrome-extension_*_0.indexeddb.blob`
  结构特征定位，不硬编码扩展 ID。
- 每库一份活跃 blob，只缓存**最新 50 条**根目录条目（外加已访问过的子文件夹）；
  更新时删旧写新，文件名是递增序号而非内容哈希——**mtime 即「本轮是否刷新」的可靠信号**。
- 刷新时机：**点击侧边栏知识库**（即使 IMA 已停在该库页面，再点一次也会重拉）；
  IMA 启动时自动刷新上次停留的库。仅把窗口激活到前台**不保证**刷新。

### 字段映射

| 缓存字段 | 提取结果 |
|---|---|
| `folders[kbId]`，`key == knowledgeBaseId` | 根目录（`is_root=True`）；其余 key 为子文件夹 |
| 根目录的 `basicInfo.name` | 知识库名（**精确**匹配，防「A」误命中「AI」）。只认根目录：子文件夹名不作归属依据，别的库有与目标库同名的子文件夹也不会命中（否则整个 blob 被当成目标库，别的库的文章入库到目标库） |
| `list[].mediaType == 6` | 公众号文章（其余条目忽略） |
| `list[].sourcePath` | 原始微信 URL（经 `normalize_url` 规范化后入库） |
| `list[].title` | 标题（无截断） |
| `list[].introduction` 的「发布时间: YYYY年MM月DD日」 | `published_date`（YYMMDD）；省略年份的文案用条目 `createTime` 锚定年份。实测 224/234（95.7%）可解析，其余（相对时间 / 斜杠格式）为 NULL |
| 根目录 `isEnd` | `False` = 缓存外还有更早条目 |

### 入库

与 AX 同口径：微信 hostname 白名单 + 规范化 URL + `INSERT OR IGNORE`（已入库行不覆盖），
另写入 `published_date` 列（见 [DATABASE.md](./DATABASE.md)）。

**日期回填**（2026-12-04 起）：已在库的条目再次出现在缓存窗口时，若该行
`published_date` 为空（历史 / AX 回落补进的行），回填缓存解析出的日期
（`_backfill_published_date`，只补空、绝不覆盖已有日期，DB 异常不影响提取）。
回填计数在 `ExtractResult.backfilled`，日志锚点 `本次回填日期`；
dry-run 时计「将回填」同样不写库。受缓存「最新 50 条」窗口限制，历史无日期行
是随每轮提取逐步补全，不是一次性全量回填。

### 新鲜度闸（防静默漏提）

缓存未刷新时可能缺最新条目（真实发生过：导航失败的库 blob 停在 3 天前）。调度侧只采用
**本进程启动以来重写过**的 blob：

1. 导航后首读，预算 `IDB_SETTLE_SECONDS = 2.0`（通常已落盘，零等待）；
2. 未刷新 → 主动再点一次侧边栏导航触发重拉，重读预算 `IDB_REFRESH_TIMEOUT = 10.0`；
3. 仍未刷新 → 不采用缓存，回落 AX，并在日志告警。

> 实跑教训（2026-12-04）：第 2 步不可省。IMA 本就停在目标库页面时 `ensure_ima_ready`
> 不导航；彼时直接判陈旧回落 AX，误伤一份 1 分钟旧的缓存——AX 上去即撞 wedge、连重启
> 5 次（8 分钟补 6 篇），同轮走 IDB 的库 0.08s 完成。加上重新导航后同一场景 26s 完成。

锚点取「进程启动」而非「导航时刻」：IMA 被本进程拉起时会自动刷新上次停留的库，那次
刷新发生在该库的导航之前，同样是有效的新鲜数据。

### CLI

```bash
python3 ima_idb_extractor.py --src AI [--dry-run] [--root-only]
```

- `--dry-run`：只报告将新增，不写库
- `--root-only`：只提取根目录（默认连同已缓存子文件夹）

独立 CLI 不带新鲜度要求（读到什么用什么，日志打印缓存更新时间）。stdout 末行为机器可读结果：

```
@@RESULT@@ {"new": N, "skipped": N, "failed": N, "deleted": N, "backfilled": N,
            "aborted": false, "fallback_needed": false, "source": "idb",
            "cache_mtime": 1796000000.0, "stale_cache": false}
```

---

## 回落与补扫（调度侧，`ima_incremental_update.update_knowledge_base`）

| 情形 | 判定 | 动作 |
|---|---|---|
| IDB 命中 | `source == "idb"` 且 `fallback_needed == False` | 读盘入库即完成，**不启 AX 子进程** |
| 缓存不可用 / 重新导航后仍未刷新 / IDB 模块异常 | `source == "ax"` 或异常 | 回落 AX **完整模式**（行为不劣于改造前） |
| 缓存最新条目全为新文且 `isEnd=False` | `fallback_needed == True`（单次积压超过 50 条窗口） | IDB 已落库的保留，再回落 AX **补扫**更早条目 |

回落判定用的是**入库前**的库内 URL 快照——回答的是「上次提取覆盖到了哪里」；用入库后的
集合判定会让刚落库的条目伪装成「已覆盖」。

**补扫必须带** `--stop-on-known --known-before <UTC 'YYYY-MM-DD HH:MM:SS'>`：缓存里那批
条目此刻已经入库，AX 只有把停止判定里的「已入库」收窄为「**此前**已入库」才能越过它们
继续向下——整页都是本轮 IDB 刚写入的条目 → 只滚动不点击；整页均为此前已入库 → 才停。
不带 `--known-before` 的 `--stop-on-known` 是「一遇全已知页即停」，只适用于没有新鲜入库行的
场景。`known_before` 取在 IDB 入库**之前**，与 `articles.extracted_at`
（SQLite `CURRENT_TIMESTAMP`，UTC）同格式直接比较。

补扫若没走到「整页此前已入库」的正常停止点，而是在两处「疑似未知候选点开后零新增」
早停收尾（「连续 N 篇已存在」早停 / `MAX_ZERO_NEW_WALK_PAGES` 熔断），会额外打印
「补扫提前停止」告警：典型成因是 AX 卡片标题与库内标题系统性失配——此时补扫停在
缓存窗口内，窗口外的更早条目本轮未覆盖，且不计失败、不触发 17:10 补扫，这行日志是该
降级唯一的可见信号（实测已在库条目的 IDB 标题与 AX 写入库的标题 158/158 归一化一致，
正常数据下不该出现）。IDB 命中后的补扫合并统计里，IDB 逐篇入库失败数并入该库失败数。

IDB 侧任何异常（含模块导入失败）一律吞掉并回落 AX：快速路径绝不能拖垮既有 AX 路径。

### 结构化结果契约

两个提取器 stdout 末行都打印 `@@RESULT@@ <JSON>`（前缀单源于
`ima_common.RESULT_PREFIX`，不得各写各的字面量）。调度侧 `_parse_result_line` 取
**最后一个**带前缀的行解析；缺失 / 损坏再回落 `_parse_extractor_stats` 日志正则
（双保险，日志锚点不动）。`aborted=true`（AX 自愈预算耗尽的优雅中止，exit 0）会把
`failed` 抬到 ≥1，武装 17:10 补扫门控——与日志锚点「中止本库提取」同一语义；
`abort_reason="scroll_capability"`（滚动能力熔断，见 AX 章节）额外触发调度侧本轮
AX 跳过。兜底路径对等：日志里出现「滚动能力缺失」锚同样透出 `abort_reason`
（否则结果行缺失时其余库会各自重演自愈风暴）。

---

## AX 提取器（回落 / 补扫路径）— ima_ax_extractor.py

### 1. AX 树解析
- 通过 `cua-driver` 获取窗口 AX 树
- 识别文章卡片特征结构：
  ```
  AXImage (缩略图)
  AXGroup > AXStaticText = "文章标题"
  AXImage (公众号图标)
  AXStaticText = "公众号"
  ```

### 2. 提取流程
```
get_window_state → 解析文章 → 点击文章 → 等待加载 → 提取 URL → 关闭 → 下一篇
```

### 3. URL 提取
- AppleScript 读取窗口 `AXDocument` 属性
- 标题从窗口标题提取

---

## 配置参数（AX）

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `WAIT_CLICK_LOAD` | 3.0s | 点击后等待加载时间 |
| `WAIT_AFTER_CLOSE` | 1.5s | 关闭文章后等待时间 |
| `WAIT_SCROLL` | 2.0s | 滚动后等待时间 |
| `MAX_PAGES` | 65 | 最大翻页数 |
| `MAX_CONSECUTIVE_SEEN` | 2 | 每页早停保险丝：主停止条件是页级标题预检「连续两页全已知」；有未知候选的页阈值放宽为「候选数 + 该值」，仅作标题匹配系统性失准时的保险丝 |
| `MAX_ZERO_NEW_WALK_PAGES` | 3 | 连续「有候选但零新增」走查页数上限——标题预检与 DB 标题系统性失配时的第二道止损线（有失败页不计入） |
| `MAX_WEDGE_RESTARTS_PER_KB` | 5 | 单库 AX 脱落自愈（重启 ima）次数上限，耗尽保留中止行为 |
| `_SCROLL_CAP_ABORT_STREAK` | 20 | 滚动同签名失败连击熔断阈值（≈两轮完整 burst）；须同时已发生 ≥1 次 wedge 重启自愈（证明重启无效）才触发，见下方「滚动能力熔断」 |
| `MAX_CARD_ATTEMPTS_PER_RUN` | 2 | 单轮运行内同一标题 URL 提取失败次数上限（分页重叠下不再每页重试同一失败卡；拦截页标记不受此限）。推论：整页可见未知候选全被 cap 跳过时按「本页无进展」结束走查，折叠线以下新内容等下轮 |
| `CLICK_VERIFY_ATTEMPTS` | 3 | 点击后「确认打开的是本篇」的最大尝试次数（含首次） |

> 页级标题预检（2026-09-17）：每页标题先与 DB 归一化比对，整页全已知则不点击任何
> 卡片、滚动一页确认折叠线以下，连续两页全已知才判定列表走完。历史中断留下的
> 「间隙」文章会表现为未知候选，按正常候选走库补全，无需手动全量（旧
> 「连续 2 篇已存在即停」语义已废弃——它会漏掉顶部已知文章下方的新文章）。
> 标题匹配只用于页级「是否有未知候选」决策，skip/新增仍以 URL 为准。

> 计数语义（保险丝）：仅在 URL 成功提取 **且** `url_exists()` 数据库命中时递增；
> URL 提取失败或确认是新文章都会清零计数。因此 AX 抖动（提取失败）只会让翻页
> 更持久，不会早停。

> 幻影跳过防护（2026-09-17）：点击后校验打开的文章页确为本篇（标题归一化匹配，
> 容忍标点/截断差异；launchd 下标题读取被 TCC 拦截，退化为「URL ≠ 上一篇」基线），
> 幻影即重试点击，幻影 URL 绝不进入 `url_exists`——否则误判"已存在"会污染连续
> 计数并在列表顶部仍有新文章时提前终止。重试耗尽按失败处理（清零连续计数）。

> AX 脱落防护（2026-09-17，自愈循环 9/18 起）：新版 ima 的 web AX 会被 macOS 回收成
> 「仅菜单栏」（element_count 仍 >100 但 0 个 AXStaticText），此态下点击全落空、状态
> 读取耗满 30s 超时，一张卡可磨 8-10 分钟。页循环与幻影重试前检测该形态：激活重读
> 一次仍脱落即触发自愈——重启 ima + 重新导航到目标库（列表回到顶部）+ 清理重启后
> 残留标签页 + 刷新句柄重解析续走。**空树形态（2026-10-02 起）**：主窗原位 AX 持续
> 死亡——CGWindow 层 bounds/标题正常、AX 树 0 元素、30+ 分钟不自愈，多在文章标签页
> 开合收尾后 ~2s 内出现（10/2 一轮三现，重启机器 33 分钟后照发，「随开机时长退化」
> 的旧判断就此证伪）；页首激活重读仍 0 元素即走同一自愈链。续走自带「宽限」：脱落时
> 已走页数+1 页内抑制
> 「本页无进展 / 两连全已知 / 零新增保险丝」三个停止条件，穿过已处理区下降回弃卡，
> 遇到首个新增页即解除；宽限耗尽恢复停止条件。已完成卡片靠 processed_titles 去重
> 跳过，弃卡与未处理卡补试；自愈页不滚动。单库自愈上限 `MAX_WEDGE_RESTARTS_PER_KB`=5，
> 耗尽才中止本库（已提取文章照常进保存阶段）。注意自愈续走消耗 MAX_PAGES 迭代预算
> （深列表位置脱落后若剩余页数不足，续走可能走不完）。运行背景：ima 已设置
> NSAppSleepDisabled=1 但不能完全防脱落；根治手段只有重启 ima（自愈即此）。
> 开合文章标签页正是脱落的诱因——这是提取主路径改走 IDB 缓存的直接动因。

> 滚动能力熔断（2026-12-04）：本机实测发现一类**重启自愈治不了**的失败——x/y 兜底滚动
> 依赖驱动端 screenshot context，而该 context 只在「**同 session** 用带截图的
> `get_window_state` 读过该窗口」后才建立（官方文档明载的语义）；纯树管线
> （`include_screenshot:false`）永远不建 → 每滚必 `screenshot_context_missing`（2026-10-22
> 起 6 周+，授权补齐后实机复现确认）。叠加因素：CuaDriver 的 **direct capture 授权**
> （Tahoe 新门，独立于屏幕录制 TCC）缺失时连截图读都建不起来——`cua-driver permissions
> grant` 是官方补授权 + 实时验证的正确入口。表现为「短健康期 → 标签页开合 → 再脱落」
> 的 5 连重启风暴（8 分钟仅得缓存窗口内 6 篇）。为此加同签名连败计数：滚动成功或换失败
> 签名即清零；连败 ≥ `_SCROLL_CAP_ABORT_STREAK`（20）且至少已自愈重启 1 次（证明重启
> 无效）→ 打「滚动能力缺失」并走既有「中止本库提取」优雅中止，`@@RESULT@@` 附
> `abort_reason: "scroll_capability"`。未重启过时即便满连击也不熔断——首轮 burst 后的
> 自愈机会保留给真 AX 脱落。调度侧读到 `abort_reason` 后置进程级
> `_AX_SCROLL_CAPABILITY_DEAD`，本轮其余知识库直接跳过 AX 子进程（日志「跳过 AX
> 提取器」；`failed=1` 照常武装 17:10 门控），下轮自然复位重试。
> **element_token 定向滚轮不受此影响**（不走截图 context，2026-12-04 实机验证 OK）——
> 它是正路，x/y 只是兜底；熔断是兜底也死时的止损线。

> 微信拦截页标记（2026-09-21）：违规/发布者删除/账号屏蔽页在 ima 内同样被拦（微信按
> URL 服务端拦截，ima 只是同 URL webview——「能打开」的只是提示页），表现为点击后
> 标题对不上、AXDocument 读不到 URL、幻影重试耗尽。此时读取文章窗口 AX 静态文本：
> 正文极短（<100 字，同保存器阈值）且命中共享词表（ima_common.DELETED_REASON_MAP，
> 与保存器 _deleted_reason 同源）即写入 `dead_articles` 表（以归一化标题为键）永久
> 跳过，计数「标记删除」不计失败。验证码/风控页无拦截文案，不误标，走普通失败路径。
> 单轮失败记忆：非拦截页失败达 `MAX_CARD_ATTEMPTS_PER_RUN` 次后本轮不再重试（跨页
> 翻案一次），下轮重新尝试。误标解除（人工核实后）：
> `sqlite3 ima_articles.db "DELETE FROM dead_articles WHERE title_norm = (…)"`。

---

## 命令行参数（AX）

```bash
--src <知识库名>          # 默认: AI
--stop-on-known           # 补扫模式（IDB 回落专用）：扫到「本页标题全在库」即停，不等连续两页确认。
                          #   自愈宽限期内不触发。默认关闭，现有行为不变
--known-before <UTC>      # 配合 --stop-on-known：停止判定只认该时刻之前入库的标题
                          #   （'YYYY-MM-DD HH:MM:SS'，SQLite CURRENT_TIMESTAMP 同格式）。
                          #   本轮 IDB 刚写入的条目不算「已入库」，须继续向下扫
```

`--known-before` 格式不符直接拒绝启动（exit 2）：停止判定靠字符串比较，
`2026-12-4 9:00:00` 这类能被 strptime 接受的形式会让比较出错。

---

## 依赖条件

- **IDB 路径**：提取器本身无依赖（只读盘）。但缓存靠导航刷新——调度侧的导航
  （`ensure_ima_ready` / `navigate_to_kb`，只点击侧边栏、不开合文章标签页）仍走
  cua-driver，所以下列授权对定时任务依然必需。
- **AX 路径**：
  1. **cua-driver daemon** 运行中
  2. **IMA** 已打开并位于目标知识库列表页（运行前 CG 标题预检：窗口可读但停在别的知识库会立即中止 exit 2 防跨库污染；标题不可读时放行，由走库漂移守卫兜底）
  3. **辅助功能权限** 已授权

---

## 数据库操作

### 写入
```sql
INSERT OR IGNORE INTO articles (url, title, knowledge_base, status, published_date)
VALUES (?, ?, ?, 'success', ?)
```

两个提取器同口径。`published_date` 可选：IDB 提取器传缓存里解析到的发布日期；
AX 提取器目前不传（NULL）。

### 去重
- URL 唯一索引
- 标题去重（同页面内）

---

## 常见问题

**日志出现「IDB 缓存在本次运行期间未刷新」**
- 调度侧会自动再导航一次重试；随后出现「重新导航后缓存已刷新」即已恢复
- 紧跟「仍未刷新」+「回落 AX 提取器（完整模式）」说明 IMA 的缓存写入行为可能变了
  （或该库导航始终失败），需人工核对 IndexedDB 目录是否还在产生新 blob

**日志出现「IDB 提取异常，回落 AX 提取器」**
- 解码层遇到了未见的缓存结构，traceback 已进日志；提取不中断（已回落 AX）。
  按 traceback 修正 `ima_idb_decoder.py` 后补用例

**某条缓存条目没有发布日期（`published_date` 为 NULL）**
- 该条的「发布时间」是相对时间 / 斜杠格式，按设计不猜；保存器会改用页面真日期

**未识别到文章卡片（AX）**
- 确认在知识库列表页
- 检查窗口元素数 > 100

**点击失败（AX）**
- 窗口可能在其他 Space，自动激活重试

**URL 提取失败（AX）**
- 文章可能未完全加载，增加 `WAIT_CLICK_LOAD`
