from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from typing import Any, AsyncGenerator

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import CodingAgent
from app.auth import AuthError, AuthManager
from app.config import (
    DEFAULT_LLM_API_KEY,
    DEFAULT_LLM_MODEL,
    FREE_DAILY_GLOBAL_LIMIT,
    FREE_DAILY_USER_LIMIT,
    GITHUB_BRANCH,
    GITHUB_OWNER,
    GITHUB_REPO,
    GITHUB_TOKEN,
    PORT,
    PREVIEW_SIGNING_SECRET,
    PUBLIC_BASE_URL,
    WEB_DIR,
    is_admin_email,
    is_github_deploy_configured,
    is_safe_public_url,
    resolve_llm_config,
)
from app.cover import generate_auto_cover_svg, sanitize_svg
from app.deploy import publish_github_pages, publish_local
from app.icarus import IcarusLeaderboardManager
from app.market import MarketManager, get_seed_author_profile
from app.pwa import (
    build_manifest,
    build_service_worker_js,
    extract_title_from_html,
    generate_pwa_icon_png,
    generate_pwa_icon_svg,
    inject_pwa_shell,
)
from app.usage import DailyFreeQuotaManager, UsageTracker
from app.workspace import WorkspaceError, WorkspaceManager

app = FastAPI(title="Delphi · AI Coding Agent", version="0.5.0")

_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024  # 4 MB（满足 2MB Base64 头像上传，拦截超大请求体 DoS）


class _SlidingRateLimiter:
    """轻量线程安全滑动窗口限流器，防范人机挑战刷券与匿名刷爆大模型额度。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, list[float]] = {}

    def check(self, key: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._buckets.get(key, []) if now - t < window_seconds]
            if len(hits) >= limit:
                self._buckets[key] = hits
                return False
            hits.append(now)
            self._buckets[key] = hits
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


rate_limiter = _SlidingRateLimiter()


_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,253}$")


def _resolve_public_base_url(request: Request) -> tuple[str, bool]:
    """解析当前站点的对外访问根地址（优先 PUBLIC_BASE_URL，其次反代 X-Forwarded-*，最后回退 request.base_url）。"""
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL, is_safe_public_url(PUBLIC_BASE_URL)
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if fwd_host and _SAFE_HOST_RE.match(fwd_host):
        proto = fwd_proto if fwd_proto in {"http", "https"} else (request.url.scheme or "http")
        candidate = f"{proto}://{fwd_host}".rstrip("/")
        return candidate, is_safe_public_url(candidate)
    fallback = str(request.base_url).rstrip("/")
    if fwd_proto in {"http", "https"} and fallback.startswith(("http://", "https://")):
        rest = fallback.split("://", 1)[1]
        fallback = f"{fwd_proto}://{rest}".rstrip("/")
    return fallback, is_safe_public_url(fallback)


def _client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd[:64]
    return (request.client.host if request.client else "") or "unknown"


def _enforce_rate_limit(bucket: str, identity: str, limit: int, window_seconds: float = 60.0) -> None:
    if not rate_limiter.check(f"{bucket}:{identity}", limit=limit, window_seconds=window_seconds):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


@app.middleware("http")
async def security_and_body_limit_middleware(request: Request, call_next):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_REQUEST_BODY_BYTES:
                return JSONResponse(status_code=413, content={"detail": "请求体超过大小限制（最大 4 MB）"})
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": "非法的 Content-Length"})
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    path = request.url.path
    if path == "/":
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self' https: data: blob:; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://challenges.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' https: data: blob:; "
            "frame-src 'self' https://challenges.cloudflare.com; "
            "frame-ancestors 'self'",
        )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

ASSETS_DIR = WEB_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")

workspace_mgr = WorkspaceManager()
usage_tracker = UsageTracker()
free_quota_mgr = DailyFreeQuotaManager()
market_mgr = MarketManager()
auth_mgr = AuthManager()
icarus_mgr = IcarusLeaderboardManager()
coding_agent = CodingAgent(workspace_mgr, usage_tracker=usage_tracker)

# 可在运行期或测试中读取/调整的每日免费体验限额
free_daily_user_limit = FREE_DAILY_USER_LIMIT
free_daily_global_limit = FREE_DAILY_GLOBAL_LIMIT


def _free_quota_keys(request: Request, authorization: str | None) -> list[str]:
    keys = [f"ip:{_client_ip(request)}"]
    user, _ = _resolve_actor(authorization, None)
    if user and user.get("id"):
        keys.append(f"usr:{user['id']}")
    return keys


def _consume_free_quota_if_needed(
    request: Request,
    authorization: str | None,
    x_llm_api_key: str | None,
    llm_config: dict[str, str],
) -> None:
    """使用服务端默认 API Key 时执行每日免费体验配额校验；用户自带 API Key 完全不受限制。"""
    if (x_llm_api_key or "").strip():
        return
    if not llm_config.get("api_key"):
        return
    if free_daily_user_limit <= 0 and free_daily_global_limit <= 0:
        return
    ok, msg, _ = free_quota_mgr.check_and_consume(
        _free_quota_keys(request, authorization),
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
    )
    if not ok:
        raise HTTPException(status_code=429, detail=msg)


def _apply_cover_quota_guard(
    request: Request,
    authorization: str | None,
    x_llm_api_key: str | None,
    llm_config: dict[str, str],
) -> dict[str, str]:
    """封面生成若使用默认 Key 且免费额度已满，则优雅降级为免费主题矢量封面，避免阻断发布。"""
    if (x_llm_api_key or "").strip() or not llm_config.get("api_key"):
        return llm_config
    if free_daily_user_limit <= 0 and free_daily_global_limit <= 0:
        return llm_config
    if not free_quota_mgr.can_use(
        _free_quota_keys(request, authorization),
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
    ):
        return {**llm_config, "api_key": ""}
    return llm_config


# ---------------------------------------------------------------------------
# 请求体定义
# ---------------------------------------------------------------------------
class CreateProjectRequest(BaseModel):
    title: str = Field(default="未命名项目", max_length=60)
    mode: str = Field(default="auto")


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    mode: str = Field(default="auto")


class PolishRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    mode: str = Field(default="auto")


class FixRuntimeRequest(BaseModel):
    error_message: str = Field(..., min_length=1, max_length=4000)
    mode: str = Field(default="auto")


class DeployRequest(BaseModel):
    github_token: str | None = None
    github_owner: str | None = None
    github_repo: str | None = None
    github_branch: str | None = None


class MarketPublishRequest(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=64)
    author_id: str = Field(default="", max_length=64)
    author_name: str = Field(default="Delphi 创作者", max_length=40)
    title: str = Field(default="", max_length=60)
    description: str = Field(default="", max_length=200)
    category: str = Field(default="game")
    tag: str = Field(default="原创", max_length=16)
    cover_svg: str | None = None
    cover_source: str = Field(default="")
    target_item_id: str | None = Field(default=None, max_length=64)
    publish_as_new: bool = False


class DirectMessageSendRequest(BaseModel):
    recipient_id: str = Field(..., min_length=1, max_length=64)
    content: str = Field(..., min_length=1, max_length=600)


class GenerateCoverRequest(BaseModel):
    title: str = Field(default="", max_length=60)
    description: str = Field(default="", max_length=200)
    category: str = Field(default="game")
    tag: str = Field(default="原创", max_length=16)


class MarketUserActionRequest(BaseModel):
    user_id: str = Field(default="", max_length=64)
    actor_name: str = Field(default="Delphi 创作者", max_length=40)
    actor_color: str = Field(default="#8C3B2B", max_length=24)


class MarketCommentCreateRequest(BaseModel):
    user_id: str = Field(default="", max_length=64)
    author_name: str = Field(default="Delphi 创作者", max_length=40)
    author_color: str = Field(default="#8C3B2B", max_length=24)
    content: str = Field(..., min_length=1, max_length=500)
    parent_id: str | None = None
    reply_to_comment_id: str | None = None


class NotificationReadRequest(BaseModel):
    user_id: str = Field(default="", max_length=64)
    notification_id: str | None = None
    mark_all: bool = False


class AuthCheckEmailRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)


class AuthVerifyChallengeRequest(BaseModel):
    challenge_id: str = Field(..., min_length=4, max_length=80)
    slider_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    action: str = Field(default="click", max_length=24)


class AuthSendCodeRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    human_token: str = Field(..., min_length=4, max_length=2048)
    purpose: str = Field(default="register")


class AuthRegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    password: str = Field(..., min_length=6, max_length=128)
    code: str = Field(..., min_length=6, max_length=6)
    display_name: str = Field(default="", max_length=24)
    avatar_color: str = Field(default="#8C3B2B", max_length=24)
    claim_guest_id: str = Field(default="", max_length=64)


class AuthLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)
    human_token: str = Field(..., min_length=4, max_length=2048)
    claim_guest_id: str = Field(default="", max_length=64)


class AuthProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=24)
    avatar_color: str | None = Field(default=None, max_length=24)
    avatar_url: str | None = Field(default=None, max_length=256)


class AuthChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class AuthAvatarUploadRequest(BaseModel):
    data_url: str = Field(..., min_length=32, max_length=3_200_000)


class IcarusScoreRequest(BaseModel):
    score: int = Field(..., ge=0, le=999)
    duration_ms: int = Field(default=0, ge=0, le=3_600_000)
    player_name: str = Field(default="", max_length=24)


class AdminBanRequest(BaseModel):
    banned: bool = True


class AdminResetQuotaRequest(BaseModel):
    key: str = Field(default="", max_length=120)


def _extract_bearer_token(authorization: str | None) -> str:
    raw = (authorization or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return ""


def _get_current_user(authorization: str | None) -> dict[str, Any] | None:
    token = _extract_bearer_token(authorization)
    if not token:
        return None
    return auth_mgr.get_user_by_token(token)


def _require_admin(authorization: str | None) -> dict[str, Any]:
    user = _require_user(authorization)
    if not is_admin_email(user.get("email")):
        raise HTTPException(status_code=403, detail="仅管理员账号可访问管理后台")
    return user


def _require_user(authorization: str | None) -> dict[str, Any]:
    user = _get_current_user(authorization)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录后再继续操作")
    return user


def _resolve_actor(
    authorization: str | None,
    x_guest_id: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    user = _get_current_user(authorization)
    if user:
        return user, user["id"]
    clean_guest = re.sub(r"[^a-zA-Z0-9_-]", "", (x_guest_id or "").strip())[:64]
    return None, clean_guest


def _ensure_project_access(
    project_id: str,
    authorization: str | None,
    x_guest_id: str | None = None,
) -> dict[str, Any]:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    try:
        meta = workspace_mgr.get_meta(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not workspace_mgr.can_access_project(project_id, actor_id):
        raise HTTPException(status_code=403, detail="无权访问其他账户的私有项目")
    return meta


def _make_preview_token(project_id: str, owner_id: str) -> str:
    """为私有项目生成 HMAC 签名预览令牌（绑定项目 ID 与归属者，避免 /preview 越权）。"""
    clean_owner = (owner_id or "").strip()
    if not clean_owner:
        return ""
    exp = int(time.time()) + 24 * 3600
    msg = f"{project_id}:{clean_owner}:{exp}".encode("utf-8")
    sig = hmac.new(PREVIEW_SIGNING_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{sig}"


def _verify_preview_token(project_id: str, owner_id: str, token: str | None) -> bool:
    raw = (token or "").strip()
    if not raw or "." not in raw:
        return False
    exp_s, sig = raw.split(".", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    msg = f"{project_id}:{(owner_id or '').strip()}:{exp}".encode("utf-8")
    expected = hmac.new(PREVIEW_SIGNING_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected)


_IFRAME_KEY_BRIDGE_JS = (
    "  // 在去除了 allow-same-origin 的强隔离沙箱中，为 localStorage 提供无报错内存垫片\n"
    "  try { void window.localStorage.length; } catch(_lsErr) {\n"
    "    var _dMem = Object.create(null);\n"
    "    var _dShim = {\n"
    "      getItem: function(k){ return Object.prototype.hasOwnProperty.call(_dMem, k) ? _dMem[k] : null; },\n"
    "      setItem: function(k, v){ _dMem[String(k)] = String(v); },\n"
    "      removeItem: function(k){ delete _dMem[String(k)]; },\n"
    "      clear: function(){ _dMem = Object.create(null); },\n"
    "      key: function(i){ var ks = Object.keys(_dMem); return i >= 0 && i < ks.length ? ks[i] : null; },\n"
    "      get length(){ return Object.keys(_dMem).length; }\n"
    "    };\n"
    "    try { Object.defineProperty(window, 'localStorage', { value: _dShim, configurable: true }); } catch(_){}\n"
    "  }\n"
    "  var CODE_TO_KEY = {KeyW:'w',KeyA:'a',KeyS:'s',KeyD:'d',ArrowUp:'ArrowUp',ArrowDown:'ArrowDown',ArrowLeft:'ArrowLeft',ArrowRight:'ArrowRight',Space:' ',Enter:'Enter',NumpadEnter:'Enter'};\n"
    "  function focusSelf(){ try { window.focus(); } catch(e){} }\n"
    "  window.addEventListener('pointerdown', focusSelf, true);\n"
    "  window.addEventListener('mousedown', focusSelf, true);\n"
    "  // 兼容中文输入法开启时按 WASD 产生 e.key==='Process'：自动按 e.code 补发标准按键给游戏\n"
    "  window.addEventListener('keydown', function(e){\n"
    "    if (!e || e.__delphiSynth) return;\n"
    "    var tag = (document.activeElement && document.activeElement.tagName || '').toUpperCase();\n"
    "    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;\n"
    "    var mapped = CODE_TO_KEY[e.code];\n"
    "    if (mapped && e.key !== mapped && e.key.toLowerCase() !== mapped) {\n"
    "      try {\n"
    "        var ke = new KeyboardEvent('keydown', { key: mapped, code: e.code, bubbles: true, cancelable: true });\n"
    "        ke.__delphiSynth = true;\n"
    "        window.dispatchEvent(ke);\n"
    "      } catch(_){}\n"
    "    }\n"
    "  }, true);\n"
    "  window.addEventListener('message', function(ev){\n"
    "    var d = ev && ev.data;\n"
    "    if (!d || d.type !== 'DELPHI_FWD_KEY') return;\n"
    "    focusSelf();\n"
    "    try {\n"
    "      var evType = d.eventType === 'keyup' ? 'keyup' : 'keydown';\n"
    "      var normKey = CODE_TO_KEY[d.code] || d.key || '';\n"
    "      var ke = new KeyboardEvent(evType, {\n"
    "        key: normKey, code: d.code || '', keyCode: d.keyCode || 0, which: d.keyCode || 0,\n"
    "        shiftKey: !!d.shiftKey, ctrlKey: !!d.ctrlKey, altKey: !!d.altKey, metaKey: !!d.metaKey,\n"
    "        repeat: !!d.repeat, bubbles: true, cancelable: true\n"
    "      });\n"
    "      ke.__delphiSynth = true;\n"
    "      try { Object.defineProperty(ke, 'keyCode', { get: function(){ return d.keyCode || 0; } }); } catch(_){}\n"
    "      try { Object.defineProperty(ke, 'which', { get: function(){ return d.keyCode || 0; } }); } catch(_){}\n"
    "      (document.activeElement || document.body || window).dispatchEvent(ke);\n"
    "    } catch(e){}\n"
    "  });\n"
)


def _inject_script_into_html(html: str, script_tag: str) -> str:
    head_match = re.search(r"<head\b[^>]*>", html, re.IGNORECASE)
    if head_match:
        insert_at = head_match.end()
        return html[:insert_at] + "\n" + script_tag + "\n" + html[insert_at:]
    return script_tag + "\n" + html


def _inject_keyboard_bridge(html: str) -> str:
    """在市场试玩 iframe 中注入键盘焦点锁定与按键转发桥，确保 WASD/方向键开箱即用。"""
    bridge_script = "<script>\n(function(){\n" + _IFRAME_KEY_BRIDGE_JS + "})();\n</script>"
    return _inject_script_into_html(html, bridge_script)


def _inject_error_monitor(html: str, project_id: str) -> str:
    """在实时预览页面中注入错误捕获脚本 + 键盘焦点/按键转发桥。"""
    monitor_script = (
        "<script>\n"
        "(function(){\n"
        f"  var pid = {json.dumps(project_id)};\n"
        "  function report(msg){\n"
        "    try { window.parent.postMessage({type:'PREVIEW_RUNTIME_ERROR', projectId: pid, message: String(msg || 'Unknown error').slice(0, 1200)}, '*'); } catch(e){}\n"
        "  }\n"
        "  window.addEventListener('error', function(e){\n"
        "    if (e && e.message) {\n"
        "      report(e.message + (e.lineno ? (' (行 ' + e.lineno + (e.colno ? (':' + e.colno) : '') + ')') : ''));\n"
        "    } else if (e && e.target && (e.target.src || e.target.href)) {\n"
        "      report('资源加载失败: ' + (e.target.src || e.target.href));\n"
        "    }\n"
        "  }, true);\n"
        "  window.addEventListener('unhandledrejection', function(e){\n"
        "    var reason = e && e.reason ? (e.reason.stack || e.reason.message || e.reason) : 'Unhandled Promise Rejection';\n"
        "    report('Promise 异常: ' + reason);\n"
        "  });\n"
        + _IFRAME_KEY_BRIDGE_JS
        + "})();\n"
        "</script>"
    )
    return _inject_script_into_html(html, monitor_script)


def _sse_pack(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# 页面与健康检查
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def serve_home() -> FileResponse:
    index_path = WEB_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="前端工作台文件 web/index.html 不存在")
    return FileResponse(index_path, headers={"Cache-Control": "no-store"})


@app.get("/manifest.webmanifest")
def serve_root_manifest() -> Response:
    manifest = build_manifest(
        app_id="/",
        scope_prefix="",
        title="Delphi · 应愿而生",
        description="一句话生成、预览、改编并发布应用与 H5 小游戏的 AI Coding Agent 工作台",
        theme_color="#1E1915",
        background_color="#FBF7EE",
    )
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sw.js")
def serve_root_sw() -> Response:
    js = build_service_worker_js(cache_name="delphi-pwa-root-v1", start_url="/")
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/pwa/icon-{size}.png")
def serve_root_pwa_icon_png(size: int) -> Response:
    if size not in {192, 512}:
        raise HTTPException(status_code=404, detail="Unsupported icon size")
    return Response(
        content=generate_pwa_icon_png(size=size, accent_hex="#8C3B2B"),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/pwa/icon.svg")
def serve_root_pwa_icon_svg() -> Response:
    return Response(
        content=generate_pwa_icon_svg("#8C3B2B"),
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
def health_check(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    quota_status = free_quota_mgr.get_status(
        _free_quota_keys(request, authorization),
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
    )
    return {
        "status": "ok",
        "llm_configured": bool(DEFAULT_LLM_API_KEY),
        "github_deploy_configured": is_github_deploy_configured(),
        "default_model": DEFAULT_LLM_MODEL,
        "free_quota": quota_status,
    }


@app.get("/api/workspace/stats")
def get_workspace_stats(
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    if user:
        return workspace_mgr.get_workspace_stats(owner_id=user["id"], include_unowned=False)
    if actor_id:
        return workspace_mgr.get_workspace_stats(owner_id=actor_id, include_unowned=True)
    return workspace_mgr.get_workspace_stats(owner_id="", include_unowned=True)


# ---------------------------------------------------------------------------
# 用户认证与账户管理（邮箱两步登录/注册、双模人机与邮箱验证、个人资料与头像）
# ---------------------------------------------------------------------------
@app.get("/api/auth/config")
def get_auth_config() -> dict[str, Any]:
    return auth_mgr.get_public_config()


@app.get("/api/auth/me")
def get_auth_me(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    user = _get_current_user(authorization)
    return {"authenticated": user is not None, "user": user}


@app.post("/api/auth/check-email")
def auth_check_email(body: AuthCheckEmailRequest) -> dict[str, Any]:
    try:
        return auth_mgr.check_email(body.email)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/auth/challenge")
def auth_create_challenge(request: Request) -> dict[str, Any]:
    _enforce_rate_limit("challenge", _client_ip(request), limit=12, window_seconds=60.0)
    return auth_mgr.create_human_challenge()


@app.post("/api/auth/challenge/verify")
def auth_verify_challenge(body: AuthVerifyChallengeRequest, request: Request) -> dict[str, Any]:
    _enforce_rate_limit("challenge_verify", _client_ip(request), limit=12, window_seconds=60.0)
    try:
        return auth_mgr.verify_builtin_challenge(
            body.challenge_id,
            slider_pct=body.slider_pct,
            action=body.action,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/auth/send-code")
def auth_send_code(body: AuthSendCodeRequest, request: Request) -> dict[str, Any]:
    remote_ip = _client_ip(request)
    try:
        return auth_mgr.send_email_code(
            email=body.email,
            human_token=body.human_token,
            purpose=body.purpose,
            remote_ip=remote_ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/auth/register")
def auth_register(body: AuthRegisterRequest) -> dict[str, Any]:
    try:
        res = auth_mgr.register(
            email=body.email,
            password=body.password,
            code=body.code,
            display_name=body.display_name,
            avatar_color=body.avatar_color,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    claimed = workspace_mgr.claim_guest_projects(
        body.claim_guest_id,
        res["user"]["id"],
        include_unowned=True,
    )
    res["claimed_projects"] = claimed
    return res


@app.post("/api/auth/login")
def auth_login(body: AuthLoginRequest, request: Request) -> dict[str, Any]:
    remote_ip = _client_ip(request)
    try:
        res = auth_mgr.login(
            email=body.email,
            password=body.password,
            human_token=body.human_token,
            remote_ip=remote_ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    claimed: list[str] = []
    if body.claim_guest_id:
        claimed = workspace_mgr.claim_guest_projects(
            body.claim_guest_id,
            res["user"]["id"],
            include_unowned=False,
        )
    res["claimed_projects"] = claimed
    return res


@app.post("/api/auth/logout")
def auth_logout(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    token = _extract_bearer_token(authorization)
    auth_mgr.logout(token)
    return {"ok": True}


@app.patch("/api/auth/profile")
def auth_update_profile(
    body: AuthProfileUpdateRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        updated = auth_mgr.update_profile(
            user["id"],
            display_name=body.display_name,
            avatar_color=body.avatar_color,
            avatar_url=body.avatar_url,
        )
        return {"ok": True, "user": updated}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/auth/password")
def auth_change_password(
    body: AuthChangePasswordRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        new_token = auth_mgr.change_password(user["id"], body.old_password, body.new_password)
        return {"ok": True, "token": new_token}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/auth/avatar")
def auth_upload_avatar(
    body: AuthAvatarUploadRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        updated = auth_mgr.save_avatar_data_url(user["id"], body.data_url)
        return {"ok": True, "user": updated}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/auth/avatars/{filename}")
def serve_user_avatar(filename: str) -> FileResponse:
    path = auth_mgr.get_avatar_path(filename)
    if not path:
        raise HTTPException(status_code=404, detail="头像文件不存在")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/usage")
def get_usage_summary(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    summary = usage_tracker.get_summary()
    if _get_current_user(authorization) is None:
        summary["recent"] = []
    return summary


# ---------------------------------------------------------------------------
# 等待消遣小游戏：伊卡洛斯逃离米诺陶迷宫 · 排行榜
# ---------------------------------------------------------------------------
@app.get("/api/minigame/icarus/leaderboard")
def get_icarus_leaderboard(
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    pid = user["id"] if user else actor_id
    return icarus_mgr.get_leaderboard(player_id=pid)


@app.post("/api/minigame/icarus/score")
def submit_icarus_score(
    body: IcarusScoreRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    pid = user["id"] if user else (actor_id or f"anon_{_client_ip(request)}")
    _enforce_rate_limit("icarus_score", pid, limit=25, window_seconds=60.0)
    pname = user["display_name"] if user else ((body.player_name or "").strip()[:24] or "迷宫旅人")
    pcolor = user["avatar_color"] if user else "#9A7634"
    try:
        return icarus_mgr.submit_score(
            player_id=pid,
            player_name=pname,
            avatar_color=pcolor,
            score=body.score,
            duration_ms=body.duration_ms,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/usage")
def clear_usage_summary(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_user(authorization)
    usage_tracker.clear()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 作品市场（推荐 / 搜索 / 发布管理 / 点赞 / 收藏 / 足迹 / 复刻）
# ---------------------------------------------------------------------------
def _hydrate_market_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """实时关联注册用户最新昵称与头像（含自定义上传头像与古希腊预设徽记）。"""
    author_ids = [str(it.get("author_id") or "") for it in items]
    profiles = auth_mgr.get_public_profiles_map(author_ids)
    for it in items:
        aid = str(it.get("author_id") or "")
        prof = profiles.get(aid)
        if prof:
            it["author_name"] = prof["display_name"]
            it["author_color"] = prof["avatar_color"]
            it["author_avatar"] = prof["avatar_url"]
        elif aid.startswith("seed-"):
            sprof = get_seed_author_profile(aid)
            if sprof:
                it["author_color"] = sprof["avatar_color"]
                it["author_avatar"] = sprof["avatar_url"]
    return items


def _hydrate_comments_tree(roots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids: list[str] = []
    for root in roots:
        ids.append(str(root.get("author_id") or ""))
        for rep in root.get("replies", []):
            ids.append(str(rep.get("author_id") or ""))
    profiles = auth_mgr.get_public_profiles_map(ids)

    def _apply(c: dict[str, Any]) -> None:
        aid = str(c.get("author_id") or "")
        prof = profiles.get(aid)
        if prof:
            c["author_name"] = prof["display_name"]
            c["author_color"] = prof["avatar_color"]
            c["author_avatar"] = prof["avatar_url"]
        elif aid.startswith("seed-"):
            sprof = get_seed_author_profile(aid)
            if sprof:
                c["author_color"] = sprof["avatar_color"]
                c["author_avatar"] = sprof["avatar_url"]

    for root in roots:
        _apply(root)
        for rep in root.get("replies", []):
            _apply(rep)
    return roots


@app.get("/api/market")
def list_market_items(
    tab: str = "recommend",
    q: str = "",
    category: str = "all",
    user_id: str = "",
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    # 防止匿名请求伪造 query 参数 ?user_id=usr_xxx 窥探他人收藏/点赞/浏览足迹
    safe_fallback = "" if (user_id or "").strip().startswith("usr_") else (user_id or "").strip()
    effective_uid = user["id"] if user else (actor_id or (safe_fallback if tab == "recommend" else ""))
    items = market_mgr.list_items(user_id=effective_uid, tab=tab, q=q, category=category)
    return {"items": _hydrate_market_items(items)}


@app.get("/api/market/covers/{filename}")
def serve_market_cover(filename: str) -> FileResponse:
    try:
        path = market_mgr.get_cover_path(filename)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    media_type = "image/svg+xml" if path.suffix.lower() == ".svg" else None
    headers = {
        "Cache-Control": "public, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }
    if path.suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return FileResponse(path, media_type=media_type, headers=headers)


@app.post("/api/projects/{project_id}/generate-cover")
async def generate_project_cover(
    project_id: str,
    body: GenerateCoverRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> dict[str, Any]:
    _enforce_rate_limit("cover", _client_ip(request), limit=12, window_seconds=60.0)
    meta = _ensure_project_access(project_id, authorization, x_guest_id)
    code = workspace_mgr.read_code(project_id, with_line_numbers=False)

    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
    svg, source = await generate_auto_cover_svg(
        title=(body.title or meta.get("title") or "未命名作品").strip(),
        description=body.description,
        category=body.category or meta.get("mode", "game"),
        tag=body.tag,
        html=code,
        llm_config=llm_config,
        client_factory=coding_agent._client_factory,
        usage_tracker=usage_tracker,
        project_id=project_id,
    )
    return {"ok": True, "cover_svg": svg, "cover_source": source}


@app.post("/api/market/publish")
async def publish_to_market(
    body: MarketPublishRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    meta = _ensure_project_access(body.project_id, authorization)
    try:
        code = workspace_mgr.read_code(body.project_id, with_line_numbers=False)
        if not code.strip():
            raise FileNotFoundError("当前项目尚未生成可发布的作品代码")

        clean_cover = sanitize_svg(body.cover_svg) if body.cover_svg else None
        cover_source = body.cover_source or ("ai" if clean_cover else "")

        # 检测是否为原地更新已有作品：若已有封面且用户未重新生成封面，则保留原封面不覆盖
        updating_existing = False
        existing_has_cover = False
        if not body.publish_as_new:
            if body.target_item_id:
                try:
                    ex_item = market_mgr.get_item(body.target_item_id, user_id=user["id"])
                    if ex_item.get("is_mine"):
                        updating_existing = True
                        existing_has_cover = bool(ex_item.get("cover_url"))
                except (WorkspaceError, FileNotFoundError):
                    pass
            else:
                ex_item = market_mgr.find_existing_for_project(body.project_id, user["id"])
                if ex_item:
                    updating_existing = True
                    existing_has_cover = bool(ex_item.get("cover_url"))

        if not clean_cover and not (updating_existing and existing_has_cover):
            llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
            llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
            clean_cover, cover_source = await generate_auto_cover_svg(
                title=(body.title or meta.get("title") or "未命名作品").strip(),
                description=body.description,
                category=body.category or meta.get("mode", "game"),
                tag=body.tag,
                html=code,
                llm_config=llm_config,
                client_factory=coding_agent._client_factory,
                usage_tracker=usage_tracker,
                project_id=body.project_id,
            )

        item = market_mgr.publish_from_workspace(
            workspace_mgr,
            project_id=body.project_id,
            author_id=user["id"],
            author_name=user["display_name"],
            title=body.title,
            description=body.description,
            category=body.category,
            tag=body.tag,
            cover_svg=clean_cover,
            cover_source=cover_source,
            target_item_id=body.target_item_id,
            publish_as_new=body.publish_as_new,
        )
        _hydrate_market_items([item])
        return {"ok": True, "item": item, "is_update": bool(item.get("is_update"))}
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/market/{item_id}")
def get_market_item(
    item_id: str,
    user_id: str = "",
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    safe_fallback = "" if (user_id or "").strip().startswith("usr_") else (user_id or "").strip()
    effective_uid = user["id"] if user else (actor_id or safe_fallback)
    try:
        item = market_mgr.get_item(item_id, user_id=effective_uid)
        _hydrate_market_items([item])
        return {"item": item}
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/edit")
def edit_market_item_in_workspace(
    item_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """作者从市场「我的发布」一键回到工作区修改并原地更新。"""
    user = _require_user(authorization)
    try:
        res = market_mgr.open_for_edit(workspace_mgr, item_id=item_id, author_id=user["id"])
        return {"ok": True, **res}
    except WorkspaceError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/regenerate-cover")
async def regenerate_market_cover(
    item_id: str,
    request: Request,
    body: MarketUserActionRequest | None = None,
    authorization: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        item = market_mgr.get_item(item_id, user_id=user["id"])
        if not item.get("is_mine"):
            raise HTTPException(status_code=403, detail="仅作品发布者可以更换封面")
        html = market_mgr.get_item_html(item_id)
        llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
        llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
        svg, source = await generate_auto_cover_svg(
            title=item["title"],
            description=item["description"],
            category=item["category"],
            tag=item["tag"],
            html=html,
            llm_config=llm_config,
            client_factory=coding_agent._client_factory,
            usage_tracker=usage_tracker,
            project_id=item.get("source_project_id") or item_id,
        )
        updated = market_mgr.update_item_cover(item_id, user["id"], svg, cover_source=source)
        return {"ok": True, "item": updated}
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/market/{item_id}")
def unpublish_market_item(
    item_id: str,
    user_id: str = "",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        ok = market_mgr.unpublish(item_id, user["id"])
    except WorkspaceError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="市场作品不存在")
    return {"ok": True}


@app.post("/api/market/{item_id}/like")
def like_market_item(
    item_id: str,
    body: MarketUserActionRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return {
            "item": market_mgr.toggle_like(
                item_id,
                user["id"],
                actor_name=user["display_name"],
                actor_color=user["avatar_color"],
            )
        }
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/favorite")
def favorite_market_item(
    item_id: str,
    body: MarketUserActionRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return {
            "item": market_mgr.toggle_favorite(
                item_id,
                user["id"],
                actor_name=user["display_name"],
                actor_color=user["avatar_color"],
            )
        }
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/market/{item_id}/comments")
def list_market_comments(
    item_id: str,
    user_id: str = "",
    sort: str = "hot",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _get_current_user(authorization)
    effective_uid = user["id"] if user else ""
    try:
        res = market_mgr.list_comments(item_id, user_id=effective_uid, sort=sort)
        _hydrate_comments_tree(res.get("comments", []))
        return res
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/comments")
def create_market_comment(
    item_id: str,
    body: MarketCommentCreateRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return market_mgr.add_comment(
            item_id,
            user_id=user["id"],
            author_name=user["display_name"],
            author_color=user["avatar_color"],
            author_avatar=user["avatar_url"],
            content=body.content,
            parent_id=body.parent_id,
            reply_to_comment_id=body.reply_to_comment_id,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/comments/{comment_id}/like")
def like_market_comment(
    item_id: str,
    comment_id: str,
    body: MarketUserActionRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return market_mgr.toggle_comment_like(
            item_id,
            comment_id,
            user_id=user["id"],
            actor_name=user["display_name"],
            actor_color=user["avatar_color"],
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/market/{item_id}/comments/{comment_id}")
def delete_market_comment(
    item_id: str,
    comment_id: str,
    user_id: str = "",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return market_mgr.delete_comment(item_id, comment_id, user_id=user["id"])
    except WorkspaceError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/notifications")
def list_notifications(
    user_id: str = "",
    kind: str = "all",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _get_current_user(authorization)
    if not user:
        return {"notifications": [], "unread_count": 0, "requires_auth": True}
    return market_mgr.list_notifications(user_id=user["id"], kind=kind)


@app.post("/api/notifications/read")
def mark_notifications_read(
    body: NotificationReadRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    return market_mgr.mark_notifications_read(
        user_id=user["id"],
        notification_id=body.notification_id,
        mark_all=body.mark_all,
    )


@app.delete("/api/notifications")
def clear_notifications(
    user_id: str = "",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    return market_mgr.clear_notifications(user_id=user["id"])


@app.post("/api/market/{item_id}/visit")
def visit_market_item(
    item_id: str,
    body: MarketUserActionRequest | None = None,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    effective_uid = user["id"] if user else actor_id
    try:
        return {"item": market_mgr.record_visit(item_id, effective_uid)}
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/market/{item_id}/remix")
def remix_market_item(
    item_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    try:
        proj = market_mgr.remix_to_workspace(workspace_mgr, item_id, owner_id=actor_id)
        meta = proj.get("meta") or {}
        proj["preview_token"] = _make_preview_token(meta.get("id", ""), meta.get("owner_id", ""))
        return proj
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/market-play/{item_id}/", response_class=HTMLResponse)
def play_market_item(item_id: str) -> HTMLResponse:
    try:
        html = market_mgr.get_item_html(item_id)
        item = market_mgr.get_item(item_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    title = (item.get("title") if item else "") or extract_title_from_html(html, fallback="Delphi 作品")
    accent = (item.get("accent") if item else "") or "#8C3B2B"
    wrapped = inject_pwa_shell(
        _inject_keyboard_bridge(html),
        scope_prefix=f"/market-play/{item_id}",
        title=title,
        theme_color=accent,
        show_install_pill=True,
    )
    return HTMLResponse(wrapped, headers={"Cache-Control": "no-store"})


@app.get("/market-play/{item_id}/manifest.webmanifest")
def serve_market_item_manifest(item_id: str) -> Response:
    item = market_mgr.get_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="作品不存在")
    manifest = build_manifest(
        app_id=f"/market-play/{item_id}/",
        scope_prefix=f"/market-play/{item_id}",
        title=item.get("title") or "Delphi 作品",
        description=item.get("description") or "",
        theme_color=item.get("accent") or "#1E1915",
    )
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "public, max-age=600"},
    )


@app.get("/market-play/{item_id}/sw.js")
def serve_market_item_sw(item_id: str) -> Response:
    if not market_mgr.get_item(item_id):
        raise HTTPException(status_code=404, detail="作品不存在")
    js = build_service_worker_js(
        cache_name=f"delphi-pwa-mkt-{item_id}-v1",
        start_url=f"/market-play/{item_id}/",
    )
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": f"/market-play/{item_id}/"},
    )


@app.get("/market-play/{item_id}/icon-{size}.png")
def serve_market_item_icon_png(item_id: str, size: int) -> Response:
    if size not in {192, 512}:
        raise HTTPException(status_code=404, detail="Unsupported icon size")
    item = market_mgr.get_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="作品不存在")
    return Response(
        content=generate_pwa_icon_png(size=size, accent_hex=item.get("accent") or "#8C3B2B"),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/market-play/{item_id}/icon.svg")
def serve_market_item_icon_svg(item_id: str) -> Response:
    item = market_mgr.get_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="作品不存在")
    return Response(
        content=generate_pwa_icon_svg(item.get("accent") or "#8C3B2B"),
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# 项目 CRUD 与版本管理（支持多用户账号隔离 + 访客本地工作区）
# ---------------------------------------------------------------------------
@app.get("/api/projects")
def list_projects(
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    if user:
        return {"projects": workspace_mgr.list_projects(owner_id=user["id"], include_unowned=False)}
    if actor_id:
        return {"projects": workspace_mgr.list_projects(owner_id=actor_id, include_unowned=True)}
    return {"projects": workspace_mgr.list_projects(owner_id="", include_unowned=True)}


@app.post("/api/projects")
def create_project(
    body: CreateProjectRequest,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    meta = workspace_mgr.create_project(title=body.title, mode=body.mode, owner_id=actor_id)
    return {
        "meta": meta,
        "messages": [],
        "code": "",
        "preview_token": _make_preview_token(meta["id"], meta.get("owner_id", "")),
    }


@app.get("/api/projects/{project_id}")
def get_project(
    project_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    proj = workspace_mgr.get_project(project_id)
    proj["preview_token"] = _make_preview_token(project_id, proj.get("meta", {}).get("owner_id", ""))
    return proj


@app.delete("/api/projects/{project_id}")
def delete_project(
    project_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    deleted = workspace_mgr.delete_project(project_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True}


@app.get("/api/projects/{project_id}/files")
def list_project_files(
    project_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    meta = _ensure_project_access(project_id, authorization, x_guest_id)
    files = workspace_mgr.list_files(project_id)
    return {"project_id": project_id, "title": meta.get("title", ""), "files": files}


@app.get("/api/projects/{project_id}/file")
def read_project_file(
    project_id: str,
    path: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    try:
        return workspace_mgr.read_workspace_file(project_id, path)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/rollback/{version}")
def rollback_project(
    project_id: str,
    version: int,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    try:
        proj = workspace_mgr.rollback(project_id, version)
        proj["preview_token"] = _make_preview_token(project_id, proj.get("meta", {}).get("owner_id", ""))
        return proj
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Agent 对话、润色、运行时报错自修复（SSE 流式）
# ---------------------------------------------------------------------------
@app.post("/api/projects/{project_id}/chat")
async def chat_stream(
    project_id: str,
    body: ChatRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> StreamingResponse:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    _enforce_rate_limit("chat", actor_id or _client_ip(request), limit=15, window_seconds=60.0)
    _ensure_project_access(project_id, authorization, x_guest_id)

    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    _consume_free_quota_if_needed(request, authorization, x_llm_api_key, llm_config)

    async def event_gen() -> AsyncGenerator[str, None]:
        async for evt in coding_agent.run_stream(
            project_id=project_id,
            user_message=body.message,
            mode=body.mode,
            llm_config=llm_config,
            is_runtime_fix=False,
        ):
            yield _sse_pack(evt)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/projects/{project_id}/fix-runtime")
async def fix_runtime_stream(
    project_id: str,
    body: FixRuntimeRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> StreamingResponse:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    _enforce_rate_limit("chat", actor_id or _client_ip(request), limit=15, window_seconds=60.0)
    _ensure_project_access(project_id, authorization, x_guest_id)

    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    _consume_free_quota_if_needed(request, authorization, x_llm_api_key, llm_config)

    async def event_gen() -> AsyncGenerator[str, None]:
        async for evt in coding_agent.run_stream(
            project_id=project_id,
            user_message=body.error_message,
            mode=body.mode,
            llm_config=llm_config,
            is_runtime_fix=True,
        ):
            yield _sse_pack(evt)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/projects/{project_id}/polish")
async def polish_prompt(
    project_id: str,
    body: PolishRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
    x_llm_api_key: str | None = Header(default=None),
    x_llm_base_url: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
) -> dict[str, Any]:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    _enforce_rate_limit("polish", actor_id or _client_ip(request), limit=20, window_seconds=60.0)
    _ensure_project_access(project_id, authorization, x_guest_id)

    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    if not llm_config.get("base_url"):
        raise HTTPException(status_code=400, detail="非法的模型接口地址")
    _consume_free_quota_if_needed(request, authorization, x_llm_api_key, llm_config)
    try:
        polished = await coding_agent.polish_prompt(body.prompt, body.mode, llm_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"润色失败：{exc}") from exc
    return {"polished": polished}


# ---------------------------------------------------------------------------
# 预览、一键部署与下载
# ---------------------------------------------------------------------------
@app.post("/api/projects/{project_id}/deploy")
async def deploy_project(
    project_id: str,
    request: Request,
    body: DeployRequest | None = None,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    try:
        base_url, is_public = _resolve_public_base_url(request)
        local_res = publish_local(
            workspace_mgr,
            project_id,
            base_url=base_url,
            port=request.url.port or PORT,
            is_public=is_public,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    result: dict[str, Any] = {
        "ok": True,
        "local_url": local_res["local_url"],
        "lan_url": local_res["lan_url"],
        "public_url": local_res.get("public_url"),
        "is_public_deployment": is_public,
        "github_error": None,
        "existing_market_item": None,
        "my_market_items": [],
    }
    user = _get_current_user(authorization)
    if user:
        ex_item = market_mgr.find_existing_for_project(project_id, user["id"])
        my_items = market_mgr.list_items_by_author(user["id"], viewer_id=user["id"])
        result["existing_market_item"] = ex_item
        result["my_market_items"] = [
            {
                "id": it["id"],
                "title": it["title"],
                "description": it["description"],
                "category": it["category"],
                "cover_url": it["cover_url"],
                "updated_at": it["updated_at"],
            }
            for it in my_items[:20]
        ]

    token = (body.github_token if body else None) or GITHUB_TOKEN
    owner = (body.github_owner if body else None) or GITHUB_OWNER
    repo = (body.github_repo if body else None) or GITHUB_REPO
    branch = (body.github_branch if body else None) or GITHUB_BRANCH or "main"

    if token and owner and repo:
        try:
            gh_res = await publish_github_pages(
                workspace_mgr,
                project_id,
                github_token=token.strip(),
                owner=owner.strip(),
                repo=repo.strip(),
                branch=branch.strip(),
            )
            result["public_url"] = gh_res["public_url"]
        except Exception as exc:
            result["github_error"] = str(exc)

    return result


@app.get("/api/projects/{project_id}/download")
def download_project(
    project_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> FileResponse:
    _ensure_project_access(project_id, authorization, x_guest_id)
    try:
        index_file = workspace_mgr.get_index_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if index_file is None:
        raise HTTPException(status_code=404, detail="当前项目尚未生成 HTML 文件")
    return FileResponse(
        index_file,
        media_type="text/html; charset=utf-8",
        filename=f"{project_id}.html",
    )


@app.get("/preview/{project_id}/", response_class=HTMLResponse)
def preview_project(
    project_id: str,
    pt: str = "",
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> HTMLResponse:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    try:
        meta = workspace_mgr.get_meta(project_id)
        proj_owner = (meta.get("owner_id") or "").strip()
        if proj_owner and not workspace_mgr.can_access_project(project_id, actor_id):
            if not _verify_preview_token(project_id, proj_owner, pt):
                raise HTTPException(status_code=403, detail="无权预览其他账户的私有项目")
        code = workspace_mgr.read_code(project_id, with_line_numbers=False)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not code.strip():
        empty_html = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'>"
            "<link href='https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@1,500;1,600&family=EB+Garamond:ital,wght@1,500;1,600&family=Mona+Sans:wght@400;500;600&display=swap' rel='stylesheet'/>"
            "<style>"
            "*{box-sizing:border-box;}"
            "body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;position:relative;overflow:hidden;"
            "font-family:'Mona Sans',system-ui,-apple-system,'Segoe UI','Microsoft YaHei UI','Microsoft YaHei',sans-serif;"
            "color:#6E5D4B;background:#FAF8F3;}"
            "body::before{content:'';position:absolute;inset:0;pointer-events:none;opacity:0.145;transition:opacity .25s ease;"
            "background-repeat:repeat-x;background-position:center bottom;background-size:640px 420px;"
            "background-image:url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 640 420' fill='none' stroke='%236B5538' stroke-width='1.15'%3E"
            "%3Cpolygon points='40,92 320,16 600,92' stroke-width='1.4'/%3E%3Cpolygon points='72,88 320,24 568,88' stroke-width='0.9' opacity='0.7'/%3E"
            "%3Crect x='48' y='92' width='544' height='14'/%3E%3Crect x='54' y='106' width='532' height='22'/%3E%3Crect x='54' y='128' width='532' height='14'/%3E"
            "%3Crect x='64' y='142' width='34' height='8'/%3E%3Cpath d='M67,150 L95,150 L91,158 L71,158 Z'/%3E%3Crect x='71' y='158' width='20' height='216'/%3E%3Cpath d='M75,158v216 M79,158v216 M83,158v216 M87,158v216' opacity='0.55'/%3E"
            "%3Crect x='134' y='142' width='34' height='8'/%3E%3Cpath d='M137,150 L165,150 L161,158 L141,158 Z'/%3E%3Crect x='141' y='158' width='20' height='216'/%3E%3Cpath d='M145,158v216 M149,158v216 M153,158v216 M157,158v216' opacity='0.55'/%3E"
            "%3Crect x='204' y='142' width='34' height='8'/%3E%3Cpath d='M207,150 L235,150 L231,158 L211,158 Z'/%3E%3Crect x='211' y='158' width='20' height='216'/%3E%3Cpath d='M215,158v216 M219,158v216 M223,158v216 M227,158v216' opacity='0.55'/%3E"
            "%3Crect x='274' y='142' width='34' height='8'/%3E%3Cpath d='M277,150 L305,150 L301,158 L281,158 Z'/%3E%3Crect x='281' y='158' width='20' height='216'/%3E%3Cpath d='M285,158v216 M289,158v216 M293,158v216 M297,158v216' opacity='0.55'/%3E"
            "%3Crect x='332' y='142' width='34' height='8'/%3E%3Cpath d='M335,150 L363,150 L359,158 L339,158 Z'/%3E%3Crect x='339' y='158' width='20' height='216'/%3E%3Cpath d='M343,158v216 M347,158v216 M351,158v216 M355,158v216' opacity='0.55'/%3E"
            "%3Crect x='402' y='142' width='34' height='8'/%3E%3Cpath d='M405,150 L433,150 L429,158 L409,158 Z'/%3E%3Crect x='409' y='158' width='20' height='216'/%3E%3Cpath d='M413,158v216 M417,158v216 M421,158v216 M425,158v216' opacity='0.55'/%3E"
            "%3Crect x='472' y='142' width='34' height='8'/%3E%3Cpath d='M475,150 L503,150 L499,158 L479,158 Z'/%3E%3Crect x='479' y='158' width='20' height='216'/%3E%3Cpath d='M483,158v216 M487,158v216 M491,158v216 M495,158v216' opacity='0.55'/%3E"
            "%3Crect x='542' y='142' width='34' height='8'/%3E%3Cpath d='M545,150 L573,150 L569,158 L549,158 Z'/%3E%3Crect x='549' y='158' width='20' height='216'/%3E%3Cpath d='M553,158v216 M557,158v216 M561,158v216 M565,158v216' opacity='0.55'/%3E"
            "%3Crect x='44' y='374' width='552' height='12'/%3E%3Crect x='30' y='386' width='580' height='13'/%3E%3Crect x='14' y='399' width='612' height='15'/%3E%3C/svg%3E\");}"
            "body.motif-off::before{opacity:0;}"
            "@keyframes haloBreath{0%,100%{opacity:0.12;transform:scale(0.90);}50%{opacity:0.62;transform:scale(1.10);}}"
            "@keyframes svgFlash{0%,100%{filter:drop-shadow(0 0 3px rgba(246,210,110,0.22));opacity:0.64;transform:scale(0.99);}"
            "50%{filter:drop-shadow(0 0 11px rgba(255,222,120,0.78)) drop-shadow(0 0 24px rgba(246,204,96,0.42));opacity:0.96;transform:scale(1.015);}}"
            "@keyframes glintFlash{0%,100%{opacity:0.10;}50%{opacity:0.62;}}"
            "@keyframes chainBreath{0%,100%{opacity:0.42;filter:drop-shadow(0 0 2px rgba(255,226,132,0.28));}"
            "50%{opacity:0.96;filter:drop-shadow(0 0 8px rgba(255,230,136,0.92)) drop-shadow(0 0 16px rgba(255,214,102,0.55));}}"
            "@keyframes starTwinkle{0%,100%{opacity:0.28;transform:scale(0.80);}50%{opacity:0.95;transform:scale(1.16);}}"
            "@keyframes labelBreath{0%,100%{opacity:0.74;}50%{opacity:0.98;}}"
            ".sanctuary{position:relative;z-index:1;display:flex;flex-direction:column;align-items:center;gap:14px;padding:32px 24px;max-width:520px;width:94%;}"
            ".emblem-wrap{position:relative;width:300px;height:142px;display:flex;align-items:center;justify-content:center;flex-shrink:0;}"
            ".halo{position:absolute;width:140px;height:140px;border-radius:50%;background:radial-gradient(circle,rgba(255,230,140,0.52) 0%,rgba(248,210,104,0.22) 48%,transparent 74%);animation:haloBreath 3.5s ease-in-out infinite;}"
            ".emblem-svg{position:relative;z-index:1;animation:svgFlash 3.5s ease-in-out infinite;}"
            ".emblem-glint{animation:glintFlash 3.5s ease-in-out infinite;}"
            ".emblem-chain{animation:chainBreath 3.5s ease-in-out infinite;}"
            ".emblem-star{transform-origin:150px 70px;animation:starTwinkle 3.5s ease-in-out infinite;}"
            ".title-row{display:flex;align-items:center;justify-content:center;gap:14px;margin-top:2px;animation:labelBreath 3.5s ease-in-out infinite;}"
            ".rule-l{height:1px;width:36px;background:linear-gradient(90deg,transparent,#D4B05E);opacity:0.78;}"
            ".rule-r{height:1px;width:36px;background:linear-gradient(90deg,#D4B05E,transparent);opacity:0.78;}"
            ".label{font-size:15px;font-weight:600;letter-spacing:0.34em;padding-left:0.34em;color:#33271D;white-space:nowrap;}"
            ".sub{font-size:12px;letter-spacing:0.06em;color:#7C6A56;text-align:center;line-height:1.7;}"
            ".maxim{margin-top:6px;text-align:center;}"
            ".maxim-gr{font-family:'Cormorant Garamond','EB Garamond','Palatino Linotype',Georgia,serif;font-style:italic;font-size:15px;letter-spacing:0.02em;color:#8D6E38;}"
            ".maxim-zh{font-size:11px;color:#8E7D68;margin-top:2px;}"
            "</style></head><body>"
            "<div class='sanctuary'>"
            "  <div class='emblem-wrap'>"
            "    <div class='halo'></div>"
            "    <svg class='emblem-svg' width='296' height='140' viewBox='0 0 300 140' fill='none' xmlns='http://www.w3.org/2000/svg'>"
            "      <defs>"
            "        <linearGradient id='goldGrad' x1='118' y1='20' x2='182' y2='120' gradientUnits='userSpaceOnUse'>"
            "          <stop offset='0%' stop-color='#F4DC96'/>"
            "          <stop offset='40%' stop-color='#D5AA4E'/>"
            "          <stop offset='74%' stop-color='#B38732'/>"
            "          <stop offset='100%' stop-color='#E8C976'/>"
            "        </linearGradient>"
            "        <linearGradient id='chainGrad' x1='10' y1='70' x2='290' y2='70' gradientUnits='userSpaceOnUse'>"
            "          <stop offset='0%' stop-color='#F7D87C' stop-opacity='0'/>"
            "          <stop offset='12%' stop-color='#E8C266' stop-opacity='0.88'/>"
            "          <stop offset='50%' stop-color='#FFF0B8' stop-opacity='1'/>"
            "          <stop offset='88%' stop-color='#E8C266' stop-opacity='0.88'/>"
            "          <stop offset='100%' stop-color='#F7D87C' stop-opacity='0'/>"
            "        </linearGradient>"
            "      </defs>"
            "      <!-- 加长清透亮金水平锁链（横贯左右两侧，纯正金光不发棕） -->"
            "      <g class='emblem-chain' stroke='url(#chainGrad)' stroke-width='1.85' fill='none' stroke-linecap='round'>"
            "        <rect x='14' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='26' y1='70' x2='38' y2='70'/>"
            "        <rect x='35' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='47' y1='70' x2='59' y2='70'/>"
            "        <rect x='56' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='68' y1='70' x2='80' y2='70'/>"
            "        <rect x='77' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='89' y1='70' x2='101' y2='70'/>"
            "        <rect x='98' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='110' y1='70' x2='122' y2='70'/>"
            "        <rect x='119' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='131' y1='70' x2='144' y2='70'/>"
            "        <rect x='141' y='66.2' width='18' height='7.6' rx='3.8'/><line x1='156' y1='70' x2='169' y2='70'/>"
            "        <rect x='166' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='178' y1='70' x2='190' y2='70'/>"
            "        <rect x='187' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='199' y1='70' x2='211' y2='70'/>"
            "        <rect x='208' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='220' y1='70' x2='232' y2='70'/>"
            "        <rect x='229' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='241' y1='70' x2='253' y2='70'/>"
            "        <rect x='250' y='66.2' width='15' height='7.6' rx='3.8'/><line x1='262' y1='70' x2='274' y2='70'/>"
            "        <rect x='271' y='66.2' width='15' height='7.6' rx='3.8'/>"
            "      </g>"
            "      <!-- 内部弧边菱形清透金光填充（中心平移至 x=150） -->"
            "      <path d='M142 53 L179 53 Q165.75 68.62 158 87 L121 87 Q134.25 71.38 142 53 Z' fill='rgba(255,224,130,0.16)'/>"
            "      <!-- 正 7：上横 142->179，弧线竖笔穿过 (158,87) 向下延伸至 (149,119) -->"
            "      <path d='M142 53 L179 53 Q154.9 81.4 149 119' stroke='url(#goldGrad)' stroke-width='5.2' stroke-linecap='round' stroke-linejoin='round'/>"
            "      <!-- 倒 7：下横 158->121，弧线竖笔穿过 (142,53) 向上延伸至 (151,21) -->"
            "      <path d='M158 87 L121 87 Q145.1 58.6 151 21' stroke='url(#goldGrad)' stroke-width='5.2' stroke-linecap='round' stroke-linejoin='round'/>"
            "      <!-- 金属柔金高光细脊 -->"
            "      <path class='emblem-glint' d='M142 53 L179 53 Q154.9 81.4 149 119' stroke='#FFF6D4' stroke-width='1.2' stroke-linecap='round' stroke-linejoin='round'/>"
            "      <path class='emblem-glint' d='M158 87 L121 87 Q145.1 58.6 151 21' stroke='#FFF6D4' stroke-width='1.2' stroke-linecap='round' stroke-linejoin='round'/>"
            "      <!-- 中心金光星芒 -->"
            "      <polygon class='emblem-star' points='150,65 152,68.3 155,70 152,71.7 150,75 148,71.7 145,70 148,68.3' fill='#FFF1B8'/>"
            "    </svg>"
            "  </div>"
            "  <div class='title-row'><span class='rule-l'></span><span class='label'>神谕正在显现</span><span class='rule-r'></span></div>"
            "  <div class='sub'>在左侧输入你的想法，生成后将在这里实时预览</div>"
            "  <div class='maxim'><div class='maxim-gr'>« Πάντα ῥεῖ »</div><div class='maxim-zh'>万物皆流，创意生生不息 · 赫拉克利特</div></div>"
            "</div>"
            "<script>(function(){"
            "try{if(localStorage.getItem('delphi_temple_motif_enabled')==='0')document.body.classList.add('motif-off');}catch(e){}"
            "window.addEventListener('message',function(ev){if(ev.data&&ev.data.type==='DELPHI_MOTIF_TOGGLE'){document.body.classList.toggle('motif-off',!ev.data.enabled);}});"
            "})();</script></body></html>"
        )
        return HTMLResponse(empty_html, headers={"Cache-Control": "no-store"})

    injected = _inject_error_monitor(code, project_id)
    return HTMLResponse(injected, headers={"Cache-Control": "no-store"})


@app.get("/published/{project_id}/", response_class=HTMLResponse)
def serve_published(project_id: str) -> HTMLResponse:
    try:
        published_file = workspace_mgr.get_published_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if published_file is None:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'></head>"
            "<body style='margin:0;height:100vh;display:flex;align-items:center;justify-content:center;"
            "font-family:system-ui,-apple-system,\"Segoe UI\",\"Microsoft YaHei UI\",sans-serif;color:#5E4F40;background:#F3EBDC;'>"
            "<div style='text-align:center;padding:28px 36px;border:1px solid #D5C7AE;background:#FBF7EE;'>"
            "<h3 style='margin:0 0 8px;color:#2E241C;font-weight:600'>尚未发布</h3>"
            "<p style='margin:0;font-size:13px;color:#7C6A56'>请先回到 Delphi 工作台点击「发布」。</p></div></body></html>",
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    # 发布版绝不注入任何调试监控脚本，仅附加轻量 PWA 清单与离线能力（独立打开可一键安装为手机/桌面 App）
    raw_html = published_file.read_text(encoding="utf-8")
    try:
        meta = workspace_mgr.get_meta(project_id)
    except Exception:
        meta = {}
    title = extract_title_from_html(raw_html, fallback=str(meta.get("title") or "Delphi 应用"))
    wrapped = inject_pwa_shell(
        raw_html,
        scope_prefix=f"/published/{project_id}",
        title=title,
        theme_color="#1E1915",
        show_install_pill=True,
    )
    return HTMLResponse(wrapped, headers={"Cache-Control": "no-store"})


@app.get("/published/{project_id}/manifest.webmanifest")
def serve_published_manifest(project_id: str) -> Response:
    try:
        published_file = workspace_mgr.get_published_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if published_file is None:
        raise HTTPException(status_code=404, detail="尚未发布")
    raw_html = published_file.read_text(encoding="utf-8")
    try:
        meta = workspace_mgr.get_meta(project_id)
    except Exception:
        meta = {}
    title = extract_title_from_html(raw_html, fallback=str(meta.get("title") or "Delphi 应用"))
    manifest = build_manifest(
        app_id=f"/published/{project_id}/",
        scope_prefix=f"/published/{project_id}",
        title=title,
        theme_color="#1E1915",
    )
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "public, max-age=600"},
    )


@app.get("/published/{project_id}/sw.js")
def serve_published_sw(project_id: str) -> Response:
    try:
        published_file = workspace_mgr.get_published_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if published_file is None:
        raise HTTPException(status_code=404, detail="尚未发布")
    js = build_service_worker_js(
        cache_name=f"delphi-pwa-pub-{project_id}-v1",
        start_url=f"/published/{project_id}/",
    )
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": f"/published/{project_id}/"},
    )


@app.get("/published/{project_id}/icon-{size}.png")
def serve_published_icon_png(project_id: str, size: int) -> Response:
    if size not in {192, 512}:
        raise HTTPException(status_code=404, detail="Unsupported icon size")
    try:
        published_file = workspace_mgr.get_published_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if published_file is None:
        raise HTTPException(status_code=404, detail="尚未发布")
    return Response(
        content=generate_pwa_icon_png(size=size, accent_hex="#8C3B2B"),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/published/{project_id}/icon.svg")
def serve_published_icon_svg(project_id: str) -> Response:
    try:
        published_file = workspace_mgr.get_published_path(project_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if published_file is None:
        raise HTTPException(status_code=404, detail="尚未发布")
    return Response(
        content=generate_pwa_icon_svg("#8C3B2B"),
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# 管理员后台（严格受 ADMIN_EMAILS 环境变量白名单鉴权）
# ---------------------------------------------------------------------------
@app.get("/api/admin/overview")
def admin_get_overview(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    admin = _require_admin(authorization)
    users = auth_mgr.list_users_admin()
    # 统计每个用户的项目数与全站工作区存储
    all_projects = workspace_mgr.list_projects(owner_id=None, include_unowned=True)
    proj_counts: dict[str, int] = {}
    for proj in all_projects:
        oid = str(proj.get("owner_id") or "")
        if oid:
            proj_counts[oid] = proj_counts.get(oid, 0) + 1
    for u in users:
        u["project_count"] = proj_counts.get(u["id"], 0)

    ws_stats = workspace_mgr.get_workspace_stats(owner_id=None, include_unowned=True)
    market_items = market_mgr.list_all_items_admin()
    usage_summary = usage_tracker.get_summary()
    usage_trend = usage_tracker.get_daily_trend(days=14)
    free_quota = free_quota_mgr.get_admin_snapshot(
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
    )
    user_by_id = {u["id"]: u for u in users}
    for entry in free_quota.get("entries", []):
        k = str(entry.get("key") or "")
        uid = str(entry.get("linked_user_id") or "")
        u_info = user_by_id.get(uid) if uid else None
        if k.startswith("usr:"):
            entry["kind"] = "user"
            entry["label"] = u_info["display_name"] if u_info else k[4:]
            entry["sub_label"] = u_info["email"] if u_info else "已删除账号"
        elif k.startswith("ip:"):
            ip_val = k[3:]
            entry["kind"] = "ip"
            entry["label"] = f"{u_info['display_name']}（{ip_val}）" if u_info else f"访客 · {ip_val}"
            entry["sub_label"] = u_info["email"] if u_info else "未登录访客或登录前调用"
        else:
            entry["kind"] = "other"
            entry["label"] = k
            entry["sub_label"] = ""

    return {
        "admin": {"id": admin["id"], "email": admin["email"], "display_name": admin["display_name"]},
        "summary": {
            "total_users": len(users),
            "banned_users": sum(1 for u in users if u.get("banned")),
            "total_projects": len(all_projects),
            "total_workspace_kb": round(ws_stats.get("total_bytes", 0) / 1024, 1),
            "total_market_items": len(market_items),
            "user_market_items": sum(1 for it in market_items if not it.get("is_seed")),
            "total_calls": usage_summary.get("total_calls", 0),
            "total_tokens": usage_summary.get("total_tokens", 0),
        },
        "free_quota": free_quota,
        "usage_trend": usage_trend,
        "by_model": usage_summary.get("by_model", []),
        "users": users,
        "market_items": market_items,
    }


@app.post("/api/admin/users/{user_id}/ban")
def admin_ban_user(
    user_id: str,
    body: AdminBanRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _require_admin(authorization)
    if user_id == admin["id"] and body.banned:
        raise HTTPException(status_code=400, detail="不能封禁当前正在使用的管理员账号")
    try:
        updated = auth_mgr.set_user_banned(user_id, body.banned)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"ok": True, "user": updated}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(
    user_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _require_admin(authorization)
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="不能删除当前正在使用的管理员账号")
    deleted = auth_mgr.delete_user_admin(user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    return {"ok": True, "deleted_user_id": user_id}


@app.delete("/api/admin/market/{item_id}")
def admin_delete_market_item(
    item_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_admin(authorization)
    try:
        removed = market_mgr.admin_unpublish(item_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="作品不存在")
    return {"ok": True, "deleted_item_id": item_id}


@app.post("/api/admin/quota/reset")
def admin_reset_free_quota(
    body: AdminResetQuotaRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_admin(authorization)
    target_key = (body.key if body else "").strip()
    if target_key:
        free_quota_mgr.reset_key(target_key)
    else:
        free_quota_mgr.reset()
    return {
        "ok": True,
        "free_quota": free_quota_mgr.get_admin_snapshot(
            user_limit=free_daily_user_limit,
            global_limit=free_daily_global_limit,
        ),
    }


# ---------------------------------------------------------------------------
# 创作者公开主页 & 站内私信（SQLite direct_messages）
# ---------------------------------------------------------------------------
@app.get("/api/users/{user_id}/profile")
def get_creator_public_profile(
    user_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    viewer = _get_current_user(authorization)
    viewer_id = viewer["id"] if viewer else ""
    prof = auth_mgr.get_public_profile(user_id)
    if prof:
        profile_payload = {
            "id": prof["id"],
            "display_name": prof["display_name"],
            "avatar_color": prof["avatar_color"],
            "avatar_url": prof["avatar_url"],
            "created_at": prof["created_at"],
            "is_seed": False,
            "is_self": bool(viewer_id and viewer_id == prof["id"]),
            "can_dm": bool(not prof.get("banned") and viewer_id != prof["id"]),
        }
    else:
        sprof = get_seed_author_profile(user_id)
        if not sprof:
            raise HTTPException(status_code=404, detail="创作者不存在")
        profile_payload = {**sprof, "created_at": "", "is_self": False}

    works = market_mgr.list_items_by_author(user_id, viewer_id=viewer_id)
    _hydrate_market_items(works)
    return {"profile": profile_payload, "items": works}


@app.get("/api/dm/conversations")
def list_direct_message_conversations(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    user = _require_user(authorization)
    return auth_mgr.list_dm_conversations(user["id"])


@app.get("/api/dm/messages/{peer_id}")
def get_direct_messages(
    peer_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        return auth_mgr.get_dm_messages(user["id"], peer_id)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/dm/send")
def send_direct_message(
    body: DirectMessageSendRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    _enforce_rate_limit("dm", user["id"], limit=30, window_seconds=60.0)
    try:
        msg = auth_mgr.send_direct_message(
            sender_id=user["id"],
            recipient_id=body.recipient_id,
            content=body.content,
        )
        return {"ok": True, "message": msg}
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
