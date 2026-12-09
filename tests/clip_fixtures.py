"""空壳/近空守卫测试的共享夹具（非 test_ 模块，12-09 评审 MIN-7：
跨测试模块 `from tests.test_empty_clip_shell import …` 会让两个测试文件强耦合，
被导入文件重命名/移动即打断收集——共享 helper 抽到这里）。"""
import ima_obsidian_saver as saver

# 2026-12-08 生产空壳的逐字节还原（70B）
SHELL_TXT = "---\ntitle:\nsource:\nauthor:\npublished:\ncreated:\ndescription:\ntags:\n---\n"

LONG_TITLE = "足够长的文章标题用于越过认领长度门槛"


def _normal_txt() -> str:
    """合法剪藏：source 有值 + 剥 frontmatter 后正文 >100 字。"""
    return ('---\ntitle: "某文章"\nsource: "https://mp.weixin.qq.com/s/abc123"\n---\n'
            "这是正文内容。" * 20)


def _make_vault(tmp_path, monkeypatch):
    """临时 vault（VAULT_DIR/CLIPPINGS_DIR 指向 tmp），返回 (vault, clippings)。"""
    vault = tmp_path / "Vault"
    clippings = vault / "Clippings"
    clippings.mkdir(parents=True)
    monkeypatch.setattr(saver, "VAULT_DIR", vault)
    monkeypatch.setattr(saver, "CLIPPINGS_DIR", clippings)
    return vault, clippings
