"""按已知的 Windows 可执行程序名自动归类，未识别应用保持未知。"""

PRODUCTIVITY = frozenset({
    "blender", "code", "code - insiders", "cursor", "devenv", "excel", "idea64", "krita",
    "notepad++", "obsidian", "outlook", "photoshop", "powerpnt", "pycharm64", "winword",
    "windowsterminal",
})
ENTERTAINMENT = frozenset({
    "applemusic", "cs2", "dota2", "epicgameslauncher", "foobar2000", "potplayer64",
    "spotify", "steam", "steamwebhelper", "vlc",
})
COMMUNICATION = frozenset({
    "discord", "ms-teams", "qq", "slack", "teams", "wechat", "weixin", "zoom",
})
SYSTEM = frozenset({"explorer", "searchhost", "startmenuexperiencehost"})
APP_PRIOR_VERSION = "role_prior_v1"
ROLE_NAMES = {
    "productivity": "生产力", "entertainment": "娱乐", "communication": "沟通",
    "system": "系统", "unknown": "未知",
}


def app_role(process):
    normalized = str(process).casefold().removesuffix(".exe")
    for role, names in (("productivity", PRODUCTIVITY), ("entertainment", ENTERTAINMENT),
                        ("communication", COMMUNICATION), ("system", SYSTEM)):
        if normalized in names:
            return role
    return "unknown"


def role_log_bias(role, relation):
    """返回三种状态的小幅对数权重，顺序为专注、碎片切换、低活跃。"""
    if relation == "same_context":
        return 0.22, -0.12, 0.0
    if role == "productivity" and relation != "other_context":
        return 0.25, 0.0, -0.10
    if role == "entertainment" and relation == "other_context":
        return -0.16, 0.36, 0.0
    return 0.0, 0.0, 0.0
