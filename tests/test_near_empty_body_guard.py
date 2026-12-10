"""近空正文守卫（near_empty_body 签名）：Web Clipper 剪到「HTML 有内容但浏览器渲染
不出正文」的页面（2026-12-09 生产粗心≠大意 16 字/0 图）——frontmatter 满值、source
有值，正文 100% 是赞赏 widget / 账号名 / 日期 / chrome，没有一句文章正文。这类文件
>200B 逃过空壳字节对账，source 非空又让空壳宽严判据全放行 → 认领改名 → mark_saved
假保存。

守卫（2026-12-09）：_near_empty_body_hit（剥 frontmatter + 剔图片/HTML/md 标记/空白
+ 剔微信 chrome/widget 短语后 < NEAR_EMPTY_BODY_MIN_CHARS(130) 字 且 内容图 <
NEAR_EMPTY_BODY_MIN_IMAGES(2) 张）→ 阻止认领；frontmatter source **值**非空（剪藏
产物恒带非空值；键缺失或裸空键都算「无可信来源」走保护路径——_frontmatter_source_empty
单源口径）→ 物理处置移 .trash + 就地重试一次（复用空壳 I-3 路径，终局同按
empty_clip 失败）。

**图片豁免（2026-12-09 用户拍板）**：内容在图里的合法图片帖不拦——简街篇实证
（原文即两张图，网页与 vault 内容一致、剪藏忠实，去噪 36 字/3 图）。**已知代价
（同日评审 IMP-1）**：渲染失败产物图数不定（生产实证 0-7 图，Gromov 71 字/7 图），
≥2 图即漏放——用户已接受该漏放以换取图片帖可达，对账另有信息级清单缓解。

阈值依据（全 vault 3410 篇同口径实测）：坏样本最高 123，最短真短文 140——真短文
误伤后果=失败留队列+日志显式告警，漏放后果=假 saved，方向失败安全。

口径分工：守卫/对账都跑同一去噪计数+图片豁免，但守卫要求有 frontmatter（Clippings
待认领区可能混入手写笔记），对账不要求（DB 标 saved 而文件无 fm 且正文近空——
存量无 fm 渲染失败形状——正是异常）。reclaim 按「文件名=标题」的旁路同样挂判据（I-2）。
"""
import re
import sqlite3
from datetime import datetime

import pytest

import ima_obsidian_saver as saver
from tests.clip_fixtures import LONG_TITLE, SHELL_TXT, _make_vault, _normal_txt

# 生产坏样本逐字还原（2026-12-09 粗心≠大意，去噪后 16 字、0 图）
WIDGET_ONLY_TXT = (
    '---\ntitle: "粗心≠大意"\nsource: "https://mp.weixin.qq.com/s/lybV"\nauthor:\n'
    'published:\ncreated: 2026-12-09\ndescription:\ntags:\n  - "clippings"\n---\n'
    '**微信扫一扫赞赏作者**\n\n赠予作者 其它金额\n\n作品\n\n暂无作品\n\n赠予作者\n\n'
    '其它金额\n\n最低赞赏 ¥0\n\n**其它金额**\n\n赞赏金额\n\n¥\n\n最低赞赏 ¥0\n\n'
    + "\n\n".join(str(d) for d in range(10)) + "\n\n."
)

# 渲染失败样本（1 图版：账号名 + 日期 + 单图 + widget/chrome，去噪 <60 字）
RENDER_FAIL_TXT = (
    '---\ntitle: "渲染失败文章标题足够长用于认领匹配"\n'
    'source: "https://mp.weixin.qq.com/s?__biz=Mzkx"\n'
    'author:\n  - "[[某账号]]"\npublished:\ncreated: 2026-12-09\ndescription:\n'
    'tags:\n  - "clippings"\n---\n'
    '某账号 某账号 *2026年11月15日 13:36* *山东*\n\n'
    '在小说阅读器读本章\n\n去阅读\n\n'
    '![图片](https://mmbiz.qpic.cn/sz_mmbiz_jpg/abc/640?wx_fmt=jpeg#imgIndex=0)\n\n'
    '如图所示\n\n**微信扫一扫赞赏作者**\n\n不喜欢\n\n知道了\n\n微信扫一扫  \n使用小程序\n\n'
    '： ， ， ， ， ， ， ， ， ， ， ， ， 。 视频 小程序 赞 ，轻点两下取消赞 '
    '推荐 ，轻点两下取消推荐 分享 留言 收藏 听过<iframe src="https://open.weixin.qq.com"></iframe>'
)

# 图片帖样本（2026-12-09 简街篇还原：去噪 36 字但 3 图——图片豁免放行）
IMAGE_POST_TXT = (
    '---\ntitle: "简街资本文章标题足够长用于认领匹配"\n'
    'source: "https://mp.weixin.qq.com/s?__biz=Mzkx"\n'
    'author:\n  - "[[倒向随机微分]]"\npublished:\ncreated: 2026-12-09\ndescription:\n'
    'tags:\n  - "clippings"\n---\n'
    '倒向随机微分 倒向随机微分 倒向随机微分 *2026年11月15日 13:36* *山东*\n\n'
    '在小说阅读器读本章\n\n去阅读\n\n'
    '![图片](https://mmbiz.qpic.cn/sz_mmbiz_jpg/aaa/640?wx_fmt=jpeg#imgIndex=0) '
    '![图片](https://mmbiz.qpic.cn/sz_mmbiz_jpg/bbb/640?wx_fmt=jpeg#imgIndex=2) '
    '![图片](https://mmbiz.qpic.cn/sz_mmbiz_jpg/ccc/640?wx_fmt=jpeg#imgIndex=4)\n\n'
    '如图所示\n\n**微信扫一扫赞赏作者**\n\n不喜欢\n\n知道了\n\n微信扫一扫  \n使用小程序\n\n'
    '： ， ， ， ， ， ， ， ， ， ， ， ， 。 视频 小程序 赞 ，轻点两下取消赞 '
    '推荐 ，轻点两下取消推荐 分享 留言 收藏 听过<iframe src="https://open.weixin.qq.com"></iframe>'
)


def _real_short_txt(n: int = 140) -> str:
    """去噪后恰好 n 字的真短文（连贯第一人称正文，对应生产最短真短文 140 字）。"""
    unit = "昨天大盘碰到压力位，短期趋势没破坏，中期目标也没变化。"
    body = (unit * (n // len(unit) + 1))[:n]
    return '---\ntitle: "真短文标题也足够长用于认领匹配"\nsource: "https://mp.weixin.qq.com/s/short"\n---\n' + body


# 手写笔记真形状（12-09 评审 IMP-2）：正文纯 CJK 117 字——raw ≥100 使空壳宽判据
# （source 空 + raw <100）不拦、去噪 <130 使近空判据命中、frontmatter 无 source 键
# → 必须走进「近空无 source 只跳认领」分支（旧 fixture 8 字正文被宽判据先截住，
# 该分支零覆盖，变异 M2 全量存活）
_NOTE_BODY_117 = "随手记的正文内容。" * 13  # 9 字 × 13 = 117
NOTE_NO_SOURCE_TXT = '---\ntitle: "随手长记足够长"\ntags: []\n---\n' + _NOTE_BODY_117
# 同形状但 source 键存在、值为空（裸空键）：同走保护路径（探针 B：旧实现
# `^source:` 只查键存在，裸空键会被误判成剪藏形状摘除）
NOTE_BARE_SOURCE_TXT = ('---\ntitle: "随手长记足够长"\nsource:\ntags: []\n---\n'
                        + _NOTE_BODY_117)
# 半壳（title 有值余七键全空）：宽判据命中、严判据不命中 → 保护跳过不处置
HALF_SHELL_TXT = ('---\ntitle: "半壳剪藏标题足够长"\nsource:\nauthor:\npublished:\n'
                  'created:\ndescription:\ntags:\n---\n')


@pytest.fixture(autouse=True)
def _reset_shell_flag():
    saver._SHELL_CLIP_REMOVED = False
    saver._SHELL_GUARD_REPORTED.clear()
    yield
    saver._SHELL_CLIP_REMOVED = False
    saver._SHELL_GUARD_REPORTED.clear()


class TestNearEmptyBodyHit:
    def test_widget_only_hits(self):
        """生产粗心≠大意形状：正文 100% widget、0 图 → 命中"""
        assert saver._near_empty_body_hit(WIDGET_ONLY_TXT) is True
        assert saver._near_empty_body_chars(WIDGET_ONLY_TXT) < 40
        assert saver._body_image_count(WIDGET_ONLY_TXT) == 0

    def test_render_fail_single_image_hits(self):
        """渲染失败 1 图形状：账号名+日期+widget → 命中（图不计入字数、不足豁免额）"""
        assert saver._near_empty_body_hit(RENDER_FAIL_TXT) is True
        assert saver._near_empty_body_chars(RENDER_FAIL_TXT) < 60
        assert saver._body_image_count(RENDER_FAIL_TXT) == 1

    def test_image_post_with_three_images_passes(self):
        """图片豁免（2026-12-09 用户拍板）：简街图片帖形状（去噪 36 字但 3 图）→ 放行。
        剪藏忠实，内容在图里——拦下=永远存不进+烧重试预算"""
        assert saver._near_empty_body_chars(IMAGE_POST_TXT) < saver.NEAR_EMPTY_BODY_MIN_CHARS
        assert saver._body_image_count(IMAGE_POST_TXT) == 3
        assert saver._near_empty_body_hit(IMAGE_POST_TXT) is False

    def test_two_images_exactly_exempt(self):
        """豁免边界：恰好 2 图即放行（阈值语义 = 「不足 2 图才拦」）"""
        one_removed = re.sub(r'!\[[^\]]*\]\([^)]*\)\s*', '', IMAGE_POST_TXT, count=1)
        assert saver._body_image_count(one_removed) == 2
        assert saver._near_empty_body_hit(one_removed) is False
        two_removed = re.sub(r'!\[[^\]]*\]\([^)]*\)\s*', '', IMAGE_POST_TXT, count=2)
        assert saver._body_image_count(two_removed) == 1
        assert saver._near_empty_body_hit(two_removed) is True  # 1 图失去豁免 → 仍拦

    def test_70b_shell_also_hits_chars_but_wide_judged_first(self):
        """70B 全空壳去噪也 <130（判据本身命中），但守卫必须宽判据优先处置（I-1）"""
        shell = "---\ntitle:\nsource:\nauthor:\npublished:\ncreated:\ndescription:\ntags:\n---\n"
        assert saver._near_empty_body_chars(shell) == 0
        assert saver._near_empty_body_hit(shell) is True

    def test_real_short_article_not_hit(self):
        """最短真短文形状（140 字连贯正文）不误伤——阈值即按它定"""
        assert saver._near_empty_body_hit(_real_short_txt(140)) is False

    def test_chars_boundary_exactly_130_passes(self):
        """字数边界：恰 130 字不拦（`< 130` 语义；12-09 评审 IMP-3，变异 M4a 曾存活）"""
        assert saver._near_empty_body_chars(_real_short_txt(130)) == 130
        assert saver._near_empty_body_hit(_real_short_txt(130)) is False

    def test_chars_exactly_129_hits(self):
        """字数边界另一侧：129 字命中（与 130 放行成对钉住阈值）"""
        assert saver._near_empty_body_chars(_real_short_txt(129)) == 129
        assert saver._near_empty_body_hit(_real_short_txt(129)) is True

    def test_thresholds_are_named_constants(self):
        """核心阈值常量钉住（对照 VERIFY_SHELL_MAX_BYTES 的钉法；改值必须显式过这关）"""
        assert saver.NEAR_EMPTY_BODY_MIN_CHARS == 130
        assert saver.NEAR_EMPTY_BODY_MIN_IMAGES == 2

    def test_bom_prefixed_near_empty_hit(self):
        """BOM 前缀的近空剪藏仍命中（先剥 BOM 再匹配 fm；变异 M18 曾存活）"""
        assert saver._near_empty_body_hit("\ufeff" + WIDGET_ONLY_TXT) is True

    def test_normal_article_not_hit(self):
        assert saver._near_empty_body_hit(_normal_txt()) is False

    def test_long_body_with_many_images_not_hit(self):
        """图片多但正文也长：图不计入字数，正文撑住阈值 → 放行"""
        txt = ('---\ntitle: t\nsource: "https://x"\n---\n'
               + '![图片](https://mmbiz.qpic.cn/a/640)\n\n' * 20
               + "正文段落有实际内容。" * 20)
        assert saver._near_empty_body_hit(txt) is False

    def test_no_frontmatter_not_hit_by_guard(self):
        """无 frontmatter（纯图片堆形状）：守卫口径不判（Clippings 手写保护）；
        对账口径不看 fm（按字数+图数算）"""
        no_fm = '\n![图** **片](https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg)\n\n微信扫一扫\n'
        assert saver._near_empty_body_hit(no_fm) is False
        assert saver._near_empty_body_chars(no_fm) < 40

    def test_chrome_tail_does_not_inflate_count(self):
        """chrome 尾巴必须剔除：真短文 + 50 字 chrome 仍按真正文计数"""
        body = _real_short_txt(140).split('---\n', 2)[2]
        inflated = ('---\ntitle: t\nsource: "https://x"\n---\n' + body
                    + "赞，轻点两下取消赞 在看，轻点两下取消在看 分享 留言 收藏 听过")
        assert saver._near_empty_body_hit(inflated) is False


class TestShellGuardNearEmptyBranch:
    """守卫三分支：近空+source 键 → 摘除；近空+无 source 键 → 只跳认领；正常 → 放行"""

    def test_near_empty_moved_to_trash(self, tmp_path, monkeypatch):
        _, clippings = _make_vault(tmp_path, monkeypatch)
        bad = clippings / "Untitled.md"
        bad.write_text(WIDGET_ONLY_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is True
        assert not bad.exists()
        trashed = list((tmp_path / "Vault" / ".trash").glob("*.md"))
        assert len(trashed) == 1 and trashed[0].name == "Untitled.md"

    def test_no_source_short_note_blocked_via_wide_shell(self, tmp_path, monkeypatch):
        """无 source 键 + 短正文（8 字）：这是**空壳宽判据**路径（source 视为空 +
        raw<100 → 疑似空壳但七键不全 → 只跳认领），不是近空分支——两路径都要有
        用例钉住（12-09 评审 IMP-2 曾因两形状混淆造成近空分支零覆盖）"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        note = clippings / "随手短记.md"
        note.write_text('---\ntags: []\n---\n今天只记一句话。\n', encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert note.exists()
        assert saver._SHELL_CLIP_REMOVED is False

    def test_near_empty_no_source_value_blocked_not_touched(self, tmp_path, monkeypatch, capsys):
        """近空真形状（raw≥100/去噪<130）+ 无 source 键：只跳认领，文件绝不动、
        旗标不置（12-09 评审 IMP-2：变异 M2/M19 曾全量存活——本用例击杀之）"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        note = clippings / "随手长记.md"
        note.write_text(NOTE_NO_SOURCE_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert note.exists()                       # 绝不动文件
        assert saver._SHELL_CLIP_REMOVED is False  # 不按 empty_clip 失败
        assert "正文近空但无 source 值" in out and "跳过认领" in out

    def test_near_empty_bare_empty_source_value_blocked_not_touched(self, tmp_path, monkeypatch, capsys):
        """裸空 `source:` 键（值空）：与无键同走保护路径——只跳认领不处置
        （探针 B：旧实现 `^source:` 只查键存在会把这种文件移入 .trash）"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        note = clippings / "随手长记乙.md"
        note.write_text(NOTE_BARE_SOURCE_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert note.exists()
        assert saver._SHELL_CLIP_REMOVED is False
        assert "正文近空但无 source 值" in out

    def test_near_empty_129_chars_with_source_disposed(self, tmp_path, monkeypatch):
        """边界另一侧的守卫级钉住：129 字近空 + source 有值 → 处置移 .trash
        （阈值改小如 100 时本用例失败——变异 M14 曾存活）"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        bad = clippings / f"{LONG_TITLE}.md"
        bad.write_text(_real_short_txt(129), encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert not bad.exists()
        assert saver._SHELL_CLIP_REMOVED is True
        assert len(list((tmp_path / "Vault" / ".trash").glob("*.md"))) == 1

    def test_guard_print_dedup_is_per_path(self, capsys):
        """打印去重按**完整路径**：同 run 同名第二份产物（不同目录）各有明细行，
        同路径的歧义逐迭代重跑仍只打一次（12-09 评审 MIN-4）"""
        saver._print_shell_guard_once("/v/Clippings/Untitled.md", "明细-Clippings")
        saver._print_shell_guard_once("/v/AI/Untitled.md", "明细-AI")
        saver._print_shell_guard_once("/v/Clippings/Untitled.md", "明细-重复")
        out = capsys.readouterr().out
        assert "明细-Clippings" in out
        assert "明细-AI" in out
        assert "明细-重复" not in out

    def test_ambiguous_same_named_files_each_reported(self, tmp_path, monkeypatch, capsys):
        """守卫调用点集成钉住（12-09 复查 F-4）：同 run 两个**同名**产物落在不同
        目录（就地重试第二份 Untitled.md 的生产形状），歧义新文件分支对每个文件
        各打一次明细。上面的 helper 级用例钉不住调用点——去重键回退成文件名的
        变异（M-I）曾全量存活：本用例下第二个文件会被同名键吞掉明细行。"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        (clippings / "Untitled.md").write_text(RENDER_FAIL_TXT, encoding="utf-8")
        (vault / "Untitled.md").write_text(RENDER_FAIL_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is True
        # 歧义分支：两个守卫处置各一行 + 汇总行
        assert out.count("已移入 .trash") == 2
        assert "守卫介入 2 个空壳/疑似空壳" in out

    def test_ambiguous_same_named_half_shells_each_reported(self, tmp_path, monkeypatch, capsys):
        """N-2（12-10 复查）：cs1 半壳跳过行同键要求——两份**同名**半壳（不同目录）
        走歧义分支，保护跳过行各打一次明细；键回退文件名的单点变异被本用例击杀。
        半壳保护路径不处置不动文件（flag 保持 False）。"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        (clippings / "Untitled.md").write_text(HALF_SHELL_TXT, encoding="utf-8")
        (vault / "Untitled.md").write_text(HALF_SHELL_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is False
        assert out.count("疑似空壳但模板七键不全") == 2
        assert (clippings / "Untitled.md").exists()   # 保护路径：原地保留
        assert (vault / "Untitled.md").exists()

    def test_ambiguous_same_named_notes_each_reported(self, tmp_path, monkeypatch, capsys):
        """N-2：cs2 无 source 值跳过行同键要求——两份**同名**手写笔记形状（不同
        目录）各打一次「正文近空但无 source 值」明细，保护路径不动文件"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        (clippings / "Untitled.md").write_text(NOTE_NO_SOURCE_TXT, encoding="utf-8")
        (vault / "Untitled.md").write_text(NOTE_NO_SOURCE_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is False
        assert out.count("正文近空但无 source 值") == 2
        assert (clippings / "Untitled.md").exists()
        assert (vault / "Untitled.md").exists()

    def test_ambiguous_same_named_dispose_failure_each_reported(self, tmp_path, monkeypatch, capsys):
        """N-2：cs4 移 .trash 失败行同键要求——两份**同名**待处置产物在 rename
        全败时各打一次「移入 .trash 失败」明细（文件原地保留、旗标置真按
        empty_clip 失败待重试）"""
        import pathlib
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        (clippings / "Untitled.md").write_text(RENDER_FAIL_TXT, encoding="utf-8")
        (vault / "Untitled.md").write_text(RENDER_FAIL_TXT, encoding="utf-8")

        def _boom(self, _target):
            raise OSError("模拟 .trash 移动失败")

        monkeypatch.setattr(pathlib.Path, "rename", _boom)
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is True
        assert out.count("移入 .trash 失败") == 2
        assert (clippings / "Untitled.md").exists()
        assert (vault / "Untitled.md").exists()

    def test_same_dir_two_named_shells_each_reported(self, tmp_path, monkeypatch, capsys):
        """INF-2（12-10 三查）：去重键必须区分到**文件名粒度**——同目录两份
        不同名半壳（Web Clipper ' 1' 去重后缀的真实形状）走歧义分支各打一行
        明细；键回退目录的近邻变异（parent 类，MUT-N2-parent-cs1 曾全量存活）
        被本用例击杀。保护路径不动文件。"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        (clippings / "Untitled.md").write_text(HALF_SHELL_TXT, encoding="utf-8")
        (clippings / "Untitled 1.md").write_text(HALF_SHELL_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is False
        assert out.count("疑似空壳但模板七键不全") == 2
        assert "守卫介入 2 个空壳/疑似空壳" in out
        assert (clippings / "Untitled.md").exists()
        assert (clippings / "Untitled 1.md").exists()

    def test_real_file_still_claimed(self, tmp_path, monkeypatch):
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        real = clippings / f"{LONG_TITLE}.md"
        real.write_text(_real_short_txt(140), encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is True
        assert saver._SHELL_CLIP_REMOVED is False
        assert len(list((vault / "AI").glob("*.md"))) == 1

    def test_trash_move_failure_blocks_claim(self, tmp_path, monkeypatch):
        """移动失败同样置旗标不认领（与空壳分支 M-3 同构）"""
        import pathlib
        _, clippings = _make_vault(tmp_path, monkeypatch)
        bad = clippings / "Untitled.md"
        bad.write_text(RENDER_FAIL_TXT, encoding="utf-8")

        def _boom(*_a):
            raise OSError("模拟 .trash 移动失败")

        monkeypatch.setattr(pathlib.Path, "rename", _boom)
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert bad.exists()                      # 留原地
        assert saver._SHELL_CLIP_REMOVED is True  # 但按 empty_clip 失败待重试

    def test_wide_shell_branch_takes_priority(self, tmp_path, monkeypatch, capsys):
        """70B 全空壳走空壳严判据分支（不走近空文案）——保 I-1 宽严语义"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "Untitled.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")
        saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        out = capsys.readouterr().out
        assert "空壳剪藏（frontmatter 全空、正文未写入）" in out
        assert "正文近空" not in out


class TestSaveOneArticleNearEmpty:
    """端到端：近空 → 摘除 + 就地重试一次；重试真文件 → saved"""

    def _patch_browser_stack(self, monkeypatch, clip_writes=None):
        monkeypatch.setattr(saver, "open_url", lambda *a, **k: None)
        monkeypatch.setattr(saver, "wait_page_ready", lambda *a, **k: 1.0)
        monkeypatch.setattr(saver, "read_page_snapshot", lambda *a, **k: {})
        monkeypatch.setattr(saver, "handle_verify_page", lambda *a, **k: False)
        monkeypatch.setattr(saver, "activate_browser", lambda *a, **k: None)
        monkeypatch.setattr(saver, "get_frontmost_app", lambda: "Google Chrome")

        def _trigger(*a, **k):
            if clip_writes is not None:
                clip_writes()
        monkeypatch.setattr(saver, "trigger_quick_clip", _trigger)
        monkeypatch.setattr(saver, "close_tab", lambda *a, **k: None)
        monkeypatch.setattr(saver, "_reprobe_add_button", lambda: False)
        monkeypatch.setattr(saver, "WAIT_CLIP_SAVE", 0)
        monkeypatch.setattr(saver, "WAIT_CLIP_TOTAL", 1.5)
        monkeypatch.setattr(saver, "WAIT_CLIP_POLL", 0.1)
        monkeypatch.setattr(saver, "WAIT_PUBLISH_TIME_RETRY", 0.01)
        monkeypatch.setattr(saver, "WAIT_CLOSE_TAB", 0)

    def _article(self):
        return {"url": "https://mp.weixin.qq.com/s/xyz", "title": LONG_TITLE,
                "knowledge_base": "AI", "published_date": None}

    def test_near_empty_fails_with_empty_clip_signature(self, tmp_path, monkeypatch):
        """近空剪藏被摘 → failed + empty_clip 签名（重试仍未落盘）"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _trigger():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(WIDGET_ONLY_TXT, encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick", target_folder="AI",
        )
        assert status == "failed" and date is None
        assert saver._LAST_FAILURE_SIGNATURE == "empty_clip"
        assert calls["n"] == 2  # 摘壳后就地重试恰好一次
        assert not (saver.CLIPPINGS_DIR / "Untitled.md").exists()

    def test_retry_after_near_empty_saves_real_file(self, tmp_path, monkeypatch):
        """渲染失败页重剪能拿到完整正文（生产实证：简街篇手工重存成功）→ saved"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _trigger():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(RENDER_FAIL_TXT, encoding="utf-8")
            else:
                (saver.CLIPPINGS_DIR / f"{LONG_TITLE}.md").write_text(_normal_txt(), encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick", target_folder="AI",
        )
        assert status == "saved" and date and len(date) == 6
        assert calls["n"] == 2
        assert len(list((tmp_path / "Vault" / "AI").glob("*.md"))) == 1


class TestVerifyContentNearEmpty:
    """--verify-content 对账：正文近空被报告（含无 fm 形状），正常/真短文不误报"""

    def _setup(self, tmp_path, monkeypatch, rows):
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        db = tmp_path / "db.sqlite3"
        monkeypatch.setattr(saver, "DB_FILE", str(db))
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, "
            "knowledge_base TEXT, obsidian_saved INTEGER, obsidian_saved_at TEXT)"
        )
        now = datetime.now().isoformat(timespec="seconds")
        con.executemany(
            "INSERT INTO articles VALUES (?,?,?,?,?)",
            [(id_, title, kb, 1, now) for id_, title, kb in rows],
        )
        con.commit()
        con.close()
        return vault, clippings

    def test_near_empty_reported(self, tmp_path, monkeypatch, capsys):
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内渲染失败的文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内渲染失败的文章标题.md").write_text(WIDGET_ONLY_TXT, encoding="utf-8")
        n = saver.verify_saved_content(days=30)
        assert n == 1
        out = capsys.readouterr().out
        assert "id=1" in out and "正文近空" in out

    def test_no_frontmatter_near_empty_reported(self, tmp_path, monkeypatch, capsys):
        """无 fm 渲染失败形状（1 图 + widget/chrome，文件 >200B）：对账口径不要求
        fm，必须报出——DB 标 saved 而文件内容近空正是异常"""
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内无fm渲染失败文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内无fm渲染失败文章标题.md").write_text(
            '\n![图** **片](https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg&tp=webp&wxfrom=5&wx_lazy=1#imgIndex=1)\n\n'
            + '**微信扫一扫赞赏作者**\n\n赠予作者 其它金额\n\n最低赞赏 ¥0\n\n'
            + "\n\n".join(str(d) for d in range(10)) + '\n\n微信扫一扫 使用小程序\n',
            encoding="utf-8")
        n = saver.verify_saved_content(days=30)
        assert n == 1
        out = capsys.readouterr().out
        assert "正文近空" in out and "1 图" in out

    def test_image_post_not_reported(self, tmp_path, monkeypatch, capsys):
        """图片帖（简街 3 图/36 字）：与守卫同口径豁免，不挂对账异常；
        但会进**信息级清单**（12-09 评审 IMP-1 的可见性设计）"""
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内简街图片帖文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内简街图片帖文章标题.md").write_text(IMAGE_POST_TXT, encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0
        out = capsys.readouterr().out
        assert "篇异常" not in out and "正文近空（" not in out   # 不计异常
        assert "图片帖豁免" in out and "id=1" in out              # 进信息级清单

    def test_real_short_article_not_reported(self, tmp_path, monkeypatch, capsys):
        """140 字真短文（阈值边界下紧邻的合法形态）不误报"""
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内真短文的文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内真短文的文章标题.md").write_text(_real_short_txt(140), encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0

    def test_normal_article_not_reported(self, tmp_path, monkeypatch):
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内完好文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内完好文章标题.md").write_text(_normal_txt(), encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0

    def test_read_failure_reported_as_io_error_not_near_empty(self, tmp_path, monkeypatch, capsys):
        """读失败（stat 可用、read 抛 OSError）按「文件无法读取」单列，不冒充
        「正文近空 0 字/0 图」误导运维方向（12-09 评审 MIN-1/M9：旧实现折叠成
        空串且 docstring 与行为相反）"""
        import os
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内读失败文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        # 0o000 文件：stat（size≥200B 过字节闸）可用、read_text 抛 PermissionError
        f = kb / "260101 窗口内读失败文章标题.md"
        f.write_text("占位正文。" * 80, encoding="utf-8")   # >200B
        os.chmod(f, 0o000)
        try:
            n = saver.verify_saved_content(days=30)
            assert n == 1
            out = capsys.readouterr().out
            assert "文件无法读取" in out
            assert "正文近空" not in out
        finally:
            os.chmod(f, 0o644)  # 还原权限，tmp 清理不受影响但保持卫生

    def test_image_exempt_listed_as_info_not_anomaly(self, tmp_path, monkeypatch, capsys):
        """恰 2 图近空（豁免边界）：不计异常、退出码口径不变，但进信息级清单
        （12-09 评审 IMP-1：渲染失败剪藏 Gromov 71 字/7 图与图片帖同形状，
        给「日后自行取舍」抓手；变异 M4c 曾存活——本用例击杀之）"""
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内恰两图近空文章标题", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        two_imgs = re.sub(r'!\[[^\]]*\]\([^)]*\)\s*', '', IMAGE_POST_TXT, count=1)
        assert saver._body_image_count(two_imgs) == 2
        (kb / "260101 窗口内恰两图近空文章标题.md").write_text(two_imgs, encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0
        out = capsys.readouterr().out
        assert "图片帖豁免" in out and "id=1" in out
        assert "篇异常" not in out

    def test_best_candidate_is_largest_file(self, tmp_path, monkeypatch, capsys):
        """同名多份候选取**最大**文件判（信息保留最全）：小的近空副本不干扰
        （变异 M20 min/max 交换曾存活——本用例击杀之）"""
        vault, _ = self._setup(tmp_path, monkeypatch, [(1, "窗口内双候选文章标题甲", "AI")])
        kb = vault / "AI"
        kb.mkdir()
        (kb / "260101 窗口内双候选文章标题甲.md").write_text(_normal_txt(), encoding="utf-8")
        (kb / "260101 窗口内双候选文章标题甲 - 副本.md").write_text(WIDGET_ONLY_TXT, encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0
        assert "篇异常" not in capsys.readouterr().out


class TestReclaimSkipsNearEmpty:
    """reclaim 旁路：晚到的近空剪藏不得被「文件名=标题」回收标 saved（I-2 同构）"""

    def test_near_empty_not_reclaimed_normal_still_is(self, temp_db, tmp_path, monkeypatch, capsys):
        vault = tmp_path / "Vault"
        clip_dir = vault / "Clippings"
        (vault / "AI").mkdir(parents=True)
        clip_dir.mkdir()
        monkeypatch.setattr(saver, "VAULT_DIR", vault)
        monkeypatch.setattr(saver, "CLIPPINGS_DIR", clip_dir)
        import reclaim_clippings as rc
        monkeypatch.setattr(rc, "VAULT_DIR", vault)
        monkeypatch.setattr(rc, "CLIPPINGS_DIR", clip_dir)
        from ima_common import init_database
        init_database()
        con = sqlite3.connect(temp_db)
        con.executemany(
            "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
            "VALUES (?,?,?,?,?)",
            [
                ("https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=SA", "测试近空文章甲", "AI", "success", 0),
                ("https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=SB", "测试正常文章乙", "AI", "success", 0),
            ])
        con.commit()
        con.close()
        # 文件名=标题（reclaim 认领判据）：甲是近空渲染失败剪藏、乙有正文
        (clip_dir / "测试近空文章甲.md").write_text(WIDGET_ONLY_TXT, encoding="utf-8")
        (clip_dir / "测试正常文章乙.md").write_text(_normal_txt(), encoding="utf-8")

        monkeypatch.setattr("sys.argv", ["reclaim_clippings.py", "--apply"])
        rc.main()
        con = sqlite3.connect(saver.DB_FILE)
        saved = {r[0]: r[1] for r in con.execute("SELECT title, obsidian_saved FROM articles")}
        con.close()
        assert saved["测试近空文章甲"] == 0                   # 近空不得被标 saved
        assert saved["测试正常文章乙"] == 1                   # 正常文件照常回收
        assert (clip_dir / "测试近空文章甲.md").exists()      # 留 Clippings 不动
        assert not (clip_dir / "测试正常文章乙.md").exists()
        out = capsys.readouterr().out
        assert "正文近空" in out and "不回收" in out
        assert '"near_empty_skipped": 1' in out

    def test_image_post_still_reclaimed(self, temp_db, tmp_path, monkeypatch, capsys):
        """reclaim 层图片豁免（≥2 图放行）：简街形状图片帖应**照常回收**——
        豁免口径三层一致（12-09 评审：变异「仅 reclaim 禁豁免/退化为要求 fm」
        曾全量存活，无专门断言「reclaim 层图片帖应回收」的用例）"""
        vault = tmp_path / "Vault"
        clip_dir = vault / "Clippings"
        (vault / "AI").mkdir(parents=True)
        clip_dir.mkdir()
        monkeypatch.setattr(saver, "VAULT_DIR", vault)
        monkeypatch.setattr(saver, "CLIPPINGS_DIR", clip_dir)
        import reclaim_clippings as rc
        monkeypatch.setattr(rc, "VAULT_DIR", vault)
        monkeypatch.setattr(rc, "CLIPPINGS_DIR", clip_dir)
        from ima_common import init_database
        init_database()
        con = sqlite3.connect(temp_db)
        con.execute(
            "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
            "VALUES ('https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=SC', "
            "'测试图片帖文章丙', 'AI', 'success', 0)")
        con.commit()
        con.close()
        # 文件名=标题（reclaim 认领判据）：近空但 3 图 → 豁免放行
        (clip_dir / "测试图片帖文章丙.md").write_text(IMAGE_POST_TXT, encoding="utf-8")

        monkeypatch.setattr("sys.argv", ["reclaim_clippings.py", "--apply"])
        rc.main()
        con = sqlite3.connect(saver.DB_FILE)
        saved = con.execute("SELECT obsidian_saved FROM articles WHERE title='测试图片帖文章丙'").fetchone()[0]
        con.close()
        assert saved == 1                                  # 图片帖被回收标 saved
        assert not (clip_dir / "测试图片帖文章丙.md").exists()  # 已移入 KB
        assert len(list((vault / "AI").glob("*.md"))) == 1
        assert '"near_empty_skipped": 0' in capsys.readouterr().out
