from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from app.config import WORKSPACES_DIR

_SEED_SCORES: list[dict[str, Any]] = [
    {"player_id": "seed-daedalus", "player_name": "代达罗斯", "avatar_color": "#9A7634", "score": 28, "is_seed": True},
    {"player_id": "seed-ariadne", "player_name": "阿里阿德涅", "avatar_color": "#8C3B2B", "score": 21, "is_seed": True},
    {"player_id": "seed-theseus", "player_name": "忒修斯", "avatar_color": "#2E4A62", "score": 15, "is_seed": True},
    {"player_id": "seed-hermes", "player_name": "赫尔墨斯", "avatar_color": "#426348", "score": 10, "is_seed": True},
    {"player_id": "seed-orpheus", "player_name": "俄耳甫斯", "avatar_color": "#5E476B", "score": 6, "is_seed": True},
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class IcarusLeaderboardManager:
    """伊卡洛斯逃离米诺陶迷宫小游戏排行榜（线程安全原子落盘，支持每玩家最高分刷新）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.file_path = self.root_dir / "_icarus_leaderboard.json"
        self._lock = threading.Lock()
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        if self.file_path.is_file():
            return
        now = _now_iso()
        entries = [{**row, "updated_at": now} for row in _SEED_SCORES]
        self._save({"entries": entries})

    def _load(self) -> dict[str, Any]:
        self._ensure_seeded()
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
        now = _now_iso()
        return {"entries": [{**row, "updated_at": now} for row in _SEED_SCORES]}

    def _save(self, data: dict[str, Any]) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = self.file_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.file_path)

    @staticmethod
    def _sort_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            entries,
            key=lambda e: (-int(e.get("score", 0)), str(e.get("updated_at", ""))),
        )

    def get_leaderboard(self, player_id: str = "", limit: int = 12) -> dict[str, Any]:
        with self._lock:
            entries = self._sort_entries(self._load().get("entries", []))

        clean_pid = (player_id or "").strip()
        ranked: list[dict[str, Any]] = []
        my_best = 0
        my_rank: int | None = None
        for idx, e in enumerate(entries, start=1):
            is_me = bool(clean_pid and e.get("player_id") == clean_pid)
            if is_me:
                my_best = int(e.get("score", 0))
                my_rank = idx
            if idx <= limit:
                ranked.append(
                    {
                        "rank": idx,
                        "player_name": str(e.get("player_name") or "迷宫旅人")[:24],
                        "avatar_color": str(e.get("avatar_color") or "#8C3B2B"),
                        "score": int(e.get("score", 0)),
                        "is_me": is_me,
                        "is_seed": bool(e.get("is_seed", False)),
                        "updated_at": str(e.get("updated_at") or ""),
                    }
                )
        return {
            "entries": ranked,
            "my_best": my_best,
            "my_rank": my_rank,
            "total_players": len(entries),
        }

    def submit_score(
        self,
        *,
        player_id: str,
        player_name: str,
        avatar_color: str,
        score: int,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        clean_pid = (player_id or "").strip()[:64]
        clean_score = max(0, min(999, int(score)))
        # 轻量反作弊合理性校验：每得 1 分至少需要合理飞行时间（含金羽奖励上限）
        if clean_score > 12 and duration_ms > 0 and duration_ms < clean_score * 250:
            raise ValueError("成绩数据异常，未予计入排行榜")

        clean_name = (player_name or "迷宫旅人").strip()[:24] or "迷宫旅人"
        clean_color = (avatar_color or "#8C3B2B").strip()[:24]
        is_new_record = False

        if clean_pid and clean_score > 0:
            with self._lock:
                data = self._load()
                entries: list[dict[str, Any]] = data.get("entries", [])
                existing = next((e for e in entries if e.get("player_id") == clean_pid), None)
                now = _now_iso()
                if existing is None:
                    entries.append(
                        {
                            "player_id": clean_pid,
                            "player_name": clean_name,
                            "avatar_color": clean_color,
                            "score": clean_score,
                            "is_seed": False,
                            "updated_at": now,
                        }
                    )
                    is_new_record = True
                else:
                    existing["player_name"] = clean_name
                    existing["avatar_color"] = clean_color
                    if clean_score > int(existing.get("score", 0)):
                        existing["score"] = clean_score
                        existing["updated_at"] = now
                        is_new_record = True
                # 保留最高 100 名，避免文件无限增长
                data["entries"] = self._sort_entries(entries)[:100]
                self._save(data)

        board = self.get_leaderboard(player_id=clean_pid)
        board["is_new_record"] = is_new_record
        board["submitted_score"] = clean_score
        return board
