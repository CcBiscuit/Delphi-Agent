from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from typing import Any
import urllib.parse
import urllib.request

from app.config import (
    DELPHI_ENV,
    SMTP_FROM,
    SMTP_HOST,
    SMTP_PASS,
    SMTP_PORT,
    SMTP_USER,
    TURNSTILE_SECRET_KEY,
    TURNSTILE_SITE_KEY,
    WORKSPACES_DIR,
    is_admin_email,
    is_smtp_configured,
    is_turnstile_configured,
)

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_AVATAR_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_-]{4,80}\.(?:png|jpg|jpeg|webp)$")
_PRESET_AVATARS = {"", "preset:laurel", "preset:lyre", "preset:owl", "preset:sun"}
_ALLOWED_COLORS = {
    "#8C3B2B",
    "#2E4A62",
    "#426348",
    "#9A7634",
    "#5E476B",
    "#261F18",
}

_PBKDF2_ITERS = 120_000
_SESSION_TTL_SECONDS = 30 * 24 * 3600
_EMAIL_CODE_TTL_SECONDS = 10 * 60
_CHALLENGE_TTL_SECONDS = 10 * 60
_CODE_COOLDOWN_SECONDS = 30
_MAX_AVATAR_BYTES = 2 * 1024 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class AuthError(ValueError):
    """认证、注册或账户管理错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iter_s, salt_hex, hash_hex = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iter_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _normalize_email(email: str) -> str:
    clean = (email or "").strip().lower()
    if not clean or len(clean) > 120 or not _EMAIL_RE.match(clean):
        raise AuthError("请输入有效的电子邮箱地址", status_code=400)
    return clean


def _default_name_from_email(email: str) -> str:
    local = email.split("@", 1)[0]
    cleaned = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "", local)
    return (cleaned or "Delphi 创作者")[:24]


class AuthManager:
    """SQLite 用户认证与会话管理器（支持双模邮箱验证、双模人机核验与自定义头像）。"""

    def __init__(
        self,
        db_path: Path | None = None,
        avatars_dir: Path | None = None,
        code_cooldown_seconds: int = _CODE_COOLDOWN_SECONDS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else (WORKSPACES_DIR / "_auth.db")
        self.avatars_dir = (
            Path(avatars_dir) if avatars_dir is not None else (WORKSPACES_DIR / "_avatars")
        )
        self.code_cooldown_seconds = max(0, int(code_cooldown_seconds))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.avatars_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._login_failures: dict[str, list[float]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    avatar_color TEXT NOT NULL DEFAULT '#8C3B2B',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    email_verified INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

                CREATE TABLE IF NOT EXISTS email_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    code TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_email_codes_lookup ON email_codes(email, purpose, created_at);

                CREATE TABLE IF NOT EXISTS human_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    target_pct REAL NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    verify_token TEXT DEFAULT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS direct_messages (
                    id TEXT PRIMARY KEY,
                    sender_id TEXT NOT NULL,
                    recipient_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dm_pair ON direct_messages(sender_id, recipient_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_dm_recipient ON direct_messages(recipient_id, is_read, created_at);
                """
            )
            # 平滑迁移老库：补齐 banned 字段
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "banned" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _public_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        keys = row.keys() if hasattr(row, "keys") else ()
        banned_val = bool(row["banned"]) if "banned" in keys else False
        return {
            "id": row["id"],
            "email": row["email"],
            "display_name": row["display_name"],
            "avatar_color": row["avatar_color"] or "#8C3B2B",
            "avatar_url": row["avatar_url"] or "",
            "email_verified": bool(row["email_verified"]),
            "banned": banned_val,
            "is_admin": is_admin_email(row["email"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_public_config(self) -> dict[str, Any]:
        return {
            "turnstile_enabled": is_turnstile_configured(),
            "turnstile_site_key": TURNSTILE_SITE_KEY if is_turnstile_configured() else "",
            "smtp_enabled": is_smtp_configured(),
        }

    # ------------------------------------------------------------------
    # 两步认证第一步：检测邮箱是否已注册
    # ------------------------------------------------------------------
    def check_email(self, email: str) -> dict[str, Any]:
        clean = _normalize_email(email)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, display_name FROM users WHERE email = ?", (clean,)
            ).fetchone()
        return {
            "email": clean,
            "exists": row is not None,
            "display_name": row["display_name"] if row else "",
        }

    # ------------------------------------------------------------------
    # 人机安全核验（支持 Cloudflare Turnstile 或内置滑动核验）
    # ------------------------------------------------------------------
    def create_human_challenge(self) -> dict[str, Any]:
        if is_turnstile_configured():
            return {
                "mode": "turnstile",
                "site_key": TURNSTILE_SITE_KEY,
            }

        now = time.time()
        challenge_id = "hc_" + secrets.token_urlsafe(12)
        # 在 72% ~ 87% 区间随机生成天穹日轮目标位置，与左侧太阳战车和中间提示文字完全错开不重叠
        target_pct = round(72.0 + (secrets.randbelow(150) / 10.0), 1)
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM human_challenges WHERE expires_at < ?", (now,))
            conn.execute(
                """
                INSERT INTO human_challenges (challenge_id, target_pct, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (challenge_id, target_pct, now, now + _CHALLENGE_TTL_SECONDS),
            )
        return {
            "mode": "builtin",
            "challenge_id": challenge_id,
            "target_pct": target_pct,
            "expires_in": _CHALLENGE_TTL_SECONDS,
        }

    def verify_builtin_challenge(
        self,
        challenge_id: str,
        slider_pct: float | None = None,
        action: str = "click",
    ) -> dict[str, Any]:
        cid = (challenge_id or "").strip()
        if not cid:
            raise AuthError("请先加载安全核验", status_code=400)
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM human_challenges WHERE challenge_id = ?", (cid,)
            ).fetchone()
            if not row:
                raise AuthError("安全核验已过期，请刷新重试", status_code=400)
            if float(row["expires_at"]) < now:
                conn.execute("DELETE FROM human_challenges WHERE challenge_id = ?", (cid,))
                raise AuthError("安全核验已过期，请刷新重试", status_code=400)
            if int(row["used"]):
                raise AuthError("该核验凭证已使用，请重新验证", status_code=400)
            # 兼容 Cloudflare 风格一键点击核验（slider_pct is None）与旧版滑块位置校验
            if slider_pct is not None:
                target = float(row["target_pct"])
                if abs(float(slider_pct) - target) > 8.5:
                    raise AuthError("安全核验未通过，请重试", status_code=400)
            verify_token = "hv_" + secrets.token_urlsafe(24)
            conn.execute(
                """
                UPDATE human_challenges
                SET verified = 1, verify_token = ?
                WHERE challenge_id = ?
                """,
                (verify_token, cid),
            )
        return {"ok": True, "human_token": verify_token}

    def _verify_turnstile_remote(self, token: str, remote_ip: str = "") -> bool:
        payload = {
            "secret": TURNSTILE_SECRET_KEY,
            "response": token,
        }
        if remote_ip:
            payload["remoteip"] = remote_ip
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=data,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return bool(body.get("success"))
        except Exception:
            return False

    def _consume_human_token(self, human_token: str, remote_ip: str = "") -> None:
        token = (human_token or "").strip()
        if not token:
            raise AuthError("请先完成安全核验", status_code=400)

        if is_turnstile_configured():
            if not self._verify_turnstile_remote(token, remote_ip=remote_ip):
                raise AuthError("Cloudflare 安全验证未通过，请重试", status_code=400)
            return

        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT challenge_id, verified, used, expires_at
                FROM human_challenges
                WHERE verify_token = ?
                """,
                (token,),
            ).fetchone()
            if not row or not int(row["verified"]):
                raise AuthError("安全核验无效，请重新勾选验证", status_code=400)
            if int(row["used"]) or float(row["expires_at"]) < now:
                raise AuthError("安全核验已过期，请重新验证", status_code=400)
            conn.execute(
                "UPDATE human_challenges SET used = 1 WHERE challenge_id = ?",
                (row["challenge_id"],),
            )

    # ------------------------------------------------------------------
    # 邮箱验证码发送（支持真实 SMTP 与内置模拟收件箱双模）
    # ------------------------------------------------------------------
    def _send_smtp_code(self, to_email: str, code: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"Delphi 注册验证码：{code}"
        msg["From"] = SMTP_FROM or SMTP_USER
        msg["To"] = to_email
        msg.set_content(
            f"你好，\n\n你正在注册 Delphi 账户，本次邮箱验证码为：{code}\n"
            f"验证码 10 分钟内有效，请勿泄露给他人。\n\n—— Delphi & Pythia"
        )
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=12) as server:
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=12) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)

    def send_email_code(
        self,
        email: str,
        human_token: str,
        purpose: str = "register",
        remote_ip: str = "",
    ) -> dict[str, Any]:
        clean = _normalize_email(email)
        clean_purpose = purpose if purpose in {"register", "reset"} else "register"

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM users WHERE email = ?", (clean,)
            ).fetchone()
            if clean_purpose == "register" and existing is not None:
                raise AuthError("该邮箱已注册，请直接输入密码登录", status_code=409)
            if clean_purpose == "reset" and existing is None:
                raise AuthError("该邮箱尚未注册", status_code=404)

            now = time.time()
            if self.code_cooldown_seconds > 0:
                recent = conn.execute(
                    """
                    SELECT created_at FROM email_codes
                    WHERE email = ? AND purpose = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (clean, clean_purpose),
                ).fetchone()
                if recent and (now - float(recent["created_at"])) < self.code_cooldown_seconds:
                    wait_s = int(self.code_cooldown_seconds - (now - float(recent["created_at"]))) + 1
                    raise AuthError(f"发送过于频繁，请 {wait_s} 秒后再试", status_code=429)

        # 验证人机凭证
        self._consume_human_token(human_token, remote_ip=remote_ip)

        code = f"{secrets.randbelow(1_000_000):06d}"
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM email_codes WHERE expires_at < ?",
                (now,),
            )
            conn.execute(
                """
                INSERT INTO email_codes (email, purpose, code, created_at, expires_at, used)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (clean, clean_purpose, code, now, now + _EMAIL_CODE_TTL_SECONDS),
            )

        if is_smtp_configured():
            try:
                self._send_smtp_code(clean, code)
            except Exception as exc:
                raise AuthError(f"邮件发送失败，请检查 SMTP 配置：{exc}", status_code=500) from exc
            return {
                "ok": True,
                "delivery": "smtp",
                "expires_in": _EMAIL_CODE_TTL_SECONDS,
                "message": "验证码已发送至你的邮箱，请在 10 分钟内完成验证",
            }

        if DELPHI_ENV == "production":
            raise AuthError("服务端未配置邮箱发信服务，暂不支持直接注册，请联系管理员", status_code=503)

        return {
            "ok": True,
            "delivery": "simulated",
            "dev_code": code,
            "expires_in": _EMAIL_CODE_TTL_SECONDS,
            "message": "当前为演示模式（未配置 SMTP），验证码已生成到下方模拟收件箱",
        }

    # ------------------------------------------------------------------
    # 注册 / 登录 / 会话校验 / 登出
    # ------------------------------------------------------------------
    def _create_session(self, conn: sqlite3.Connection, user_id: str) -> str:
        now = time.time()
        token = secrets.token_urlsafe(32)
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute(
            """
            INSERT INTO sessions (token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (token, user_id, now, now + _SESSION_TTL_SECONDS),
        )
        return token

    def register(
        self,
        email: str,
        password: str,
        code: str,
        display_name: str = "",
        avatar_color: str = "#8C3B2B",
    ) -> dict[str, Any]:
        clean_email = _normalize_email(email)
        raw_pw = password or ""
        if len(raw_pw) < 6 or len(raw_pw) > 128:
            raise AuthError("密码长度需在 6 ~ 128 位之间", status_code=400)
        clean_code = (code or "").strip()
        if not re.match(r"^\d{6}$", clean_code):
            raise AuthError("请输入 6 位数字邮箱验证码", status_code=400)

        clean_name = (display_name or "").strip()[:24] or _default_name_from_email(clean_email)
        clean_color = avatar_color if avatar_color in _ALLOWED_COLORS else "#8C3B2B"
        now_ts = time.time()
        now_iso = _now_iso()

        with self._lock, self._connect() as conn:
            if conn.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone():
                raise AuthError("该邮箱已注册，请直接登录", status_code=409)

            code_row = conn.execute(
                """
                SELECT id, code, expires_at, used
                FROM email_codes
                WHERE email = ? AND purpose = 'register'
                ORDER BY id DESC LIMIT 1
                """,
                (clean_email,),
            ).fetchone()
            if (
                not code_row
                or int(code_row["used"])
                or float(code_row["expires_at"]) < now_ts
                or not hmac.compare_digest(str(code_row["code"]), clean_code)
            ):
                raise AuthError("邮箱验证码不正确或已过期", status_code=400)

            conn.execute("UPDATE email_codes SET used = 1 WHERE id = ?", (code_row["id"],))

            user_id = "usr_" + secrets.token_hex(6)
            pw_hash = _hash_password(raw_pw)
            conn.execute(
                """
                INSERT INTO users (
                    id, email, password_hash, display_name, avatar_color,
                    avatar_url, email_verified, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', 1, ?, ?)
                """,
                (user_id, clean_email, pw_hash, clean_name, clean_color, now_iso, now_iso),
            )
            token = self._create_session(conn, user_id)
            user_row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

        return {
            "user": self._public_user(user_row),
            "token": token,
        }

    def login(
        self,
        email: str,
        password: str,
        human_token: str,
        remote_ip: str = "",
    ) -> dict[str, Any]:
        clean_email = _normalize_email(email)
        raw_pw = password or ""
        if not raw_pw:
            raise AuthError("请输入密码", status_code=400)

        self._consume_human_token(human_token, remote_ip=remote_ip)

        now_ts = time.time()
        with self._lock:
            recent_fails = [t for t in self._login_failures.get(clean_email, []) if now_ts - t < 600]
            if len(recent_fails) >= 5:
                self._login_failures[clean_email] = recent_fails
                raise AuthError("密码错误次数过多，请 10 分钟后再试", status_code=429)

        with self._lock, self._connect() as conn:
            user_row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (clean_email,)
            ).fetchone()
            if not user_row or not _verify_password(raw_pw, user_row["password_hash"]):
                fails = [t for t in self._login_failures.get(clean_email, []) if now_ts - t < 600]
                fails.append(now_ts)
                self._login_failures[clean_email] = fails
                raise AuthError("邮箱或密码不正确", status_code=401)
            if bool(user_row["banned"]):
                raise AuthError("该账号已被管理员停用，如有疑问请联系站长", status_code=403)
            self._login_failures.pop(clean_email, None)
            token = self._create_session(conn, user_row["id"])

        return {
            "user": self._public_user(user_row),
            "token": token,
        }

    def get_user_by_token(self, token: str | None) -> dict[str, Any] | None:
        clean = (token or "").strip()
        if not clean:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.*
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ? AND s.expires_at > ? AND COALESCE(u.banned, 0) = 0
                """,
                (clean, now),
            ).fetchone()
        return self._public_user(row) if row else None

    def logout(self, token: str | None) -> bool:
        clean = (token or "").strip()
        if not clean:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE token = ?", (clean,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 资料、密码与自定义头像管理
    # ------------------------------------------------------------------
    def update_profile(
        self,
        user_id: str,
        display_name: str | None = None,
        avatar_color: str | None = None,
        avatar_url: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AuthError("账户不存在", status_code=404)

            new_name = row["display_name"]
            if display_name is not None:
                trimmed = display_name.strip()[:24]
                if not trimmed:
                    raise AuthError("昵称不能为空", status_code=400)
                new_name = trimmed

            new_color = row["avatar_color"]
            if avatar_color is not None:
                if avatar_color not in _ALLOWED_COLORS:
                    raise AuthError("不支持的头像色卡", status_code=400)
                new_color = avatar_color

            new_avatar = row["avatar_url"]
            if avatar_url is not None:
                val = avatar_url.strip()
                if val in _PRESET_AVATARS or val.startswith("/api/auth/avatars/"):
                    new_avatar = val
                else:
                    raise AuthError("不支持的头像地址", status_code=400)

            now_iso = _now_iso()
            conn.execute(
                """
                UPDATE users
                SET display_name = ?, avatar_color = ?, avatar_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_color, new_avatar, now_iso, user_id),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._public_user(updated)

    def change_password(self, user_id: str, old_password: str, new_password: str) -> str:
        if len(new_password or "") < 6 or len(new_password or "") > 128:
            raise AuthError("新密码长度需在 6 ~ 128 位之间", status_code=400)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AuthError("账户不存在", status_code=404)
            if not _verify_password(old_password or "", row["password_hash"]):
                raise AuthError("当前密码不正确", status_code=401)
            new_hash = _hash_password(new_password)
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (new_hash, _now_iso(), user_id),
            )
            # 修改密码后吊销全部旧会话并签发新令牌，防止被盗令牌继续生效
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            return self._create_session(conn, user_id)

    # ------------------------------------------------------------------
    # 管理员后台操作（列表、封禁/解封、删除账号）
    # ------------------------------------------------------------------
    def list_users_admin(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.*,
                       (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.expires_at > ?) AS active_sessions
                FROM users u
                ORDER BY u.created_at DESC
                """,
                (now,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            item = self._public_user(r)
            item["active_sessions"] = int(r["active_sessions"] or 0)
            result.append(item)
        return result

    def set_user_banned(self, user_id: str, banned: bool) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AuthError("目标用户不存在", status_code=404)
            conn.execute(
                "UPDATE users SET banned = ?, updated_at = ? WHERE id = ?",
                (1 if banned else 0, _now_iso(), user_id),
            )
            if banned:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._public_user(updated)

    def delete_user_admin(self, user_id: str) -> bool:
        avatar_url = ""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT id, avatar_url FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                return False
            avatar_url = str(row["avatar_url"] or "")
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM direct_messages WHERE sender_id = ? OR recipient_id = ?", (user_id, user_id))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if avatar_url.startswith("/api/auth/avatars/"):
            fname = avatar_url.rsplit("/", 1)[-1].split("?", 1)[0]
            fpath = self.avatars_dir / fname
            if fpath.is_file():
                try:
                    fpath.unlink()
                except OSError:
                    pass
        return True

    # ------------------------------------------------------------------
    # 公开创作者资料查询与站内私信（SQLite direct_messages）
    # ------------------------------------------------------------------
    @staticmethod
    def _public_profile_brief(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "display_name": row["display_name"],
            "avatar_color": row["avatar_color"] or "#8C3B2B",
            "avatar_url": row["avatar_url"] or "",
            "created_at": row["created_at"],
            "banned": bool(row["banned"]) if "banned" in row.keys() else False,
        }

    def get_public_profiles_map(self, user_ids: list[str]) -> dict[str, dict[str, Any]]:
        clean_ids = [uid for uid in dict.fromkeys(user_ids) if uid and uid.startswith("usr_")]
        if not clean_ids:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, display_name, avatar_color, avatar_url, created_at, banned FROM users WHERE id IN ({placeholders})",
                clean_ids,
            ).fetchall()
        return {r["id"]: self._public_profile_brief(r) for r in rows}

    def get_public_profile(self, user_id: str) -> dict[str, Any] | None:
        clean = (user_id or "").strip()
        if not clean:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, display_name, avatar_color, avatar_url, created_at, banned FROM users WHERE id = ?",
                (clean,),
            ).fetchone()
        return self._public_profile_brief(row) if row else None

    def send_direct_message(self, *, sender_id: str, recipient_id: str, content: str) -> dict[str, Any]:
        clean_recipient = (recipient_id or "").strip()
        text = (content or "").strip()
        if not text:
            raise AuthError("私信内容不能为空", status_code=400)
        if len(text) > 600:
            raise AuthError("单条私信不能超过 600 字", status_code=400)
        if not clean_recipient or clean_recipient == sender_id:
            raise AuthError("不能给自己发送私信", status_code=400)

        now = _now_iso()
        msg_id = f"dm_{secrets.token_hex(8)}"
        with self._lock, self._connect() as conn:
            target = conn.execute(
                "SELECT id, display_name, avatar_color, avatar_url, created_at, banned FROM users WHERE id = ?",
                (clean_recipient,),
            ).fetchone()
            if not target:
                raise AuthError("对方不是已注册创作者，暂无法发送私信", status_code=404)
            if bool(target["banned"]):
                raise AuthError("对方账号不可用，暂无法发送私信", status_code=403)
            conn.execute(
                """
                INSERT INTO direct_messages (id, sender_id, recipient_id, content, is_read, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (msg_id, sender_id, clean_recipient, text, now),
            )
            peer = self._public_profile_brief(target)
        return {
            "id": msg_id,
            "sender_id": sender_id,
            "recipient_id": clean_recipient,
            "content": text,
            "is_read": False,
            "created_at": now,
            "is_mine": True,
            "peer": peer,
        }

    def list_dm_conversations(self, user_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, sender_id, recipient_id, content, is_read, created_at
                FROM direct_messages
                WHERE sender_id = ? OR recipient_id = ?
                ORDER BY created_at DESC
                LIMIT 500
                """,
                (user_id, user_id),
            ).fetchall()

        conv_map: dict[str, dict[str, Any]] = {}
        total_unread = 0
        for r in rows:
            peer_id = r["recipient_id"] if r["sender_id"] == user_id else r["sender_id"]
            is_incoming_unread = (r["recipient_id"] == user_id) and (not bool(r["is_read"]))
            if is_incoming_unread:
                total_unread += 1
            if peer_id not in conv_map:
                conv_map[peer_id] = {
                    "peer_id": peer_id,
                    "last_message": r["content"],
                    "last_at": r["created_at"],
                    "last_from_me": r["sender_id"] == user_id,
                    "unread_count": 1 if is_incoming_unread else 0,
                }
            elif is_incoming_unread:
                conv_map[peer_id]["unread_count"] += 1

        profiles = self.get_public_profiles_map(list(conv_map.keys()))
        conversations: list[dict[str, Any]] = []
        for pid, c in conv_map.items():
            peer = profiles.get(pid)
            if not peer:
                continue
            conversations.append(
                {
                    "peer": peer,
                    "last_message": c["last_message"],
                    "last_at": c["last_at"],
                    "last_from_me": c["last_from_me"],
                    "unread_count": c["unread_count"],
                }
            )
        conversations.sort(key=lambda x: x["last_at"], reverse=True)
        return {"conversations": conversations, "total_unread": total_unread}

    def get_dm_messages(self, user_id: str, peer_id: str, limit: int = 80) -> dict[str, Any]:
        clean_peer = (peer_id or "").strip()
        if not clean_peer or clean_peer == user_id:
            raise AuthError("无效的对话对象", status_code=400)
        with self._lock, self._connect() as conn:
            peer_row = conn.execute(
                "SELECT id, display_name, avatar_color, avatar_url, created_at, banned FROM users WHERE id = ?",
                (clean_peer,),
            ).fetchone()
            if not peer_row:
                raise AuthError("目标用户不存在", status_code=404)
            # 打开对话自动将对方发来的未读私信标记为已读
            conn.execute(
                "UPDATE direct_messages SET is_read = 1 WHERE sender_id = ? AND recipient_id = ? AND is_read = 0",
                (clean_peer, user_id),
            )
            rows = conn.execute(
                """
                SELECT id, sender_id, recipient_id, content, is_read, created_at
                FROM direct_messages
                WHERE (sender_id = ? AND recipient_id = ?) OR (sender_id = ? AND recipient_id = ?)
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (user_id, clean_peer, clean_peer, user_id, max(1, min(200, limit))),
            ).fetchall()
            peer = self._public_profile_brief(peer_row)

        msgs = [
            {
                "id": r["id"],
                "sender_id": r["sender_id"],
                "recipient_id": r["recipient_id"],
                "content": r["content"],
                "is_read": bool(r["is_read"]),
                "created_at": r["created_at"],
                "is_mine": r["sender_id"] == user_id,
            }
            for r in reversed(rows)
        ]
        return {"peer": peer, "messages": msgs}

    def save_avatar_data_url(self, user_id: str, data_url: str) -> dict[str, Any]:
        raw = (data_url or "").strip()
        match = re.match(r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)$", raw)
        if not match:
            raise AuthError("请上传 PNG、JPG 或 WebP 格式的图片", status_code=400)

        ext = "jpg" if match.group(1) in {"jpeg", "jpg"} else match.group(1)
        try:
            payload = base64.b64decode(match.group(2), validate=True)
        except Exception as exc:
            raise AuthError("图片数据损坏，请重新选择", status_code=400) from exc

        if not payload or len(payload) > _MAX_AVATAR_BYTES:
            raise AuthError("头像图片不能超过 2 MB", status_code=400)

        # 魔数校验，防止伪装文件头
        if ext == "png" and not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise AuthError("PNG 图片格式无效", status_code=400)
        if ext == "jpg" and not payload.startswith(b"\xff\xd8\xff"):
            raise AuthError("JPG 图片格式无效", status_code=400)
        if ext == "webp" and not (payload[:4] == b"RIFF" and payload[8:12] == b"WEBP"):
            raise AuthError("WebP 图片格式无效", status_code=400)

        filename = f"{user_id}_{int(time.time() * 1000)}.{ext}"
        target = self.avatars_dir / filename
        target.write_bytes(payload)

        # 清理该用户此前上传的旧头像文件
        for old in self.avatars_dir.glob(f"{user_id}_*"):
            if old.name != filename:
                try:
                    old.unlink()
                except OSError:
                    pass

        return self.update_profile(user_id, avatar_url=f"/api/auth/avatars/{filename}")

    def get_avatar_path(self, filename: str) -> Path | None:
        clean = (filename or "").strip()
        if not clean or not _AVATAR_FILENAME_RE.match(clean):
            return None
        path = (self.avatars_dir / clean).resolve()
        root = self.avatars_dir.resolve()
        if root not in path.parents or not path.is_file():
            return None
        return path
