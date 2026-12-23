from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from app.config import WORKSPACES_DIR


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class UsageTracker:
    """记录每次大模型调用的真实/估算 Token 用量与调用历史（落盘 workspaces/_usage.json）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.file_path = self.root_dir / "_usage.json"
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        if not self.file_path.is_file():
            return {"records": []}
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
        return {"records": []}

    def _save(self, data: dict[str, Any]) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = self.file_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.file_path)

    def record(
        self,
        *,
        project_id: str,
        model: str,
        action: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
        estimated: bool = False,
    ) -> None:
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        t_tok = max(p_tok + c_tok, int(total_tokens or 0))
        with self._lock:
            data = self._load()
            records: list[dict[str, Any]] = data.get("records", [])
            records.append(
                {
                    "timestamp": _now_iso(),
                    "project_id": project_id,
                    "model": model or "unknown",
                    "action": action,
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "total_tokens": t_tok,
                    "estimated": estimated,
                }
            )
            # 保留最近 300 条明细避免文件无限膨胀
            data["records"] = records[-300:]
            self._save(data)

    def get_summary(self) -> dict[str, Any]:
        records: list[dict[str, Any]] = self._load().get("records", [])
        total_calls = len(records)
        total_prompt = sum(int(r.get("prompt_tokens", 0)) for r in records)
        total_completion = sum(int(r.get("completion_tokens", 0)) for r in records)
        total_tokens = sum(int(r.get("total_tokens", 0)) for r in records)

        by_model: dict[str, dict[str, int]] = {}
        for r in records:
            m = str(r.get("model") or "unknown")
            bucket = by_model.setdefault(m, {"calls": 0, "tokens": 0})
            bucket["calls"] += 1
            bucket["tokens"] += int(r.get("total_tokens", 0))

        model_breakdown = [
            {"model": m, "calls": stats["calls"], "tokens": stats["tokens"]}
            for m, stats in sorted(by_model.items(), key=lambda kv: kv[1]["tokens"], reverse=True)
        ]

        return {
            "total_calls": total_calls,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_tokens": total_tokens,
            "by_model": model_breakdown,
            "recent": list(reversed(records[-20:])),
        }

    def get_daily_trend(self, days: int = 14) -> list[dict[str, Any]]:
        """按日期聚合最近 N 天的调用次数与 Token 消耗，供管理后台趋势图使用。"""
        records: list[dict[str, Any]] = self._load().get("records", [])
        today_dt = datetime.now(timezone(timedelta(hours=8))).date()
        buckets: dict[str, dict[str, int]] = {}
        for offset in range(days - 1, -1, -1):
            d_str = (today_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
            buckets[d_str] = {"calls": 0, "tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
        for r in records:
            ts = str(r.get("timestamp") or "")
            d_str = ts[:10]
            if d_str in buckets:
                b = buckets[d_str]
                b["calls"] += 1
                b["tokens"] += int(r.get("total_tokens", 0) or 0)
                b["prompt_tokens"] += int(r.get("prompt_tokens", 0) or 0)
                b["completion_tokens"] += int(r.get("completion_tokens", 0) or 0)
        return [{"date": d, **vals} for d, vals in buckets.items()]

    def clear(self) -> None:
        with self._lock:
            self._save({"records": []})


def _today_cn() -> str:
    """以东八区自然日作为每日免费体验配额重置周期。"""
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


class DailyFreeQuotaManager:
    """公网免费体验每日配额管理器（持久化至 workspaces/_free_quota.json，线程安全原子写入）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.file_path = self.root_dir / "_free_quota.json"
        self._lock = threading.Lock()

    def _load(self, today: str) -> dict[str, Any]:
        if self.file_path.is_file():
            try:
                data = json.loads(self.file_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("date") == today:
                    users = data.get("users")
                    ip_users = data.get("ip_users")
                    return {
                        "date": today,
                        "global_used": max(0, int(data.get("global_used", 0) or 0)),
                        "global_tokens": max(0, int(data.get("global_tokens", 0) or 0)),
                        "users": users if isinstance(users, dict) else {},
                        "ip_users": ip_users if isinstance(ip_users, dict) else {},
                    }
            except (json.JSONDecodeError, OSError, ValueError):
                pass
        return {"date": today, "global_used": 0, "global_tokens": 0, "users": {}, "ip_users": {}}

    def _save(self, data: dict[str, Any]) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = self.file_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.file_path)

    def _build_status(
        self,
        data: dict[str, Any],
        identity_keys: list[str],
        *,
        user_limit: int,
        global_limit: int,
        global_token_limit: int = 0,
    ) -> dict[str, Any]:
        users: dict[str, int] = data.get("users", {})
        user_used = max((int(users.get(k, 0) or 0) for k in identity_keys if k), default=0)
        global_used = int(data.get("global_used", 0) or 0)
        global_tokens = int(data.get("global_tokens", 0) or 0)
        enabled = user_limit > 0 or global_limit > 0 or global_token_limit > 0
        user_remaining = max(0, user_limit - user_used) if user_limit > 0 else None
        global_remaining = max(0, global_limit - global_used) if global_limit > 0 else None
        token_remaining = max(0, global_token_limit - global_tokens) if global_token_limit > 0 else None
        return {
            "enabled": enabled,
            "date": data.get("date", _today_cn()),
            "user_limit": user_limit,
            "user_used": user_used,
            "user_remaining": user_remaining,
            "global_limit": global_limit,
            "global_used": global_used,
            "global_remaining": global_remaining,
            "global_token_limit": global_token_limit,
            "global_tokens": global_tokens,
            "global_tokens_remaining": token_remaining,
        }

    def get_status(
        self,
        identity_keys: list[str],
        *,
        user_limit: int,
        global_limit: int,
        global_token_limit: int = 0,
    ) -> dict[str, Any]:
        today = _today_cn()
        with self._lock:
            data = self._load(today)
            return self._build_status(
                data,
                identity_keys,
                user_limit=user_limit,
                global_limit=global_limit,
                global_token_limit=global_token_limit,
            )

    def can_use(
        self,
        identity_keys: list[str],
        *,
        user_limit: int,
        global_limit: int,
        global_token_limit: int = 0,
    ) -> bool:
        if user_limit <= 0 and global_limit <= 0 and global_token_limit <= 0:
            return True
        st = self.get_status(
            identity_keys,
            user_limit=user_limit,
            global_limit=global_limit,
            global_token_limit=global_token_limit,
        )
        if global_limit > 0 and st["global_used"] >= global_limit:
            return False
        if global_token_limit > 0 and st["global_tokens"] >= global_token_limit:
            return False
        if user_limit > 0 and st["user_used"] >= user_limit:
            return False
        return True

    def add_free_tokens(self, tokens: int) -> None:
        inc = max(0, int(tokens or 0))
        if inc <= 0:
            return
        today = _today_cn()
        with self._lock:
            data = self._load(today)
            data["global_tokens"] = int(data.get("global_tokens", 0) or 0) + inc
            self._save(data)

    def check_and_consume(
        self,
        identity_keys: list[str],
        *,
        user_limit: int,
        global_limit: int,
        global_token_limit: int = 0,
    ) -> tuple[bool, str, dict[str, Any]]:
        today = _today_cn()
        clean_keys = [k for k in dict.fromkeys(identity_keys) if k]
        with self._lock:
            data = self._load(today)
            if user_limit <= 0 and global_limit <= 0 and global_token_limit <= 0:
                return True, "", self._build_status(
                    data,
                    clean_keys,
                    user_limit=user_limit,
                    global_limit=global_limit,
                    global_token_limit=global_token_limit,
                )

            users: dict[str, int] = data.setdefault("users", {})
            global_used = int(data.get("global_used", 0) or 0)
            global_tokens = int(data.get("global_tokens", 0) or 0)
            user_used = max((int(users.get(k, 0) or 0) for k in clean_keys), default=0)

            if global_limit > 0 and global_used >= global_limit:
                msg = "今日全站免费体验额度已用完，请点击左下角设置图标，在「模型配置」中填入你自己的 API Key 继续无限创作。"
                return False, msg, self._build_status(
                    data, clean_keys, user_limit=user_limit, global_limit=global_limit, global_token_limit=global_token_limit
                )

            if global_token_limit > 0 and global_tokens >= global_token_limit:
                msg = "今日全站免费体验 Token 池已达保护上限，请点击左下角设置图标，在「模型配置」中填入你自己的 API Key 继续无限创作。"
                return False, msg, self._build_status(
                    data, clean_keys, user_limit=user_limit, global_limit=global_limit, global_token_limit=global_token_limit
                )

            if user_limit > 0 and user_used >= user_limit:
                msg = f"你今日的 {user_limit} 次免费体验额度已用完，请点击左下角设置图标，在「模型配置」中填入你自己的 API Key 继续无限创作。"
                return False, msg, self._build_status(
                    data, clean_keys, user_limit=user_limit, global_limit=global_limit, global_token_limit=global_token_limit
                )

            data["global_used"] = global_used + 1
            for k in clean_keys:
                users[k] = int(users.get(k, 0) or 0) + 1
            # 记录 IP 与登录用户 ID 的关联，便于管理后台看清每条 IP 对应哪位用户
            ip_k = next((k for k in clean_keys if k.startswith("ip:")), "")
            usr_k = next((k for k in clean_keys if k.startswith("usr:")), "")
            if ip_k and usr_k:
                ip_users = data.setdefault("ip_users", {})
                ip_users[ip_k] = usr_k[4:]
            self._save(data)
            return True, "", self._build_status(
                data, clean_keys, user_limit=user_limit, global_limit=global_limit, global_token_limit=global_token_limit
            )

    def get_admin_snapshot(self, *, user_limit: int, global_limit: int) -> dict[str, Any]:
        today = _today_cn()
        with self._lock:
            data = self._load(today)
            users: dict[str, int] = data.get("users", {})
            ip_users: dict[str, str] = data.get("ip_users", {})
            entries = [
                {
                    "key": k,
                    "count": int(v or 0),
                    "linked_user_id": k[4:] if k.startswith("usr:") else ip_users.get(k, ""),
                }
                for k, v in sorted(users.items(), key=lambda kv: int(kv[1] or 0), reverse=True)
            ]
            global_used = int(data.get("global_used", 0) or 0)
            return {
                "date": data.get("date", today),
                "enabled": user_limit > 0 or global_limit > 0,
                "user_limit": user_limit,
                "global_limit": global_limit,
                "global_used": global_used,
                "global_remaining": max(0, global_limit - global_used) if global_limit > 0 else None,
                "entries": entries[:40],
            }

    def reset_key(self, key: str) -> None:
        clean_key = (key or "").strip()
        if not clean_key:
            return
        today = _today_cn()
        with self._lock:
            data = self._load(today)
            users: dict[str, int] = data.get("users", {})
            if clean_key in users:
                users.pop(clean_key, None)
                self._save(data)

    def reset(self) -> None:
        with self._lock:
            self._save({"date": _today_cn(), "global_used": 0, "users": {}, "ip_users": {}})
