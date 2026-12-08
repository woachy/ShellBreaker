"""莫奈动态壁纸拾色引擎（纯标准库 math + QImage，零第三方依赖）。

核心链路：
1. 通过 Windows ``SystemParametersInfoW(SPI_GETDESKWALLPAPER)`` 读取桌面壁纸路径
   （回退 ``%APPDATA%\\Microsoft\\Windows\\Themes\\TranscodedWallpaper``）；
2. 用 ``QImage`` 缩放至 ``48x48``，在 **OKLCH** 感知均匀色彩空间内滤除极暗/过曝/无彩色点，
   构建 36 桶色度加权直方图提取主色相 H1 与伴色相 H2（单色调壁纸自动取 ``(H1 + 38°) % 360°``）；
3. 若壁纸缺失或为纯灰/纯黑桌面，回退注册表 ``DWM\\ColorizationColor``，再兜底睡莲默认色相；
4. 按系统 ``AppsUseLightTheme``（或显式 ``prefer_dark``）与莫奈低色度钳制曲线生成完整 ``Tokens``，
   严格保证正文与强调色达到 WCAG AA (>= 4.5:1) 对比度，且 ``card``/``window`` 100% 不透明 6 位 ``#RRGGBB``；
5. 按 ``(壁纸路径, mtime_ns, is_dark)`` 缓存，命中耗时 < 2ms。
"""
from __future__ import annotations

import ctypes
import dataclasses
import math
import os
import sys
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from ui.theme.tokens import Tokens

_SPI_GETDESKWALLPAPER = 0x0073
_DEFAULT_HUES: tuple[float, float] = (205.0, 290.0)
_CUSTOM_DEFAULT_HUES: tuple[float, float] = (218.0, 250.0)
_HIST_BUCKETS = 36
_MIN_SECONDARY_DIST_DEG = 30.0
_MIN_SECONDARY_RATIO = 0.15
_STAT_TTL_SECONDS = 2.0

# 缓存键 (path, mtime_ns, is_dark) -> Tokens，以及短时热缓存避免重复 Win32 SPI I/O
_WALLPAPER_TOKENS_CACHE: dict[tuple[str, int, bool], Tokens] = {}
_HOT_CACHE_KEY_BY_DARK: dict[bool, tuple[float, tuple[str, int, bool]]] = {}
_CUSTOM_HUES_CACHE: dict[tuple[str, int], Optional[tuple[float, float]]] = {}
_CUSTOM_TOKENS_CACHE: dict[tuple[str, int], Tokens] = {}


# ==================== OKLCH 色彩空间数学 ====================


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x) if x != 0.0 else 0.0


def _srgb_channel_to_linear(c: float) -> float:
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb_channel(c: float) -> float:
    if c <= 0.0:
        return 0.0
    if c >= 1.0:
        return 1.0
    if c <= 0.0031308:
        return 12.92 * c
    return 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _rgb_to_oklch(r8: int, g8: int, b8: int) -> tuple[float, float, float]:
    """将 sRGB (0..255) 转为 OKLCH (L in [0,1], C >= 0, H in [0,360))。"""
    r = _srgb_channel_to_linear(r8 / 255.0)
    g = _srgb_channel_to_linear(g8 / 255.0)
    b = _srgb_channel_to_linear(b8 / 255.0)

    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = _cbrt(l)
    m_ = _cbrt(m)
    s_ = _cbrt(s)

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_

    C = math.hypot(a, b_)
    H = math.degrees(math.atan2(b_, a)) % 360.0
    return L, C, H


def _oklch_to_linear_rgb(L: float, C: float, H: float) -> tuple[float, float, float]:
    rad = math.radians(H)
    a = C * math.cos(rad)
    b_ = C * math.sin(rad)

    l_ = L + 0.3963377774 * a + 0.2158037573 * b_
    m_ = L - 0.1055613458 * a - 0.0638541728 * b_
    s_ = L - 0.0894841775 * a - 1.2914855480 * b_

    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
    b = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    return r, g, b


def _in_srgb_gamut(r: float, g: float, b: float) -> bool:
    eps = 1e-4
    return (-eps <= r <= 1.0 + eps) and (-eps <= g <= 1.0 + eps) and (-eps <= b <= 1.0 + eps)


def _oklch_to_rgb8(L: float, C: float, H: float) -> tuple[int, int, int]:
    """将 OKLCH 转为 sRGB (0..255)，超出色域时二分缩减色度以保持明度与色相稳定。"""
    L_c = max(0.0, min(1.0, L))
    C_c = max(0.0, C)
    H_c = H % 360.0

    r, g, b = _oklch_to_linear_rgb(L_c, C_c, H_c)
    if not _in_srgb_gamut(r, g, b) and C_c > 0.0:
        lo, hi = 0.0, C_c
        for _ in range(12):
            mid = (lo + hi) * 0.5
            mr, mg, mb = _oklch_to_linear_rgb(L_c, mid, H_c)
            if _in_srgb_gamut(mr, mg, mb):
                lo = mid
            else:
                hi = mid
        r, g, b = _oklch_to_linear_rgb(L_c, lo, H_c)

    r8 = max(0, min(255, int(round(_linear_to_srgb_channel(r) * 255.0))))
    g8 = max(0, min(255, int(round(_linear_to_srgb_channel(g) * 255.0))))
    b8 = max(0, min(255, int(round(_linear_to_srgb_channel(b) * 255.0))))
    return r8, g8, b8


def _oklch_hex(L: float, C: float, H: float, alpha: Optional[int] = None) -> str:
    """将 OKLCH 转为 6 位 #RRGGBB 或 Qt 8 位 #AARRGGBB。"""
    r8, g8, b8 = _oklch_to_rgb8(L, C, H)
    if alpha is None:
        return f"#{r8:02X}{g8:02X}{b8:02X}"
    a8 = max(0, min(255, int(alpha)))
    return f"#{a8:02X}{r8:02X}{g8:02X}{b8:02X}"


def _with_alpha(hex_rgb: str, alpha: int) -> str:
    """将 6 位 #RRGGBB 包装为 Qt 8 位 #AARRGGBB。"""
    raw = hex_rgb.lstrip("#")
    if len(raw) == 8:
        raw = raw[2:]
    a8 = max(0, min(255, int(alpha)))
    return f"#{a8:02X}{raw.upper()}"


def _hex_to_rgb8(hex_color: str) -> tuple[int, int, int]:
    raw = hex_color.lstrip("#")
    if len(raw) == 8:
        raw = raw[2:]
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _relative_luminance(hex_color: str) -> float:
    r8, g8, b8 = _hex_to_rgb8(hex_color)
    r = _srgb_channel_to_linear(r8 / 255.0)
    g = _srgb_channel_to_linear(g8 / 255.0)
    b = _srgb_channel_to_linear(b8 / 255.0)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    ya = _relative_luminance(hex_a)
    yb = _relative_luminance(hex_b)
    hi = max(ya, yb)
    lo = min(ya, yb)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast_hex(
    L: float,
    C: float,
    H: float,
    bg_hex: str,
    min_ratio: float = 4.5,
    darken: bool = True,
) -> str:
    """在保持色相 H 下微调明度 L，严格保证与背景 bg_hex 对比度 >= min_ratio。"""
    candidate = _oklch_hex(L, C, H)
    if _contrast_ratio(candidate, bg_hex) >= min_ratio:
        return candidate

    cur_L = L
    step = -0.025 if darken else 0.025
    for _ in range(40):
        cur_L = max(0.06, min(0.98, cur_L + step))
        candidate = _oklch_hex(cur_L, C, H)
        if _contrast_ratio(candidate, bg_hex) >= min_ratio:
            return candidate
        if cur_L <= 0.06 or cur_L >= 0.98:
            break

    # 极端兜底：压低色度以确保达标
    return _oklch_hex(0.12 if darken else 0.96, min(C, 0.02), H)


def _hue_distance(h1: float, h2: float) -> float:
    diff = abs((h1 - h2) % 360.0)
    return min(diff, 360.0 - diff)


def _blend_hue(h1: float, h2: float, t: float) -> float:
    diff = ((h2 - h1 + 540.0) % 360.0) - 180.0
    return (h1 + diff * t) % 360.0


# ==================== Windows 壁纸与系统外观查询 ====================


def _get_windows_wallpaper_path() -> Optional[Path]:
    """读取 Windows 当前壁纸路径，失败回退 TranscodedWallpaper。"""
    if sys.platform == "win32":
        try:
            buf = ctypes.create_unicode_buffer(512)
            ok = ctypes.windll.user32.SystemParametersInfoW(_SPI_GETDESKWALLPAPER, 512, buf, 0)
            if ok and buf.value:
                p = Path(buf.value.strip())
                if p.is_file():
                    return p
        except Exception:
            pass

        appdata = os.environ.get("APPDATA", "")
        if appdata:
            transcoded = Path(appdata) / "Microsoft" / "Windows" / "Themes" / "TranscodedWallpaper"
            if transcoded.is_file():
                return transcoded
    return None


def _read_dwm_colorization_rgb() -> Optional[tuple[int, int, int]]:
    """从注册表读取 Windows DWM 主题色，作为无壁纸/纯色桌面回退。"""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\DWM",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "ColorizationColor")
            argb = int(val) & 0xFFFFFFFF
            r = (argb >> 16) & 0xFF
            g = (argb >> 8) & 0xFF
            b = argb & 0xFF
            return r, g, b
    except Exception:
        return None


def _detect_system_prefer_dark() -> bool:
    """读取 Windows 注册表 AppsUseLightTheme 判断系统深浅色偏好（默认浅色 False）。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except Exception:
        return False


# ==================== 36 桶色度加权直方图拾色 ====================


def _extract_hues_from_image(image_path: Path) -> Optional[tuple[float, float]]:
    """使用 QImage 缩放至 48x48，在 OKLCH 空间提取主色相 H1 与伴色相 H2。"""
    img = QImage(str(image_path))
    if img.isNull():
        return None

    scaled = img.scaled(
        48,
        48,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )
    if scaled.isNull():
        return None
    if scaled.format() != QImage.Format.Format_ARGB32:
        scaled = scaled.convertToFormat(QImage.Format.Format_ARGB32)

    bucket_w = [0.0] * _HIST_BUCKETS
    bucket_sin = [0.0] * _HIST_BUCKETS
    bucket_cos = [0.0] * _HIST_BUCKETS

    width = scaled.width()
    height = scaled.height()
    for y in range(height):
        for x in range(width):
            px = scaled.pixel(x, y)
            r8 = (px >> 16) & 0xFF
            g8 = (px >> 8) & 0xFF
            b8 = px & 0xFF
            L, C, H = _rgb_to_oklch(r8, g8, b8)
            # 滤除极暗、过曝与无彩色灰点
            if L < 0.14 or L > 0.94 or C < 0.035:
                continue
            # 中明度与高色度权重更高
            weight = C * (1.0 - 0.55 * abs(L - 0.55))
            if weight <= 0.0:
                continue
            b_idx = int(H // 10.0) % _HIST_BUCKETS
            rad = math.radians(H)
            bucket_w[b_idx] += weight
            bucket_sin[b_idx] += weight * math.sin(rad)
            bucket_cos[b_idx] += weight * math.cos(rad)

    total_w = sum(bucket_w)
    if total_w <= 1e-6:
        return None

    # 1. 找到主峰桶及邻近 3 桶圆均值 -> H1
    p1 = max(range(_HIST_BUCKETS), key=lambda i: bucket_w[i])
    p1_weight = bucket_w[p1]
    if p1_weight <= 1e-6:
        return None

    s1 = sum(bucket_sin[(p1 + d) % _HIST_BUCKETS] for d in (-1, 0, 1))
    c1 = sum(bucket_cos[(p1 + d) % _HIST_BUCKETS] for d in (-1, 0, 1))
    h1 = (math.degrees(math.atan2(s1, c1)) % 360.0) if (abs(s1) + abs(c1) > 1e-9) else (p1 * 10.0 + 5.0)

    # 2. 寻找与 H1 色相差 >= 30° 且权重 >= 15% 主峰的次峰 -> H2
    p2 = -1
    p2_weight = 0.0
    for idx in range(_HIST_BUCKETS):
        center_h = idx * 10.0 + 5.0
        if _hue_distance(center_h, h1) < _MIN_SECONDARY_DIST_DEG:
            continue
        if bucket_w[idx] > p2_weight:
            p2_weight = bucket_w[idx]
            p2 = idx

    if p2 >= 0 and p2_weight >= p1_weight * _MIN_SECONDARY_RATIO:
        s2 = sum(bucket_sin[(p2 + d) % _HIST_BUCKETS] for d in (-1, 0, 1))
        c2 = sum(bucket_cos[(p2 + d) % _HIST_BUCKETS] for d in (-1, 0, 1))
        h2 = (math.degrees(math.atan2(s2, c2)) % 360.0) if (abs(s2) + abs(c2) > 1e-9) else (p2 * 10.0 + 5.0)
    else:
        # 单色调壁纸自动取冷暖邻近伴色
        h2 = (h1 + 38.0) % 360.0

    return (h1, h2)


def extract_wallpaper_hues() -> Optional[tuple[float, float]]:
    """提取当前 Windows 壁纸的主色相 H1 与伴色相 H2（度，0..360）。

    若壁纸不可用或为无彩色纯灰，回退注册表 ``DWM\\ColorizationColor``；
    仍不可用时返回 ``None``（由调用方回退默认睡莲色相）。
    """
    wp = _get_windows_wallpaper_path()
    if wp is not None:
        hues = _extract_hues_from_image(wp)
        if hues is not None:
            return hues

    dwm_rgb = _read_dwm_colorization_rgb()
    if dwm_rgb is not None:
        _, C, H = _rgb_to_oklch(*dwm_rgb)
        if C >= 0.02:
            return (H, (H + 38.0) % 360.0)

    return None


# ==================== 莫奈低色度钳制令牌生成器 ====================


def _build_monet_tokens_from_hues(h1: float, h2: float, is_dark: bool) -> Tokens:
    """将 (H1, H2) 投入莫奈低色度钳制曲线，产出符合 WCAG AA 对比度与双轨表面约束的 Tokens。"""
    h1 = h1 % 360.0
    h2 = h2 % 360.0
    h_mix = _blend_hue(h1, h2, 0.25)

    if not is_dark:
        # ---- 莫奈浅色体系：底色 L≈0.96, C≈0.018；强调色 C≈0.095 ----
        window_top = _oklch_hex(0.976, 0.013, h1)
        window = _oklch_hex(0.958, 0.018, h1)
        window_bottom = _oklch_hex(0.934, 0.020, h_mix)

        nav = _oklch_hex(0.946, 0.018, h1)
        nav_surface = _with_alpha(nav, 0xB8)
        nav_hover = _oklch_hex(0.916, 0.022, h1)
        nav_checked = _oklch_hex(0.892, 0.028, h1)

        # card 永远为 100% 不透明 6 位 #RRGGBB
        card = _oklch_hex(0.988, 0.008, h1)
        card_surface = _with_alpha(card, 0xD8)
        card_border = _oklch_hex(0.875, 0.020, h1)
        header_bg = _oklch_hex(0.952, 0.015, h1)
        divider = _oklch_hex(0.902, 0.016, h1)
        row_hover = _oklch_hex(0.942, 0.018, h1)
        selection = _oklch_hex(0.902, 0.030, h1)

        text = _ensure_contrast_hex(0.24, 0.022, h1, card, min_ratio=9.0, darken=True)
        text2 = _ensure_contrast_hex(0.45, 0.024, h1, card, min_ratio=4.6, darken=True)
        text3 = _oklch_hex(0.57, 0.020, h1)

        accent = _ensure_contrast_hex(0.53, 0.095, h1, card, min_ratio=4.5, darken=True)
        accent_hover = _oklch_hex(0.47, 0.098, h1)
        accent_pressed = _oklch_hex(0.41, 0.095, h1)
        accent_text = "#FFFFFF" if _contrast_ratio("#FFFFFF", accent) >= 4.5 else "#141A1F"
        accent_tint = _oklch_hex(0.922, 0.028, h1)

        control = _oklch_hex(0.992, 0.006, h1)
        control_border = _oklch_hex(0.835, 0.022, h1)
        control_hover = _oklch_hex(0.964, 0.014, h1)
        control_pressed = _oklch_hex(0.930, 0.020, h1)

        # 语义胶囊：印象派柔和粉彩底 + WCAG AA 高对比文字
        success_bg = _oklch_hex(0.925, 0.030, 158.0)
        success = _ensure_contrast_hex(0.46, 0.088, 158.0, success_bg, min_ratio=4.7, darken=True)
        danger_bg = _oklch_hex(0.925, 0.030, 18.0)
        danger = _ensure_contrast_hex(0.47, 0.110, 18.0, danger_bg, min_ratio=4.7, darken=True)
        warning_bg = _oklch_hex(0.935, 0.034, 78.0)
        warning = _ensure_contrast_hex(0.48, 0.095, 72.0, warning_bg, min_ratio=4.7, darken=True)
        neutral_bg = _oklch_hex(0.925, 0.014, h1)
        neutral = _ensure_contrast_hex(0.45, 0.020, h1, neutral_bg, min_ratio=4.7, darken=True)

        shadow = _oklch_hex(0.80, 0.024, h1)
        caption_hover = _oklch_hex(0.912, 0.020, h1)

        bloom_primary = _oklch_hex(0.68, 0.085, h1, alpha=0x36)
        bloom_secondary = _oklch_hex(0.74, 0.075, h2, alpha=0x2C)

        progress_bar = accent
        progress_cell = _oklch_hex(0.56, 0.095, 158.0)
        progress_track = _oklch_hex(0.895, 0.018, h1)
    else:
        # ---- 莫奈深色体系：底色 L≈0.19, C≈0.022；强调色 C≈0.095 ----
        window_top = _oklch_hex(0.220, 0.022, h1)
        window = _oklch_hex(0.192, 0.022, h1)
        window_bottom = _oklch_hex(0.168, 0.024, h_mix)

        nav = _oklch_hex(0.180, 0.022, h1)
        nav_surface = _with_alpha(nav, 0xC0)
        nav_hover = _oklch_hex(0.240, 0.025, h1)
        nav_checked = _oklch_hex(0.275, 0.038, h1)

        # card 永远为 100% 不透明 6 位 #RRGGBB
        card = _oklch_hex(0.248, 0.022, h1)
        card_surface = _with_alpha(card, 0xC4)
        card_border = _oklch_hex(0.345, 0.026, h1)
        header_bg = _oklch_hex(0.218, 0.022, h1)
        divider = _oklch_hex(0.305, 0.024, h1)
        row_hover = _oklch_hex(0.278, 0.026, h1)
        selection = _oklch_hex(0.305, 0.044, h1)

        text = _ensure_contrast_hex(0.94, 0.012, h1, card, min_ratio=9.0, darken=False)
        text2 = _ensure_contrast_hex(0.79, 0.018, h1, card, min_ratio=4.6, darken=False)
        text3 = _oklch_hex(0.62, 0.020, h1)

        accent = _ensure_contrast_hex(0.75, 0.095, h1, card, min_ratio=4.5, darken=False)
        accent_hover = _oklch_hex(0.81, 0.092, h1)
        accent_pressed = _oklch_hex(0.68, 0.095, h1)
        accent_text = _ensure_contrast_hex(0.17, 0.020, h1, accent, min_ratio=4.5, darken=True)
        accent_tint = _oklch_hex(0.280, 0.042, h1)

        control = _oklch_hex(0.275, 0.024, h1)
        control_border = _oklch_hex(0.395, 0.028, h1)
        control_hover = _oklch_hex(0.315, 0.026, h1)
        control_pressed = _oklch_hex(0.355, 0.028, h1)

        # 语义胶囊：深宝石柔底 + 柔和亮粉彩文字
        success_bg = _oklch_hex(0.285, 0.036, 158.0)
        success = _ensure_contrast_hex(0.79, 0.095, 158.0, success_bg, min_ratio=4.7, darken=False)
        danger_bg = _oklch_hex(0.285, 0.042, 18.0)
        danger = _ensure_contrast_hex(0.78, 0.100, 18.0, danger_bg, min_ratio=4.7, darken=False)
        warning_bg = _oklch_hex(0.295, 0.036, 78.0)
        warning = _ensure_contrast_hex(0.83, 0.095, 82.0, warning_bg, min_ratio=4.7, darken=False)
        neutral_bg = _oklch_hex(0.295, 0.018, h1)
        neutral = _ensure_contrast_hex(0.79, 0.016, h1, neutral_bg, min_ratio=4.7, darken=False)

        shadow = _oklch_hex(0.11, 0.014, h1)
        caption_hover = _oklch_hex(0.305, 0.024, h1)

        bloom_primary = _oklch_hex(0.54, 0.092, h1, alpha=0x38)
        bloom_secondary = _oklch_hex(0.48, 0.085, h2, alpha=0x30)

        progress_bar = accent
        progress_cell = _oklch_hex(0.69, 0.095, 158.0)
        progress_track = _oklch_hex(0.315, 0.024, h1)

    return Tokens(
        name="monet_wallpaper",
        window_top=window_top,
        window=window,
        window_bottom=window_bottom,
        nav=nav,
        nav_hover=nav_hover,
        nav_checked=nav_checked,
        card=card,
        card_border=card_border,
        header_bg=header_bg,
        divider=divider,
        row_hover=row_hover,
        selection=selection,
        text=text,
        text2=text2,
        text3=text3,
        accent=accent,
        accent_hover=accent_hover,
        accent_pressed=accent_pressed,
        accent_text=accent_text,
        accent_tint=accent_tint,
        control=control,
        control_border=control_border,
        control_hover=control_hover,
        control_pressed=control_pressed,
        success=success,
        success_bg=success_bg,
        danger=danger,
        danger_bg=danger_bg,
        warning=warning,
        warning_bg=warning_bg,
        neutral=neutral,
        neutral_bg=neutral_bg,
        shadow=shadow,
        caption_hover=caption_hover,
        is_dark=is_dark,
        card_surface=card_surface,
        nav_surface=nav_surface,
        bloom_primary=bloom_primary,
        bloom_secondary=bloom_secondary,
        card_radius=8,
        progress_bar=progress_bar,
        progress_cell=progress_cell,
        progress_track=progress_track,
        caption_close_hover="#C42B1C",
        caption_close_pressed="#A92716",
        header_plate_surface=card_surface,
        header_plate_border=card_border,
        statusbar_surface=card_surface,
        statusbar_border=card_border,
        drop_card_border=card_border,
        drop_card_border_width=2,
    )


def _compute_cache_key(is_dark: bool) -> tuple[str, int, bool]:
    wp = _get_windows_wallpaper_path()
    if wp is not None:
        try:
            st = wp.stat()
            return (str(wp), st.st_mtime_ns, is_dark)
        except OSError:
            pass
    dwm_rgb = _read_dwm_colorization_rgb()
    if dwm_rgb is not None:
        packed = (dwm_rgb[0] << 16) | (dwm_rgb[1] << 8) | dwm_rgb[2]
        return ("__dwm__", packed, is_dark)
    return ("__default__", 0, is_dark)


def invalidate_wallpaper_cache() -> None:
    """清空壁纸莫奈令牌缓存，下次构建时强制重新采样桌面或自定义壁纸。"""
    _WALLPAPER_TOKENS_CACHE.clear()
    _HOT_CACHE_KEY_BY_DARK.clear()
    _CUSTOM_HUES_CACHE.clear()
    _CUSTOM_TOKENS_CACHE.clear()


def _app_root_dir() -> Path:
    """返回应用根目录（frozen 态为程序同级目录，源码态为仓库根目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parents[2]


def resolve_custom_wallpaper_path(raw_path: Optional[str] = None) -> Optional[Path]:
    """解析自定义壁纸路径（未配置或文件不存在返回 None）。

    若 ``raw_path`` 为 ``None``，从 ``ConfigManager().get("custom_wallpaper_path", "")`` 读取；
    相对路径相对于应用根目录解析（frozen 态为 ``Path(sys.executable).parent``，
    源码态为 ``Path(__file__).resolve().parents[2]``）。
    """
    if raw_path is None:
        try:
            from data.config_manager import ConfigManager

            raw_path = ConfigManager().get("custom_wallpaper_path", "")
        except Exception:
            raw_path = ""

    text = str(raw_path or "").strip()
    if not text:
        return None

    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = _app_root_dir() / candidate

    try:
        if not candidate.is_file():
            return None
    except OSError:
        return None

    try:
        return candidate.resolve()
    except OSError:
        return candidate


def build_custom_wallpaper_monet_tokens() -> Tokens:
    """构建并缓存基于用户自定义壁纸的莫奈浅色主题令牌（强制锁定浅色模式）。

    - 图片存在时调用 ``_extract_hues_from_image`` 提取 ``(h1, h2)`` 并按 ``(str(img_path), mtime_ns)`` 缓存；
    - 未配置图片或读取失败时回退柔和浅色莫奈默认色相 ``(218.0, 250.0)``；
    - ``card`` 与 ``window`` 保持 6 位不透明 ``#RRGGBB``，``card_surface`` (``#BC...``) 与
      ``nav_surface`` (``#B0...``) 为 8 位 ``#AARRGGBB`` 柔和半透明雾面浅色。
    """
    img_path = resolve_custom_wallpaper_path()
    cache_key: tuple[str, int] = ("__custom_default__", 0)

    if img_path is not None:
        try:
            st = img_path.stat()
            cache_key = (str(img_path), st.st_mtime_ns)
        except OSError:
            img_path = None

    cached_tokens = _CUSTOM_TOKENS_CACHE.get(cache_key)
    if cached_tokens is not None:
        return cached_tokens

    hues: Optional[tuple[float, float]] = None
    if img_path is not None:
        if cache_key in _CUSTOM_HUES_CACHE:
            hues = _CUSTOM_HUES_CACHE[cache_key]
        else:
            hues = _extract_hues_from_image(img_path)
            _CUSTOM_HUES_CACHE[cache_key] = hues

    h1, h2 = hues if hues is not None else _CUSTOM_DEFAULT_HUES
    base = _build_monet_tokens_from_hues(h1, h2, is_dark=False)
    # 30% 低遮罩壁纸下保证无框分组说明等次级文字具备更高 WCAG AA 对比度
    custom_text2 = _ensure_contrast_hex(0.35, 0.024, h1, base.card, min_ratio=7.0, darken=True)
    tokens = dataclasses.replace(
        base,
        name="monet_custom_wallpaper",
        text2=custom_text2,
        card_surface=_with_alpha(base.card, 0xEA),
        nav_surface=_with_alpha(base.nav, 0xE0),
        header_plate_surface=_with_alpha(base.card, 0xDF),
        header_plate_border=_with_alpha(base.card_border, 0xA8),
        statusbar_surface=_with_alpha(base.card, 0xEE),
        statusbar_border=base.card_border,
        drop_card_border=base.card_border,
        drop_card_border_width=2,
    )
    _CUSTOM_TOKENS_CACHE[cache_key] = tokens
    return tokens


def build_wallpaper_monet_tokens(prefer_dark: Optional[bool] = None) -> Tokens:
    """构建并缓存基于当前 Windows 桌面壁纸的莫奈主题令牌。

    Args:
        prefer_dark: 显式指定深色(True)或浅色(False)；为 None 时自动读取系统 AppsUseLightTheme。
    """
    is_dark = _detect_system_prefer_dark() if prefer_dark is None else bool(prefer_dark)
    now = time.monotonic()

    hot = _HOT_CACHE_KEY_BY_DARK.get(is_dark)
    if hot is not None and (now - hot[0]) < _STAT_TTL_SECONDS:
        cached = _WALLPAPER_TOKENS_CACHE.get(hot[1])
        if cached is not None:
            return cached

    cache_key = _compute_cache_key(is_dark)
    _HOT_CACHE_KEY_BY_DARK[is_dark] = (now, cache_key)
    cached = _WALLPAPER_TOKENS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    hues = extract_wallpaper_hues()
    h1, h2 = hues if hues is not None else _DEFAULT_HUES
    tokens = _build_monet_tokens_from_hues(h1, h2, is_dark=is_dark)
    _WALLPAPER_TOKENS_CACHE[cache_key] = tokens
    return tokens
