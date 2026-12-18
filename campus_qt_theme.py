"""Qt theme palettes and QSS for the new shell (P2).

A = daytime light, B = nighttime dark signal console. Both share one
layout; switching theme only swaps the stylesheet. Colours follow the
approved clickable prototype.
"""
from __future__ import annotations

PALETTES = {
    "light": {
        "bg": "#F4F6FA", "side": "#E9EDF4", "surface": "#FFFFFF",
        "border": "#E1E6EE", "text": "#1C2430", "muted": "#5B6575",
        "accent": "#16794C", "accent_hover": "#12663F",
        "accent_text": "#FFFFFF", "nav_hover": "#DDE4EF",
        "nav_on_bg": "#FFFFFF", "nav_on_text": "#1457C8",
        "hero_bg": "#E7F4EC", "hero_border": "#CFE6D6",
        "chip_bg": "#DCF2E4", "chip_text": "#11663D",
        "rank_bg": "#E8F1FE", "rank_text": "#1457C8",
        "seg_border": "#C4CDD9",
        "ok": "#16A34A", "warn": "#D97706", "bad": "#DC2626",
        "busy": "#2563EB", "idle": "#8A94A3", "unknown": "#68707D",
    },
    "dark": {
        "bg": "#0B1216", "side": "#0F191E", "surface": "#122027",
        "border": "#263A42", "text": "#E7ECE8", "muted": "#90A4A7",
        "accent": "#2E9E73", "accent_hover": "#35B383",
        "accent_text": "#06120D", "nav_hover": "#16242B",
        "nav_on_bg": "#17332A", "nav_on_text": "#79CFAE",
        "hero_bg": "#122A24", "hero_border": "#27503F",
        "chip_bg": "#17332A", "chip_text": "#79CFAE",
        "rank_bg": "#17332A", "rank_text": "#79CFAE",
        "seg_border": "#33505C",
        "ok": "#79CFAE", "warn": "#E0BE6B", "bad": "#E58474",
        "busy": "#8FB8C8", "idle": "#90A4A7", "unknown": "#90A4A7",
    },
}

FONT_FAMILY = '"Microsoft YaHei UI", "PingFang SC", sans-serif'


def tone_color(theme: str, tone: str) -> str:
    palette = PALETTES.get(theme, PALETTES["light"])
    return palette.get(tone, palette["unknown"])


def stylesheet(theme: str) -> str:
    p = PALETTES.get(theme, PALETTES["light"])
    return f"""
    QWidget {{ background: {p['bg']}; color: {p['text']};
               font-family: {FONT_FAMILY}; font-size: 14px; }}
    QLabel {{ background: transparent; }}
    #sidebar {{ background: {p['side']}; }}
    #brand {{ font-size: 18px; font-weight: 800; }}
    #version, #muted, #sidefoot {{ color: {p['muted']}; font-size: 12px; }}
    #subtitle {{ color: {p['muted']}; font-size: 13px; }}
    #pageTitle {{ font-size: 24px; font-weight: 800; }}
    QPushButton#nav {{ background: transparent; border: none; border-radius: 10px;
                       text-align: left; padding: 11px 12px; font-size: 14px; }}
    QPushButton#nav:hover {{ background: {p['nav_hover']}; }}
    QPushButton#nav:checked {{ background: {p['nav_on_bg']};
                               color: {p['nav_on_text']}; font-weight: 800; }}
    #hero {{ background: {p['hero_bg']}; border: 1px solid {p['hero_border']};
             border-radius: 16px; }}
    #heroKicker {{ color: {p['muted']}; font-size: 12px; font-weight: 700;
                   letter-spacing: 2px; }}
    #heroBig {{ font-size: 36px; font-weight: 800; }}
    #heroText {{ font-size: 14px; }}
    #card {{ background: {p['surface']}; border: 1px solid {p['border']};
             border-radius: 16px; }}
    #cardTitle {{ font-size: 14px; font-weight: 700; }}
    #cardValue {{ font-size: 21px; font-weight: 800; }}
    #cardNote {{ color: {p['muted']}; font-size: 12px; }}
    #chip {{ background: {p['chip_bg']}; color: {p['chip_text']};
             border-radius: 9px; padding: 3px 9px; font-size: 11px;
             font-weight: 700; }}
    QPushButton#primary {{ background: {p['accent']}; color: {p['accent_text']};
                           border: none; border-radius: 10px;
                           padding: 10px 18px; font-weight: 700; }}
    QPushButton#primary:hover {{ background: {p['accent_hover']}; }}
    QPushButton#ghost {{ background: {p['surface']}; color: {p['text']};
                         border: 1px solid {p['seg_border']};
                         border-radius: 10px; padding: 10px 18px;
                         font-weight: 700; }}
    QPushButton#ghost:hover {{ background: {p['nav_hover']}; }}
    QPushButton#mini {{ background: transparent; color: {p['text']};
                        border: 1px solid {p['seg_border']};
                        border-radius: 8px; padding: 7px 12px;
                        font-size: 12px; font-weight: 700; }}
    QPushButton#mini:hover {{ background: {p['nav_hover']}; }}
    #rank {{ background: {p['rank_bg']}; color: {p['rank_text']};
             border-radius: 15px; font-weight: 800; font-size: 14px; }}
    #themeBox {{ border-top: 1px solid {p['border']}; }}
    #themeLabel {{ color: {p['muted']}; font-size: 12px; }}
    #themeSeg {{ border: 1px solid {p['seg_border']}; border-radius: 16px; }}
    QPushButton#themeBtn {{ background: transparent; border: none;
                            border-radius: 13px; padding: 7px 4px;
                            font-size: 12px; color: {p['text']}; }}
    QPushButton#themeBtn:checked {{ background: {p['accent']};
                                    color: {p['accent_text']};
                                    font-weight: 800; }}
    #stepCell, #settingRow {{ background: transparent; }}
    #stepName {{ font-size: 12px; color: {p['muted']}; }}
    #stepState {{ font-size: 12px; font-weight: 700; }}
    #sectionTitle {{ font-size: 15px; font-weight: 800; }}
    #dialogTitle {{ font-size: 18px; font-weight: 800; }}
    #priorityList, #candidateList {{ background: transparent; border: none;
                                      outline: none; }}
    #priorityList::item {{ background: {p['surface']};
                           border: 1px solid {p['border']};
                           border-radius: 14px; margin-bottom: 8px; }}
    #candidateList::item {{ background: {p['surface']};
                            border: 1px solid {p['border']};
                            border-radius: 10px; padding: 10px 12px;
                            margin-bottom: 6px; }}
    #candidateList::item:disabled {{ color: {p['muted']}; }}
    #priorityRow {{ background: transparent; }}
    #dragHandle {{ color: {p['muted']}; font-size: 18px; padding: 4px 2px; }}
    QPushButton#switchBtn {{ background: transparent; color: {p['muted']};
                             border: 1px solid {p['seg_border']};
                             border-radius: 999px; padding: 7px 14px;
                             font-size: 12px; font-weight: 700; }}
    QPushButton#switchBtn:checked {{ background: {p['chip_bg']};
                                     color: {p['chip_text']};
                                     border-color: {p['chip_bg']}; }}
    #searchBox {{ background: {p['surface']}; color: {p['text']};
                  border: 1px solid {p['seg_border']}; border-radius: 10px;
                  padding: 9px 12px; }}
    #searchBox:focus {{ border-color: {p['accent']}; }}
    #choiceBox, #numberBox {{ background: {p['surface']};
                  color: {p['text']}; border: 1px solid {p['seg_border']};
                  border-radius: 10px; padding: 8px 30px 8px 10px; }}
    #choiceBox QAbstractItemView {{ background: {p['surface']};
                  color: {p['text']}; selection-background-color: {p['nav_hover']}; }}
    #toast {{ color: {p['chip_text']}; font-size: 12px; font-weight: 700; }}
    QDialog {{ background: {p['bg']}; }}
    QScrollArea {{ border: none; background: transparent; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    """
