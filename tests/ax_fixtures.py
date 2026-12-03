"""共享 AX 脱落/健康窗口形态常量（供 wedge 防护、轻量复活、分页探测测试复用）。

集中维护单一口径，防止各测试套件对仅菜单栏形态 / 空树形态 / 健康树形态的定义
各自漂移（评审 M7）。
"""

# 仅菜单栏形态：有 AXMenuBar/AXMenuItem、无 AXStaticText，element_count 仍 >100
WEDGED_MD = (
    "- [0] AXMenuBar\n"
    "  - [1] AXMenuBarItem \"Apple\"\n"
    "    - [2] AXMenuItem \"关于本机\"\n"
)
WEDGED_STATE = {"element_count": 262, "tree_markdown": WEDGED_MD}

# 空树形态（2026-10-02 实证）：主窗原位 AX 持续死亡——element_count == 0
EMPTY_TREE_STATE = {"element_count": 0, "tree_markdown": ""}

HEALTHY_MD = (
    "- [0] AXWindow \"AI\"\n"
    "- [12] AXStaticText = \"个人知识库\"\n"
)
HEALTHY_STATE = {"element_count": 500, "tree_markdown": HEALTHY_MD}


def make_healthy_md(kb_name: str) -> str:
    """构造带指定知识库标题的健康 AX 树文本。"""
    return (
        f"- [0] AXWindow \"{kb_name}\"\n"
        f"- [12] AXStaticText = \"个人知识库\"\n"
        f"- [14] AXStaticText = \"{kb_name}\"\n"
    )
