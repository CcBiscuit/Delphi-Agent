from __future__ import annotations

from datetime import datetime, timezone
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

    def clear(self) -> None:
        with self._lock:
            self._save({"records": []})
