"""应用共用字体加载、字形配置与绘制质量设置。"""
from PyQt6.QtGui import QFont, QFontDatabase, QPainter

from coinpilot_ai.core.paths import resource_path

FONT_FAMILY = "HarmonyOS Sans SC"
LATIN_FONT_FAMILY = "Inter Variable"
CHINESE_FONT_FAMILY = "HarmonyOS Sans SC"
_FALLBACK_CJK_FAMILY = "Microsoft YaHei UI"
_BUNDLED_FONTS = (
    "HarmonyOS_Sans_SC_Regular.ttf",
    "HarmonyOS_Sans_SC_Medium.ttf",
    "HarmonyOS_Sans_SC_Bold.ttf",
    "InterVariable.ttf",
    "InterVariable-Italic.ttf",
)


def load_fonts() -> bool:
    """从应用资源加载随包 HarmonyOS Sans SC（中英一体圆润无衬线）及 Inter 回退字体。"""
    families: list[str] = []
    for name in _BUNDLED_FONTS:
        font_id = QFontDatabase.addApplicationFont(
            str(resource_path(f"coinpilot_ai/assets/fonts/{name}")))
        if font_id >= 0:
            families.extend(QFontDatabase.applicationFontFamilies(font_id))
    return FONT_FAMILY in families


def font(size: int, bold: bool = False, latin: bool = False) -> QFont:
    result = QFont()
    result.setFamilies([FONT_FAMILY, LATIN_FONT_FAMILY, _FALLBACK_CJK_FAMILY])
    result.setPixelSize(size)
    result.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    result.setStyleStrategy(QFont.StyleStrategy.PreferAntialias | QFont.StyleStrategy.PreferQuality)
    # 关闭纵向网格强制吸附，完整保留 HarmonyOS Sans SC 原生细腻圆润笔画弧度。
    result.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    if latin:
        result.setFeature(QFont.Tag("tnum"), 1)
    return result


def render_hints(painter: QPainter) -> None:
    painter.setRenderHints(
        QPainter.RenderHint.Antialiasing
        | QPainter.RenderHint.TextAntialiasing
        | QPainter.RenderHint.SmoothPixmapTransform
    )
