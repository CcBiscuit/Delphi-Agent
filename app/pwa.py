"""
Delphi 动态 PWA（Progressive Web App）打包模块。

职责：
1. 优先沿用作品真实封面图作为手机/电脑桌面 App 图标：
   - 预置精选作品的 .jpg 封面直接作为高清桌面图标；
   - 用户发布作品的 AI/主题 SVG 封面：自动裁切为 1:1 居中正方形 SVG（/icon.svg）供现代浏览器直用，
     同时支持接收并托管前端 Canvas 渲染的 512x512 像素级封面 PNG（{item_id}_icon.png），
     让 iOS Safari / Android / Windows 桌面图标直接呈现作品真实封面而非千篇一律的三角形！
   - 尚未发布封面的纯工作区项目：按项目标题首字与提取主题色动态生成专属 PNG/SVG 徽标。
2. 零外部图像依赖生成 manifest.webmanifest 与网络优先+离线缓存 Service Worker（sw.js）。
3. 向独立访问的发布页注入标准 PWA 元信息与可关闭的「安装到桌面」浮钮（iframe 内自动静默）。
"""

from __future__ import annotations

import functools
import html as html_lib
import json
import re
import struct
import zlib
from typing import Any


_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_VIEWBOX_RE = re.compile(r'viewBox\s*=\s*["\']\s*([-\d.]+)[,\s]+([-\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)\s*["\']', re.I)


def normalize_accent(color: str | None, default: str = "#8C3B2B") -> str:
    raw = str(color or "").strip()
    m = _HEX_RE.match(raw)
    if not m:
        return default
    return f"#{m.group(1).upper()}"


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = normalize_accent(hex_color).lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)


def _dist_point_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-9:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    cx, cy = ax + t * dx, ay + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def make_square_svg_icon(cover_svg: str) -> str:
    """将 16:9 封面 SVG 居中裁切为 1:1 正方形应用图标 SVG（保留全部原画视觉细节）。"""
    text = (cover_svg or "").strip()
    if not text or "<svg" not in text.lower():
        return generate_pwa_icon_svg("#8C3B2B")
    m = _VIEWBOX_RE.search(text)
    if m:
        vx, vy, vw, vh = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
        if vw > 0 and vh > 0:
            side = min(vw, vh)
            cx = vx + vw * 0.5
            cy = vy + vh * 0.5
            nx = cx - side * 0.5
            ny = cy - side * 0.5
            square_vb = f'viewBox="{nx:.1f} {ny:.1f} {side:.1f} {side:.1f}"'
            patched = _VIEWBOX_RE.sub(square_vb, text, count=1)
            # 替换宽/高属性为 512x512 避免部分桌面环境按 16:9 拉伸
            patched = re.sub(r'(<svg\b[^>]*?)\s+width="[^"]*"', r"\1", patched, count=1, flags=re.I)
            patched = re.sub(r'(<svg\b[^>]*?)\s+height="[^"]*"', r"\1", patched, count=1, flags=re.I)
            patched = re.sub(r"<svg\b", '<svg width="512" height="512" preserveAspectRatio="xMidYMid slice"', patched, count=1, flags=re.I)
            return patched
    return text


@functools.lru_cache(maxsize=64)
def generate_pwa_icon_png(size: int = 192, accent_hex: str = "#8C3B2B") -> bytes:
    """
    兜底纯标准库高清 PNG 图标（用于 Delphi 平台主图标或尚无封面图的未上架项目）：
    - 暖深玄武岩 + 主题色柔光渐变底（maskable 满幅安全区）
    - 中央古金圆环与 Delphi 几何 Δ 徽记
    """
    dim = max(64, min(512, int(size)))
    ar, ag, ab = _hex_to_rgb(accent_hex)
    base_r, base_g, base_b = 30, 25, 21
    gold_r, gold_g, gold_b = 216, 178, 102
    ivory_r, ivory_g, ivory_b = 250, 244, 232

    top_x, top_y = 0.50, 0.24
    bl_x, bl_y = 0.27, 0.72
    br_x, br_y = 0.73, 0.72
    bm_x, bm_y = 0.41, 0.72
    dot_x, dot_y = 0.50, 0.57

    stroke_gold = 0.024
    stroke_ivory = 0.036
    ring_r = 0.37
    ring_w = 0.011
    dot_r = 0.036
    aa = 1.35 / dim

    rows = bytearray()
    inv = 1.0 / (dim - 1) if dim > 1 else 1.0

    for y in range(dim):
        ny = y * inv
        rows.append(0)
        for x in range(dim):
            nx = x * inv
            dx_g = nx - 0.32
            dy_g = ny - 0.28
            rad = (dx_g * dx_g + dy_g * dy_g) ** 0.5
            glow = max(0.0, 1.0 - rad * 1.18)
            glow = glow * glow * 0.62

            r = base_r * (1.0 - glow) + ar * glow
            g = base_g * (1.0 - glow) + ag * glow
            b = base_b * (1.0 - glow) + ab * glow

            cd = ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) ** 0.5
            d_ring = abs(cd - ring_r)
            if d_ring < ring_w + aa:
                alpha = max(0.0, min(1.0, (ring_w + aa - d_ring) / (2.0 * aa))) * 0.42
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            d_left = _dist_point_to_segment(nx, ny, top_x, top_y, bl_x, bl_y)
            if d_left < stroke_gold + aa:
                alpha = max(0.0, min(1.0, (stroke_gold + aa - d_left) / (2.0 * aa)))
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            d_right = _dist_point_to_segment(nx, ny, top_x, top_y, br_x, br_y)
            d_base = _dist_point_to_segment(nx, ny, br_x, br_y, bm_x, bm_y)
            d_main = d_right if d_right < d_base else d_base
            if d_main < stroke_ivory + aa:
                alpha = max(0.0, min(1.0, (stroke_ivory + aa - d_main) / (2.0 * aa)))
                r = r * (1.0 - alpha) + ivory_r * alpha
                g = g * (1.0 - alpha) + ivory_g * alpha
                b = b * (1.0 - alpha) + ivory_b * alpha

            d_dot = ((nx - dot_x) ** 2 + (ny - dot_y) ** 2) ** 0.5
            if d_dot < dot_r + aa:
                alpha = max(0.0, min(1.0, (dot_r + aa - d_dot) / (2.0 * aa)))
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            rows.append(max(0, min(255, int(r + 0.5))))
            rows.append(max(0, min(255, int(g + 0.5))))
            rows.append(max(0, min(255, int(b + 0.5))))

    ihdr = struct.pack("!IIBBBBB", dim, dim, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def generate_pwa_icon_svg(accent_hex: str = "#8C3B2B") -> str:
    acc = normalize_accent(accent_hex)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192" fill="none">'
        "<defs>"
        '<radialGradient id="g" cx="32%" cy="28%" r="82%">'
        f'<stop offset="0%" stop-color="{acc}" stop-opacity="0.72"/>'
        '<stop offset="100%" stop-color="#1E1915"/>'
        "</radialGradient>"
        "</defs>"
        '<rect width="192" height="192" rx="40" fill="#1E1915"/>'
        '<rect width="192" height="192" rx="40" fill="url(#g)"/>'
        '<circle cx="96" cy="96" r="71" stroke="#D8B266" stroke-opacity="0.42" stroke-width="3"/>'
        '<path d="M96 46 L52 138" stroke="#D8B266" stroke-width="7" stroke-linecap="round"/>'
        '<path d="M96 46 L140 138 L78 138" stroke="#FAF4E8" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="96" cy="109" r="7" fill="#D8B266"/>'
        "</svg>"
    )


def build_manifest(
    *,
    app_id: str,
    scope_prefix: str,
    title: str,
    description: str = "",
    theme_color: str = "#1E1915",
    background_color: str = "#FBF7EE",
    raster_cover_url: str | None = None,
    raster_cover_mime: str | None = None,
    prefer_svg_first: bool = False,
    icon_version: str = "",
) -> dict[str, Any]:
    """构建符合 W3C Web App Manifest 规范的 JSON 字典，优先使用作品真实封面图作为应用图标。"""
    prefix = scope_prefix.rstrip("/")
    start_url = f"{prefix}/" if prefix else "/"
    scope = start_url
    icon_base = prefix if prefix else "/pwa"
    ver_q = f"?v={re.sub(r'[^0-9A-Za-z_-]', '', icon_version)[:20]}" if icon_version else ""
    clean_title = (title or "Delphi 应用").strip()[:48]
    short_title = clean_title[:12]

    icons: list[dict[str, str]] = []
    if raster_cover_url and raster_cover_mime:
        # 真实光栅封面图（如预置精选作品的高清 .jpg 封面）直接作为首选应用图标
        icons.append(
            {
                "src": raster_cover_url,
                "sizes": "512x512",
                "type": raster_cover_mime,
                "purpose": "any",
            }
        )
    if prefer_svg_first:
        icons.append(
            {
                "src": f"{icon_base}/icon.svg{ver_q}",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            }
        )
    icons.extend(
        [
            {
                "src": f"{icon_base}/icon-512.png{ver_q}",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": f"{icon_base}/icon-192.png{ver_q}",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
        ]
    )
    if not prefer_svg_first:
        icons.append(
            {
                "src": f"{icon_base}/icon.svg{ver_q}",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            }
        )

    return {
        "id": app_id or start_url,
        "name": clean_title,
        "short_name": short_title,
        "description": (description or f"{clean_title} · 由 Delphi 构建，支持离线与独立窗口运行")[:160],
        "start_url": start_url,
        "scope": scope,
        "display": "standalone",
        "orientation": "any",
        "background_color": background_color,
        "theme_color": normalize_accent(theme_color, default="#1E1915"),
        "icons": icons,
    }


def build_service_worker_js(*, cache_name: str, start_url: str) -> str:
    """
    轻量级网络优先 + 离线缓存回退 Service Worker：
    - 有网时始终拉取最新版本并顺手刷新离线缓存（作者原地更新作品后用户立即可见新版）；
    - 断网 / 地铁 / 飞行模式下自动命中本地缓存秒开，体验接近原生 App。
    """
    safe_cache = re.sub(r"[^a-zA-Z0-9._-]", "-", cache_name)[:64] or "delphi-pwa-v1"
    safe_start = json.dumps(start_url)
    return f"""const CACHE_NAME = {json.dumps(safe_cache)};
const START_URL = {safe_start};

self.addEventListener("install", (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll([START_URL]).catch(() => {{}}))
      .then(() => self.skipWaiting())
  );
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME && k.startsWith("delphi-pwa-")).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
}});

self.addEventListener("fetch", (event) => {{
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws/")) return;

  event.respondWith(
    fetch(req)
      .then((resp) => {{
        if (resp && resp.status === 200 && (resp.type === "basic" || resp.type === "default")) {{
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {{}});
        }}
        return resp;
      }})
      .catch(() => caches.match(req).then((cached) => cached || caches.match(START_URL)))
  );
}});
"""


def extract_title_from_html(html: str, fallback: str = "Delphi 应用") -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", flags=re.IGNORECASE | re.DOTALL)
    if m:
        t = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()
        if t and len(t) <= 60:
            return t
    return fallback


def inject_pwa_shell(
    html: str,
    *,
    scope_prefix: str,
    title: str,
    theme_color: str = "#1E1915",
    apple_icon_url: str | None = None,
    show_install_pill: bool = True,
) -> str:
    """
    向发布页 HTML 注入标准 PWA <head> 标签与独立打开时的「安装到桌面」轻量浮钮：
    - 绝不注入任何调试脚本（与 /preview/ 严格隔离）；
    - 当运行在 iframe 内部（如市场试玩弹窗）时完全静默，不弹出浮钮、不抢占焦点。
    """
    prefix = scope_prefix.rstrip("/")
    scope = f"{prefix}/" if prefix else "/"
    manifest_url = f"{prefix}/manifest.webmanifest" if prefix else "/manifest.webmanifest"
    sw_url = f"{prefix}/sw.js" if prefix else "/sw.js"
    icon_apple = apple_icon_url or (f"{prefix}/icon-192.png" if prefix else "/pwa/icon-192.png")
    safe_title = html_lib.escape((title or "Delphi 应用").strip()[:48], quote=True)
    safe_theme = normalize_accent(theme_color, default="#1E1915")
    safe_apple_icon = html_lib.escape(icon_apple, quote=True)

    head_tags = (
        f'<link rel="manifest" href="{manifest_url}">'
        f'<meta name="theme-color" content="{safe_theme}">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        '<meta name="mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
        f'<meta name="apple-mobile-web-app-title" content="{safe_title}">'
        f'<link rel="icon" href="{safe_apple_icon}">'
        f'<link rel="apple-touch-icon" href="{safe_apple_icon}">'
    )

    install_flag = "true" if show_install_pill else "false"
    sw_and_install_js = (
        "<script>(function(){"
        "try{"
        "if(window.self!==window.top)return;"
        f"if('serviceWorker' in navigator){{window.addEventListener('load',function(){{navigator.serviceWorker.register({json.dumps(sw_url)},{{scope:{json.dumps(scope)}}}).catch(function(){{}});}});}}"
        f"if(!{install_flag})return;"
        "var isStandalone=(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches)||window.navigator.standalone===true;"
        "if(isStandalone)return;"
        "var wantInstall=/[?&]install=1(?:&|$)/.test(location.search||'');"
        f"var dismissKey='delphi_pwa_dismiss_'+{json.dumps(scope)};"
        "if(!wantInstall){try{if(sessionStorage.getItem(dismissKey)==='1')return;}catch(e){}}"
        "var deferred=null,pill=null,pillBtn=null,tip=null;"
        "var ua=navigator.userAgent||'';"
        "var isWechat=/micromessenger|qq\\/|dingtalk|weibo/i.test(ua);"
        "var isIos=/iphone|ipad|ipod/i.test(ua);"
        "var isAndroid=/android/i.test(ua);"
        "function hideTip(){if(tip){tip.remove();tip=null;}}"
        "function hideAll(){if(pill)pill.remove();hideTip();pill=null;pillBtn=null;try{sessionStorage.setItem(dismissKey,'1');}catch(e){}}"
        "function getGuideText(){"
        "if(isWechat)return '微信/内置浏览器屏蔽了应用安装。请点右上角「···」→「在默认浏览器 / Safari 中打开」，再点「安装应用」即可生成桌面图标。';"
        "if(isIos)return '在 Safari 点底部「分享」图标 → 选择「添加到主屏幕」，即可生成独立图标、全屏运行并支持离线。';"
        "if(isAndroid)return '若未弹出系统安装窗，请点浏览器菜单（⋮ / ≡）→「安装应用」或「添加到主屏幕」，即可生成独立桌面图标。';"
        "return '若未弹出系统安装窗，请点浏览器地址栏最右侧「安装」小图标（或在右上角菜单选「安装应用 / 作为应用安装」），即可装到电脑桌面独立运行。';"
        "}"
        "function toggleTip(forceOpen){"
        "if(!document.body)return;"
        "if(tip&&!forceOpen){hideTip();return;}"
        "hideTip();"
        "tip=document.createElement('div');"
        "tip.setAttribute('style','position:fixed;right:14px;bottom:56px;z-index:2147483001;max-width:290px;padding:12px 13px;border-radius:14px;background:rgba(28,24,20,0.96);color:#FAF4E8;border:1px solid rgba(216,178,102,0.48);box-shadow:0 12px 32px rgba(0,0,0,0.34);font:400 12px/1.55 system-ui,-apple-system,sans-serif;');"
        "var hd=document.createElement('div');"
        "hd.setAttribute('style','display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;font-weight:600;color:#E6C276;');"
        "var ttl=document.createElement('span');ttl.textContent=deferred?'一键安装为独立 App':'安装为手机 / 桌面独立 App';"
        "var x=document.createElement('button');x.type='button';x.textContent='×';x.setAttribute('style','background:none;border:0;color:rgba(250,244,232,0.68);font:600 15px/1 system-ui;cursor:pointer;padding:0 2px;');x.onclick=hideTip;"
        "hd.appendChild(ttl);hd.appendChild(x);tip.appendChild(hd);"
        "var p=document.createElement('div');p.textContent=deferred?'点击下方按钮即可把本作品直接安装到桌面，独立窗口打开、断网也可用。':getGuideText();tip.appendChild(p);"
        "if(deferred){"
        "var go=document.createElement('button');go.type='button';go.textContent='立即安装到桌面';"
        "go.setAttribute('style','margin-top:9px;width:100%;padding:7px 10px;border-radius:9px;border:0;background:#B54D38;color:#FFFDF8;font:600 12px/1.2 system-ui;cursor:pointer;');"
        "go.onclick=function(){if(!deferred)return;var d=deferred;deferred=null;d.prompt();d.userChoice.then(function(r){if(r&&r.outcome==='accepted')hideAll();else hideTip();}).catch(function(){hideTip();});};"
        "tip.appendChild(go);"
        "}"
        "document.body.appendChild(tip);"
        "}"
        "function handlePillClick(){"
        "if(deferred){var d=deferred;deferred=null;d.prompt();d.userChoice.then(function(r){if(r&&r.outcome==='accepted')hideAll();else ensurePill('安装应用');}).catch(function(){});return;}"
        "toggleTip(false);"
        "}"
        "function ensurePill(label){"
        "if(!document.body)return;"
        "if(pill&&pillBtn){pillBtn.textContent=label;return;}"
        "pill=document.createElement('div');"
        "pill.setAttribute('style','position:fixed;right:14px;bottom:14px;z-index:2147483000;display:inline-flex;align-items:center;gap:6px;padding:7px 10px 7px 12px;border-radius:999px;background:rgba(30,25,21,0.92);color:#FAF4E8;border:1px solid rgba(216,178,102,0.46);box-shadow:0 8px 24px rgba(0,0,0,0.26);font:500 12px/1.2 system-ui,-apple-system,sans-serif;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);');"
        "pillBtn=document.createElement('button');"
        "pillBtn.type='button';pillBtn.textContent=label;"
        "pillBtn.setAttribute('style','background:none;border:0;color:#FAF4E8;font:inherit;cursor:pointer;padding:0;white-space:nowrap;');"
        "pillBtn.onclick=handlePillClick;"
        "var cls=document.createElement('button');"
        "cls.type='button';cls.textContent='×';cls.setAttribute('aria-label','关闭');"
        "cls.setAttribute('style','background:none;border:0;color:rgba(250,244,232,0.65);font:600 14px/1 system-ui;cursor:pointer;padding:0 2px;');"
        "cls.onclick=hideAll;"
        "pill.appendChild(pillBtn);pill.appendChild(cls);document.body.appendChild(pill);"
        "}"
        "window.addEventListener('beforeinstallprompt',function(e){"
        "e.preventDefault();deferred=e;"
        "ensurePill('安装到桌面');"
        "if(wantInstall)toggleTip(true);"
        "});"
        "window.addEventListener('appinstalled',hideAll);"
        "function showFallback(){"
        "ensurePill(deferred?'安装到桌面':(isIos?'添加到主屏幕':'安装应用'));"
        "if(wantInstall&&!tip)toggleTip(true);"
        "}"
        "if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',function(){setTimeout(showFallback,wantInstall?450:1100);});"
        "else setTimeout(showFallback,wantInstall?450:1100);"
        "}catch(e){}"
        "})();</script>"
    )

    payload = head_tags + sw_and_install_js
    lower = html.lower()
    head_idx = lower.find("<head")
    if head_idx != -1:
        head_end = lower.find(">", head_idx)
        if head_end != -1:
            return html[: head_end + 1] + payload + html[head_end + 1 :]
    return payload + html
