import ipaddress
from pathlib import Path
import os
import secrets
import socket
from urllib.parse import urlparse
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# 运行环境：development（默认，允许演示模拟验证码）/ production（禁止回显验证码）
DELPHI_ENV = (os.getenv("DELPHI_ENV", "development").strip().lower() or "development")
PREVIEW_SIGNING_SECRET = os.getenv("PREVIEW_SIGNING_SECRET", "").strip() or secrets.token_hex(32)


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


# 公网免费体验每日配额（0 表示不限；production 默认每人每日 5 次 / 全站每日 50 次；填写自有 API Key 完全不受限）
FREE_DAILY_USER_LIMIT = _int_env("FREE_DAILY_USER_LIMIT", 5 if DELPHI_ENV == "production" else 0)
FREE_DAILY_GLOBAL_LIMIT = _int_env("FREE_DAILY_GLOBAL_LIMIT", 50 if DELPHI_ENV == "production" else 0)
# 可选：全站免费体验每日总 Token 硬上限（0 表示不限；例如设 1500000 即可彻底锁死每日成本红线）
FREE_DAILY_GLOBAL_TOKENS = _int_env("FREE_DAILY_GLOBAL_TOKENS", 0)

# 管理员邮箱白名单（逗号分隔，仅白名单内的注册账号可访问 /api/admin/* 与管理后台页面）
ADMIN_EMAILS: set[str] = {
    item.strip().lower()
    for item in os.getenv("ADMIN_EMAILS", "").replace(";", ",").split(",")
    if item.strip()
}

# 可通过 DELPHI_WORKSPACES_DIR 指定独立数据目录（Docker 数据卷 / 隔离测试实例）
WORKSPACES_DIR = Path(os.getenv("DELPHI_WORKSPACES_DIR", "").strip() or (BASE_DIR / "workspaces"))
WEB_DIR = BASE_DIR / "web"

DEFAULT_LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").strip()
DEFAULT_LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
DEFAULT_LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat").strip()

# 可选：大小模型分级路由（轻量辅助任务如封面 SVG 生成 / 提示词润色 / 灰区语义路由可指向免费或低价模型，未配时自动回退主力模型）
AUX_LLM_BASE_URL = os.getenv("AUX_LLM_BASE_URL", "").strip()
AUX_LLM_API_KEY = os.getenv("AUX_LLM_API_KEY", "").strip()
AUX_LLM_MODEL = os.getenv("AUX_LLM_MODEL", "").strip()

# 可选：主力模型限流（429）/ 服务端 5xx / 连续超时时的自动降级备用模型（留空时，若配置了独立 AUX_LLM_MODEL 也可作为二级兜底）
FALLBACK_LLM_BASE_URL = os.getenv("FALLBACK_LLM_BASE_URL", "").strip()
FALLBACK_LLM_API_KEY = os.getenv("FALLBACK_LLM_API_KEY", "").strip()
FALLBACK_LLM_MODEL = os.getenv("FALLBACK_LLM_MODEL", "").strip()

# 并发保护：同时运行中的后台 Agent 任务上限（0 表示不限，2GiB 单机默认 6，超出自动排队并推送排队状态）
MAX_CONCURRENT_AGENT_RUNS = _int_env("MAX_CONCURRENT_AGENT_RUNS", 6)

# 多 Agent 灰区语义路由开关：auto（默认，仅在配置了独立 AUX_LLM_MODEL 时对灰区需求启用）/ 1 / 0
ENABLE_LLM_ROUTER = (os.getenv("ENABLE_LLM_ROUTER", "auto").strip().lower() or "auto")

HOST = os.getenv("HOST", "0.0.0.0").strip()
PORT = int(os.getenv("PORT", "8000"))
# 可选：公网访问根地址（如 https://delphi.example.com），配置后发布链接优先使用该域名
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
# 可选：独立作品沙箱域名（如 https://play.delphi-sandbox.fun），配置后独立发布页与市场作品独立打开将指向该隔离域
SANDBOX_PUBLIC_BASE_URL = os.getenv("SANDBOX_PUBLIC_BASE_URL", "").strip().rstrip("/")

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_OWNER = os.getenv("GITHUB_OWNER", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip()
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip() or "main"

# 可选：真实 SMTP 发信配置（未配置时自动降级为内置模拟收件箱验证码）
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465") or "465")
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", "").strip() or SMTP_USER

# 可选：Cloudflare Turnstile 人机验证配置（未配置时自动启用内置安全滑块核验）
TURNSTILE_SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "").strip()


def is_safe_public_url(url: str) -> bool:
    """校验用户自定义接口 URL：仅允许公网 http/https，拦截回环、内网与云元数据地址（防 SSRF）。"""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "ip6-localhost", "ip6-loopback"} or host.endswith((".local", ".internal", ".localhost")):
        return False
    # 直接 IP 检查
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)
    except ValueError:
        pass
    # 公网域名必须包含点号（拦截单标签容器/内网/测试主机名，如 testserver、redis、metadata）
    if "." not in host:
        return False
    # 可解析域名时顺带校验解析出的 IP（离线/不可解析的外部域名仍按域名规则放行，由请求层处理）
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for _, _, _, _, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
    except OSError:
        pass
    return True


def resolve_llm_config(
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """合并前端请求头覆盖配置与 .env 默认配置（防 SSRF 与服务端密钥外泄，不打印密钥）。"""
    default_url = DEFAULT_LLM_BASE_URL.rstrip("/")
    custom_url = (base_url or "").strip().rstrip("/")
    custom_key = (api_key or "").strip()
    resolved_model = (model or "").strip() or DEFAULT_LLM_MODEL

    if custom_url and custom_url != default_url:
        # 1) 拦截指向内网/云元数据的自定义 base_url
        if not is_safe_public_url(custom_url):
            return {"api_key": "", "base_url": "", "model": resolved_model}
        # 2) 自定义了第三方 base_url 时，严禁回退携带服务端 .env 密钥（防止伪造域名窃取服务端 Key）
        return {
            "api_key": custom_key,
            "base_url": custom_url,
            "model": resolved_model,
        }

    return {
        "api_key": custom_key or DEFAULT_LLM_API_KEY,
        "base_url": default_url,
        "model": resolved_model,
    }


def resolve_aux_llm_config(
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """
    轻量任务（封面 SVG / 润色）的模型路由解析：
    - 若用户自带 BYOK（传了 custom api_key），尊重用户配置；
    - 否则若服务端配置了 AUX_LLM_MODEL（及可选 AUX_LLM_API_KEY / AUX_LLM_BASE_URL），自动路由至轻量低价/免费模型；
    - 未配置时无缝回退主力模型。
    """
    custom_key = (api_key or "").strip()
    if custom_key or not AUX_LLM_MODEL:
        return resolve_llm_config(api_key=api_key, base_url=base_url, model=model)
    aux_url = (AUX_LLM_BASE_URL or DEFAULT_LLM_BASE_URL).rstrip("/")
    aux_key = AUX_LLM_API_KEY or DEFAULT_LLM_API_KEY
    return {
        "api_key": aux_key,
        "base_url": aux_url,
        "model": AUX_LLM_MODEL,
    }


def resolve_fallback_llm_config(
    primary_config: dict[str, str],
    *,
    is_byok: bool = False,
) -> dict[str, str] | None:
    """
    解析上游模型 429 限流 / 5xx / 连续超时时的自动降级备用模型配置：
    - 若当前请求为用户自带 BYOK 密钥，严禁静默切到服务端付费 Key（既保护用户隐私，又防止绕过免费配额）；
    - 优先使用显式配置的 FALLBACK_LLM_*；未配置时若存在与主力不同的 AUX_LLM_*，则复用其作为二级兜底；
    - 仅返回合法公网地址且与主力配置有实质差异（不同模型、不同网关或不同 Key）的备用配置。
    """
    if is_byok:
        return None

    p_url = (primary_config.get("base_url") or "").strip().rstrip("/")
    p_key = (primary_config.get("api_key") or "").strip()
    p_model = (primary_config.get("model") or "").strip()

    candidates: list[tuple[str, str, str]] = []
    if FALLBACK_LLM_MODEL or FALLBACK_LLM_API_KEY or FALLBACK_LLM_BASE_URL:
        candidates.append(
            (
                (FALLBACK_LLM_BASE_URL or DEFAULT_LLM_BASE_URL).rstrip("/"),
                FALLBACK_LLM_API_KEY or DEFAULT_LLM_API_KEY,
                FALLBACK_LLM_MODEL or DEFAULT_LLM_MODEL,
            )
        )
    if AUX_LLM_MODEL:
        candidates.append(
            (
                (AUX_LLM_BASE_URL or DEFAULT_LLM_BASE_URL).rstrip("/"),
                AUX_LLM_API_KEY or DEFAULT_LLM_API_KEY,
                AUX_LLM_MODEL,
            )
        )

    for c_url, c_key, c_model in candidates:
        if not c_url or not c_key or not c_model:
            continue
        if not is_safe_public_url(c_url):
            continue
        if (c_url, c_key, c_model) == (p_url, p_key, p_model):
            continue
        return {"api_key": c_key, "base_url": c_url, "model": c_model}
    return None


def resolve_router_llm_config(*, is_byok: bool = False) -> dict[str, str] | None:
    """仅在配置了独立 AUX_LLM_MODEL 且启用灰区语义路由时返回轻量分类器配置。"""
    if is_byok or ENABLE_LLM_ROUTER in {"0", "false", "off", "no"}:
        return None
    if not AUX_LLM_MODEL:
        return None
    aux_url = (AUX_LLM_BASE_URL or DEFAULT_LLM_BASE_URL).rstrip("/")
    aux_key = AUX_LLM_API_KEY or DEFAULT_LLM_API_KEY
    if not aux_url or not aux_key or not is_safe_public_url(aux_url):
        return None
    return {"api_key": aux_key, "base_url": aux_url, "model": AUX_LLM_MODEL}


def is_fallback_llm_configured() -> bool:
    return resolve_fallback_llm_config(
        {
            "base_url": DEFAULT_LLM_BASE_URL.rstrip("/"),
            "api_key": DEFAULT_LLM_API_KEY,
            "model": DEFAULT_LLM_MODEL,
        },
        is_byok=False,
    ) is not None


def is_github_deploy_configured() -> bool:
    return bool(GITHUB_TOKEN and GITHUB_OWNER and GITHUB_REPO)


def is_smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASS)


def is_turnstile_configured() -> bool:
    return bool(TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY)


def is_admin_email(email: str | None) -> bool:
    clean = (email or "").strip().lower()
    return bool(clean and clean in ADMIN_EMAILS)
