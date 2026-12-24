from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import threading
import time
from typing import Any, AsyncGenerator

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import CodingAgent
from app.auth import AuthError, AuthManager
from app.config import (
    DEFAULT_LLM_API_KEY,
    DEFAULT_LLM_MODEL,
    DELPHI_ENV,
    FREE_DAILY_GLOBAL_LIMIT,
    FREE_DAILY_GLOBAL_TOKENS,
    FREE_DAILY_USER_LIMIT,
    GITHUB_BRANCH,
    GITHUB_OWNER,
    GITHUB_REPO,
    GITHUB_TOKEN,
    MAX_CONCURRENT_AGENT_RUNS,
    PORT,
    PREVIEW_SIGNING_SECRET,
    PUBLIC_BASE_URL,
    SANDBOX_PUBLIC_BASE_URL,
    WEB_DIR,
    is_admin_email,
    is_fallback_llm_configured,
    is_github_deploy_configured,
    is_safe_public_url,
    resolve_aux_llm_config,
    resolve_fallback_llm_config,
    resolve_llm_config,
    resolve_router_llm_config,
)
from app.cover import generate_auto_cover_svg, sanitize_svg
from app.deploy import publish_github_pages, publish_local
from app.game_hub import (
    AppCloudStorageManager,
    GameLeaderboardManager,
    GameRoomManager,
    MAX_WS_PAYLOAD_BYTES,
    generate_room_code,
    sanitize_game_id,
    sanitize_room_code,
)
from app.icarus import IcarusLeaderboardManager
from app.market import MarketManager, get_seed_author_profile
from app.pwa import (
    build_manifest,
    build_service_worker_js,
    extract_title_from_html,
    generate_pwa_icon_png,
    generate_pwa_icon_svg,
    inject_pwa_shell,
    make_square_svg_icon,
)
from app.run_manager import BackgroundRunManager
from app.sandbox_shell import SHELL_CSP, USER_HTML_SANDBOX_CSP, build_standalone_sandbox_shell
from app.usage import DailyFreeQuotaManager, UsageTracker
from app.workspace import WorkspaceError, WorkspaceManager

app = FastAPI(
    title="Delphi · AI Coding Agent",
    version="0.5.0",
    docs_url=None if DELPHI_ENV == "production" else "/docs",
    redoc_url=None if DELPHI_ENV == "production" else "/redoc",
    openapi_url=None if DELPHI_ENV == "production" else "/openapi.json",
)


class _HealthAccessLogFilter(logging.Filter):
    """过滤容器健康检查对 /api/health 的 200 刷屏访问日志，确保线上排错日志清晰可读。"""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not ('"GET /api/health ' in msg and " 200" in msg)


_uvicorn_access_logger = logging.getLogger("uvicorn.access")
if not any(isinstance(f, _HealthAccessLogFilter) for f in _uvicorn_access_logger.filters):
    _uvicorn_access_logger.addFilter(_HealthAccessLogFilter())
if not logging.getLogger("delphi.agent").handlers:
    _agent_handler = logging.StreamHandler()
    _agent_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger("delphi.agent").addHandler(_agent_handler)
    logging.getLogger("delphi.agent").setLevel(logging.INFO)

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


def _resolve_sandbox_base_url(request: Request) -> tuple[str, bool]:
    """解析作品独立打开/发布链接根地址（配置 SANDBOX_PUBLIC_BASE_URL 时自动走独立隔离域，否则回退主站并由外层沙箱壳兜底）。"""
    if SANDBOX_PUBLIC_BASE_URL:
        return SANDBOX_PUBLIC_BASE_URL, is_safe_public_url(SANDBOX_PUBLIC_BASE_URL)
    return _resolve_public_base_url(request)


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_trusted_proxy_ip(host: str) -> bool:
    """仅当直连 TCP 对端为本机回环或 Docker/RFC1918 内网反代（如 Caddy）时，才信任其透传的客户端 IP 头。"""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host.strip())
    except ValueError:
        return False
    return any(ip in net for net in _TRUSTED_PROXY_NETS)


def _extract_client_ip(direct_host: str, headers: Any) -> str:
    host = (direct_host or "").strip()[:64]
    if _is_trusted_proxy_ip(host):
        # 优先取 Caddy 通过 `header_up X-Real-IP {remote_host}` 强制覆写的真实来源 IP
        real_ip = (headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip[:64]
        # 若仅存在 X-Forwarded-For，取最右端非私网 IP（Caddy 将真实客户端追加在末尾，防止客户端伪造首段）
        xff_raw = headers.get("x-forwarded-for") or ""
        if xff_raw:
            parts = [p.strip() for p in xff_raw.split(",") if p.strip()]
            for candidate in reversed(parts):
                if not _is_trusted_proxy_ip(candidate):
                    return candidate[:64]
            if parts:
                return parts[-1][:64]
    return host or "unknown"


def _client_ip(request: Request) -> str:
    direct = request.client.host if request.client else ""
    return _extract_client_ip(direct, request.headers)


def _ws_client_ip(websocket: WebSocket) -> str:
    direct = websocket.client.host if websocket.client else ""
    return _extract_client_ip(direct, websocket.headers)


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
    elif request.method in {"POST", "PUT", "PATCH"} and "chunked" in (request.headers.get("transfer-encoding") or "").lower():
        raw_body = await request.body()
        if len(raw_body) > _MAX_REQUEST_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "请求体超过大小限制（最大 4 MB）"})
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    path = request.url.path
    if path.startswith("/assets/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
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
game_lb_mgr = GameLeaderboardManager()
game_room_mgr = GameRoomManager()
app_storage_mgr = AppCloudStorageManager()
run_manager = BackgroundRunManager(max_concurrent_runs=MAX_CONCURRENT_AGENT_RUNS)
coding_agent = CodingAgent(workspace_mgr, usage_tracker=usage_tracker)

# 可在运行期或测试中读取/调整的每日免费体验限额
free_daily_user_limit = FREE_DAILY_USER_LIMIT
free_daily_global_limit = FREE_DAILY_GLOBAL_LIMIT
free_daily_global_tokens = FREE_DAILY_GLOBAL_TOKENS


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
    if free_daily_user_limit <= 0 and free_daily_global_limit <= 0 and free_daily_global_tokens <= 0:
        return
    ok, msg, _ = free_quota_mgr.check_and_consume(
        _free_quota_keys(request, authorization),
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
        global_token_limit=free_daily_global_tokens,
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
    if free_daily_user_limit <= 0 and free_daily_global_limit <= 0 and free_daily_global_tokens <= 0:
        return llm_config
    if not free_quota_mgr.can_use(
        _free_quota_keys(request, authorization),
        user_limit=free_daily_user_limit,
        global_limit=free_daily_global_limit,
        global_token_limit=free_daily_global_tokens,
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
    cover_icon_png: str | None = None
    target_item_id: str | None = Field(default=None, max_length=64)
    publish_as_new: bool = False


class GameScoreSubmitRequest(BaseModel):
    score: float
    player_name: str = Field(default="", max_length=32)
    lower_is_better: bool = False
    unit: str = Field(default="", max_length=8)
    meta: dict[str, Any] | None = None


class AppStoragePutRequest(BaseModel):
    value: Any = None


class MarketCoverIconRequest(BaseModel):
    icon_png: str = Field(..., min_length=64, max_length=980_000)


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


def _build_delphi_game_sdk_script(game_id: str, *, show_leaderboard_pill: bool = False) -> str:
    """
    构建平台级 window.DelphiGame 安全 SDK：
    - 在受限沙箱 iframe（无 allow-same-origin）中自动走 window.parent.postMessage 代理，零安全妥协；
    - 在独立打开的新标签页或已安装的 PWA 中自动直连同源 /api/games 与 /ws/game，支持跨设备联机与全服榜单；
    - 独立窗口提交分数时提供轻量反馈提示与可展开全服榜浮钮，方便玩家实时查看成绩入榜。
    """
    gid_js = json.dumps(game_id)
    pill_flag = "true" if show_leaderboard_pill else "false"
    return (
        "<script>\n(function(){\n"
        f"  var GAME_ID = {gid_js};\n"
        f"  var SHOW_LB_PILL = {pill_flag};\n"
        "  var inFrame = false;\n"
        "  try { inFrame = window.self !== window.top; } catch (e) { inFrame = true; }\n"
        "  var pending = Object.create(null);\n"
        "  var seq = 0;\n"
        "  var listeners = Object.create(null);\n"
        "  var activeWs = null;\n"
        "  var activeRoom = null;\n"
        "  function emit(ev, data){\n"
        "    var list = listeners[ev];\n"
        "    if (!list) return;\n"
        "    for (var i = 0; i < list.length; i++) { try { list[i](data); } catch(e){} }\n"
        "  }\n"
        "  function callParent(action, payload){\n"
        "    return new Promise(function(resolve, reject){\n"
        "      var id = 'dg_' + (++seq) + '_' + Date.now();\n"
        "      var timer = setTimeout(function(){ delete pending[id]; reject(new Error('DelphiGame 请求超时')); }, 12000);\n"
        "      pending[id] = { resolve: function(v){ clearTimeout(timer); resolve(v); }, reject: function(e){ clearTimeout(timer); reject(e); } };\n"
        "      try { window.parent.postMessage({ type: 'DELPHI_GAME_REQ', reqId: id, gameId: GAME_ID, action: action, payload: payload || {} }, '*'); } catch(err){\n"
        "        clearTimeout(timer); delete pending[id]; reject(err);\n"
        "      }\n"
        "    });\n"
        "  }\n"
        "  if (inFrame) {\n"
        "    window.addEventListener('message', function(ev){\n"
        "      var d = ev && ev.data;\n"
        "      if (!d || typeof d !== 'object') return;\n"
        "      if (d.type === 'DELPHI_GAME_RES' && d.reqId && pending[d.reqId]) {\n"
        "        var p = pending[d.reqId]; delete pending[d.reqId];\n"
        "        if (d.ok) p.resolve(d.data); else p.reject(new Error(d.error || '请求失败'));\n"
        "      } else if (d.type === 'DELPHI_GAME_EVENT' && d.event) {\n"
        "        if (d.event === 'room_joined') activeRoom = d.data;\n"
        "        if (d.event === 'disconnected') activeRoom = null;\n"
        "        emit(d.event, d.data);\n"
        "      }\n"
        "    });\n"
        "  }\n"
        "  function getStandaloneGuest(){\n"
        "    var gid = '';\n"
        "    try {\n"
        "      gid = localStorage.getItem('delphi_guest_id_v1') || localStorage.getItem('delphi_guest_id') || '';\n"
        "      if (!gid) { gid = 'g_' + Math.random().toString(36).slice(2, 10); }\n"
        "      localStorage.setItem('delphi_guest_id_v1', gid);\n"
        "    } catch(e){ gid = 'g_' + Math.random().toString(36).slice(2, 10); }\n"
        "    var name = '旅人';\n"
        "    try { var p = JSON.parse(localStorage.getItem('delphi_profile_v1') || '{}'); if (p && p.name) name = String(p.name).slice(0, 24); } catch(e){}\n"
        "    var tok = '';\n"
        "    try { tok = localStorage.getItem('delphi_auth_token_v1') || ''; } catch(e){}\n"
        "    return { id: gid, name: name, token: tok };\n"
        "  }\n"
        "  function standaloneHeaders(){\n"
        "    var u = getStandaloneGuest();\n"
        "    var h = { 'Content-Type': 'application/json', 'X-Guest-Id': u.id };\n"
        "    if (u.token) h['Authorization'] = 'Bearer ' + u.token;\n"
        "    return h;\n"
        "  }\n"
        "  var lbPill = null, lbDrawer = null, lbToast = null, lbToastTimer = null;\n"
        "  function showStandaloneToast(text){\n"
        "    if (inFrame || !document.body) return;\n"
        "    if (!lbToast) {\n"
        "      lbToast = document.createElement('div');\n"
        "      lbToast.setAttribute('style','position:fixed;left:50%;top:14px;transform:translateX(-50%);z-index:2147483002;padding:7px 14px;border-radius:999px;background:rgba(30,25,21,0.92);color:#FAF4E8;border:1px solid rgba(216,178,102,0.45);box-shadow:0 8px 24px rgba(0,0,0,0.28);font:500 12px/1.2 system-ui,-apple-system,sans-serif;pointer-events:none;transition:opacity .2s;');\n"
        "      document.body.appendChild(lbToast);\n"
        "    }\n"
        "    lbToast.textContent = text;\n"
        "    lbToast.style.opacity = '1';\n"
        "    clearTimeout(lbToastTimer);\n"
        "    lbToastTimer = setTimeout(function(){ if (lbToast) lbToast.style.opacity = '0'; }, 2400);\n"
        "  }\n"
        "  function renderStandaloneLeaderboard(){\n"
        "    if (!lbDrawer) return;\n"
        "    var bodyEl = lbDrawer.querySelector('[data-dg-lb-body]');\n"
        "    if (!bodyEl) return;\n"
        "    bodyEl.textContent = '正在加载全服榜…';\n"
        "    fetch('/api/games/' + encodeURIComponent(GAME_ID) + '/leaderboard', { headers: standaloneHeaders() })\n"
        "      .then(function(r){ return r.json(); })\n"
        "      .then(function(d){\n"
        "        var list = (d && Array.isArray(d.entries)) ? d.entries : [];\n"
        "        bodyEl.innerHTML = '';\n"
        "        if (!list.length) { bodyEl.textContent = '暂无上榜成绩，完成一局即可冲榜！'; return; }\n"
        "        var unit = d.unit ? (' ' + d.unit) : '';\n"
        "        list.slice(0, 12).forEach(function(e){\n"
        "          var row = document.createElement('div');\n"
        "          row.setAttribute('style','display:flex;align-items:center;justify-content:space-between;gap:10px;padding:6px 8px;border-radius:8px;font-size:12px;' + (e.is_me ? 'background:rgba(216,178,102,0.16);' : ''));\n"
        "          var left = document.createElement('div');\n"
        "          left.setAttribute('style','display:flex;align-items:center;gap:8px;min-width:0;overflow:hidden;');\n"
        "          var rk = document.createElement('span');\n"
        "          rk.textContent = '#' + e.rank;\n"
        "          rk.setAttribute('style','font-weight:700;min-width:22px;color:' + (e.rank===1?'#D8B266':e.rank===2?'#B4BAC4':e.rank===3?'#C68356':'#A89E8E') + ';');\n"
        "          var nm = document.createElement('span');\n"
        "          nm.textContent = String(e.player_name || '旅人') + (e.is_me ? ' (我)' : '');\n"
        "          nm.setAttribute('style','white-space:nowrap;overflow:hidden;text-overflow:ellipsis;');\n"
        "          var sc = document.createElement('span');\n"
        "          sc.textContent = String(e.score) + unit;\n"
        "          sc.setAttribute('style','font-weight:700;color:#E2BA6F;white-space:nowrap;');\n"
        "          left.appendChild(rk); left.appendChild(nm); row.appendChild(left); row.appendChild(sc);\n"
        "          bodyEl.appendChild(row);\n"
        "        });\n"
        "      })\n"
        "      .catch(function(){ bodyEl.textContent = '全服榜加载失败，请稍后重试'; });\n"
        "  }\n"
        "  function ensureStandaloneLbPill(){\n"
        "    if (inFrame || lbPill || !document.body) return;\n"
        "    lbPill = document.createElement('button');\n"
        "    lbPill.type = 'button';\n"
        "    lbPill.textContent = '全服榜';\n"
        "    lbPill.setAttribute('style','position:fixed;left:14px;bottom:14px;z-index:2147483000;padding:7px 12px;border-radius:999px;background:rgba(30,25,21,0.88);color:#FAF4E8;border:1px solid rgba(216,178,102,0.42);box-shadow:0 6px 20px rgba(0,0,0,0.24);font:500 12px/1.2 system-ui,-apple-system,sans-serif;cursor:pointer;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);');\n"
        "    lbPill.onclick = function(){\n"
        "      if (lbDrawer && lbDrawer.style.display !== 'none') { lbDrawer.style.display = 'none'; return; }\n"
        "      if (!lbDrawer) {\n"
        "        lbDrawer = document.createElement('div');\n"
        "        lbDrawer.setAttribute('style','position:fixed;left:14px;bottom:54px;z-index:2147483001;width:min(280px,calc(100vw - 28px));max-height:55vh;display:flex;flex-direction:column;border-radius:14px;background:rgba(28,24,20,0.96);color:#FAF4E8;border:1px solid rgba(216,178,102,0.42);box-shadow:0 12px 32px rgba(0,0,0,0.36);font:400 12px/1.4 system-ui,-apple-system,sans-serif;overflow:hidden;');\n"
        "        var hd = document.createElement('div');\n"
        "        hd.setAttribute('style','display:flex;align-items:center;justify-content:space-between;padding:9px 12px;border-bottom:1px solid rgba(255,255,255,0.08);font-weight:600;');\n"
        "        var ttl = document.createElement('span'); ttl.textContent = '全服排行榜';\n"
        "        var cls = document.createElement('button'); cls.type = 'button'; cls.textContent = '×'; cls.setAttribute('style','background:none;border:0;color:#D6CCBC;font-size:16px;cursor:pointer;line-height:1;'); cls.onclick = function(){ lbDrawer.style.display = 'none'; };\n"
        "        hd.appendChild(ttl); hd.appendChild(cls);\n"
        "        var bd = document.createElement('div'); bd.setAttribute('data-dg-lb-body','1'); bd.setAttribute('style','padding:8px;overflow-y:auto;display:flex;flex-direction:column;gap:4px;');\n"
        "        lbDrawer.appendChild(hd); lbDrawer.appendChild(bd); document.body.appendChild(lbDrawer);\n"
        "      }\n"
        "      lbDrawer.style.display = 'flex';\n"
        "      renderStandaloneLeaderboard();\n"
        "    };\n"
        "    document.body.appendChild(lbPill);\n"
        "  }\n"
        "  if (!inFrame && SHOW_LB_PILL) {\n"
        "    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ensureStandaloneLbPill);\n"
        "    else ensureStandaloneLbPill();\n"
        "  }\n"
        "  function openStandaloneRoom(roomCode, opts){\n"
        "    return new Promise(function(resolve, reject){\n"
        "      try { if (activeWs) { activeWs.close(); activeWs = null; } } catch(e){}\n"
        "      var u = getStandaloneGuest();\n"
        "      var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';\n"
        "      var qs = new URLSearchParams({ player_id: u.id, player_name: (opts && opts.playerName) || u.name, max_players: String((opts && opts.maxPlayers) || 2) });\n"
        "      if (u.token) qs.set('token', u.token);\n"
        "      var ws = new WebSocket(proto + '//' + location.host + '/ws/game/' + encodeURIComponent(GAME_ID) + '/' + encodeURIComponent(roomCode) + '?' + qs.toString());\n"
        "      activeWs = ws;\n"
        "      var settled = false;\n"
        "      ws.onmessage = function(ev){\n"
        "        var msg; try { msg = JSON.parse(ev.data); } catch(e){ return; }\n"
        "        if (msg.type === 'room_joined') {\n"
        "          activeRoom = msg;\n"
        "          emit('room_joined', msg);\n"
        "          if (!settled) { settled = true; resolve(msg); }\n"
        "        } else if (msg.type === 'error') {\n"
        "          emit('error', msg);\n"
        "          if (!settled) { settled = true; reject(new Error(msg.message || '房间连接失败')); }\n"
        "        } else if (msg.type) {\n"
        "          emit(msg.type, msg);\n"
        "        }\n"
        "      };\n"
        "      ws.onerror = function(){ if (!settled) { settled = true; reject(new Error('联机连接失败')); } };\n"
        "      ws.onclose = function(){ activeWs = null; activeRoom = null; emit('disconnected', {}); };\n"
        "    });\n"
        "  }\n"
        "  window.DelphiGame = {\n"
        "    gameId: GAME_ID,\n"
        "    getUser: function(){\n"
        "      if (inFrame) return callParent('getUser', {});\n"
        "      var u = getStandaloneGuest();\n"
        "      return Promise.resolve({ id: u.id, name: u.name, authenticated: Boolean(u.token) });\n"
        "    },\n"
        "    submitScore: function(score, opts){\n"
        "      var body = { score: Number(score), lower_is_better: Boolean(opts && opts.lowerIsBetter), unit: (opts && opts.unit) || '', player_name: (opts && opts.playerName) || '', meta: (opts && opts.meta) || null };\n"
        "      if (inFrame) return callParent('submitScore', body);\n"
        "      return fetch('/api/games/' + encodeURIComponent(GAME_ID) + '/leaderboard', { method: 'POST', headers: standaloneHeaders(), body: JSON.stringify(body) })\n"
        "        .then(function(r){ return r.json().then(function(d){ if (!r.ok) throw new Error((d && d.detail) || '提交分数失败'); return d; }); })\n"
        "        .then(function(d){\n"
        "          ensureStandaloneLbPill();\n"
        "          if (d && d.is_new_best) showStandaloneToast('刷新最佳成绩 · 全服第 ' + (d.my_rank || '-') + ' 名');\n"
        "          else if (d && d.my_rank) showStandaloneToast('成绩已入榜 · 全服第 ' + d.my_rank + ' 名');\n"
        "          if (lbDrawer && lbDrawer.style.display !== 'none') renderStandaloneLeaderboard();\n"
        "          return d;\n"
        "        });\n"
        "    },\n"
        "    getLeaderboard: function(opts){\n"
        "      var lower = Boolean(opts && opts.lowerIsBetter);\n"
        "      if (inFrame) return callParent('getLeaderboard', { lower_is_better: lower });\n"
        "      return fetch('/api/games/' + encodeURIComponent(GAME_ID) + '/leaderboard?lower_is_better=' + (lower ? '1' : '0'), { headers: standaloneHeaders() }).then(function(r){ return r.json(); });\n"
        "    },\n"
        "    storage: {\n"
        "      get: function(key, fallback){\n"
        "        var lsKey = 'delphi_cloud_' + GAME_ID + '_' + String(key || 'data');\n"
        "        function readLocal(){ try { var raw = localStorage.getItem(lsKey); return raw !== null ? JSON.parse(raw) : fallback; } catch(e){ return fallback; } }\n"
        "        if (inFrame) {\n"
        "          return callParent('storageGet', { key: String(key || 'data') }).then(function(res){\n"
        "            if (res && res.cloud && res.exists) { try { localStorage.setItem(lsKey, JSON.stringify(res.value)); } catch(e){} return res.value; }\n"
        "            return readLocal();\n"
        "          }).catch(readLocal);\n"
        "        }\n"
        "        var u = getStandaloneGuest();\n"
        "        if (!u.token) return Promise.resolve(readLocal());\n"
        "        return fetch('/api/apps/' + encodeURIComponent(GAME_ID) + '/storage/' + encodeURIComponent(String(key || 'data')), { headers: standaloneHeaders() })\n"
        "          .then(function(r){ return r.ok ? r.json() : null; })\n"
        "          .then(function(d){ if (d && d.exists) { try { localStorage.setItem(lsKey, JSON.stringify(d.value)); } catch(e){} return d.value; } return readLocal(); })\n"
        "          .catch(readLocal);\n"
        "      },\n"
        "      set: function(key, value){\n"
        "        var lsKey = 'delphi_cloud_' + GAME_ID + '_' + String(key || 'data');\n"
        "        try { localStorage.setItem(lsKey, JSON.stringify(value)); } catch(e){}\n"
        "        if (inFrame) return callParent('storageSet', { key: String(key || 'data'), value: value }).catch(function(){ return { ok: true, cloud: false }; });\n"
        "        var u = getStandaloneGuest();\n"
        "        if (!u.token) return Promise.resolve({ ok: true, cloud: false });\n"
        "        return fetch('/api/apps/' + encodeURIComponent(GAME_ID) + '/storage/' + encodeURIComponent(String(key || 'data')), { method: 'PUT', headers: standaloneHeaders(), body: JSON.stringify({ value: value }) })\n"
        "          .then(function(r){ return r.ok ? r.json() : { ok: true, cloud: false }; })\n"
        "          .catch(function(){ return { ok: true, cloud: false }; });\n"
        "      },\n"
        "      remove: function(key){\n"
        "        var lsKey = 'delphi_cloud_' + GAME_ID + '_' + String(key || 'data');\n"
        "        try { localStorage.removeItem(lsKey); } catch(e){}\n"
        "        if (inFrame) return callParent('storageRemove', { key: String(key || 'data') }).catch(function(){ return { ok: true, cloud: false }; });\n"
        "        var u = getStandaloneGuest();\n"
        "        if (!u.token) return Promise.resolve({ ok: true, cloud: false });\n"
        "        return fetch('/api/apps/' + encodeURIComponent(GAME_ID) + '/storage/' + encodeURIComponent(String(key || 'data')), { method: 'DELETE', headers: standaloneHeaders() })\n"
        "          .then(function(r){ return r.ok ? r.json() : { ok: true, cloud: false }; })\n"
        "          .catch(function(){ return { ok: true, cloud: false }; });\n"
        "      }\n"
        "    },\n"
        "    room: {\n"
        "      create: function(opts){ return inFrame ? callParent('roomCreate', opts || {}) : openStandaloneRoom('NEW', opts || {}); },\n"
        "      join: function(code, opts){ return inFrame ? callParent('roomJoin', Object.assign({ roomCode: String(code || '').trim().toUpperCase() }, opts || {})) : openStandaloneRoom(String(code || '').trim().toUpperCase(), opts || {}); },\n"
        "      send: function(payload, opts){\n"
        "        if (inFrame) return callParent('roomSend', { payload: payload, toPlayerId: (opts && opts.toPlayerId) || '' });\n"
        "        if (activeWs && activeWs.readyState === 1) { activeWs.send(JSON.stringify({ type: 'game_msg', payload: payload, to_player_id: (opts && opts.toPlayerId) || '' })); return Promise.resolve({ ok: true }); }\n"
        "        return Promise.reject(new Error('尚未加入联机房间'));\n"
        "      },\n"
        "      leave: function(){\n"
        "        if (inFrame) return callParent('roomLeave', {});\n"
        "        try { if (activeWs) activeWs.close(); } catch(e){}\n"
        "        activeWs = null; activeRoom = null; return Promise.resolve({ ok: true });\n"
        "      },\n"
        "      on: function(ev, fn){\n"
        "        if (typeof fn !== 'function') return function(){};\n"
        "        (listeners[ev] = listeners[ev] || []).push(fn);\n"
        "        return function(){ listeners[ev] = (listeners[ev] || []).filter(function(f){ return f !== fn; }); };\n"
        "      },\n"
        "      getState: function(){ return activeRoom; }\n"
        "    }\n"
        "  };\n"
        "  window.DelphiApp = window.DelphiGame;\n"
        "})();\n</script>"
    )


def _inject_keyboard_bridge(html: str, game_id: str = "", *, show_leaderboard_pill: bool = False) -> str:
    """在市场游玩 iframe 中注入键盘焦点锁定、按键转发桥与可选 window.DelphiGame SDK。"""
    bridge_script = "<script>\n(function(){\n" + _IFRAME_KEY_BRIDGE_JS + "})();\n</script>"
    if game_id:
        bridge_script = _build_delphi_game_sdk_script(game_id, show_leaderboard_pill=show_leaderboard_pill) + "\n" + bridge_script
    return _inject_script_into_html(html, bridge_script)


def _inject_error_monitor(html: str, project_id: str) -> str:
    """在实时预览页面中注入错误捕获脚本 + 键盘焦点/按键转发桥 + window.DelphiGame SDK。"""
    monitor_script = (
        _build_delphi_game_sdk_script(f"proj:{project_id}")
        + "\n<script>\n"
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


def _resolve_cover_pwa_assets(item: dict[str, Any] | None) -> dict[str, Any]:
    """根据市场作品封面解析 PWA 桌面图标资产（优先使用作品真实 .jpg/.png 或渲染封面 PNG/SVG）。"""
    if not item:
        return {
            "accent": "#8C3B2B",
            "raster_cover_url": None,
            "raster_cover_mime": None,
            "prefer_svg_first": False,
            "apple_icon_url": None,
            "custom_png_path": None,
            "cover_svg_text": None,
            "icon_version": "",
        }
    item_id = str(item.get("id") or "")
    accent = str(item.get("accent") or "#8C3B2B")
    cover_url = str(item.get("cover_url") or "").split("?", 1)[0].strip()

    # 1) 内置预置作品的静态光栅封面（.jpg / .png / .webp）
    if cover_url.startswith("/assets/covers/"):
        lower = cover_url.lower()
        if lower.endswith((".jpg", ".jpeg")):
            return {
                "accent": accent,
                "raster_cover_url": cover_url,
                "raster_cover_mime": "image/jpeg",
                "prefer_svg_first": False,
                "apple_icon_url": cover_url,
                "custom_png_path": None,
                "cover_svg_text": None,
                "icon_version": "",
            }
        if lower.endswith(".png"):
            return {
                "accent": accent,
                "raster_cover_url": cover_url,
                "raster_cover_mime": "image/png",
                "prefer_svg_first": False,
                "apple_icon_url": cover_url,
                "custom_png_path": None,
                "cover_svg_text": None,
                "icon_version": "",
            }
        if lower.endswith(".svg"):
            svg_path = (WEB_DIR / cover_url.lstrip("/")).resolve()
            svg_txt = svg_path.read_text(encoding="utf-8") if svg_path.is_file() else None
            return {
                "accent": accent,
                "raster_cover_url": None,
                "raster_cover_mime": None,
                "prefer_svg_first": bool(svg_txt),
                "apple_icon_url": None,
                "custom_png_path": None,
                "cover_svg_text": svg_txt,
                "icon_version": "",
            }

    # 2) 用户发布的自定义 SVG 封面 + 前端 Canvas 渲染保存的真实封面 PNG
    custom_png = market_mgr.get_cover_icon_png_path(item_id) if item_id else None
    svg_txt = market_mgr.get_cover_svg_text(item_id) if item_id else None
    icon_ver = ""
    if custom_png and custom_png.is_file():
        try:
            icon_ver = str(int(custom_png.stat().st_mtime))
        except OSError:
            icon_ver = "1"
    return {
        "accent": accent,
        "raster_cover_url": None,
        "raster_cover_mime": None,
        "prefer_svg_first": bool(svg_txt and not custom_png),
        "apple_icon_url": None,
        "custom_png_path": custom_png,
        "cover_svg_text": svg_txt,
        "icon_version": icon_ver,
    }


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
        "fallback_llm_configured": is_fallback_llm_configured(),
        "github_deploy_configured": is_github_deploy_configured(),
        "default_model": DEFAULT_LLM_MODEL,
        "sandbox_base_url": SANDBOX_PUBLIC_BASE_URL,
        "free_quota": quota_status,
        "concurrency": run_manager.get_stats(),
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


def _project_cover_context_hint(project_id: str | None) -> str:
    """读取项目首条用户需求作为封面生成/主题识别的补充上下文（缺省安全返回空串）。"""
    pid = (project_id or "").strip()
    if not pid:
        return ""
    try:
        msgs = workspace_mgr.get_messages(pid)
        for m in msgs:
            if m.get("role") == "user":
                txt = str(m.get("content") or "").strip()
                if txt:
                    return txt[:240]
    except Exception:
        pass
    return ""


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

    llm_config = resolve_aux_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
    svg, source = await generate_auto_cover_svg(
        title=(body.title or meta.get("title") or "未命名作品").strip(),
        description=body.description,
        category=body.category or meta.get("mode", "game"),
        tag=body.tag,
        html=code,
        context_hint=_project_cover_context_hint(project_id),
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
            llm_config = resolve_aux_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
            llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
            clean_cover, cover_source = await generate_auto_cover_svg(
                title=(body.title or meta.get("title") or "未命名作品").strip(),
                description=body.description,
                category=body.category or meta.get("mode", "game"),
                tag=body.tag,
                html=code,
                context_hint=_project_cover_context_hint(body.project_id),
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
        if body.cover_icon_png:
            market_mgr.save_cover_icon_png(item["id"], body.cover_icon_png)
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


@app.post("/api/market/{item_id}/icon-png")
def upload_market_cover_icon_png(
    item_id: str,
    body: MarketCoverIconRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """保存前端 Canvas 从作品真实封面 SVG 渲染出的 512x512 PNG 桌面图标（仅作者本人可写）。"""
    user = _require_user(authorization)
    try:
        item = market_mgr.get_item(item_id, user_id=user["id"])
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not item.get("is_mine"):
        raise HTTPException(status_code=403, detail="仅作品作者可更新桌面图标")
    ok = market_mgr.save_cover_icon_png(item_id, body.icon_png)
    if not ok:
        raise HTTPException(status_code=400, detail="无效的 PNG 图标数据")
    return {"ok": True}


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
        llm_config = resolve_aux_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
        llm_config = _apply_cover_quota_guard(request, authorization, x_llm_api_key, llm_config)
        svg, source = await generate_auto_cover_svg(
            title=item["title"],
            description=item["description"],
            category=item["category"],
            tag=item["tag"],
            html=html,
            context_hint=_project_cover_context_hint(item.get("source_project_id")),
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
def play_market_item(item_id: str, embed: int = 0) -> HTMLResponse:
    try:
        html = market_mgr.get_item_html(item_id)
        item = market_mgr.get_item(item_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    title = (item.get("title") if item else "") or extract_title_from_html(html, fallback="Delphi 作品")
    assets = _resolve_cover_pwa_assets(item)
    gid = f"market:{item_id}"
    show_lb = bool(item and item.get("category") == "game")
    if embed:
        inner = _inject_keyboard_bridge(html, game_id=gid, show_leaderboard_pill=False)
        return HTMLResponse(
            inner,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": USER_HTML_SANDBOX_CSP,
            },
        )
    apple_icon = assets["apple_icon_url"] or (
        f"/market-play/{item_id}/icon-192.png?v={assets['icon_version']}" if assets["icon_version"] else None
    )
    shell = build_standalone_sandbox_shell(
        embed_src=f"/market-play/{item_id}/?embed=1",
        scope_prefix=f"/market-play/{item_id}",
        game_id=gid,
        title=title,
        theme_color=assets["accent"],
        apple_icon_url=apple_icon,
        show_leaderboard_pill=show_lb,
    )
    return HTMLResponse(
        shell,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": SHELL_CSP,
        },
    )


def _get_market_item_or_404(item_id: str) -> dict[str, Any]:
    try:
        return market_mgr.get_item(item_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="作品不存在") from exc


@app.get("/market-play/{item_id}/manifest.webmanifest")
def serve_market_item_manifest(item_id: str) -> Response:
    item = _get_market_item_or_404(item_id)
    assets = _resolve_cover_pwa_assets(item)
    manifest = build_manifest(
        app_id=f"/market-play/{item_id}/",
        scope_prefix=f"/market-play/{item_id}",
        title=item.get("title") or "Delphi 作品",
        description=item.get("description") or "",
        theme_color=assets["accent"],
        raster_cover_url=assets["raster_cover_url"],
        raster_cover_mime=assets["raster_cover_mime"],
        prefer_svg_first=assets["prefer_svg_first"],
        icon_version=assets["icon_version"],
    )
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/market-play/{item_id}/sw.js")
def serve_market_item_sw(item_id: str) -> Response:
    _get_market_item_or_404(item_id)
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
    item = _get_market_item_or_404(item_id)
    assets = _resolve_cover_pwa_assets(item)
    if assets["custom_png_path"]:
        return Response(
            content=assets["custom_png_path"].read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )
    return Response(
        content=generate_pwa_icon_png(size=size, accent_hex=assets["accent"]),
        media_type="image/png",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/market-play/{item_id}/icon.svg")
def serve_market_item_icon_svg(item_id: str) -> Response:
    item = _get_market_item_or_404(item_id)
    assets = _resolve_cover_pwa_assets(item)
    svg_body = make_square_svg_icon(assets["cover_svg_text"]) if assets["cover_svg_text"] else generate_pwa_icon_svg(assets["accent"])
    return Response(
        content=svg_body,
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ---------------------------------------------------------------------------
# 平台级小游戏全服排行榜 & WebSocket 跨设备联机房间中枢
# ---------------------------------------------------------------------------
def _hydrate_game_leaderboard(game_id: str, player_id: str, lower_is_better: bool = False) -> dict[str, Any]:
    raw = game_lb_mgr.get_leaderboard(game_id=game_id, player_id=player_id, limit=20, lower_is_better=lower_is_better)
    uids = [e["player_id"] for e in raw.get("entries", []) if str(e.get("player_id", "")).startswith("usr_")]
    if uids:
        profiles = auth_mgr.get_public_profiles_map(uids)
        raw = game_lb_mgr.get_leaderboard(
            game_id=game_id,
            player_id=player_id,
            limit=20,
            lower_is_better=lower_is_better,
            profiles_map=profiles,
        )
    raw["room_stats"] = game_room_mgr.get_game_stats(game_id)
    return raw


@app.get("/api/games/{game_id}/leaderboard")
def get_game_leaderboard(
    game_id: str,
    lower_is_better: int = 0,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _, actor_id = _resolve_actor(authorization, x_guest_id)
    try:
        clean_gid = sanitize_game_id(game_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _hydrate_game_leaderboard(clean_gid, actor_id or "", lower_is_better=bool(lower_is_better))


@app.post("/api/games/{game_id}/leaderboard")
def submit_game_leaderboard_score(
    game_id: str,
    body: GameScoreSubmitRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    user, actor_id = _resolve_actor(authorization, x_guest_id)
    pid = (user["id"] if user else (actor_id or f"ip_{_client_ip(request)}")).strip()
    _enforce_rate_limit("game_lb", pid, limit=30, window_seconds=60.0)
    pname = (user["display_name"] if user else (body.player_name.strip() or f"旅人 {pid[-4:]}"))[:32]
    pcolor = (user.get("avatar_color") if user else "#8C3B2B") or "#8C3B2B"
    pavatar = (user.get("avatar_url") if user else "") or ""
    try:
        clean_gid = sanitize_game_id(game_id)
        res = game_lb_mgr.submit_score(
            game_id=clean_gid,
            player_id=pid,
            player_name=pname,
            score=body.score,
            avatar_color=pcolor,
            avatar_url=pavatar,
            lower_is_better=body.lower_is_better,
            unit=body.unit,
            meta=body.meta,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hydrated = _hydrate_game_leaderboard(clean_gid, pid, lower_is_better=body.lower_is_better)
    hydrated["ok"] = True
    hydrated["is_new_best"] = res.get("is_new_best", False)
    hydrated["submitted_score"] = res.get("submitted_score")
    return hydrated


@app.get("/api/market/{item_id}/leaderboard")
def get_market_game_leaderboard(
    item_id: str,
    lower_is_better: int = 0,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    return get_game_leaderboard(
        f"market:{item_id}",
        lower_is_better=lower_is_better,
        authorization=authorization,
        x_guest_id=x_guest_id,
    )


@app.post("/api/market/{item_id}/leaderboard")
def submit_market_game_leaderboard(
    item_id: str,
    body: GameScoreSubmitRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    return submit_game_leaderboard_score(
        f"market:{item_id}",
        body=body,
        request=request,
        authorization=authorization,
        x_guest_id=x_guest_id,
    )


# ---------------------------------------------------------------------------
# 轻量软件 & 闯关游戏通用云端防丢 KV 存储（严格登录隔离，单条 <= 64KB）
# ---------------------------------------------------------------------------
@app.get("/api/apps/{app_id}/storage/{storage_key}")
def get_app_cloud_storage(
    app_id: str,
    storage_key: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    try:
        res = app_storage_mgr.get_value(app_id, user["id"], storage_key)
        res["cloud"] = True
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/apps/{app_id}/storage/{storage_key}")
def put_app_cloud_storage(
    app_id: str,
    storage_key: str,
    body: AppStoragePutRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    _enforce_rate_limit("app_storage", user["id"], limit=60, window_seconds=60.0)
    try:
        res = app_storage_mgr.set_value(app_id, user["id"], storage_key, body.value)
        res["cloud"] = True
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/apps/{app_id}/storage/{storage_key}")
def delete_app_cloud_storage(
    app_id: str,
    storage_key: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    user = _require_user(authorization)
    _enforce_rate_limit("app_storage", user["id"], limit=60, window_seconds=60.0)
    try:
        res = app_storage_mgr.delete_value(app_id, user["id"], storage_key)
        res["cloud"] = True
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.websocket("/ws/game/{game_id}/{room_code}")
async def game_multiplayer_ws(websocket: WebSocket, game_id: str, room_code: str) -> None:
    await websocket.accept()
    ws_ip = _ws_client_ip(websocket)
    if not rate_limiter.check(f"ws_game:{ws_ip}", limit=30, window_seconds=60.0):
        await websocket.send_json({"type": "error", "message": "联机连接过于频繁，请稍后再试"})
        await websocket.close(code=1008)
        return
    try:
        clean_gid = sanitize_game_id(game_id)
        raw_code = (room_code or "").strip().upper()
        clean_code = generate_room_code(4) if raw_code == "NEW" else sanitize_room_code(raw_code)
    except ValueError as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=1008)
        return

    token = (websocket.query_params.get("token") or "").strip()
    user = auth_mgr.get_user_by_token(token) if token else None
    player_id = (
        user["id"]
        if user
        else (websocket.query_params.get("player_id") or "").strip()[:48]
    )
    player_name = (
        user["display_name"]
        if user
        else (websocket.query_params.get("player_name") or "旅人").strip()[:24]
    )
    try:
        max_players = int(websocket.query_params.get("max_players") or "2")
    except ValueError:
        max_players = 2

    try:
        room, peer = await game_room_mgr.join_room(
            game_id=clean_gid,
            room_code=clean_code,
            player_id=player_id,
            player_name=player_name,
            websocket=websocket,
            max_players=max_players,
            client_ip=ws_ip,
        )
    except (ValueError, RuntimeError) as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=1008)
        return

    roster = room.roster()
    await websocket.send_json(
        {
            "type": "room_joined",
            "game_id": clean_gid,
            "room_code": clean_code,
            "player_id": peer.player_id,
            "player_name": peer.player_name,
            "player_index": peer.player_index,
            "is_host": peer.is_host,
            "max_players": room.max_players,
            "players": roster,
        }
    )

    others = await game_room_mgr.get_broadcast_targets(clean_gid, clean_code, exclude_player_id=peer.player_id)
    join_evt = {
        "type": "player_joined",
        "room_code": clean_code,
        "player": peer.public_info(),
        "players": roster,
    }
    for ws_peer in others:
        try:
            await ws_peer.send_json(join_evt)
        except Exception:
            pass

    try:
        while True:
            raw_text = await websocket.receive_text()
            if len(raw_text.encode("utf-8")) > MAX_WS_PAYLOAD_BYTES:
                await websocket.send_json({"type": "error", "message": "单条联机消息超过 16 KB 上限"})
                continue
            if not game_room_mgr.check_peer_rate_limit(peer):
                await websocket.send_json({"type": "error", "message": "消息发送过快，请稍候"})
                continue
            try:
                msg = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or "")
            if mtype == "ping":
                await websocket.send_json({"type": "pong", "ts": int(time.time() * 1000)})
                continue
            if mtype == "game_msg":
                to_pid = str(msg.get("to_player_id") or "").strip()
                targets = await game_room_mgr.get_broadcast_targets(
                    clean_gid,
                    clean_code,
                    exclude_player_id=peer.player_id,
                    only_player_id=to_pid,
                )
                relay = {
                    "type": "game_msg",
                    "room_code": clean_code,
                    "from_player_id": peer.player_id,
                    "from_player_index": peer.player_index,
                    "from_name": peer.player_name,
                    "payload": msg.get("payload"),
                }
                for ws_peer in targets:
                    try:
                        await ws_peer.send_json(relay)
                    except Exception:
                        pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        left_targets, left_evt = await game_room_mgr.leave_room(clean_gid, clean_code, peer.player_id)
        if left_evt:
            for ws_peer in left_targets:
                try:
                    await ws_peer.send_json(left_evt)
                except Exception:
                    pass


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
# Agent 对话、润色、运行时报错自修复（SSE 流式 + 心跳保活）
# ---------------------------------------------------------------------------
async def _sse_stream_with_heartbeat(
    raw_gen: AsyncGenerator[dict[str, Any], None],
    heartbeat_interval: float = 15.0,
) -> AsyncGenerator[str, None]:
    """包装 Agent 事件流：在长耗时等待期间定时发送 SSE 心跳注释 `: ping\\n\\n`，防止代理/网关空闲断连。"""
    sentinel = object()
    queue: asyncio.Queue[Any] = asyncio.Queue()

    async def _pump() -> None:
        try:
            async for evt in raw_gen:
                await queue.put(evt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await queue.put(exc)
        finally:
            await queue.put(sentinel)

    pump_task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if item is sentinel:
                break
            if isinstance(item, Exception):
                raise item
            yield _sse_pack(item)
    finally:
        if not pump_task.done():
            pump_task.cancel()
        try:
            await pump_task
        except (asyncio.CancelledError, Exception):
            pass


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

    is_byok = bool((x_llm_api_key or "").strip())
    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    fallback_llm_config = resolve_fallback_llm_config(llm_config, is_byok=is_byok)
    router_llm_config = resolve_router_llm_config(is_byok=is_byok)
    _consume_free_quota_if_needed(request, authorization, x_llm_api_key, llm_config)
    track_free_tokens = not is_byok and bool(llm_config.get("api_key"))
    before_tokens = int(usage_tracker.get_summary().get("total_tokens", 0) or 0) if track_free_tokens else 0

    def _on_finish() -> None:
        if track_free_tokens:
            after_tokens = int(usage_tracker.get_summary().get("total_tokens", 0) or 0)
            if after_tokens > before_tokens:
                free_quota_mgr.add_free_tokens(after_tokens - before_tokens)

    raw_stream = coding_agent.run_stream(
        project_id=project_id,
        user_message=body.message,
        mode=body.mode,
        llm_config=llm_config,
        is_runtime_fix=False,
        fallback_llm_config=fallback_llm_config,
        router_llm_config=router_llm_config,
    )
    run = run_manager.start_run(
        project_id=project_id,
        owner_id=actor_id,
        kind="chat",
        raw_gen=raw_stream,
        on_finish=_on_finish,
    )

    return StreamingResponse(
        run_manager.subscribe(run.run_id, after_id=0, heartbeat_interval=15.0),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Delphi-Run-Id": run.run_id},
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

    is_byok = bool((x_llm_api_key or "").strip())
    llm_config = resolve_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
    fallback_llm_config = resolve_fallback_llm_config(llm_config, is_byok=is_byok)
    _consume_free_quota_if_needed(request, authorization, x_llm_api_key, llm_config)
    track_free_tokens = not is_byok and bool(llm_config.get("api_key"))
    before_tokens = int(usage_tracker.get_summary().get("total_tokens", 0) or 0) if track_free_tokens else 0

    def _on_finish() -> None:
        if track_free_tokens:
            after_tokens = int(usage_tracker.get_summary().get("total_tokens", 0) or 0)
            if after_tokens > before_tokens:
                free_quota_mgr.add_free_tokens(after_tokens - before_tokens)

    raw_stream = coding_agent.run_stream(
        project_id=project_id,
        user_message=body.error_message,
        mode=body.mode,
        llm_config=llm_config,
        is_runtime_fix=True,
        fallback_llm_config=fallback_llm_config,
    )
    run = run_manager.start_run(
        project_id=project_id,
        owner_id=actor_id,
        kind="fix_runtime",
        raw_gen=raw_stream,
        on_finish=_on_finish,
    )

    return StreamingResponse(
        run_manager.subscribe(run.run_id, after_id=0, heartbeat_interval=15.0),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Delphi-Run-Id": run.run_id},
    )


@app.get("/api/projects/{project_id}/active-run")
def get_project_active_run(
    project_id: str,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _ensure_project_access(project_id, authorization, x_guest_id)
    run = run_manager.get_active_run_for_project(project_id)
    if not run:
        return {"active": False, "run": None}
    return {"active": True, "run": run.to_summary()}


@app.get("/api/runs/{run_id}/events")
async def stream_run_events(
    run_id: str,
    after: int = 0,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None),
) -> StreamingResponse:
    run = run_manager.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="后台生成任务不存在或已过期")
    _ensure_project_access(run.project_id, authorization, x_guest_id)
    effective_after = max(0, int(after or 0))
    if last_event_id and str(last_event_id).strip().isdigit():
        effective_after = max(effective_after, int(str(last_event_id).strip()))
    return StreamingResponse(
        run_manager.subscribe(run.run_id, after_id=effective_after, heartbeat_interval=15.0),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Delphi-Run-Id": run.run_id},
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

    llm_config = resolve_aux_llm_config(x_llm_api_key, x_llm_base_url, x_llm_model)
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
        base_url, is_public = _resolve_sandbox_base_url(request)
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
    return HTMLResponse(
        injected,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": USER_HTML_SANDBOX_CSP,
        },
    )


@app.get("/published/{project_id}/", response_class=HTMLResponse)
def serve_published(project_id: str, embed: int = 0) -> HTMLResponse:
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
    # 发布版绝不注入任何调试监控脚本；独立访问走受信任外层强沙箱壳，嵌入模式加严格 sandbox CSP，杜绝同源登录态泄漏
    raw_html = published_file.read_text(encoding="utf-8")
    try:
        meta = workspace_mgr.get_meta(project_id)
    except Exception:
        meta = {}
    linked_item = market_mgr.find_item_by_source_project(project_id)
    assets = _resolve_cover_pwa_assets(linked_item)
    title = (linked_item.get("title") if linked_item else "") or extract_title_from_html(raw_html, fallback=str(meta.get("title") or "Delphi 应用"))
    gid = f"market:{linked_item['id']}" if linked_item else f"proj:{project_id}"
    show_lb = bool((linked_item and linked_item.get("category") == "game") or (not linked_item and meta.get("mode") == "game"))
    if embed:
        inner = _inject_keyboard_bridge(raw_html, game_id=gid, show_leaderboard_pill=False)
        return HTMLResponse(
            inner,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": USER_HTML_SANDBOX_CSP,
            },
        )
    shell = build_standalone_sandbox_shell(
        embed_src=f"/published/{project_id}/?embed=1",
        scope_prefix=f"/published/{project_id}",
        game_id=gid,
        title=title,
        theme_color=assets["accent"],
        apple_icon_url=assets["apple_icon_url"],
        show_leaderboard_pill=show_lb,
    )
    return HTMLResponse(
        shell,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": SHELL_CSP,
        },
    )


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
    linked_item = market_mgr.find_item_by_source_project(project_id)
    assets = _resolve_cover_pwa_assets(linked_item)
    title = (linked_item.get("title") if linked_item else "") or extract_title_from_html(raw_html, fallback=str(meta.get("title") or "Delphi 应用"))
    manifest = build_manifest(
        app_id=f"/published/{project_id}/",
        scope_prefix=f"/published/{project_id}",
        title=title,
        theme_color=assets["accent"],
        raster_cover_url=assets["raster_cover_url"],
        raster_cover_mime=assets["raster_cover_mime"],
        prefer_svg_first=assets["prefer_svg_first"],
        icon_version=assets["icon_version"],
    )
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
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
    linked_item = market_mgr.find_item_by_source_project(project_id)
    assets = _resolve_cover_pwa_assets(linked_item)
    if assets["custom_png_path"]:
        return Response(
            content=assets["custom_png_path"].read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )
    return Response(
        content=generate_pwa_icon_png(size=size, accent_hex=assets["accent"]),
        media_type="image/png",
        headers={"Cache-Control": "no-cache"},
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
    linked_item = market_mgr.find_item_by_source_project(project_id)
    assets = _resolve_cover_pwa_assets(linked_item)
    svg_body = make_square_svg_icon(assets["cover_svg_text"]) if assets["cover_svg_text"] else generate_pwa_icon_svg(assets["accent"])
    return Response(
        content=svg_body,
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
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
