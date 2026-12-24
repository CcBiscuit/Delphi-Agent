"""独立作品页外层强沙箱壳与严格 CSP 策略。

核心安全原则：
1. 所有不可信用户/AI 生成 HTML 响应（/preview/{id}/、/published/{id}/?embed=1、/market-play/{id}/?embed=1）
   一律附加 `Content-Security-Policy: sandbox ...`（严禁 `allow-same-origin`），并收紧
   `connect-src 'none' / form-action 'none' / base-uri 'none' / object-src 'none'`；
   即便攻击者绕过外层壳直连 `?embed=1`，浏览器仍将其隔离在不可信 opaque `null` origin，
   绝无法读取主站 `delphi_auth_token_v1` 或 Cookie。
2. 独立打开 `/published/{id}/` 与 `/market-play/{id}/` 时，由本模块生成受信任的外层壳页面：
   - 承载 PWA 清单、离线 Service Worker 与全浏览器「安装应用」浮钮；
   - 以全屏 `<iframe sandbox="allow-scripts allow-forms allow-modals allow-pointer-lock allow-downloads">`
     （无 `allow-same-origin`）隔离加载作品；
   - 严格校验 `ev.source === frame.contentWindow` 后，代理转发 `window.DelphiGame` / `window.DelphiApp`
     排行榜、云端防丢存档与 WebSocket 双人联机 RPC，主站登录态全程不暴露给作品代码。
"""

from __future__ import annotations

import html as _html
import json

from app.pwa import inject_pwa_shell

# 不可信作品 HTML 响应统一强制下发的严格 CSP（含无 allow-same-origin 的 sandbox 指令）
USER_HTML_SANDBOX_CSP = (
    "sandbox allow-scripts allow-forms allow-modals allow-pointer-lock allow-downloads; "
    "default-src 'none'; "
    "script-src 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com; "
    "style-src 'unsafe-inline' https:; "
    "img-src data: blob: https:; "
    "font-src data: https:; "
    "media-src data: blob: https:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "object-src 'none'"
)

# 外层受信任沙箱壳自身的 CSP（允许同源 API/WS 与内联壳脚本，禁止插件与外部表单）
SHELL_CSP = (
    "default-src 'self' https: data: blob:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https: data: blob:; "
    "connect-src 'self' ws: wss:; "
    "frame-src 'self'; "
    "form-action 'none'; "
    "base-uri 'self'; "
    "object-src 'none'"
)


def build_standalone_sandbox_shell(
    *,
    embed_src: str,
    scope_prefix: str,
    game_id: str,
    title: str,
    theme_color: str = "#8C3B2B",
    apple_icon_url: str | None = None,
    show_leaderboard_pill: bool = False,
) -> str:
    """构建独立标签页 / PWA 使用的受信任外层强沙箱壳页面。"""
    safe_title = _html.escape((title or "Delphi 作品").strip()[:60], quote=True)
    safe_src = _html.escape(embed_src, quote=True)
    gid_json = json.dumps(game_id)
    show_lb_js = "true" if show_leaderboard_pill else "false"

    shell_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>{safe_title}</title>
  <style>
    html, body {{
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: #141210;
    }}
    #delphiSandboxFrame {{
      display: block;
      width: 100vw;
      height: 100dvh;
      border: 0;
      background: #ffffff;
    }}
  </style>
</head>
<body>
  <iframe
    id="delphiSandboxFrame"
    title="{safe_title}"
    src="{safe_src}"
    sandbox="allow-scripts allow-forms allow-modals allow-pointer-lock allow-downloads"
    allow="fullscreen"
    referrerpolicy="no-referrer"
  ></iframe>

  <script>
  (function(){{
    var GAME_ID = {gid_json};
    var SHOW_LB_PILL = {show_lb_js};
    var frame = document.getElementById("delphiSandboxFrame");
    var activeWs = null;

    function getAuthHeaders() {{
      var h = {{ "Content-Type": "application/json" }};
      try {{
        var tok = localStorage.getItem("delphi_auth_token_v1") || "";
        if (tok) h["Authorization"] = "Bearer " + tok;
        var gid = localStorage.getItem("delphi_guest_id_v1") || "";
        if (!gid) {{
          gid = "g_" + Math.random().toString(36).slice(2, 12);
          localStorage.setItem("delphi_guest_id_v1", gid);
        }}
        h["X-Guest-Id"] = gid;
      }} catch (e) {{}}
      return h;
    }}

    function showToast(msg, ok) {{
      var el = document.getElementById("__delphi_shell_toast");
      if (!el) {{
        el = document.createElement("div");
        el.id = "__delphi_shell_toast";
        el.style.cssText = "position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483645;padding:7px 14px;border-radius:999px;font-size:12px;font-weight:600;color:#FFFDF9;box-shadow:0 6px 20px rgba(0,0,0,0.28);pointer-events:none;transition:opacity 0.25s;font-family:system-ui,-apple-system,sans-serif;";
        document.body.appendChild(el);
      }}
      el.textContent = msg;
      el.style.background = ok === false ? "rgba(158,52,43,0.92)" : "rgba(38,31,24,0.9)";
      el.style.opacity = "1";
      clearTimeout(el._t);
      el._t = setTimeout(function(){{ el.style.opacity = "0"; }}, 2600);
    }}

    function mountLeaderboardPill() {{
      if (!SHOW_LB_PILL || document.getElementById("__delphi_shell_lb_btn")) return;
      var btn = document.createElement("button");
      btn.id = "__delphi_shell_lb_btn";
      btn.type = "button";
      btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M8 21h8m-4-4v4m-5-9a5 5 0 0010 0V5H7v7zm10-5h2a2 2 0 010 4h-2M7 7H5a2 2 0 000 4h2"/></svg><span>全服榜</span>';
      btn.style.cssText = "position:fixed;right:14px;bottom:62px;z-index:2147483640;display:inline-flex;align-items:center;gap:5px;padding:7px 12px;border-radius:999px;border:1px solid rgba(232,206,152,0.45);background:rgba(30,25,21,0.88);color:#F7E9C8;font-size:12px;font-weight:600;cursor:pointer;box-shadow:0 6px 18px rgba(0,0,0,0.28);backdrop-filter:blur(8px);font-family:system-ui,-apple-system,sans-serif;";
      var drawer = document.createElement("div");
      drawer.id = "__delphi_shell_lb_drawer";
      drawer.style.cssText = "display:none;position:fixed;right:14px;bottom:104px;width:280px;max-width:calc(100vw - 28px);max-height:60vh;overflow:auto;z-index:2147483641;border-radius:14px;border:1px solid rgba(232,206,152,0.35);background:rgba(28,24,20,0.95);color:#F5EFE4;padding:12px;box-shadow:0 12px 32px rgba(0,0,0,0.42);font-family:system-ui,-apple-system,sans-serif;font-size:12px;";
      async function refreshLb() {{
        drawer.innerHTML = '<div style="font-weight:600;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;"><span>全服排行榜</span><span style="font-size:11px;opacity:0.7;">实时</span></div><div style="opacity:0.7;">加载中…</div>';
        try {{
          var r = await fetch("/api/games/" + encodeURIComponent(GAME_ID) + "/leaderboard?limit=15", {{ headers: getAuthHeaders() }});
          var d = await r.json();
          var rows = d.entries || [];
          var unit = d.unit || "分";
          var hdr = '<div style="font-weight:600;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;"><span>全服排行榜（' + (d.total_players || 0) + '人）</span><button id="__dlb_x" style="background:none;border:0;color:#D8C9AE;cursor:pointer;font-size:15px;">×</button></div>';
          if (!rows.length) {{
            drawer.innerHTML = hdr + '<div style="opacity:0.7;padding:8px 0;">暂无上榜成绩，完成一局即可上榜！</div>';
          }} else {{
            drawer.innerHTML = hdr + rows.map(function(e){{
              var n = String(e.player_name || "玩家").replace(/</g, "&lt;");
              return '<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 2px;border-top:1px solid rgba(255,255,255,0.08);"><span>#' + e.rank + ' ' + n + '</span><span style="color:#E6C275;font-weight:600;">' + e.score + ' ' + unit + '</span></div>';
            }}).join("");
          }}
          var x = document.getElementById("__dlb_x");
          if (x) x.onclick = function(){{ drawer.style.display = "none"; }};
        }} catch (err) {{
          drawer.innerHTML = '<div style="color:#E88A7A;">读取排行榜失败</div>';
        }}
      }}
      btn.onclick = function(){{
        var open = drawer.style.display !== "none";
        drawer.style.display = open ? "none" : "block";
        if (!open) refreshLb();
      }};
      document.body.appendChild(drawer);
      document.body.appendChild(btn);
    }}

    function closeWs() {{
      if (activeWs) {{
        try {{ activeWs.close(); }} catch (e) {{}}
        activeWs = null;
      }}
    }}

    function postToFrame(payload) {{
      try {{
        if (frame && frame.contentWindow) frame.contentWindow.postMessage(payload, "*");
      }} catch (e) {{}}
    }}

    window.addEventListener("message", async function(ev){{
      if (!frame || !frame.contentWindow || ev.source !== frame.contentWindow) return;
      var msg = ev.data || {{}};
      if (msg.type !== "DELPHI_GAME_RPC") return;
      var reqId = msg.reqId;
      var action = msg.action || "";
      var payload = msg.payload || {{}};

      function reply(ok, dataOrErr) {{
        postToFrame({{
          type: "DELPHI_GAME_RPC_RES",
          reqId: reqId,
          ok: ok,
          data: ok ? dataOrErr : null,
          error: ok ? "" : String(dataOrErr || "操作失败"),
        }});
      }}

      try {{
        if (action === "submit_score") {{
          var r = await fetch("/api/games/" + encodeURIComponent(GAME_ID) + "/scores", {{
            method: "POST",
            headers: getAuthHeaders(),
            body: JSON.stringify({{
              score: Number(payload.score || 0),
              meta: payload.meta || {{}},
              unit: payload.unit || "分",
              lower_is_better: Boolean(payload.lower_is_better),
            }}),
          }});
          var d = await r.json();
          if (!r.ok) return reply(false, d.detail || "成绩上报失败");
          SHOW_LB_PILL = true;
          mountLeaderboardPill();
          showToast(d.is_new_best ? ("新纪录！全服第 " + (d.rank || "-") + " 名") : ("成绩已同步全服榜（第 " + (d.rank || "-") + " 名）"));
          return reply(true, d);
        }}

        if (action === "get_leaderboard") {{
          var lim = Math.max(1, Math.min(50, Number(payload.limit || 20)));
          var r2 = await fetch("/api/games/" + encodeURIComponent(GAME_ID) + "/leaderboard?limit=" + lim, {{ headers: getAuthHeaders() }});
          var d2 = await r2.json();
          if (!r2.ok) return reply(false, d2.detail || "获取排行榜失败");
          return reply(true, d2);
        }}

        if (action === "storage_get") {{
          var k = encodeURIComponent(String(payload.key || ""));
          var r3 = await fetch("/api/apps/" + encodeURIComponent(GAME_ID) + "/storage/" + k, {{ headers: getAuthHeaders() }});
          if (!r3.ok) return reply(true, {{ found: false, value: null }});
          return reply(true, await r3.json());
        }}

        if (action === "storage_set") {{
          var k2 = encodeURIComponent(String(payload.key || ""));
          var r4 = await fetch("/api/apps/" + encodeURIComponent(GAME_ID) + "/storage/" + k2, {{
            method: "PUT",
            headers: getAuthHeaders(),
            body: JSON.stringify({{ value: payload.value }}),
          }});
          var d4 = await r4.json();
          if (!r4.ok) return reply(false, d4.detail || "存档失败");
          return reply(true, d4);
        }}

        if (action === "storage_remove") {{
          var k3 = encodeURIComponent(String(payload.key || ""));
          var r5 = await fetch("/api/apps/" + encodeURIComponent(GAME_ID) + "/storage/" + k3, {{
            method: "DELETE",
            headers: getAuthHeaders(),
          }});
          if (!r5.ok) return reply(false, "删除存档失败");
          return reply(true, {{ ok: true }});
        }}

        if (action === "room_create" || action === "room_join") {{
          closeWs();
          var roomCode = String(payload.roomCode || "").trim().toUpperCase();
          var playerName = String(payload.playerName || "玩家").slice(0, 20);
          if (action === "room_create") {{
            var rc = await fetch("/api/games/" + encodeURIComponent(GAME_ID) + "/rooms", {{
              method: "POST",
              headers: getAuthHeaders(),
              body: JSON.stringify({{ max_players: Math.max(2, Math.min(8, Number(payload.maxPlayers || 2))) }}),
            }});
            var dc = await rc.json();
            if (!rc.ok) return reply(false, dc.detail || "创建房间失败");
            roomCode = dc.room_code;
          }}
          var proto = location.protocol === "https:" ? "wss:" : "ws:";
          var wsUrl = proto + "//" + location.host + "/ws/game/" + encodeURIComponent(GAME_ID) + "/" + encodeURIComponent(roomCode) + "?name=" + encodeURIComponent(playerName);
          var ws = new WebSocket(wsUrl);
          activeWs = ws;
          var settled = false;
          ws.onmessage = function(wev){{
            var data;
            try {{ data = JSON.parse(wev.data); }} catch (e) {{ return; }}
            if (data.type === "welcome" && !settled) {{
              settled = true;
              reply(true, {{
                roomCode: data.room_code,
                playerId: data.player_id,
                playerIndex: data.player_index,
                isHost: data.is_host,
                players: data.players || [],
                maxPlayers: data.max_players || 2,
              }});
            }} else if (data.type === "error" && !settled) {{
              settled = true;
              reply(false, data.message || "加入房间失败");
            }} else {{
              postToFrame({{ type: "DELPHI_GAME_EVENT", event: data.type, data: data }});
            }}
          }};
          ws.onerror = function(){{
            if (!settled) {{ settled = true; reply(false, "联机连接失败"); }}
          }};
          ws.onclose = function(){{
            if (activeWs === ws) activeWs = null;
            postToFrame({{ type: "DELPHI_GAME_EVENT", event: "disconnected", data: {{}} }});
          }};
          return;
        }}

        if (action === "room_send") {{
          if (!activeWs || activeWs.readyState !== 1) return reply(false, "尚未连接房间");
          activeWs.send(JSON.stringify({{ type: "game_msg", payload: payload.payload }}));
          return reply(true, {{ ok: true }});
        }}

        if (action === "room_leave") {{
          closeWs();
          return reply(true, {{ ok: true }});
        }}

        reply(false, "未知操作");
      }} catch (err) {{
        reply(false, err && err.message ? err.message : "操作失败");
      }}
    }});

    ["keydown", "keyup"].forEach(function(evType){{
      window.addEventListener(evType, function(e){{
        if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;
        postToFrame({{ type: "DELPHI_FWD_KEY", eventType: evType, key: e.key, code: e.code }});
      }});
    }});

    window.addEventListener("beforeunload", closeWs);
    if (SHOW_LB_PILL) mountLeaderboardPill();
  }})();
  </script>
</body>
</html>"""

    return inject_pwa_shell(
        shell_html,
        scope_prefix=scope_prefix,
        title=title,
        theme_color=theme_color,
        apple_icon_url=apple_icon_url,
        show_install_pill=True,
    )
