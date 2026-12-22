from __future__ import annotations

import hashlib
import html as _html_mod
import re
from typing import Any
import xml.etree.ElementTree as ET

from openai import AsyncOpenAI

from app.usage import UsageTracker

_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_SVG_BLOCK_RE = re.compile(r"<svg\b[\s\S]*?</svg>", re.IGNORECASE)
_DANGEROUS_TAG_RE = re.compile(
    r"<(?:script|foreignObject|iframe|object|embed|style\s+[^>]*import)[\s\S]*?</(?:script|foreignObject|iframe|object|embed|style)>",
    re.IGNORECASE,
)
_DANGEROUS_SELF_TAG_RE = re.compile(r"<(?:script|foreignObject|iframe|object|embed)\b[^>]*/>", re.IGNORECASE)
_EVENT_ATTR_RE = re.compile(r"\s+on[a-zA-Z]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", re.IGNORECASE)
_JS_URI_RE = re.compile(r"(?:javascript|vbscript|data\s*:\s*text/html)\s*:", re.IGNORECASE)
_EXT_HREF_RE = re.compile(r"\s+(?:xlink:)?href\s*=\s*([\"'])\s*https?://[^\"']*\1", re.IGNORECASE)

COVER_SYSTEM_PROMPT = """你是 Delphi 作品市场的封面艺术总监，擅长为互动小游戏与轻量应用创作精致、高级的 16:9 矢量 SVG 封面插画。

请根据用户提供的作品名称、简介、分类、页面文字线索与配色，输出一个纯 SVG 封面图：
1. 必须直接输出单个完整 `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">...</svg>`，不要附带任何解释或多余说明。
2. 严禁包含 `<script>`、`<foreignObject>`、事件属性（如 `onclick`）或任何外部图片/字体链接；引用内部渐变请直接用 `href="#id"`，不要使用 `xlink:href`，不要在文本中出现未转义的 `&`。
3. 视觉要求：
   - 构图饱满、风格贴合作品真实主题（使用 `<defs>` 线性/径向渐变、道具/角色/界面剪影等 14~32 个精炼图形元素），不同作品封面必须有鲜明辨识度，一眼看出玩法或功能。
   - 封面画面中不要出现乱码文字或长段文字，优先用纯净图形符号与光影表达主题。
   - 色调克制而有高级感，可融合作品自身的主题色与暖金/赤陶/象牙白点缀。"""


def _normalize_hex(color: str) -> str:
    c = color.strip().lower()
    if len(c) == 4 and c.startswith("#"):
        return f"#{c[1]*2}{c[2]*2}{c[3]*2}"
    return c


def _is_usable_accent(hex_color: str) -> bool:
    c = _normalize_hex(hex_color)
    if len(c) != 7:
        return False
    r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    sat = max(r, g, b) - min(r, g, b)
    return 35 <= luma <= 220 and sat >= 24


_STYLE_SCRIPT_RE = re.compile(r"<(?:style|script)\b[\s\S]*?</(?:style|script)>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_STRAY_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def extract_html_visual_hints(html: str) -> dict[str, Any]:
    """从作品 HTML 源码中提取配色、标题与可见正文线索（剔除 CSS/JS 防止关键词误判）。"""
    sample = (html or "")[:16000]
    raw_colors = [_normalize_hex(m.group(0)) for m in _HEX_COLOR_RE.finditer(sample)]
    seen: list[str] = []
    for col in raw_colors:
        if col not in seen and _is_usable_accent(col):
            seen.append(col)
        if len(seen) >= 5:
            break

    title_match = re.search(r"<title[^>]*>(.*?)</title>", sample, re.IGNORECASE | re.DOTALL)
    html_title = re.sub(r"\s+", " ", title_match.group(1)).strip()[:40] if title_match else ""
    body_match = re.search(r"<body\b[^>]*>([\s\S]*?)</body>", sample, re.IGNORECASE)
    body_raw = body_match.group(1) if body_match else sample
    body_no_code = _STYLE_SCRIPT_RE.sub(" ", body_raw)
    visible_text = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", body_no_code)).strip()[:360]
    has_canvas = bool(re.search(r"<canvas\b", sample, re.IGNORECASE))
    return {
        "colors": seen,
        "html_title": html_title,
        "visible_text": visible_text,
        "has_canvas": has_canvas,
    }


_ALLOWED_SVG_TAGS = {
    "svg", "g", "defs", "title", "desc",
    "lineargradient", "radialgradient", "stop", "pattern", "clippath", "mask",
    "path", "circle", "ellipse", "rect", "polygon", "polyline", "line",
    "text", "tspan", "use",
    "filter", "fegaussianblur", "fedropshadow", "femerge", "femergenode", "feoffset", "feblend", "fecolormatrix",
}
_SAFE_SHAPE_TAGS = {"path", "circle", "rect", "polygon", "ellipse", "line", "polyline"}
_UNSAFE_URI_RE = re.compile(r"(?:javascript|vbscript|data\s*:\s*text/html|expression\s*\(|url\s*\(\s*['\"]?\s*(?:https?:|javascript:|data:))", re.IGNORECASE)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def sanitize_svg(raw_text: str) -> str | None:
    """基于 XML AST 严格白名单清洗 SVG，杜绝斜杠属性、嵌套拆分、实体编码等各类 XSS 绕过。"""
    if not raw_text or len(raw_text) > 120_000:
        return None
    match = _SVG_BLOCK_RE.search(raw_text)
    if not match:
        return None
    candidate = match.group(0).strip()
    # 拒绝 DOCTYPE / ENTITY（防 XXE / 实体扩展）
    if re.search(r"<!(?:DOCTYPE|ENTITY)\b", candidate, re.IGNORECASE):
        return None
    # 兼容大模型偶发写出未声明命名空间的 xlink:href 与裸 &（安全策略仍在下方白名单层严格执行）
    normalized = re.sub(r"\bxlink:href\s*=", "href=", candidate, flags=re.IGNORECASE)
    normalized = _STRAY_AMP_RE.sub("&amp;", normalized)
    try:
        ET.register_namespace("", "http://www.w3.org/2000/svg")
        root = ET.fromstring(normalized)
    except ET.ParseError:
        return None

    if _strip_ns(root.tag).lower() != "svg":
        return None

    shape_count = 0

    def _clean_elem(elem: ET.Element) -> ET.Element | None:
        nonlocal shape_count
        local = _strip_ns(elem.tag)
        local_l = local.lower()
        if local_l not in _ALLOWED_SVG_TAGS:
            return None
        if local_l in _SAFE_SHAPE_TAGS:
            shape_count += 1

        clean_attrib: dict[str, str] = {}
        for k, v in elem.attrib.items():
            attr_name = _strip_ns(k)
            attr_l = attr_name.lower()
            # 拦截所有事件处理器属性（onload / onerror / onbegin 等）
            if attr_l.startswith("on") or attr_l in {"xmlns:xlink"}:
                continue
            val = str(v or "")
            decoded = _html_mod.unescape(val)
            if _UNSAFE_URI_RE.search(val) or _UNSAFE_URI_RE.search(decoded):
                continue
            # href / xlink:href 只允许指向 SVG 内部 #id（如渐变/裁切引用），拒绝一切外部或脚本 URI
            if attr_l == "href":
                if not decoded.strip().startswith("#"):
                    continue
                clean_attrib["href"] = decoded.strip()
                continue
            clean_attrib[attr_name] = val

        new_el = ET.Element(local, clean_attrib)
        new_el.text = elem.text
        new_el.tail = elem.tail
        for child in list(elem):
            cleaned_child = _clean_elem(child)
            if cleaned_child is not None:
                new_el.append(cleaned_child)
        return new_el

    cleaned_root = _clean_elem(root)
    if cleaned_root is None or shape_count == 0:
        return None

    cleaned_root.set("xmlns", "http://www.w3.org/2000/svg")
    if not any(k.lower() == "viewbox" for k in cleaned_root.attrib):
        cleaned_root.set("viewBox", "0 0 640 360")
    if not any(k.lower() == "preserveaspectratio" for k in cleaned_root.attrib):
        cleaned_root.set("preserveAspectRatio", "xMidYMid slice")

    svg_out = ET.tostring(cleaned_root, encoding="unicode")
    if len(svg_out) < 120 or _UNSAFE_URI_RE.search(_html_mod.unescape(svg_out)):
        return None
    return svg_out


def _has_kw(blob: str, zh_words: tuple[str, ...], en_words: tuple[str, ...] = ()) -> bool:
    if any(w in blob for w in zh_words):
        return True
    for ew in en_words:
        if re.search(rf"\b{ew}\b", blob):
            return True
    return False


def _match_theme_blob(blob: str) -> str | None:
    if _has_kw(blob, ("贪吃蛇",), ("snake",)):
        return "snake"
    if _has_kw(blob, ("2048", "数字合成", "滑块"), ("2048",)):
        return "grid2048"
    if _has_kw(blob, ("打砖块", "弹砖块", "乒乓"), ("breakout", "arkanoid", "pong", "brick")):
        return "brick"
    if _has_kw(blob, ("扫雷", "五子棋", "象棋", "围棋", "棋盘", "井字棋"), ("minesweeper", "chess", "gomoku", "tic-tac-toe")):
        return "board"
    if _has_kw(blob, ("翻牌", "记忆", "闪卡", "卡牌", "抽卡", "扑克"), ("flashcard", "memory", "poker", "blackjack", "tarot")):
        return "cards"
    if _has_kw(blob, ("俄罗斯", "方块", "消除", "消消乐", "拼图"), ("tetris", "puzzle", "match-3")):
        return "blocks"
    if _has_kw(blob, ("飞鸟", "小鸟", "跑酷", "跳跃", "伊卡洛斯", "像素鸟"), ("flappy", "runner", "dino", "jumper")):
        return "bird"
    if _has_kw(blob, ("水果", "西瓜", "合成", "弹球", "台球", "保龄球"), ("merge", "pinball", "billiard")):
        return "orbs"
    if _has_kw(blob, ("太空", "星际", "战机", "弹幕", "雷电", "飞机大战", "射击"), ("spaceship", "starfighter", "shooter", "invader", "galaxy")):
        return "space"
    if _has_kw(blob, ("番茄", "计时", "专注", "倒计时", "倒数", "时钟", "秒表"), ("pomodoro", "timer", "stopwatch", "countdown", "clock")):
        return "timer"
    if _has_kw(blob, ("记账", "账本", "财务", "消费", "预算", "支出", "收支", "计算器", "汇率"), ("ledger", "finance", "expense", "budget", "calculator")):
        return "chart"
    if _has_kw(blob, ("看板", "待办", "任务", "计划", "习惯", "打卡", "日程", "清单"), ("todo", "kanban", "habit", "planner", "checklist")):
        return "kanban"
    if _has_kw(blob, ("转盘", "抽签", "决定", "吃什么", "大转盘", "骰子"), ("wheel", "roulette", "dice", "spinner")):
        return "wheel"
    if _has_kw(blob, ("笔记", "文档", "写作", "日记", "备忘录", "便签", "手账"), ("markdown", "notepad", "journal", "diary", "memo", "notes")):
        return "notes"
    if _has_kw(blob, ("音乐", "钢琴", "节拍", "吉他", "木鱼", "白噪音", "合成器"), ("music", "piano", "synth", "metronome", "beat")):
        return "music"
    return None


def _detect_theme(title: str, description: str, category: str, tag: str, html: str) -> str:
    # 第一优先级：作品标题、简介与标签；第二优先级：页面 <title> 与可见文字（绝不扫描原始 CSS）
    primary = f"{title} {description} {tag}".lower()
    matched = _match_theme_blob(primary)
    if matched:
        return matched
    hints = extract_html_visual_hints(html)
    secondary = f"{hints['html_title']} {hints['visible_text']}".lower()
    matched = _match_theme_blob(secondary)
    if matched:
        return matched
    return "app_generic" if category == "app" else "game_generic"


def build_fallback_cover_svg(
    *,
    title: str,
    description: str = "",
    category: str = "game",
    tag: str = "",
    html: str = "",
) -> str:
    """离线/无模型可用时的高质感 16:9 矢量封面生成器（自动融合作品源码配色与主题意象）。"""
    hints = extract_html_visual_hints(html)
    theme = _detect_theme(title, description, category, tag, html)

    seed_int = int(hashlib.sha256(f"{title}:{category}:{tag}".encode("utf-8")).hexdigest()[:8], 16)
    palettes = [
        ("#1E2430", "#2F3D52", "#E6C275", "#D97B59"),
        ("#28211C", "#4A3728", "#E8C678", "#B5513C"),
        ("#1F2C27", "#324A40", "#E2C47A", "#69B58D"),
        ("#2B2330", "#4A3A54", "#E6C47B", "#C97A63"),
        ("#242A2F", "#3B4B59", "#E9CA82", "#C46D4E"),
        ("#2E251D", "#5A442E", "#F0D18A", "#9E4635"),
    ]
    bg1, bg2, gold, accent = palettes[seed_int % len(palettes)]
    if hints["colors"]:
        accent = hints["colors"][0]
        if len(hints["colors"]) > 1:
            gold = hints["colors"][1]

    if theme == "space":
        art = f"""
        <circle cx="490" cy="96" r="68" fill="{accent}" fill-opacity="0.22"/>
        <circle cx="150" cy="270" r="90" fill="{gold}" fill-opacity="0.14"/>
        <g fill="#FFF5DA" fill-opacity="0.72">
          <circle cx="96" cy="72" r="2.2"/><circle cx="174" cy="112" r="1.6"/><circle cx="242" cy="54" r="2.4"/>
          <circle cx="412" cy="64" r="1.8"/><circle cx="536" cy="138" r="2.2"/><circle cx="578" cy="242" r="1.7"/>
          <circle cx="118" cy="212" r="1.5"/><circle cx="468" cy="286" r="2"/>
        </g>
        <line x1="304" y1="184" x2="304" y2="72" stroke="{gold}" stroke-width="4" stroke-linecap="round" opacity="0.9"/>
        <line x1="336" y1="184" x2="336" y2="72" stroke="{gold}" stroke-width="4" stroke-linecap="round" opacity="0.9"/>
        <polygon points="320,162 276,262 320,240 364,262" fill="#FAF6ED" stroke="{gold}" stroke-width="2.5"/>
        <polygon points="320,186 303,234 320,224 337,234" fill="{accent}"/>
        <polygon points="222,102 246,124 222,138 198,124" fill="{accent}" fill-opacity="0.88"/>
        <polygon points="418,102 442,124 418,138 394,124" fill="{accent}" fill-opacity="0.88"/>
        <circle cx="320" cy="74" r="22" fill="none" stroke="{gold}" stroke-width="2.5" stroke-dasharray="6 5"/>
        <circle cx="320" cy="74" r="11" fill="{accent}"/>
        """
    elif theme == "snake":
        art = f"""
        <g stroke="#FFF6DF" stroke-opacity="0.08" stroke-width="1">
          <path d="M140 60V300 M200 60V300 M260 60V300 M320 60V300 M380 60V300 M440 60V300 M500 60V300"/>
          <path d="M140 90H500 M140 150H500 M140 210H500 M140 270H500"/>
        </g>
        <path d="M170 240 H290 V180 H380 V120 H430" fill="none" stroke="#53C995" stroke-width="26" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M170 240 H290 V180 H380 V120 H430" fill="none" stroke="#B6F5D4" stroke-width="7" stroke-linecap="round" stroke-linejoin="round" opacity="0.65"/>
        <circle cx="436" cy="114" r="3" fill="#16211C"/><circle cx="436" cy="126" r="3" fill="#16211C"/>
        <circle cx="486" cy="180" r="24" fill="{gold}" fill-opacity="0.24"/>
        <circle cx="486" cy="180" r="13" fill="{gold}"/>
        """
    elif theme == "grid2048":
        art = f"""
        <rect x="200" y="60" width="240" height="240" rx="22" fill="#F5EFE2" fill-opacity="0.14" stroke="{gold}" stroke-opacity="0.35" stroke-width="2"/>
        <rect x="220" y="80" width="60" height="60" rx="12" fill="#FAF5EA" fill-opacity="0.9"/>
        <rect x="290" y="80" width="60" height="60" rx="12" fill="#E8C98A" fill-opacity="0.92"/>
        <rect x="360" y="80" width="60" height="60" rx="12" fill="#FAF5EA" fill-opacity="0.32"/>
        <rect x="220" y="150" width="60" height="60" rx="12" fill="#D48857"/>
        <rect x="290" y="150" width="60" height="60" rx="12" fill="{accent}"/>
        <rect x="360" y="150" width="60" height="60" rx="12" fill="#E6BE68"/>
        <rect x="220" y="220" width="60" height="60" rx="12" fill="#FAF5EA" fill-opacity="0.22"/>
        <rect x="290" y="220" width="60" height="60" rx="12" fill="#FAF5EA" fill-opacity="0.58"/>
        <rect x="360" y="220" width="60" height="60" rx="12" fill="#8C3B2B"/>
        """
    elif theme == "brick":
        art = f"""
        <g rx="6">
          <rect x="132" y="72" width="70" height="22" rx="6" fill="{gold}"/>
          <rect x="212" y="72" width="70" height="22" rx="6" fill="{accent}"/>
          <rect x="292" y="72" width="70" height="22" rx="6" fill="{gold}"/>
          <rect x="372" y="72" width="70" height="22" rx="6" fill="{accent}"/>
          <rect x="452" y="72" width="56" height="22" rx="6" fill="#6F9A76"/>
          <rect x="156" y="106" width="70" height="22" rx="6" fill="#6F9A76"/>
          <rect x="236" y="106" width="70" height="22" rx="6" fill="{gold}" fill-opacity="0.88"/>
          <rect x="396" y="106" width="70" height="22" rx="6" fill="{accent}"/>
          <rect x="196" y="140" width="70" height="22" rx="6" fill="{accent}" fill-opacity="0.8"/>
          <rect x="356" y="140" width="70" height="22" rx="6" fill="{gold}" fill-opacity="0.8"/>
        </g>
        <path d="M262 274 Q314 214 344 156" fill="none" stroke="#FFF4D6" stroke-width="2.2" stroke-dasharray="6 6" opacity="0.55"/>
        <circle cx="348" cy="150" r="11" fill="#FFF8E8"/>
        <rect x="238" y="280" width="164" height="16" rx="8" fill="{gold}"/>
        """
    elif theme == "cards":
        art = f"""
        <g transform="rotate(-10 245 185)">
          <rect x="175" y="92" width="124" height="174" rx="16" fill="#FBF7EE" stroke="{gold}" stroke-width="2.5"/>
          <circle cx="237" cy="179" r="28" fill="{accent}" fill-opacity="0.22" stroke="{accent}" stroke-width="2.5"/>
        </g>
        <g transform="rotate(8 395 180)">
          <rect x="334" y="88" width="124" height="174" rx="16" fill="#FBF7EE" stroke="{gold}" stroke-width="2.5"/>
          <polygon points="396,142 426,204 366,204" fill="none" stroke="{gold}" stroke-width="3"/>
          <circle cx="396" cy="184" r="6" fill="{accent}"/>
        </g>
        """
    elif theme == "timer":
        art = f"""
        <circle cx="320" cy="180" r="102" fill="#FFFFFF" fill-opacity="0.08" stroke="#FAF3E2" stroke-opacity="0.22" stroke-width="12"/>
        <circle cx="320" cy="180" r="102" fill="none" stroke="{gold}" stroke-width="12" stroke-linecap="round" stroke-dasharray="440 220" transform="rotate(-90 320 180)"/>
        <circle cx="320" cy="180" r="76" fill="#FAF6EC" fill-opacity="0.94"/>
        <line x1="320" y1="180" x2="320" y2="128" stroke="#261F18" stroke-width="5" stroke-linecap="round"/>
        <line x1="320" y1="180" x2="358" y2="196" stroke="{accent}" stroke-width="4" stroke-linecap="round"/>
        <circle cx="320" cy="180" r="7" fill="{accent}"/>
        """
    elif theme == "chart":
        art = f"""
        <rect x="128" y="68" width="384" height="224" rx="20" fill="#FAF7F0" fill-opacity="0.94"/>
        <circle cx="236" cy="182" r="56" fill="none" stroke="#E7DFD1" stroke-width="20"/>
        <circle cx="236" cy="182" r="56" fill="none" stroke="{accent}" stroke-width="20" stroke-dasharray="155 210" transform="rotate(-90 236 182)"/>
        <circle cx="236" cy="182" r="56" fill="none" stroke="{gold}" stroke-width="20" stroke-dasharray="95 270" transform="rotate(68 236 182)"/>
        <rect x="336" y="198" width="28" height="52" rx="7" fill="#D5C8B2"/>
        <rect x="378" y="160" width="28" height="90" rx="7" fill="{gold}"/>
        <rect x="420" y="128" width="28" height="122" rx="7" fill="{accent}"/>
        <rect x="462" y="176" width="28" height="74" rx="7" fill="#4F7358"/>
        """
    elif theme == "kanban":
        art = f"""
        <rect x="108" y="70" width="130" height="220" rx="16" fill="#FAF7F0" fill-opacity="0.92"/>
        <rect x="255" y="70" width="130" height="220" rx="16" fill="#FAF7F0" fill-opacity="0.96"/>
        <rect x="402" y="70" width="130" height="220" rx="16" fill="#FAF7F0" fill-opacity="0.92"/>
        <rect x="124" y="106" width="98" height="44" rx="10" fill="#EFE7D8"/>
        <rect x="124" y="162" width="98" height="58" rx="10" fill="#EFE7D8"/>
        <rect x="271" y="106" width="98" height="56" rx="10" fill="{gold}" fill-opacity="0.34"/>
        <rect x="271" y="174" width="98" height="44" rx="10" fill="{accent}" fill-opacity="0.26"/>
        <rect x="418" y="106" width="98" height="44" rx="10" fill="#5D8766" fill-opacity="0.32"/>
        <rect x="418" y="162" width="98" height="44" rx="10" fill="#5D8766" fill-opacity="0.22"/>
        """
    elif theme == "wheel":
        art = f"""
        <circle cx="320" cy="186" r="112" fill="#FAF6EC" stroke="{gold}" stroke-width="5"/>
        <path d="M320 186 L320 74 A112 112 0 0 1 417 130 Z" fill="{accent}" fill-opacity="0.85"/>
        <path d="M320 186 L417 130 A112 112 0 0 1 417 242 Z" fill="{gold}" fill-opacity="0.85"/>
        <path d="M320 186 L417 242 A112 112 0 0 1 320 298 Z" fill="#E6DAC2"/>
        <path d="M320 186 L320 298 A112 112 0 0 1 223 242 Z" fill="#597A62" fill-opacity="0.85"/>
        <path d="M320 186 L223 242 A112 112 0 0 1 223 130 Z" fill="#D5B982"/>
        <path d="M320 186 L223 130 A112 112 0 0 1 320 74 Z" fill="#EFE5D1"/>
        <circle cx="320" cy="186" r="22" fill="#261F18"/>
        <polygon points="320,88 306,54 334,54" fill="{accent}"/>
        """
    elif theme == "notes":
        art = f"""
        <rect x="136" y="62" width="368" height="236" rx="18" fill="#FAF7F0" fill-opacity="0.96"/>
        <rect x="136" y="62" width="112" height="236" rx="18" fill="#EFE8D9"/>
        <rect x="158" y="96" width="68" height="12" rx="6" fill="#C4B499"/>
        <rect x="158" y="124" width="54" height="10" rx="5" fill="#D8CCB7"/>
        <rect x="158" y="148" width="62" height="10" rx="5" fill="#D8CCB7"/>
        <rect x="276" y="96" width="144" height="18" rx="9" fill="{accent}" fill-opacity="0.82"/>
        <rect x="276" y="132" width="194" height="11" rx="5.5" fill="#CBBDA4"/>
        <rect x="276" y="156" width="176" height="11" rx="5.5" fill="#D9CEBB"/>
        <rect x="276" y="180" width="188" height="11" rx="5.5" fill="#D9CEBB"/>
        <rect x="276" y="214" width="194" height="52" rx="12" fill="{gold}" fill-opacity="0.22" stroke="{gold}" stroke-opacity="0.5"/>
        """
    elif theme in {"blocks", "board"}:
        art = f"""
        <rect x="204" y="64" width="232" height="232" rx="18" fill="#FAF6EC" fill-opacity="0.12" stroke="{gold}" stroke-opacity="0.4" stroke-width="2"/>
        <rect x="224" y="192" width="44" height="44" rx="8" fill="{accent}"/>
        <rect x="274" y="192" width="44" height="44" rx="8" fill="{accent}"/>
        <rect x="324" y="192" width="44" height="44" rx="8" fill="{gold}"/>
        <rect x="374" y="192" width="44" height="44" rx="8" fill="#5D8766"/>
        <rect x="274" y="142" width="44" height="44" rx="8" fill="{gold}"/>
        <rect x="324" y="142" width="44" height="44" rx="8" fill="{gold}"/>
        <rect x="274" y="92" width="44" height="44" rx="8" fill="#FAF6EC" fill-opacity="0.88"/>
        <rect x="324" y="242" width="44" height="44" rx="8" fill="#5D8766"/>
        <rect x="374" y="242" width="44" height="44" rx="8" fill="#5D8766"/>
        """
    elif theme == "bird":
        art = f"""
        <circle cx="510" cy="86" r="46" fill="{gold}" fill-opacity="0.28"/>
        <circle cx="510" cy="86" r="24" fill="{gold}" fill-opacity="0.78"/>
        <rect x="372" y="18" width="52" height="122" rx="8" fill="#FAF6EC" fill-opacity="0.22" stroke="{gold}" stroke-width="2"/>
        <rect x="372" y="232" width="52" height="110" rx="8" fill="#FAF6EC" fill-opacity="0.22" stroke="{gold}" stroke-width="2"/>
        <rect x="148" y="18" width="46" height="86" rx="8" fill="#FAF6EC" fill-opacity="0.16" stroke="{gold}" stroke-opacity="0.55" stroke-width="1.6"/>
        <rect x="148" y="218" width="46" height="124" rx="8" fill="#FAF6EC" fill-opacity="0.16" stroke="{gold}" stroke-opacity="0.55" stroke-width="1.6"/>
        <path d="M214 198 Q254 146 312 164 Q292 184 268 188 Q296 190 318 202 Q266 226 214 198 Z" fill="#FAF6EC" stroke="{gold}" stroke-width="2.5"/>
        <path d="M250 174 Q224 128 178 134 Q206 164 236 180 Z" fill="{gold}" fill-opacity="0.88"/>
        <circle cx="290" cy="176" r="4.5" fill="{accent}"/>
        """
    elif theme == "music":
        art = f"""
        <rect x="136" y="74" width="368" height="212" rx="22" fill="#FAF7F0" fill-opacity="0.94"/>
        <rect x="168" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="212" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="256" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="300" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="344" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="388" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="432" y="114" width="38" height="132" rx="6" fill="#FFFFFF" stroke="#D5C8B2" stroke-width="2"/>
        <rect x="196" y="114" width="24" height="78" rx="5" fill="#261F18"/>
        <rect x="240" y="114" width="24" height="78" rx="5" fill="#261F18"/>
        <rect x="328" y="114" width="24" height="78" rx="5" fill="{accent}"/>
        <rect x="372" y="114" width="24" height="78" rx="5" fill="#261F18"/>
        <rect x="416" y="114" width="24" height="78" rx="5" fill="{gold}"/>
        """
    elif theme == "orbs":
        art = f"""
        <circle cx="244" cy="212" r="56" fill="{accent}" fill-opacity="0.9"/>
        <circle cx="228" cy="194" r="14" fill="#FFFFFF" fill-opacity="0.28"/>
        <circle cx="364" cy="220" r="44" fill="{gold}" fill-opacity="0.92"/>
        <circle cx="352" cy="206" r="10" fill="#FFFFFF" fill-opacity="0.32"/>
        <circle cx="310" cy="134" r="34" fill="#63A375" fill-opacity="0.92"/>
        <circle cx="300" cy="122" r="8" fill="#FFFFFF" fill-opacity="0.32"/>
        <circle cx="426" cy="150" r="24" fill="#E69A64"/>
        """
    elif theme == "app_generic":
        art = f"""
        <rect x="122" y="64" width="396" height="232" rx="22" fill="#FAF7F0" fill-opacity="0.95"/>
        <circle cx="154" cy="92" r="6" fill="{accent}"/><circle cx="174" cy="92" r="6" fill="{gold}"/><circle cx="194" cy="92" r="6" fill="#648A6C"/>
        <rect x="148" y="120" width="160" height="72" rx="14" fill="{accent}" fill-opacity="0.16"/>
        <rect x="324" y="120" width="168" height="72" rx="14" fill="{gold}" fill-opacity="0.22"/>
        <rect x="148" y="208" width="344" height="62" rx="14" fill="#EFE7D8"/>
        <rect x="168" y="144" width="92" height="12" rx="6" fill="{accent}"/>
        <rect x="344" y="144" width="110" height="12" rx="6" fill="#7D5E2A"/>
        """
    else:
        art = f"""
        <circle cx="320" cy="180" r="118" fill="{gold}" fill-opacity="0.12"/>
        <rect x="168" y="114" width="304" height="132" rx="66" fill="#FAF6EC" fill-opacity="0.95" stroke="{gold}" stroke-width="3"/>
        <rect x="226" y="168" width="52" height="24" rx="7" fill="#261F18"/>
        <rect x="240" y="154" width="24" height="52" rx="7" fill="#261F18"/>
        <circle cx="392" cy="162" r="12" fill="{accent}"/>
        <circle cx="420" cy="186" r="12" fill="{gold}"/>
        <circle cx="364" cy="186" r="12" fill="#5D8766"/>
        <circle cx="392" cy="210" r="12" fill="#46627F"/>
        """

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360" preserveAspectRatio="xMidYMid slice">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="640" y2="360" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="{bg1}"/>
      <stop offset="100%" stop-color="{bg2}"/>
    </linearGradient>
    <radialGradient id="glow" cx="50%" cy="46%" r="58%">
      <stop offset="0%" stop-color="{gold}" stop-opacity="0.24"/>
      <stop offset="100%" stop-color="{gold}" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="640" height="360" fill="url(#bg)"/>
  <rect width="640" height="360" fill="url(#glow)"/>
  <rect x="18" y="18" width="604" height="324" rx="18" fill="none" stroke="{gold}" stroke-opacity="0.22" stroke-width="1.2"/>
  {art}
</svg>"""


async def generate_auto_cover_svg(
    *,
    title: str,
    description: str = "",
    category: str = "game",
    tag: str = "",
    html: str = "",
    llm_config: dict[str, str] | None = None,
    client_factory: Any = None,
    usage_tracker: UsageTracker | None = None,
    project_id: str = "",
) -> tuple[str, str]:
    """为上架作品自动生成 16:9 封面图，返回 (svg_content, source: 'ai'|'fallback')。"""
    cfg = llm_config or {}
    api_key = (cfg.get("api_key") or "").strip()
    base_url = (cfg.get("base_url") or "").strip()
    model = (cfg.get("model") or "").strip()

    if client_factory is not None or api_key:
        try:
            hints = extract_html_visual_hints(html)
            color_hint = ", ".join(hints["colors"]) if hints["colors"] else "暖象牙白、古金色、赤陶红"
            cat_label = "轻量应用" if category == "app" else "互动小游戏"
            page_snippet = hints["visible_text"][:180] if hints.get("visible_text") else ""
            user_prompt = (
                f"作品名称：{title}\n"
                f"页面标题：{hints.get('html_title') or title}\n"
                f"作品类型：{cat_label}（标签：{tag or '原创'}）\n"
                f"作品简介：{description or '一个可直接在浏览器中体验的创意作品'}\n"
                f"页面关键文字：{page_snippet or '无'}\n"
                f"源码提取色板：{color_hint}\n"
                f"页面特征：{'包含 Canvas 互动画面' if hints['has_canvas'] else '现代化交互界面卡片'}\n\n"
                "请紧扣上述作品主题创作独一无二的 640x360 SVG 封面插画代码。"
            )
            client = (
                client_factory(cfg)
                if client_factory is not None
                else AsyncOpenAI(api_key=api_key, base_url=base_url or None, timeout=45.0)
            )
            resp = await client.chat.completions.create(
                model=model or "deepseek-chat",
                messages=[
                    {"role": "system", "content": COVER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.75,
                max_tokens=4096,
            )
            raw = (resp.choices[0].message.content or "").strip()
            if usage_tracker is not None:
                usage_obj = getattr(resp, "usage", None)
                pt = int(getattr(usage_obj, "prompt_tokens", 0) or 0) if usage_obj else max(1, len(user_prompt) // 2)
                ct = int(getattr(usage_obj, "completion_tokens", 0) or 0) if usage_obj else max(1, len(raw) // 2)
                usage_tracker.record(
                    project_id=project_id,
                    model=model or "default",
                    action="cover",
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    estimated=not bool(usage_obj and getattr(usage_obj, "total_tokens", 0)),
                )
            cleaned = sanitize_svg(raw)
            if cleaned:
                return cleaned, "ai"
        except Exception:
            pass

    return (
        build_fallback_cover_svg(
            title=title,
            description=description,
            category=category,
            tag=tag,
            html=html,
        ),
        "fallback",
    )
