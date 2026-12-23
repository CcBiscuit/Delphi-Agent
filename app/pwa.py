"""
Delphi 动态 PWA（Progressive Web App）打包模块。

职责：
1. 为平台本身以及每一个已发布作品（/published/{id}/）与市场作品（/market-play/{id}/）
   动态生成独立的 manifest.webmanifest、离线优先回退 Service Worker（sw.js）与真实 PNG 应用图标；
2. 零外部图像库依赖：使用标准库 zlib + struct 生成 192x192 / 512x512 抗锯齿圆角几何 Δ 徽标 PNG，
   满足 Chrome/Edge 原生安装（beforeinstallprompt）与 iOS Safari「添加到主屏幕」（apple-touch-icon）规范；
3. 向独立访问的发布页安全注入 PWA 元信息、Service Worker 注册与轻量可关闭的「安装到桌面」引导浮钮
   （在 iframe 内预览/试玩时自动静默，不干扰工作台与沙箱隔离）。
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


@functools.lru_cache(maxsize=64)
def generate_pwa_icon_png(size: int = 192, accent_hex: str = "#8C3B2B") -> bytes:
    """
    纯标准库生成高清 PNG 应用图标（支持 192 / 512 等任意尺寸，内存 LRU 缓存）：
    - 暖深玄武岩 + 作品主题色柔光渐变底（maskable 满幅安全区，兼容 Android 自适应裁切与 iOS 圆角）
    - 中央古金圆环与 Delphi 开放式几何 Δ 徽记 + 核心星点
    """
    dim = max(64, min(512, int(size)))
    ar, ag, ab = _hex_to_rgb(accent_hex)
    # 深玄武岩基色 (#1E1915) 与作品主题色柔和融合
    base_r, base_g, base_b = 30, 25, 21
    gold_r, gold_g, gold_b = 216, 178, 102
    ivory_r, ivory_g, ivory_b = 250, 244, 232

    # 归一化坐标下的几何 Δ 顶点（留足 20% maskable 安全边距）
    top_x, top_y = 0.50, 0.24
    bl_x, bl_y = 0.27, 0.72
    br_x, br_y = 0.73, 0.72
    bm_x, bm_y = 0.41, 0.72  # 开放底边左起点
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
        rows.append(0)  # PNG filter type 0 (None)
        for x in range(dim):
            nx = x * inv
            # 对角径向柔光背景
            dx_g = nx - 0.32
            dy_g = ny - 0.28
            rad = (dx_g * dx_g + dy_g * dy_g) ** 0.5
            glow = max(0.0, 1.0 - rad * 1.18)
            glow = glow * glow * 0.62

            r = base_r * (1.0 - glow) + ar * glow
            g = base_g * (1.0 - glow) + ag * glow
            b = base_b * (1.0 - glow) + ab * glow

            # 外圈纤细古金光环
            cd = ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) ** 0.5
            d_ring = abs(cd - ring_r)
            if d_ring < ring_w + aa:
                alpha = max(0.0, min(1.0, (ring_w + aa - d_ring) / (2.0 * aa))) * 0.42
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            # 左斜边（古金细线）
            d_left = _dist_point_to_segment(nx, ny, top_x, top_y, bl_x, bl_y)
            if d_left < stroke_gold + aa:
                alpha = max(0.0, min(1.0, (stroke_gold + aa - d_left) / (2.0 * aa)))
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            # 右斜边 + 开放底边（象牙白主笔）
            d_right = _dist_point_to_segment(nx, ny, top_x, top_y, br_x, br_y)
            d_base = _dist_point_to_segment(nx, ny, br_x, br_y, bm_x, bm_y)
            d_main = d_right if d_right < d_base else d_base
            if d_main < stroke_ivory + aa:
                alpha = max(0.0, min(1.0, (stroke_ivory + aa - d_main) / (2.0 * aa)))
                r = r * (1.0 - alpha) + ivory_r * alpha
                g = g * (1.0 - alpha) + ivory_g * alpha
                b = b * (1.0 - alpha) + ivory_b * alpha

            # 中心古金圆点
            d_dot = ((nx - dot_x) ** 2 + (ny - dot_y) ** 2) ** 0.5
            if d_dot < dot_r + aa:
                alpha = max(0.0, min(1.0, (dot_r + aa - d_dot) / (2.0 * aa)))
                r = r * (1.0 - alpha) + gold_r * alpha
                g = g * (1.0 - alpha) + gold_g * alpha
                b = b * (1.0 - alpha) + gold_b * alpha

            rows.append(max(0, min(255, int(r + 0.5))))
            rows.append(max(0, min(255, int(g + 0.5))))
            rows.append(max(0, min(255, int(b + 0.5))))

    ihdr = struct.pack("!IIBBBBB", dim, dim, 8, 2, 0, 0, 0)  # 8-bit RGB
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
) -> dict[str, Any]:
    """构建符合 W3C Web App Manifest 规范的 JSON 字典。"""
    prefix = scope_prefix.rstrip("/")
    start_url = f"{prefix}/" if prefix else "/"
    scope = start_url
    icon_base = prefix if prefix else "/pwa"
    clean_title = (title or "Delphi 应用").strip()[:48]
    short_title = clean_title[:12]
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
        "icons": [
            {
                "src": f"{icon_base}/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": f"{icon_base}/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": f"{icon_base}/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            },
        ],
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
  if (url.pathname.startsWith("/api/")) return;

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
    icon_192 = f"{prefix}/icon-192.png" if prefix else "/pwa/icon-192.png"
    safe_title = html_lib.escape((title or "Delphi 应用").strip()[:48], quote=True)
    safe_theme = normalize_accent(theme_color, default="#1E1915")

    head_tags = (
        f'<link rel="manifest" href="{manifest_url}">'
        f'<meta name="theme-color" content="{safe_theme}">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        '<meta name="mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
        f'<meta name="apple-mobile-web-app-title" content="{safe_title}">'
        f'<link rel="apple-touch-icon" href="{icon_192}">'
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
        f"var dismissKey='delphi_pwa_dismiss_'+{json.dumps(scope)};"
        "try{if(sessionStorage.getItem(dismissKey)==='1')return;}catch(e){}"
        "var deferred=null,pill=null,tip=null;"
        "var isIos=/iphone|ipad|ipod/i.test(navigator.userAgent||'');"
        "function hideAll(){if(pill)pill.remove();if(tip)tip.remove();try{sessionStorage.setItem(dismissKey,'1');}catch(e){}}"
        "function ensurePill(label,onClick){"
        "if(pill||!document.body)return;"
        "pill=document.createElement('div');"
        "pill.setAttribute('style','position:fixed;right:14px;bottom:14px;z-index:2147483000;display:inline-flex;align-items:center;gap:6px;padding:7px 10px 7px 12px;border-radius:999px;background:rgba(30,25,21,0.9);color:#FAF4E8;border:1px solid rgba(216,178,102,0.42);box-shadow:0 8px 24px rgba(0,0,0,0.24);font:500 12px/1.2 system-ui,-apple-system,sans-serif;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);');"
        "var btn=document.createElement('button');"
        "btn.type='button';btn.textContent=label;"
        "btn.setAttribute('style','background:none;border:0;color:#FAF4E8;font:inherit;cursor:pointer;padding:0;white-space:nowrap;');"
        "btn.onclick=onClick;"
        "var cls=document.createElement('button');"
        "cls.type='button';cls.textContent='×';cls.setAttribute('aria-label','关闭');"
        "cls.setAttribute('style','background:none;border:0;color:rgba(250,244,232,0.65);font:600 14px/1 system-ui;cursor:pointer;padding:0 2px;');"
        "cls.onclick=hideAll;"
        "pill.appendChild(btn);pill.appendChild(cls);document.body.appendChild(pill);"
        "}"
        "window.addEventListener('beforeinstallprompt',function(e){"
        "e.preventDefault();deferred=e;"
        "ensurePill('安装到桌面',function(){"
        "if(!deferred)return;deferred.prompt();"
        "deferred.userChoice.then(function(){deferred=null;hideAll();}).catch(function(){});"
        "});"
        "});"
        "window.addEventListener('appinstalled',hideAll);"
        "if(isIos){"
        "window.addEventListener('load',function(){"
        "setTimeout(function(){"
        "if(deferred)return;"
        "ensurePill('添加到主屏幕',function(){"
        "if(tip){tip.remove();tip=null;return;}"
        "tip=document.createElement('div');"
        "tip.setAttribute('style','position:fixed;right:14px;bottom:56px;z-index:2147483000;max-width:250px;padding:10px 12px;border-radius:12px;background:rgba(30,25,21,0.95);color:#FAF4E8;border:1px solid rgba(216,178,102,0.42);box-shadow:0 10px 28px rgba(0,0,0,0.3);font:400 12px/1.55 system-ui,-apple-system,sans-serif;');"
        "tip.textContent='在 Safari 点底部「分享」按钮，选择「添加到主屏幕」，即可像独立 App 全屏启动并离线使用。';"
        "document.body.appendChild(tip);"
        "});"
        "},1200);"
        "});"
        "}"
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
