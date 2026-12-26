# 保存器详细文档 — ima_obsidian_saver.py

## 功能说明

从数据库读取文章 URL，通过浏览器 + Obsidian Web Clipper 保存到 Obsidian Vault。

---

## 工作原理

### 1. 日期提取

文件命名日期（`YYMMDD title.md`）按三级优先取（2026-12-04 起）：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | 页面真日期 | 打开文章后快照里的 `#publish_time`（冷启动渲染慢时短等 2s 经 JS 兜底重读） |
| 2 | **DB 日期** | `articles.published_date`——IDB 提取器入库时从 IMA 缓存解析的发布日期（命中率约 96%）。页面取不到时用它命名，日志标「发布日期(DB 提取缓存)」 |
| 3 | 今日 | 两者皆无才按今日命名，并打显式告警 |

重命名阶段若从剪藏文件内容里读到 `*YYYY年M月D日*`，仍以内容日期为最高优先（现状不变）。

落库同样守这个优先级（`mark_saved` 是 `COALESCE(?, published_date)`）：页面 / 内容日期照常
写回；只有「今日兜底值」不会覆盖 DB 里已有的真实日期（`published_date_for_mark` 拦截）。
`published_date` 使用前一律过 6 位 YYMMDD 校验，脏值视同没有。

`--dry-run` 预览仍走 `extract_publish_date`（requests 抓页面 HTML 匹配 `create_time` /
`ori_create_time` / `publish_time` 等四种格式）；正式跑已不用它——微信精简页对这些正则必失配。

### 2. 保存流程
```
提取日期 → 打开文章 → 验证页检测 → 删除页检测 → 触发 Web Clipper → 等待保存 → 查找文件 → 重命名 → 关闭标签
```

- **验证页**：「当前环境异常」风控页，点确认后继续 clip（可恢复，保持未保存下次重试）；两轮自动确认后复读快照**仍停留验证/滑块页**（如滑块拼图无人拖动）→ 放弃剪藏保持未保存，认领失败时另清理本轮新落的「微信公众平台」剪藏垃圾（2026-09-27 滑块墙事故修复）
- **删除页**：「文章已被发布者删除」永久不可恢复，标记 `status='deleted'` 短路跳过（不 clip，不计失败）

### 3. 文件重命名
- 格式: `YYMMDD title.md`
- 自动清理非法字符
- 可选移动到指定文件夹

---

## 配置参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `WAIT_PAGE_LOAD_MAX` | 6.0s | 页面加载自适应等待上限（readyState 轮询，微信页通常 2~3s 就绪） |
| `WAIT_POPUP_APPEAR` | 10.0s | 剪藏器弹窗窗口出现等待超时（超时即 popup_missing 快速失败） |
| `WAIT_AX_BUTTONS` | 30.0s | 弹窗 AX 按钮就绪轮询预算（每轮首个弹窗预热实测 ~6s；重页面冷启动可超 12s——9/29-10/1「认知投降」连续两轮 12s 内未就绪，放宽到 30s） |
| `AX_POLL_HARD_FAIL_ABORT` | 3 | get_window_state 连续硬失败止损阈值（exit 1 多为窗口已关/渲染器 AX 故障——非唯一签名：12-17 实证弹窗存活仍 34 连败；止损只提前交回车兜底、不当作确定性死亡。12-18 修复 30s 白等+日志风暴） |
| `WAIT_CLIP_SAVE` | 1.0s | 落盘首轮轮询前起步间隔；半成品由 `_file_write_settled` 双采样防护 |
| `MAX_SAVE_PER_RUN` | 36 | 每轮保存硬顶（--limit 只能收窄不能放大），防积压日一口气全开触发风控（12-11 由 12 调 36，见 §3.6） |
| `VERIFY_WALL_ABORT_THRESHOLD` | 2 | verify_page_stuck 连续达此次数判定风控墙活跃，熔断本轮并写冷却 |
| `SAVE_WALL_COOLDOWN_MINUTES` | 45 | 墙熔断后的冷却时长（16:10 撞墙 → 17:10 仍能探测一次） |
| `DEFAULT_LIMIT` | 1300 | 每次最多处理文章数 |

### 性能调优（2026-08-27）

保存循环篇均 ~21s → 目标 ~12s 的调整：
1. **跳过日期预取 HTTP**：requests 抓微信精简页对日期正则必失配（每篇白付一次请求），正式跑直接用页面快照的 `publish_time` 与文件内容日期覆盖
2. **readyState 自适应加载**：`wait_page_ready` 轮询 `document.readyState`，带 `require_url` URL 守卫——`open -a` 后 Chrome 切换活动标签有延迟，complete 但 href 还停在上篇（按 `sn=` 唯一标识比对）不放行，防快照读到旧页面误判删除页。**短链说明**：约 47% 文章是 `/s/<token>` 短链，实机验证（2026-08-27，真实 Chrome + 生产库样本）加载后 href 保持短链形态、无重定向，弱前缀匹配即时命中；若未来微信改为跳转长链，守卫会退化为预算耗尽+告警（安全但变慢），届时需加重定向预解析
3. **快照单次往返**：验证页检测、删除判定、发布日期共用一次 AppleScript 调用（原三次，`handle_verify_page` 复用调用方快照后 happy-path 真正只此一次）
4. **早轮询 + 稳定性检查**：`find_and_rename_in_vault(..., require_stable=True)` 用双采样 size+mtime 防半成品
5. ~~AX 就绪预算 30s → 12s~~：当日按生产日志收紧（只省等不改变行为）；**后被证伪回退**——9/29-10/1「认知投降」连续两轮 12s 内按钮未就绪、回车兜底救不回，已放宽回 30s 并加晚到按钮补点（现值见参数表 `WAIT_AX_BUTTONS`；12-18 又加连续硬失败止损，见 `AX_POLL_HARD_FAIL_ABORT`——止损只在持续硬失败时提前退出，正常就绪路径零开销，与本次调优同性质）

评审跟进补充：publish_time 首读为空（冷启动渲染慢）时短等 2s 经 JS 兜底重读一次；三级日期来源都落空打显式告警（否则文件静默以今日命名）；轮询有 `MAX_PAGE_POLLS=60` 硬上限防垃圾返回空转。

**测试注意**：conftest 有 autouse fixture 默认将 `ima_obsidian_saver.execute_chrome_js` 置为失败桩——save_one_article 旧用例若真连本机 Chrome，轮询会烧满就绪预算（全量测试曾因此从 ~10s 涨到 ~165s）。需要真实链路语义的用例在测试内显式 patch 即可。

---

## 命令行参数

```bash
--limit <数量>         # 每次处理文章数
--dry-run             # 预览模式
--browser <浏览器>     # chrome/edge/safari
--mode <模式>          # quick/clipper
--des <文件夹>         # 目标文件夹名称
--verify-content      # 对账模式：报告缺失/空壳/正文近空 + 图片豁免信息级清单（不保存、不改 DB；退出码 0=干净 1=有异常 2=DB 不可读）
```

---

## 环境变量

| 变量 | 默认 | 语义 |
|------|------|------|
| `IMA_DEBUG_BODY_LEN` | 未设置等同 `"1"`（**默认开启**） | 每篇文章处理时向 stdout 打印 `[debug] len(body)=N` 日志 |

- **用途**：spec §5 风险表的渐进验证缓解措施——确认 `<60 字` 阈值对真实屏蔽/违规页是否有效（防止 `_deleted_reason` 漏检导致 bug 静默存留）。
- **opt-out**：设 `IMA_DEBUG_BODY_LEN=0` 关闭（仅识别字符串 `"0"`，其他任何值视为开启）。
- **退场**：首篇屏蔽/违规 URL 命中并完成实证后，可移除该 print 与门控（参见 `ima_obsidian_saver.py` 中对应 `TODO(渐进验证)` 注释）。

---

## 环境预检与漂移预警（2026-08-27 新增）

背景：2026-08-12 换 Chrome 登录账号后自动化标签页落到新 Profile（扩展不在那里），加上中文输入法拦截 ⌥ 组合键，保存器 0 落盘且 rc=0 无声，**静默失败 15 天**。为此引入三道防线：

### 1. 启动预检（saver `preflight_clipper_env`，fail-closed）

实跑前显式断言环境前提，任何硬性缺失直接终止并给出修复提示：

| 检查项 | 判定 | 修复提示 |
|---|---|---|
| 激活 Profile 装有 Web Clipper | 读 `Local State` → `Secure Preferences` | 在**该 Profile** 重装扩展（扩展按 Profile 隔离） |
| 扩展已启用 | `state≠0` 且无 `disable_reasons` | chrome://extensions 开启 |
| 快捷键已绑定且键位一致 | clipper 模式查 `_execute_action`，quick 模式查 `quick_clip`，且与 saver 实际发送的键位（Command+Shift+O / Alt+Shift+O，由常量推导）比对 | chrome://extensions/shortcuts 改回键位，或同步修改 saver 常量 |
| 输入法兼容 | quick 模式 + 中文输入法 → **fail-closed**（⌥+字母 被输入法层拦截，按键永远到不了扩展） | 改用 `--mode clipper`（⌘⇧O 不受影响） |

`--skip-preflight` 可强制跳过；dry-run 只提示不阻断。Local State 读不到时仅警告放行。

> **锁屏是预检管不到的前提**：锁屏/熄屏时被拉起的 Chrome 是无头实例（进程存活、AppleScript 逻辑窗口可读，但真实窗口 0、无法成为前台），Web Clipper 弹窗永远不出现，保存器会连续 `popup_missing` 熔断、0 落盘（2026-12-06）。调度入口 `ima_incremental_update.py` 开跑前有锁屏预检（日志关键字 `疑似锁屏`），**手动运行本保存器没有**——先确认屏幕已解锁。

### 2. 弹窗回执 + AX 优先（clipper 模式 `trigger_clipper_with_receipt`）

旧流程是"热键 fire-and-forget + 25s 文件轮询"，命令层没响应也要空等。新流程：

1. 触发 ⇧⌘O 前记 Chrome 窗口基线，触发后轮询 `list_windows`（窗口层，不受 Chromium 渲染器 AX 按需开启影响）等待**新弹窗窗口**出现——命令层回执；
2. 弹窗出现后优先 **AX 点击** 'Add to Obsidian'（cua-driver 双模：token 优先 0.31+ / element_index 回退 ≤0.8，语义动作）——按钮搜索在 `WAIT_AX_BUTTONS` 预算内轮询：Chromium 每轮**首个弹窗**的渲染器 AX 需数秒开启（实测 ~6s，超 1.5s 会在日志记录实际预热时长），后续弹窗首探即中零开销；get_window_state **连续硬失败**（`AX_POLL_HARD_FAIL_ABORT` 次 exit 1——多为窗口已关/渲染器 AX 故障，非唯一签名：12-17 实证弹窗存活仍 34 连败）提前止损不耗满预算，止损后仍交回车兜底——与「AX 预热中返回空树」（可自愈，继续等）严格区分（12-18 修复：生产风暴 6→53→104→188 条/轮）；
3. AX 点击未完成（预算内未见按钮 / 硬失败止损 / 点击未确认）才回退回车键（最后手段）；点击成功即置 `_ADD_BUTTON_CLICKED` 旗标，落盘轮询失败后的晚到按钮补点（`_reprobe_add_button`）见旗标**前置跳过**——按钮已点击 = 弹窗已消费，「按钮迟到」不可能成立，不跳过会对已关闭 window_id 白轮询满预算（近空/空壳守卫摘壳路径必经，12-18 同源修复）；
4. 弹窗未出现 → **快速失败**（跳过 25s 轮询），签名 `popup_missing`。

### 3. 同签名熔断（`ConsecutiveFailureBreaker`，阈值 3）

同一失败签名连续 3 次说明是系统性环境故障而非单篇问题（扩展被禁用/输入法拦截/击键被 TCC 丢弃），熔断剩余批次并按签名打印排查指引——2026-08 曾一天 94 篇 × ~90s 全失败空转 1.5 小时。签名：`popup_missing`（命令层未响应）/ `file_not_found`（触发成功但未落盘）/ `empty_clip`（落盘无正文：空壳/近空，见下两节；并计连续失败终态，见 §3.5）/ `verify_page_stuck`（验证墙，走专项熔断）/ `exception`。成功或 deleted 重置计数。

### 3.2 空壳剪藏守卫（empty_clip，2026-12-08；同日评审收口宽严分离）

**故障**：Web Clipper 偶发内容负载丢失，落一个模板渲染后全空的 .md（生产实测 70B：frontmatter 七字段全空、无正文）。它与「半成品」是两种失败——`_file_write_settled` 的 size+mtime 双采样防的是写一半，防不了「完整写入但内容为空」，于是空壳被正常认领改名并 `mark_saved`，形成「DB 已保存、vault 无正文」的**静默丢内容**（2026-05 起生产至少 10 篇，2026-12-08 一次性清理 7+3 篇；落点可在 vault 根目录/Clippings/KB 文件夹，与 quick/clipper 模式无关，间歇后首篇显著聚集）。

**宽严分离**（评审 I-1：宽判据会命中「无 source 键 + 短正文」的用户手写笔记形状，物理处置必须另设门槛）：

- **宽判据**（`_empty_clip_shell_hit`，只决定「不认领」）：frontmatter `source` 语义为空（裸空 / 成对引号包空 / null / ~ / 块指示符；引号内视为显式字符串，`"null"` 是字面值非空——复查 Minor-6；剥 BOM 后匹配）**且** 剥 frontmatter 后正文 <100 字（`EMPTY_CLIP_BODY_MIN_CHARS`）→ 本轮跳过认领（真文件可能晚到），**绝不动文件**。
- **严判据**（`_empty_clip_shell_strict`，物理处置前置）：Web Clipper 模板七键（`EMPTY_CLIP_TEMPLATE_KEYS`）齐备且值全空。生产 70B 空壳必命中；用户手写短笔记 / 半壳（title 有值）不命中。
- **处置**（`_block_if_empty_clip_shell`）：严判据命中 → 移入 vault `.trash`（Obsidian 删除文件的默认去处；认领扫描与 `--verify-content` 都不看它）并置旗标；**移动失败也置旗标并继续阻止认领**，绝不回落成认领改名（评审 M-3）。三条认领分支（标题精确匹配 / 唯一新文件 / 歧义新文件）全覆盖，歧义中的空壳也处置（防滞留）；歧义分支守卫前同样过 `_file_write_settled` 稳态检查，与另两分支同构（复查 Minor-1）。守卫的处置/跳过说明每文件每 run 只打印一次——歧义分支逐轮询迭代重跑守卫，不去重会刷屏 30+ 行（复查 Minor-3）。
- **失败归因与就地重试**（评审 I-3：空壳多发生在运行间歇后的首剪，等下一时槽大概率还是首剪）：终局未认领且旗标为真 → 签名 `empty_clip`（参与 §3 同签名熔断）+ **就地重试一次**（页面还开着，重新触发剪藏 + 一轮完整轮询；重试用新快照，防两次触发产物互成歧义）。重试成功 → 正常 saved；仍失败 → 文章保持未保存下轮自动重试；重试时弹窗未出现 → 归因 `popup_missing`。
- **reclaim 旁路**（评审 I-2）：`reclaim_clippings.py` 按「文件名=标题」认领并标 saved，晚到空壳（saver 轮询窗口外落盘）会从这里绕过守卫——reclaim 已加同样的宽判据检查：空壳一律不回收、留 Clippings 并打印，计入 `RECLAIM_RESULT` 的 `shell_skipped`。

### 3.3 近空正文守卫（渲染失败签名，2026-12-09；同日加图片豁免）

**故障**：「HTML 有内容但浏览器渲染不出正文」——页面 HTML 正常返回，浏览器里正文区渲染失败，剪藏产物 frontmatter 满值、source 有值（空壳宽严判据全放行），正文 100% 是赞赏 widget / 账号名 / 日期 / 尾部 chrome，没有一句文章正文（生产首例：粗心≠大意 去噪后 16 字/0 图）。文件 >200B 逃过对账字节阈值 → 认领改名 → `mark_saved` 假保存。

**判据**（`_near_empty_body_hit`）：剥 frontmatter → 剔图片 / HTML 标签 / md 标记 / 空白（链接保留锚文本）→ 再剔微信 chrome 与赞赏 widget 短语（`_CLIPPER_CHROME_PHRASES`，不剔则 chrome 尾巴 ~50 字统一抬高计数）→ 剩余字符 < `NEAR_EMPTY_BODY_MIN_CHARS`（130）**且** 内容图 < `NEAR_EMPTY_BODY_MIN_IMAGES`（2）张 → 命中。**要求有 frontmatter**（剪藏产物恒有；无 fm 的手写笔记不判）。**阈值依据**（全 vault 3410 篇同口径实测）：坏样本最高 123，最短真短文 140——真短文误伤后果 = 失败留队列 + 日志显式告警（可人工救），漏放后果 = 假 saved，方向失败安全。

**图片豁免（2026-12-09 用户拍板）**：内容在图里的合法图片帖不拦——简街篇实证（**原文即两张图**，网页与 vault 内容一致、剪藏忠实，去噪 36 字但 3 图；初版守卫误将其判「渲染失败」，用户澄清后加豁免）。**已知代价（同日评审 IMP-1，生产样本证伪初版前提）**：渲染失败产物的图数并非 0-1 图——.trash 里的 Gromov 篇（71 字/**7 图**）与渲染失败同签名，图 CDN 独立于正文渲染、部分图正常；凡「去噪 <130 字且 ≥2 图」的渲染失败剪藏都会被豁免漏放（守卫/对账/reclaim 三层同时失明）——用户已接受该漏放以换取图片帖可达。缓解：`--verify-content` 把这类文件列**信息级清单**（不计异常、不改退出码，见 §3.4）供人工复核；Gromov（3823）重存结果须人工核对正文完整性。

**处置**（`_block_if_empty_clip_shell` 内与空壳分支并列，空壳判据优先）：近空命中 + frontmatter 的 `source` 键有**非空值**（`_frontmatter_source_empty` 单源判定，与宽判据同口径——键缺失或裸空 `source:` 值都算「无可信剪藏来源」；12-09 评审探针 B：裸空键旧实现会被误摘）→ 移 `.trash` + 置旗标 → 与空壳同走**就地重试一次**（I-3，签名同为 `empty_clip` 参与熔断）——渲染失败页重剪大概率拿到完整正文。无 source 值只跳认领不动文件（I-1 同构）；移动失败同样置旗标不认领（M-3 同构）。**分类口径（12-09 复查 F-2，文档化决策）**：「无 source 值只跳认领」分支不置旗标 → 终局按 `file_not_found`（环境类）归类——不计 `empty_clip` 终态、无就地重试，与半壳「模板七键不全」先例同构：疑手写笔记不能动文件，也不宜按「疑似」推终态；重复出现靠守卫打印（每 run 一次）与 reclaim 不回收清单暴露。

**对账与旁路**：`--verify-content` 对最大同名文件做同口径检查（字数 + 图数豁免，**不要求 frontmatter**——DB 标 saved 而文件无 fm 且正文近空，正是异常），报告「正文近空（去噪 N 字/M 图 <130字·2图阈值）」（详见 §3.4）；`reclaim_clippings.py` 同挂判据（近空一律不回收，计 `RECLAIM_RESULT` 的 `near_empty_skipped`；留 Clippings **无人自动清理**——守卫只看 60s 认领窗口，晚到近空文件会无限滞留，按 reclaim 打印清单由运维处置）。

**日志关键字**：`正文近空（去噪 N 字/M 图，低于 130字·2图阈值…已移入 .trash`（摘壳处置）/ `正文近空但无 source 值…跳过认领`（三条认领分支均会打）/ `无正文剪藏（空壳/近空）已摘除，就地重试一次`（I-3）/ `移出待保存队列`（连续失败终态，见 §3.5）。

**口径边角（12-09 评审 MIN-6，探针实测、当前 vault 无受害者，留档防误判）**：正文 `---` 水平线不在 md 标记剔除类，每条 +3 字（虚增方向）；`![[x]]` 嵌入 / 引用式图片 / HTML `<img>` 不计图数 → 豁免额少算（误伤方向；Web Clipper 恒产 `![]()`，仅手写笔记可触）；代码块内 `![]()` 计入豁免额（漏放方向，构造性）；chrome 通用词剔除对真文压字（单句实测 24→14 字），与阈值余量叠加理论上可误伤 130-160 字高频用词的真短文。全部线性匹配无 ReDoS（4 万字病态输入 0ms）。

**存量处置**（2026-12-09 全 vault 扫描 → 当日用户令「删」）：按最终口径（去噪 <130 字**且** <2 图）重筛出 **19 篇**（迁移页 ×14 + XGBoost 123/人大附中 120/NotebookLM 82/数竞 107/widget 壳 16——后五篇均为 0 图）→ DB 置 `status='deleted'`+`obsidian_saved` 清零（备份 `ima_articles.db.bak.20261209_purge_badshells`）+ 文件移 `.trash`（可恢复），19/19 成功。**图片豁免口径下不删**（≥2 图=图片帖，简街先例）：北约漫画帖、康奈尔 74/7 图、Math & YOU 48/9 图、DeepMind 81、费曼 124、皮皮鲁 260806、王蔷 0 字/纯图片堆（DB id=1364）——留在 vault，用户日后自行取舍。窗口内 3 篇：粗心（4097）与 Gromov（3823，12-06 保存、文件滞留 Clippings）已重置+摘壳待重存验证；简街（4125）= 图片帖保持 saved。

### 3.4 对账兜底（--verify-content，报告式）

守卫管不到「落盘后被删/移走」的场景（如 2026-12-08 id=4114）：`--verify-content` 报告式检查窗口期（默认 30 天，`VERIFY_CONTENT_WINDOW_DAYS`）内已存文章的 vault 文件——缺失、小于 `VERIFY_SHELL_MAX_BYTES`（200B）或正文近空（含图数豁免）即报告并给出重置 SQL；读文件失败（OSError）按「文件无法读取」单列，不冒充「近空 0 字/0 图」（12-09 评审 MIN-1）。**图片豁免信息级清单**（12-09 评审 IMP-1）：「近空但 ≥2 图」的已存文件单列 `ℹ️` 清单——渲染失败剪藏（Gromov 71 字/7 图）与合法图片帖（简街 36 字/3 图）同形状无法自动区分，不计异常、不影响退出码，给「日后自行取舍」一个抓手。只读连接（`mode=ro`）：不改 DB，DB 缺失也不创建空库文件（复查 Minor-2）。**退出码：0=干净，1=有异常，2=DB 不可读**（对账未能执行不得冒充「干净」，评审 M-6）。标题匹配用去符号 token 归一（文件名中 `|"/:` 已净化为 `-`，朴素子串匹配会误报）；同名多份取**最大**文件判（信息保留最全的那份）。**截断标题（2026-12-26）**：落盘名 = `YYMMDD + sanitize_filename(标题)`，超长标题被 240 字节截断后双向子串全败（正向长度倒挂、反向隔日期前缀），曾把 id=4281/4448 误报「文件缺失」——修复为「截断 + 前缀」双条件：仅当该标题落盘会被截断时，追加剥日期前缀 token 的**前缀匹配**（`t.startswith(nd_tok)`）；中间包含一律不认（0ac2820 初版对所有带日期文件放开反向子串，曾致系列标题串篇/短 token 文件掩盖真缺失，12-26 max 评审收回）。

### 3.5 连续保存失败的终态（saver_failures 表，2026-12-09 评审 I-3）

近空/空壳失败是**按文章确定性复现**的：队列按 id 升序无重试上限，一篇卡死 = 每个时槽都告警（调度器 `total_failed>0` 即 exit 1）、17:10 槽见残留必重跑、每轮烧 2 次剪藏 + ~60s 轮询预算并扣每轮保存预算（§3.6）。为此加终态机制：

- **计数**：`empty_clip` 签名失败一次计一次（`saver_failures` 表，`record_empty_clip_failure`）；保存成功、标记删除或 **reclaim 救回**即清零（复查 F-3：救回后由 reclaim 在 commit 成功后按救回 id 清行——独立事务，失败退化为残留行、**需人工 DELETE 清理**：救回后文章已 saved 永不回队列，saver 主循环的清零轮不到它；12-10 复查 N-1）。只计 `empty_clip`——`popup_missing`/`file_not_found` 是环境问题（锁屏/未落盘），换轮自愈，不该把文章推向终态。
- **移出**：连续达 `SAVE_FAILURE_TERMINAL_AFTER`（3）次，该文章从所有待保存查询消失（saver `get_unsaved_articles`/`get_stats` 与 update 侧 `count_unsaved_articles` 同口径排除）——17:10 门控不再被它判「有残留」，预算不再被它扣。
- **醒目日志**（移出后唯一的自动信号，每次运行都打印、全库口径不限 `--kb`；队列只剩终态文章、`unsaved==0` 早退时也照常打印——清单在早退返回**之前**，复查 F-1）：
  `⛔ 以下文章连续 ≥3 次保存失败（empty_clip），已移出待保存队列…` + 逐篇 id/库/标题/次数 + 恢复 SQL。
- **恢复**（人工确认 vault 文件正文完整后）：

```sql
DELETE FROM saver_failures WHERE article_id=<id>;   -- 恢复单篇入队
SELECT f.article_id, a.title, f.consecutive, f.last_failed_at FROM saver_failures f
  LEFT JOIN articles a ON a.id=f.article_id;         -- 查看当前终态文章
```

### 3.6 保存节流三件套（2026-09-27 滑块墙事故后）

一次补 3 天积压连开 ~29 个文章页触发微信滑块风控墙（32 次验证页、16 存 3）。三层节流：

1. **每轮上限 `MAX_SAVE_PER_RUN=36`**：saver 单次运行至多开 36 页；`--limit` 只能收窄不能放大。正常日每库新增 1-3 篇碰不到上限。原取 12 靠双槽摊平（24 页/天消化力）；2026-12-10 生产实证当日新增 44 > 消化 24、垫底库连槽轮不到，12-11 用户拍板调 36（双槽日消化力 72 页/天；**周日单槽 36 页**）——**36 已超 9-27 事故 ~29 页触发线**，撞墙止损仍靠第 2/3 层熔断+冷却
2. **验证墙熔断**：`verify_page_stuck` 连续 2 次（成功重置，人工拖滑块救回一篇即继续）判定墙活跃，熔断本轮并把冷却截止时刻写入 `saver_state` 表（45 分钟）——滑块拼图解不了，继续开页只会喂风控
3. **update 侧传播**：`ima_incremental_update` 每库保存前查冷却（墙按账号计，换库开页同样喂风控，一库撞墙全轮停保存、提取不受影响）+ 跨库共享保存预算 `SAVE_BUDGET_PER_UPDATE=36`（12-11 与 saver 侧 `MAX_SAVE_PER_RUN` 同步由 12 调 36；按实际开页数递减——成功/失败/删除页都先开了文章页，同计风控暴露）

冷却 45 分钟的设计：16:10 撞墙熔断后 17:10 兜底槽（约 55 分钟后）仍能探测一次，再撞再冷却，每天探测代价有界（每次 ~2 篇尝试即止损）。冷却中的跳过不计失败（熔断当轮已非零退出告警过）。手动解除/查看冷却：

```sql
SELECT * FROM saver_state WHERE key='save_wall_cooldown_until';
DELETE FROM saver_state WHERE key='save_wall_cooldown_until';  -- 立即恢复保存
```

### 4. 环境漂移快照（incremental 主流程，`ima_common.environment_snapshot`）

每次增量更新把 `{激活 Profile, 扩展版本/启用, 输入法}` 写入 `environment_snapshot.json`（已 gitignore），与上一份对比，漂移当天在日志告警：

```
⚠️  环境漂移（自动化前提可能失效，今日保存异常请优先排查此项）:
     chrome_profile_dir: 'Default' → 'Profile 1'
```

2026-08 的两个根因（换 Profile、输入法拦截）有此快照均可在发生当天暴露。

---

## Web Clipper 自动化依赖

`save_one_article` 通过模拟快捷键触发 Chrome 的 Obsidian Web Clipper 扩展（quick 模式 Option+Shift+O / clipper 模式 Cmd+Shift+O，见上节）。该机制有 **双层 TCC 要求**（缺一不可）：

### 1. cliclick 二进制（PR #7）

`send_keystroke` 用 `cliclick`（[CGEventPost](https://developer.apple.com/documentation/coregraphics/1455361-cgeventpost)）替代 `osascript`（Apple Event），绕过 macOS TCC AppleEvents 限制（osascript 报错 1002「"osascript"不允许发送按键」）。

**安装**：

```bash
brew install cliclick
```

`saver` 启动时通过 `_find_cliclick()` 检测常见路径（`/opt/homebrew/bin/cliclick` → `/usr/local/bin/cliclick` → `/usr/bin/cliclick` → `shutil.which` fallback），不依赖 launchd PATH 含 Homebrew（launchd 启动的进程默认 PATH 仅 `/usr/bin:/bin:/usr/sbin:/sbin`）。

### 2. cliclick Accessibility 授权（必装步骤）

⚠️ **launchd 启动的 cliclick 不继承用户 GUI session 的 Accessibility 授权**——CGEventPost 事件会被 TCC 默默 drop（`cliclick` 命令 rc=0 但事件无效，Web Clipper 不响应）。这与在 iTerm/Terminal 里跑 `cliclick` 不同（交互式终端已有了 Accessibility，会让人误以为 launchd 也能用）。

**必须手动添加 cliclick 到辅助功能**：

1. 打开 **系统设置 → 隐私与安全性 → 辅助功能**
2. 解锁左下角锁图标（如需要）
3. 点 **+** 号
4. 按 **Cmd+Shift+G** 输入路径：`/opt/homebrew/bin/cliclick`（Intel Mac 用 `/usr/local/bin/cliclick`）
5. 选中 cliclick → 添加
6. **确保开关打开**（蓝色）

**验证**：`launchctl start com.ima2obsidian.update` 后看 `incremental_update.log` 是否出现「移动(新文件)」+「✅ 完成」。

**已实证**（2026-07-28 18:30 launchctl start 跑）：
- 修复前（cliclick 未在辅助功能里）：0 成功 / 18 失败
- 用户手动添加 cliclick 到辅助功能后：38+ 成功 / 2 失败（独立原因）

### 3. Chrome「允许 Apple 事件中的 JavaScript」自动开启

**用户可见行为：自动开启过程会退出并重启 Chrome**（标签页自动恢复，但窗口会闪断重开）。

`execute_chrome_js` 依赖 Chrome 菜单「查看 → 开发者 → 允许 Apple 事件中的 JavaScript」，而 **Chrome 更新会重置该设置**（重置后 JS 执行全部失败，saver 0 落盘）。saver 实跑（非 dry-run）启动时执行 `ensure_chrome_js_enabled`：

1. 先探测（`execute javascript "1"`），已开启则放行——Chrome 已在运行且含窗口时零副作用；冷启动/无窗口时探测前奏会先拉起 Chrome 或新开窗口（保存器本来就需要 Chrome，功能无害）；
2. 未开启 → 通过 cua-driver patch Chrome 偏好自动开启——**此过程退出并重启 Chrome**，随后轮询重启完成并复验；
3. 开启失败（cua-driver 缺失/超时）→ fail-closed 直接 `exit 1` 终止，不进入必全失败的保存流程。

非 Chrome 浏览器直接放行。

### 4. cua-driver daemon 的拉起与收尾（2026-12-26）

**原则：cua-driver 不常驻内存，需要时拉起即可。** clipper 弹窗回执依赖 daemon（仅
`--mode clipper` 且 Chrome 系浏览器会走到；`--skip-preflight` 时不拉起），单独跑
saver 而调度入口没先 `ensure_daemon` 时，预检会自动拉起（带权限门旁路，探活后还
要做 IPC 握手）。亲手拉起的实例记入 `_DAEMON_WE_STARTED`，入口 `__main__` 块
`finally` 里 `_cleanup_daemon_we_started` 只清理它——复用调度侧/用户手动起的
daemon 未记录，不碰；轮询未确认（如挂死在权限门）也照样记录所有权。收尾**按名
复核**（`is_daemon_running`，锚定正则 `DAEMON_PROC_PATTERN` 单源）：句柄 SIGTERM
→ 按名仍走锚定 pkill 兜底 → 兜底后仍在只告警不强杀；整段 best-effort，不影响
退出码。修复背景：此前单独跑 saver 拉起后无收尾，孤儿 daemon 曾残留 41 小时。
12-26 双语境实测（IDE + launchd 临时任务）：Popen 子进程就是 daemon、句柄收尾
有效、launchd python 身份的辅助功能授权可用。同日已禁用 cua-driver 官方安装器的
launchd 自启动项（`com.trycua.cua-driver`，RunAtLoad+KeepAlive 曾让调度收尾的
pkill 形同虚设；plist 改名为
`~/Library/LaunchAgents/com.trycua.cua-driver.plist.disabled-by-ima2obsidian`；
恢复需改回原名**且** `launchctl enable`）。调度器侧（2026-12-26 起）：TTY 交互
运行不强退 GUI 应用，但**本轮亲手拉起的** daemon 照常收掉（`_DAEMON_OWNED_BY_THIS_RUN`
所有权）；复用的 daemon 保留。手动启动须带门旁路：
`CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &`，用完 `cua-driver stop`。

### 故障排查

| 现象 | 根因 | 修复 |
|---|---|---|
| `⚠️ send_keystroke 失败：cliclick 未安装` | `_CLICLICK_PATH` 解析失败（None） | `brew install cliclick` |
| `osascript 报错 1002「不允许发送按键」` | 旧版本（PR #7 之前） | 升级到 PR #7+（改用 cliclick） |
| quick_clip 触发 + Chrome 在前台 + 但 Web Clipper 不响应 | **cliclick 缺 Accessibility 授权** | 上方「cliclick Accessibility 授权」步骤添加 |
| `[诊断] quick_clip 触发时前台应用='ima.copilot'` | `activate_browser` 时机问题（部分文章） | 独立问题，不阻塞主流程 |

---

## 浏览器快捷键

| 浏览器 | Quick Clip | Clipper |
|--------|-----------|---------|
| Chrome | Option+Shift+O | Cmd+Shift+O |
| Edge | Option+Shift+O | Cmd+Shift+O |
| Safari | Option+Shift+O | Cmd+Shift+O |

---

## 依赖条件

1. **浏览器** 已安装 Obsidian Web Clipper 扩展
2. **Obsidian** 应用运行并打开目标 Vault
3. **Web Clipper** 已连接到 Obsidian

---

## 文件查找策略

### 第一步：精确匹配
文件名与标题匹配的最近创建文件

### 第二步：新文件检测
不存在于保存前快照中的新文件

---

## 常见问题

**未找到保存的文件**
- 检查 Obsidian 是否运行
- 确认 Web Clipper 已连接
- 增大 `WAIT_CLIP_TOTAL`（落盘轮询总预算，默认 25s）

**文件名过长**
- 自动截断到 100 字符
- 非法字符替换为 `-`

**目标文件夹不存在**
- 自动创建

**文章已被发布者删除**
- saver 检测到删除页（`该内容已被发布者删除` / `此内容因违规已删除`）自动标记 `status='deleted'`
- 永久跳过，不再重试，不计失败（避免反复打开已删文章 + 触发上游告警）
- 统计行「累计已删除(永久跳过)」可见数量；日志经 `incremental_update.log` 落盘
- 如需重试：`UPDATE articles SET status='success' WHERE id=?`


## 人在回路（--human-in-loop）

滑块墙活跃时的手动兜底模式：saver 复检确认仍卡在验证/滑块页时，每篇开
150s（HUMAN_VERIFY_WINDOW）窗口等真人拖动，期间**弹 macOS 通知+提示音**
（`_notify_human`，无需盯终端）；解除即继续保存，超时计 verify_page_stuck
留待重试。配套放宽：墙熔断阈值 2→3（VERIFY_WALL_ABORT_THRESHOLD_HUMAN）；
saver 启动冷却门与 update KB 循环冷却检查均被该旗标旁路（人工在场重跑
不受 45 分钟冷却限制）。自动解滑块为明确否决项：解题尝试本身喂风控信号，
易升级账号标记期。
