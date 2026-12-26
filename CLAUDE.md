# IMA to Obsidian — AI 上下文导航

> **项目定位**: IMA AI 知识库文章批量提取 → Obsidian 保存自动化工具链

---

## 快速导航

| 组件 | 文档 | 用途 |
|------|------|------|
| **提取器** | [EXTRACTOR.md](./EXTRACTOR.md) | 从 IMA 批量提取文章 URL（IndexedDB 快速路径 + AX 回落） |
| **保存器** | [SAVER.md](./SAVER.md) | 保存文章到 Obsidian Vault |
| **数据库** | [DATABASE.md](./DATABASE.md) | SQLite 存储结构 |

---

## 工作流概览

```mermaid
graph LR
    A[IMA 知识库] -->|导航触发刷新| B[本地 IndexedDB 缓存]
    B -->|IDB 快速提取 · 读盘 0.1s/库| D[(SQLite DB)]
    A -.->|AX 回落 / 补扫 · 逐卡点击| D
    D -->|保存器| C[Obsidian Vault]
    C -->|YYMMDD title.md| E[知识库]
```

提取主路径是 **IndexedDB 快速缓存**（2026-12-04 起）：调度先把 IMA 导航到目标库
（触发它重拉列表并重写本地缓存），再读盘入库；AX 逐卡点击只在缓存不可用 / 未刷新 /
窗口外仍有积压时回落。详见 [EXTRACTOR.md](./EXTRACTOR.md)。

所有回复用中文
---

## 核心命令

### 提取文章
```bash
# 手动启动 cua-driver daemon（仅 AX 提取器单独跑时需要；调度入口会自动拉起并收尾）
# 须带门旁路：0.31 起 serve 缺授权会弹系统设置等点击，无人值守必挂
CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &
# 用完停止：cua-driver stop

# 调度入口（定时任务跑的就是它）：IDB 优先，必要时自动回落 AX
python3 ima_incremental_update.py            # 全部知识库：提取 + 保存
python3 ima_incremental_update.py --kb AI    # 只处理指定库
python3 ima_incremental_update.py --dry-run  # 预览：按当前缓存报告将新增（不导航、不写库；仍会激活/拉起 IMA）

# 单独跑 IDB 提取器（只读盘；缓存新旧见日志「缓存更新于」）
python3 ima_idb_extractor.py --src AI --dry-run

# 单独跑 AX 提取器（一般无需手动：调度侧会自动回落）
python3 ima_ax_extractor.py --src AI
```

### 保存到 Obsidian
```bash
# 预览模式
python3 ima_obsidian_saver.py --dry-run

# 保存前 10 篇
python3 ima_obsidian_saver.py --limit 10

# 保存到指定文件夹
python3 ima_obsidian_saver.py --des AI

# 使用 Safari
python3 ima_obsidian_saver.py --browser safari
```

> **输入法提示**：中文等 CJK 输入法会拦截 ⌥+字母 组合，quick 模式（⌥⇧O）
> 的按键到不了扩展——交互式运行请加 `--mode clipper`（⌘⇧O+弹窗确认，预检
> 也会在 quick 模式下直接拦截并提示）。定时任务已默认 clipper 模式。

---

## 技术栈

- **macOS UI**: cua-driver + AX Tree
- **自动化**: AppleScript + subprocess
- **存储**: SQLite3
- **网络**: requests
- **缓存解码**: 纯标准库（Snappy 解压 + V8 结构化克隆），读 IMA 的 IndexedDB blob

---

## 依赖

```bash
# Python 包
pip install requests

# 外部工具
# 1. cua-driver - macOS UI 自动化
# 2. Obsidian Web Clipper - 浏览器扩展
```

---

## 目录结构

```
Ima2Obsidian/
├── ima_incremental_update.py  # 调度入口：IDB 优先 → AX 回落 → 保存（定时任务）
├── ima_idb_extractor.py       # IDB 快速提取器（读盘入库 + 回落判定）
├── ima_idb_decoder.py         # 缓存解码（Snappy + V8 结构化克隆 → 文章列表）
├── ima_ax_extractor.py        # AX 提取器（回落 / 补扫路径）
├── ima_obsidian_saver.py      # Obsidian 保存器
├── ima_common.py              # 共享：DB schema / URL 规范化 / 结果行前缀 / cua 调用
├── ima_articles.db            # SQLite 数据库
├── CLAUDE.md                  # 本文件（导航地图；AGENTS.md 为其软链）
├── EXTRACTOR.md               # 提取器详细文档
├── SAVER.md                   # 保存器详细文档
└── DATABASE.md                # 数据库文档
```

---

## 快速开始

1. **初始化数据库**: 首次运行提取器自动创建
2. **启动 cua-driver**: `CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &`（用完 `cua-driver stop`；调度入口会自动拉起并收尾，无需手动）
3. **打开 IMA**: 定位到目标知识库列表页
4. **运行提取器**: `python3 ima_ax_extractor.py --src AI`
5. **运行保存器**: `python3 ima_obsidian_saver.py --dry-run` 先预览

---

## 注意事项

- **辅助功能**: macOS 需授权终端/Python 辅助功能权限；**launchd 跑 quick_clip 还需手动把 `/opt/homebrew/bin/cliclick` 加入「系统设置 → 隐私与安全性 → 辅助功能」**（详见 [SAVER.md](./SAVER.md) 「Web Clipper 自动化依赖」章节）
- **cua-driver 0.31+**: 项目走纯树模式（不消费截图）；提取/保存的元素动作只认 `element_token`，代码已双模（token 优先/index 回退 ≤0.8）。授权要求：辅助功能 + 屏幕录制 + **direct capture**（macOS 新门，独立于屏幕录制；`cua-driver permissions grant` 是官方补授权+实时验证入口，2026-12-04 已补齐）。x/y 兜底滚动依赖驱动端 screenshot context（只在**同 session 带截图读过该窗口**后建立）——纯树管线里该路径常态失败并触发熔断，element_token 定向滚轮不受影响、是正路。**手动启动守护进程须带门旁路** `CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &`（否则缺授权时挂交互门等点击，无人值守必死；`ima_incremental_update` 自动启动已注入该变量）
- **提取日志关键字**: `缓存命中`（IDB 路径）/ `未刷新` → `重新点击侧边栏导航`（自动重试刷新）/
  `回落 AX 提取器`（已降级到 AX）/ `滚动能力缺失`（AX 滚动熔断，同库优雅中止）/
  `跳过 AX 提取器`（熔断后本轮其余库跳过 AX，下轮照常重试）/ `补扫提前停止`（补扫没走到
  「整页此前已入库」就早停——多为 AX 卡片标题与库内标题失配，窗口外积压本轮未覆盖）。
  调度侧还有 `疑似锁屏`（锁屏预检失败，本轮开跑前即中止——锁屏/熄屏下被拉起的应用是无头
  实例，saver 必然 popup_missing 熔断；解锁后手动重跑或等下一时槽：周二/周四的 17:10 兜底槽
  按「今天还没真实运行」自然补跑，周日 18:10 是当天唯一的槽、中止即丢该槽）/
  `✅ 锁屏预检通过`（确认未锁屏，括号内是前台 ASN 与 bundleID）/ `锁屏预检通道异常`
  （lsappinfo 非零退出/缺失/超时，fail-open 照跑——是「没检测成」不是「检测通过」，
  当轮保存异常先看这行给的原始输出）。
  保存侧关键字：`空壳剪藏`（守卫摘壳进 .trash / 疑似空壳跳过认领，随后本篇就地重试
  一次）/ `空壳重试认领成功`（重试翻正）/ `正文近空`（渲染失败签名：frontmatter 满值
  但正文只剩 widget/chrome——摘壳+就地重试，与空壳同按 empty_clip 失败）/
  `提前止损`（get_window_state 连续硬失败提前退出按钮轮询，控制权交回车兜底）/
  `跳过补点`（Add 按钮本轮已 AX 点击、弹窗已消费——晚到补点前置跳过，防死窗轮询风暴）/
  `移出待保存队列`（同一文章连续 ≥3 次 empty_clip 终态：不再自动重试、不再告警，
  日志附逐篇清单与恢复 SQL，详见 [SAVER.md](./SAVER.md) §3.2–3.5）。
  提取器 stdout 末行的
  `@@RESULT@@ <JSON>` 是跨进程结果契约（单源 `ima_common.RESULT_PREFIX`），调度侧优先解析它、
  日志正则仅兜底——改提取器输出时不要动这个前缀和 `本次新增/跳过/失败`、`中止本库提取`、
  `滚动能力缺失` 锚点
- **锁屏**: 锁屏/熄屏时被拉起的 GUI 应用是无头实例（真实窗口 0、无法成为前台），任何 UI 自动化必败；调度入口有锁屏预检，**手动跑保存器没有**——先确认屏幕已解锁
- **浏览器**: Chrome/Edge/Safari 需安装 Obsidian Web Clipper
- **Obsidian**: 保存期间需运行并打开目标 Vault（更新脚本会自动拉起）
- **运行收尾**: 更新结束后脚本自动退出 IMA/Obsidian/Chrome 及 cua-driver 守护进程（无人值守运行时；交互式终端手动跑或加 `--no-cleanup` 则不强退 GUI 应用——但**本轮亲手拉起的** cua-driver daemon 照常收掉（2026-12-26 不常驻原则），复用的 daemon 保留；cua-driver 下次运行会自动拉起）
- **快捷键**: 保存期间勿操作键盘鼠标

---

*详细信息请查看各组件独立文档*
