"""便捷解压 V2/V3 设计令牌 (Design Tokens)。

单一事实来源：颜色 / 尺寸 / 字体。
QSS 与自绘控件都从这里取值，禁止在页面里硬编码颜色。

支持 7 套主题：
- classic: light / dark（原有字段值 100% 兼容旧测试）
- monet: monet_waterlilies / monet_giverny / monet_twilight / monet_wallpaper / monet_custom_wallpaper

双轨表面约束（死守铁律 D.1 与 PySide6 颜色合法性）：
- ``card`` 与 ``window`` 永远为 100% 不透明 6 位 ``#RRGGBB``（供原生弹窗与浮层使用）；
- 半透明表面令牌一律使用 Qt 8 位 ``#AARRGGBB`` 格式（严禁 ``rgba(...)``）。
"""
from __future__ import annotations

from dataclasses import dataclass, replace


THEME_REGISTRY: list[tuple[str, str, str, tuple[str, str, str]]] = [
    ("light", "经典浅色", "纯净雾白", ("#F6F8FA", "#0E7490", "#D6EEF5")),
    ("dark", "经典深色", "深邃暗夜", ("#1C2126", "#22B8CF", "#1A3A44")),
    ("monet_waterlilies", "莫奈·睡莲晨雾", "雾蓝灰青", ("#EDF2F7", "#3B7A8C", "#D8C4DC")),
    ("monet_giverny", "莫奈·吉维尼花园", "鼠尾草暖米", ("#F4F3EC", "#4A7C62", "#E8C8B8")),
    ("monet_twilight", "莫奈·暮色鸢尾", "夜幕柔紫", ("#1C1D29", "#8EA4E8", "#4A3F6E")),
    ("monet_wallpaper", "莫奈·壁纸拾色", "随桌面壁纸生成", ("#EEF2F6", "#5A7D9A", "#D4C2D8")),
    ("monet_custom_wallpaper", "自定义壁纸", "导入图片铺底 · 莫奈浅色拾色", ("#E5F4F9", "#017890", "#9EC0E2")),
]

VALID_THEME_IDS: tuple[str, ...] = tuple(item[0] for item in THEME_REGISTRY)


@dataclass(frozen=True)
class Tokens:
    """一套完整主题的颜色与表面令牌。"""

    name: str

    # ---- 窗口与表面（card / window 永远为 100% 不透明 6 位 #RRGGBB） ----
    window_top: str          # 背景渐变起点
    window: str              # 背景渐变中点（不透明）
    window_bottom: str       # 背景渐变终点
    nav: str                 # 左侧导航底色（不透明基色）
    nav_hover: str           # 导航项 hover
    nav_checked: str         # 导航项选中底色
    card: str                # 卡片/原生弹窗表面（不透明）
    card_border: str         # 卡片描边
    header_bg: str           # 表头 / 次级表面
    divider: str             # 分隔线
    row_hover: str           # 行 hover / 禁用表面
    selection: str           # 选中底色

    # ---- 文本 ----
    text: str                # 主文本
    text2: str               # 次要文本
    text3: str               # 三级文本 / 占位

    # ---- 强调色 ----
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_text: str         # 强调色之上的文字
    accent_tint: str         # 淡强调底

    # ---- 输入控件 ----
    control: str
    control_border: str
    control_hover: str
    control_pressed: str

    # ---- 语义状态 ----
    success: str
    success_bg: str
    danger: str
    danger_bg: str
    warning: str
    warning_bg: str
    neutral: str
    neutral_bg: str

    # ---- 杂项 ----
    shadow: str
    caption_hover: str       # 标题栏按钮 hover

    # ---- Phase 2 莫奈多主题扩展令牌（均带安全默认值） ----
    is_dark: bool = False
    card_surface: str = ""
    nav_surface: str = ""
    bloom_primary: str = "#00000000"
    bloom_secondary: str = "#00000000"
    card_radius: int = 8
    progress_bar: str = ""
    progress_cell: str = ""
    progress_track: str = ""
    caption_close_hover: str = "#C42B1C"
    caption_close_pressed: str = "#A92716"
    header_plate_surface: str = ""
    header_plate_border: str = ""
    statusbar_surface: str = ""
    statusbar_border: str = ""
    drop_card_border: str = ""
    drop_card_border_width: int = 2

    def __post_init__(self) -> None:
        if not self.card_surface:
            object.__setattr__(self, "card_surface", self.card)
        if not self.nav_surface:
            object.__setattr__(self, "nav_surface", self.nav)
        if not self.progress_bar:
            object.__setattr__(self, "progress_bar", self.accent)
        if not self.progress_cell:
            object.__setattr__(self, "progress_cell", self.success)
        if not self.progress_track:
            object.__setattr__(self, "progress_track", self.divider)
        if not self.header_plate_surface:
            object.__setattr__(self, "header_plate_surface", self.card_surface)
        if not self.header_plate_border:
            object.__setattr__(self, "header_plate_border", self.card_border)
        if not self.statusbar_surface:
            object.__setattr__(self, "statusbar_surface", self.card_surface)
        if not self.statusbar_border:
            object.__setattr__(self, "statusbar_border", self.card_border)
        if not self.drop_card_border:
            object.__setattr__(self, "drop_card_border", self.card_border)


LIGHT = Tokens(
    name="light",
    window_top="#FAFDFF",
    window="#F4F9FD",
    window_bottom="#E8F1FA",
    nav="#F3F9FD",
    nav_hover="#EAF3FB",
    nav_checked="#E4F2F8",
    card="#FFFFFF",
    card_border="#DCE7F1",
    header_bg="#F6FAFD",
    divider="#E7EFF6",
    row_hover="#F7FBFE",
    selection="#EAF5F9",
    text="#16212B",
    text2="#52616F",
    text3="#7E8D9A",
    accent="#0E7490",
    accent_hover="#1483A0",
    accent_pressed="#0A5A70",
    accent_text="#FFFFFF",
    accent_tint="#E6F4F8",
    control="#FFFFFF",
    control_border="#C9D8E5",
    control_hover="#F5FAFD",
    control_pressed="#EEF4FA",
    success="#0F7B0F",
    success_bg="#DFF6DD",
    danger="#C42B1C",
    danger_bg="#FDE7E9",
    warning="#9D5D00",
    warning_bg="#FFF4CE",
    neutral="#5D5D5D",
    neutral_bg="#EEF2F6",
    shadow="#B9CBD9",
    caption_hover="#E7F0F7",
    is_dark=False,
    card_surface="#FFFFFF",
    nav_surface="#F3F9FD",
    bloom_primary="#00000000",
    bloom_secondary="#00000000",
    card_radius=8,
    progress_bar="#0E7490",
    progress_cell="#228B5B",
    progress_track="#E2ECF4",
    caption_close_hover="#C42B1C",
    caption_close_pressed="#A92716",
    header_plate_surface="#FFFFFF",
    header_plate_border="#DCE7F1",
    statusbar_surface="#FFFFFF",
    statusbar_border="#DCE7F1",
    drop_card_border="#DCE7F1",
    drop_card_border_width=2,
)


DARK = Tokens(
    name="dark",
    window_top="#242C32",
    window="#1E2429",
    window_bottom="#191F24",
    nav="#1B2228",
    nav_hover="#242C33",
    nav_checked="#1B3A42",
    card="#262E34",
    card_border="#3A464F",
    header_bg="#20272D",
    divider="#344048",
    row_hover="#2B353C",
    selection="#1B3A42",
    text="#F4F8FA",
    text2="#C3CDD4",
    text3="#8C9AA4",
    accent="#5BC8D8",
    accent_hover="#74D4E1",
    accent_pressed="#45B3C3",
    accent_text="#071A1F",
    accent_tint="#17343B",
    control="#2B343B",
    control_border="#46545E",
    control_hover="#323D45",
    control_pressed="#3A464F",
    success="#6CCB5F",
    success_bg="#1E3A20",
    danger="#FF99A4",
    danger_bg="#3A1F22",
    warning="#E8C36A",
    warning_bg="#332A18",
    neutral="#C5C5C5",
    neutral_bg="#2E363C",
    shadow="#0B0F12",
    caption_hover="#323D45",
    is_dark=True,
    card_surface="#262E34",
    nav_surface="#1B2228",
    bloom_primary="#00000000",
    bloom_secondary="#00000000",
    card_radius=8,
    progress_bar="#5BC8D8",
    progress_cell="#47A876",
    progress_track="#334049",
    caption_close_hover="#C42B1C",
    caption_close_pressed="#A92716",
    header_plate_surface="#262E34",
    header_plate_border="#3A464F",
    statusbar_surface="#262E34",
    statusbar_border="#3A464F",
    drop_card_border="#3A464F",
    drop_card_border_width=2,
)


MONET_WATERLILIES = Tokens(
    name="monet_waterlilies",
    window_top="#F4F8FB",
    window="#EDF2F7",
    window_bottom="#E5E9F1",
    nav="#E8EFF5",
    nav_hover="#DCE7F0",
    nav_checked="#D2E3EE",
    card="#F9FBFD",
    card_border="#CFDCE6",
    header_bg="#EDF3F8",
    divider="#DCE5EE",
    row_hover="#EBF2F8",
    selection="#D7E7F1",
    text="#1A2733",
    text2="#4A5D6E",
    text3="#6E8091",
    accent="#3B7A8C",
    accent_hover="#316A7B",
    accent_pressed="#265766",
    accent_text="#FFFFFF",
    accent_tint="#DDECF0",
    control="#FBFDFE",
    control_border="#C1D2DF",
    control_hover="#F1F7FA",
    control_pressed="#E4EEF4",
    success="#256D56",
    success_bg="#D9EDE5",
    danger="#A83846",
    danger_bg="#F5DFE3",
    warning="#8C5B1A",
    warning_bg="#F6EAD5",
    neutral="#50606E",
    neutral_bg="#E3EBF1",
    shadow="#B4C6D4",
    caption_hover="#DDE7F0",
    is_dark=False,
    card_surface="#D8F9FBFD",
    nav_surface="#B8E8EFF5",
    bloom_primary="#387CA8B8",
    bloom_secondary="#2EC8B0D4",
    card_radius=8,
    progress_bar="#3B7A8C",
    progress_cell="#358F73",
    progress_track="#D8E4ED",
    caption_close_hover="#C42B1C",
    caption_close_pressed="#A92716",
    header_plate_surface="#D8F9FBFD",
    header_plate_border="#CFDCE6",
    statusbar_surface="#D8F9FBFD",
    statusbar_border="#CFDCE6",
    drop_card_border="#CFDCE6",
    drop_card_border_width=2,
)


MONET_GIVERNY = Tokens(
    name="monet_giverny",
    window_top="#F8F7F2",
    window="#F4F3EC",
    window_bottom="#EAE6DA",
    nav="#EEECE2",
    nav_hover="#E5E3D6",
    nav_checked="#DCE5DC",
    card="#FCFBF7",
    card_border="#D8D7CA",
    header_bg="#F2F0E7",
    divider="#E3E0D4",
    row_hover="#EFECE2",
    selection="#DCE7DF",
    text="#222B24",
    text2="#525F54",
    text3="#78857A",
    accent="#4A7C62",
    accent_hover="#3E6B53",
    accent_pressed="#315843",
    accent_text="#FFFFFF",
    accent_tint="#DFECE4",
    control="#FDFCF9",
    control_border="#C9CABB",
    control_hover="#F5F3EC",
    control_pressed="#EAE7DC",
    success="#2E6F4E",
    success_bg="#DAEBE0",
    danger="#A9403C",
    danger_bg="#F4E0DF",
    warning="#8E5C1B",
    warning_bg="#F5E9D3",
    neutral="#58635A",
    neutral_bg="#E7E6DC",
    shadow="#C8C4B4",
    caption_hover="#E6E3D7",
    is_dark=False,
    card_surface="#D8FCFBF7",
    nav_surface="#B8EEECE2",
    bloom_primary="#347A9E84",
    bloom_secondary="#30E0B8A0",
    card_radius=8,
    progress_bar="#4A7C62",
    progress_cell="#4D8C6A",
    progress_track="#E0DFD3",
    caption_close_hover="#C42B1C",
    caption_close_pressed="#A92716",
    header_plate_surface="#D8FCFBF7",
    header_plate_border="#D8D7CA",
    statusbar_surface="#D8FCFBF7",
    statusbar_border="#D8D7CA",
    drop_card_border="#D8D7CA",
    drop_card_border_width=2,
)


MONET_TWILIGHT = Tokens(
    name="monet_twilight",
    window_top="#212231",
    window="#1C1D29",
    window_bottom="#171824",
    nav="#191A26",
    nav_hover="#242638",
    nav_checked="#2A2E47",
    card="#252736",
    card_border="#3A3D54",
    header_bg="#1F2130",
    divider="#32354A",
    row_hover="#2A2D40",
    selection="#2E3350",
    text="#ECEEF7",
    text2="#B8BED4",
    text3="#858CA6",
    accent="#8EA4E8",
    accent_hover="#A2B5F0",
    accent_pressed="#778FDB",
    accent_text="#111422",
    accent_tint="#282E4A",
    control="#2A2C3E",
    control_border="#454964",
    control_hover="#32354A",
    control_pressed="#3B3F58",
    success="#7AD1A6",
    success_bg="#203831",
    danger="#F09BA8",
    danger_bg="#3C232C",
    warning="#E8C778",
    warning_bg="#3A3220",
    neutral="#B9BFD4",
    neutral_bg="#2F3246",
    shadow="#0D0E16",
    caption_hover="#31344A",
    is_dark=True,
    card_surface="#C4252736",
    nav_surface="#C0191A26",
    bloom_primary="#3A6E82C8",
    bloom_secondary="#34685094",
    card_radius=8,
    progress_bar="#8EA4E8",
    progress_cell="#5AB892",
    progress_track="#343850",
    caption_close_hover="#C42B1C",
    caption_close_pressed="#A92716",
    header_plate_surface="#C4252736",
    header_plate_border="#3A3D54",
    statusbar_surface="#C4252736",
    statusbar_border="#3A3D54",
    drop_card_border="#3A3D54",
    drop_card_border_width=2,
)


# V2 与基础令牌共用同一套名称；保留别名以便测试/外部引用。
V2_LIGHT = replace(LIGHT, name="v2-light")
V2_DARK = replace(DARK, name="v2-dark")

DEFAULT_TOKENS = V2_LIGHT


# ---- 尺寸常量（非颜色，供布局代码引用） ----
TITLE_BAR_HEIGHT = 40
NAV_WIDTH = 216
NAV_COLLAPSED_WIDTH = 48
NAV_COLLAPSE_THRESHOLD = 1008
STATUS_BAR_HEIGHT = 36
PAGE_MARGIN = 24
CONTENT_MAX_WIDTH = 960
CONTROL_HEIGHT = 32
SETTING_ROW_HEIGHT = 64
TABLE_ROW_HEIGHT = 44
TABLE_HEADER_HEIGHT = 36
CARD_RADIUS = 8
DIALOG_WIDTH = 440

FONT_FAMILIES = [
    "Segoe UI Variable Text",
    "Microsoft YaHei UI",
    "Segoe UI",
    "sans-serif",
]
MONO_FAMILIES = ["Cascadia Mono", "Consolas", "Courier New", "monospace"]


def tokens_for(name: str) -> Tokens:
    """按主题 ID 或旧别名取主题；未知名称回退经典浅色。"""
    key = str(name or "").strip().lower()
    if key in ("dark", "v2-dark"):
        return V2_DARK
    if key in ("light", "v2-light"):
        return V2_LIGHT
    if key == "monet_waterlilies":
        return MONET_WATERLILIES
    if key == "monet_giverny":
        return MONET_GIVERNY
    if key == "monet_twilight":
        return MONET_TWILIGHT
    if key == "monet_wallpaper":
        from ui.theme.monet import build_wallpaper_monet_tokens

        return build_wallpaper_monet_tokens()
    if key == "monet_custom_wallpaper":
        from ui.theme.monet import build_custom_wallpaper_monet_tokens

        return build_custom_wallpaper_monet_tokens()
    return V2_LIGHT
