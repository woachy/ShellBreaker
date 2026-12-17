from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QImage, QLinearGradient, QPainter, QPaintEvent, QPixmap,
    QRadialGradient, QResizeEvent,
)
from PySide6.QtWidgets import QFrame, QWidget

from data.config_manager import ConfigManager
from ui.theme.monet import resolve_custom_wallpaper_path
from ui.theme.theme_manager import ThemeManager, get_current_theme


class Shell(QFrame):
    """窗口外壳：离屏 QPixmap 缓存三段底色渐变 / 自定义壁纸 Cover + 莫奈双光晕漫射画布。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._bg_cache: QPixmap | None = None
        self._bg_cache_key: tuple | None = None
        self._wp_src_cache_key: tuple[str, int] | None = None
        self._wp_src_image: QImage | None = None

    def invalidate_background(self) -> None:
        self._bg_cache = None
        self._bg_cache_key = None
        self._wp_src_cache_key = None
        self._wp_src_image = None
        self.update()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        self._bg_cache = None
        self._bg_cache_key = None
        super().resizeEvent(event)

    def _load_custom_wallpaper_image(self, wp_path: Path, mtime_ns: int) -> QImage | None:
        key = (str(wp_path), mtime_ns)
        if (
            self._wp_src_cache_key == key
            and self._wp_src_image is not None
            and not self._wp_src_image.isNull()
        ):
            return self._wp_src_image
        img = QImage(str(wp_path))
        if img.isNull():
            return None
        self._wp_src_cache_key = key
        self._wp_src_image = img
        return img

    @staticmethod
    def _draw_monet_blooms(
        p: QPainter,
        w: int,
        h: int,
        full_rect: QRectF,
        bloom_primary: str,
        bloom_secondary: str,
        alpha_scale: float = 1.0,
    ) -> None:
        c1 = QColor(bloom_primary)
        if c1.isValid() and c1.alpha() > 0:
            c1.setAlpha(max(0, min(255, int(round(c1.alpha() * alpha_scale)))))
            radius1 = max(w, h) * 0.62
            rg1 = QRadialGradient(QPointF(w * 0.16, h * 0.12), radius1)
            c1_mid = QColor(c1)
            c1_mid.setAlpha(int(round(c1.alpha() * 0.45)))
            c1_end = QColor(c1)
            c1_end.setAlpha(0)
            rg1.setColorAt(0.0, c1)
            rg1.setColorAt(0.5, c1_mid)
            rg1.setColorAt(1.0, c1_end)
            p.fillRect(full_rect, rg1)

        c2 = QColor(bloom_secondary)
        if c2.isValid() and c2.alpha() > 0:
            c2.setAlpha(max(0, min(255, int(round(c2.alpha() * alpha_scale)))))
            radius2 = max(w, h) * 0.58
            rg2 = QRadialGradient(QPointF(w * 0.86, h * 0.88), radius2)
            c2_mid = QColor(c2)
            c2_mid.setAlpha(int(round(c2.alpha() * 0.42)))
            c2_end = QColor(c2)
            c2_end.setAlpha(0)
            rg2.setColorAt(0.0, c2)
            rg2.setColorAt(0.5, c2_mid)
            rg2.setColorAt(1.0, c2_end)
            p.fillRect(full_rect, rg2)

    def _ensure_bg_cache(self) -> QPixmap | None:
        w = self.width()
        h = self.height()
        if w <= 0 or h <= 0:
            return None

        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        theme = get_current_theme()
        mode = ThemeManager.current_mode()
        bloom_primary = str(getattr(theme, "bloom_primary", "#00000000") or "#00000000")
        bloom_secondary = str(getattr(theme, "bloom_secondary", "#00000000") or "#00000000")

        wp_path: Path | None = None
        wp_mtime_ns = 0
        mask_opacity = 72
        if mode == "monet_custom_wallpaper":
            wp_path = resolve_custom_wallpaper_path()
            if wp_path is not None:
                try:
                    wp_mtime_ns = wp_path.stat().st_mtime_ns
                except OSError:
                    wp_path = None
            raw_mask = ConfigManager().get("custom_wallpaper_mask_opacity", 72)
            try:
                mask_opacity = max(30, min(92, int(72 if raw_mask is None else raw_mask)))
            except (TypeError, ValueError):
                mask_opacity = 72

        if wp_path is not None:
            key = (
                w,
                h,
                round(dpr, 2),
                mode,
                str(wp_path),
                wp_mtime_ns,
                mask_opacity,
                theme.window,
                bloom_primary,
                bloom_secondary,
            )
        else:
            key = (
                w,
                h,
                round(dpr, 2),
                theme.window_top,
                theme.window,
                theme.window_bottom,
                bloom_primary,
                bloom_secondary,
            )
        if self._bg_cache is not None and self._bg_cache_key == key:
            return self._bg_cache

        pm = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        full_rect = QRectF(0.0, 0.0, float(w), float(h))

        drawn_custom_wp = False
        if wp_path is not None:
            src_img = self._load_custom_wallpaper_image(wp_path, wp_mtime_ns)
            if src_img is not None and not src_img.isNull() and src_img.width() > 0 and src_img.height() > 0:
                img_w = float(src_img.width())
                img_h = float(src_img.height())
                scale = max(float(w) / img_w, float(h) / img_h)
                draw_w = img_w * scale
                draw_h = img_h * scale
                draw_x = (float(w) - draw_w) * 0.5
                draw_y = (float(h) - draw_h) * 0.5
                p.fillRect(full_rect, QColor(theme.window))
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                p.drawImage(QRectF(draw_x, draw_y, draw_w, draw_h), src_img)

                mask_color = QColor(theme.window)
                mask_color.setAlpha(max(0, min(255, int(round(mask_opacity / 100.0 * 255)))))
                p.fillRect(full_rect, mask_color)
                self._draw_monet_blooms(p, w, h, full_rect, bloom_primary, bloom_secondary, alpha_scale=0.35)

                # 顶部页头带 (0 ~ 115px) 与底部状态栏带 (底部 48px) 柔和线性渐变托底柔化层
                top_h = min(float(h), 115.0)
                if top_h > 0.0:
                    c_top = QColor(theme.window)
                    c_top.setAlpha(0xB8)
                    c_mid = QColor(theme.window)
                    c_mid.setAlpha(0x78)
                    c_end = QColor(theme.window)
                    c_end.setAlpha(0x00)
                    top_grad = QLinearGradient(0.0, 0.0, 0.0, top_h)
                    top_grad.setColorAt(0.0, c_top)
                    top_grad.setColorAt(0.55, c_mid)
                    top_grad.setColorAt(1.0, c_end)
                    p.fillRect(QRectF(0.0, 0.0, float(w), top_h), top_grad)

                bot_h = min(float(h), 48.0)
                if bot_h > 0.0:
                    y0 = float(h) - bot_h
                    c_bot0 = QColor(theme.window)
                    c_bot0.setAlpha(0x00)
                    c_bot1 = QColor(theme.window)
                    c_bot1.setAlpha(0xB8)
                    bot_grad = QLinearGradient(0.0, y0, 0.0, float(h))
                    bot_grad.setColorAt(0.0, c_bot0)
                    bot_grad.setColorAt(1.0, c_bot1)
                    p.fillRect(QRectF(0.0, y0, float(w), bot_h), bot_grad)

                drawn_custom_wp = True

        if not drawn_custom_wp:
            # 1) 三段柔和纵向线性底色渐变
            grad = QLinearGradient(0.0, 0.0, 0.0, float(h))
            grad.setColorAt(0.0, QColor(theme.window_top))
            grad.setColorAt(0.55, QColor(theme.window))
            grad.setColorAt(1.0, QColor(theme.window_bottom))
            p.fillRect(full_rect, grad)

            # 2) 左上印象派主光晕 & 右下冷暖伴色漫射光晕
            self._draw_monet_blooms(p, w, h, full_rect, bloom_primary, bloom_secondary, alpha_scale=1.0)

        p.end()
        self._bg_cache = pm
        self._bg_cache_key = key
        return pm

    def paintEvent(self, event: QPaintEvent):  # noqa: N802
        pm = self._ensure_bg_cache()
        if pm is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, pm)
        p.end()
