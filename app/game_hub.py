"""
Delphi 平台级小游戏全服排行榜 & WebSocket 跨设备联机房间中枢。

设计要点：
1. GameLeaderboardManager（SQLite 持久化 `workspaces/_game_hub.db`）：
   - 按 `game_id` 隔离每款市场作品/项目的全服排行榜，自动保留每位玩家的个人最佳记录；
   - 支持正序（分数越高越靠前，默认）与倒序（耗时/步数越少越靠前）；
   - 查询时可传入实时用户资料映射，自动水合最新头像与昵称。
2. GameRoomManager（异步内存 WebSocket 房间中心）：
   - 支持 4 位易读房间码（剔除 0/O/1/I）创建与加入，默认 2 人对战，最高支持 8 人同房；
   - 自动房主分配、房主掉线顺位迁移、全员离开自动回收房间；
   - 单连接滑动窗口限流（30 消息/秒）、单包 16 KB 上限与全站房间上限（200），防联机 DoS 滥用。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any

from fastapi import WebSocket

from app.config import WORKSPACES_DIR

_GAME_ID_RE = re.compile(r"^[a-zA-Z0-9:_-]{2,80}$")
_STORAGE_KEY_RE = re.compile(r"^[a-zA-Z0-9._:-]{1,64}$")
_ROOM_CODE_RE = re.compile(r"^[A-Z0-9]{4,8}$")
_ROOM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

MAX_ACTIVE_ROOMS = 200
MAX_ROOM_PLAYERS = 8
MAX_WS_PAYLOAD_BYTES = 16 * 1024
WS_RATE_LIMIT_PER_SEC = 30
MAX_STORAGE_VALUE_BYTES = 64 * 1024
MAX_STORAGE_KEYS_PER_USER_APP = 32


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sanitize_game_id(game_id: str) -> str:
    clean = (game_id or "").strip()
    if not clean or not _GAME_ID_RE.match(clean):
        raise ValueError("非法的游戏标识")
    return clean


def sanitize_room_code(room_code: str) -> str:
    clean = (room_code or "").strip().upper()
    if not clean or not _ROOM_CODE_RE.match(clean):
        raise ValueError("房间号需为 4~8 位大写字母或数字")
    return clean


def generate_room_code(length: int = 4) -> str:
    return "".join(secrets.choice(_ROOM_ALPHABET) for _ in range(max(4, min(8, length))))


class GameLeaderboardManager:
    """基于 SQLite 的按游戏隔离全服排行榜管理器（线程安全）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root_dir / "_game_hub.db"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS game_scores (
                    game_id TEXT NOT NULL,
                    player_id TEXT NOT NULL,
                    player_name TEXT NOT NULL,
                    avatar_color TEXT NOT NULL DEFAULT '#8C3B2B',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    score REAL NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (game_id, player_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_game_scores_rank ON game_scores (game_id, score DESC, updated_at ASC)"
            )
            conn.commit()

    def submit_score(
        self,
        *,
        game_id: str,
        player_id: str,
        player_name: str,
        score: float | int,
        avatar_color: str = "#8C3B2B",
        avatar_url: str = "",
        lower_is_better: bool = False,
        unit: str = "",
        meta: dict[str, Any] | None = None,
        profiles_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_gid = sanitize_game_id(game_id)
        clean_pid = (player_id or "").strip()[:64]
        if not clean_pid:
            raise ValueError("缺少玩家标识")
        try:
            num_score = float(score)
        except (TypeError, ValueError) as exc:
            raise ValueError("分数必须为有效数字") from exc
        if not math.isfinite(num_score) or num_score < -1e9 or num_score > 1e9:
            raise ValueError("分数超出合理范围")
        # 若本身是整数值则存整洁整数形式
        if num_score.is_integer():
            num_score = float(int(num_score))

        clean_name = (player_name or "旅人").strip()[:32] or "旅人"
        clean_color = (avatar_color or "#8C3B2B").strip()[:24] or "#8C3B2B"
        clean_avatar = (avatar_url or "").strip()[:260]
        meta_obj: dict[str, Any] = dict(meta) if isinstance(meta, dict) else {}
        clean_unit = (unit or str(meta_obj.get("unit") or "")).strip()[:8]
        if clean_unit:
            meta_obj["unit"] = clean_unit
        if lower_is_better:
            meta_obj["lower_is_better"] = True
        meta_str = json.dumps(meta_obj, ensure_ascii=False)[:400]
        now = _now_iso()
        is_new_best = False

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT score FROM game_scores WHERE game_id = ? AND player_id = ?",
                (clean_gid, clean_pid),
            ).fetchone()
            if row is None:
                is_new_best = True
                conn.execute(
                    """
                    INSERT INTO game_scores (game_id, player_id, player_name, avatar_color, avatar_url, score, meta_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (clean_gid, clean_pid, clean_name, clean_color, clean_avatar, num_score, meta_str, now),
                )
            else:
                old_score = float(row["score"])
                improved = (num_score < old_score) if lower_is_better else (num_score > old_score)
                if improved:
                    is_new_best = True
                    conn.execute(
                        """
                        UPDATE game_scores
                        SET player_name = ?, avatar_color = ?, avatar_url = ?, score = ?, meta_json = ?, updated_at = ?
                        WHERE game_id = ? AND player_id = ?
                        """,
                        (clean_name, clean_color, clean_avatar, num_score, meta_str, now, clean_gid, clean_pid),
                    )
                else:
                    # 同步更新最新昵称/头像（不覆盖历史最佳成绩）
                    conn.execute(
                        """
                        UPDATE game_scores
                        SET player_name = ?, avatar_color = ?, avatar_url = ?
                        WHERE game_id = ? AND player_id = ?
                        """,
                        (clean_name, clean_color, clean_avatar, clean_gid, clean_pid),
                    )
            conn.commit()

        board = self.get_leaderboard(
            game_id=clean_gid,
            player_id=clean_pid,
            limit=20,
            lower_is_better=lower_is_better,
            profiles_map=profiles_map,
        )
        board["ok"] = True
        board["is_new_best"] = is_new_best
        board["submitted_score"] = int(num_score) if num_score.is_integer() else round(num_score, 2)
        return board

    def get_leaderboard(
        self,
        *,
        game_id: str,
        player_id: str = "",
        limit: int = 20,
        lower_is_better: bool = False,
        profiles_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_gid = sanitize_game_id(game_id)
        lim = max(1, min(50, int(limit or 20)))
        order_sql = "score ASC, updated_at ASC" if lower_is_better else "score DESC, updated_at ASC"

        with self._lock, self._connect() as conn:
            # 若未显式传 lower_is_better，自动读取该游戏已有记录中的排序偏好
            if not lower_is_better:
                sample = conn.execute(
                    "SELECT meta_json FROM game_scores WHERE game_id = ? ORDER BY updated_at DESC LIMIT 1",
                    (clean_gid,),
                ).fetchone()
                if sample:
                    try:
                        sm = json.loads(sample["meta_json"] or "{}")
                        if isinstance(sm, dict) and sm.get("lower_is_better"):
                            lower_is_better = True
                            order_sql = "score ASC, updated_at ASC"
                    except Exception:
                        pass

            rows = conn.execute(
                f"""
                SELECT player_id, player_name, avatar_color, avatar_url, score, meta_json, updated_at
                FROM game_scores
                WHERE game_id = ?
                ORDER BY {order_sql}
                LIMIT ?
                """,
                (clean_gid, lim),
            ).fetchall()
            total_players = int(
                conn.execute("SELECT COUNT(*) FROM game_scores WHERE game_id = ?", (clean_gid,)).fetchone()[0]
            )
            my_best: int | float | None = None
            my_rank: int | None = None
            if player_id:
                mine = conn.execute(
                    "SELECT score, updated_at FROM game_scores WHERE game_id = ? AND player_id = ?",
                    (clean_gid, player_id),
                ).fetchone()
                if mine is not None:
                    sc_val = float(mine["score"])
                    my_best = int(sc_val) if sc_val.is_integer() else round(sc_val, 2)
                    cmp_op = "<" if lower_is_better else ">"
                    ahead = int(
                        conn.execute(
                            f"""
                            SELECT COUNT(*) FROM game_scores
                            WHERE game_id = ? AND (score {cmp_op} ? OR (score = ? AND updated_at < ?))
                            """,
                            (clean_gid, sc_val, sc_val, mine["updated_at"]),
                        ).fetchone()[0]
                    )
                    my_rank = ahead + 1

        prof_map = profiles_map or {}
        entries: list[dict[str, Any]] = []
        board_unit = ""
        for idx, r in enumerate(rows, start=1):
            pid = str(r["player_id"])
            live = prof_map.get(pid) or {}
            sc_val = float(r["score"])
            entry_unit = ""
            try:
                m_obj = json.loads(r["meta_json"] or "{}")
                if isinstance(m_obj, dict):
                    entry_unit = str(m_obj.get("unit") or "").strip()[:8]
            except Exception:
                entry_unit = ""
            if entry_unit and not board_unit:
                board_unit = entry_unit
            entries.append(
                {
                    "rank": idx,
                    "player_id": pid,
                    "player_name": live.get("display_name") or str(r["player_name"] or "旅人"),
                    "avatar_color": live.get("avatar_color") or str(r["avatar_color"] or "#8C3B2B"),
                    "avatar_url": live.get("avatar_url") if live else str(r["avatar_url"] or ""),
                    "score": int(sc_val) if sc_val.is_integer() else round(sc_val, 2),
                    "unit": entry_unit,
                    "updated_at": str(r["updated_at"] or ""),
                    "is_me": bool(player_id and pid == player_id),
                }
            )
        return {
            "game_id": clean_gid,
            "total_players": total_players,
            "my_best": my_best,
            "my_rank": my_rank,
            "unit": board_unit,
            "lower_is_better": lower_is_better,
            "entries": entries,
        }


class AppCloudStorageManager:
    """
    面向轻量软件（记账本/待办/习惯/笔记）与养成闯关游戏的云端防丢 KV 存储（SQLite 持久化）。
    严格按 (app_id, user_id) 双重隔离，限制单条 <= 64KB、每用户每应用 <= 32 键。
    """

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root_dir / "_game_hub.db"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_storage (
                    app_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    storage_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (app_id, user_id, storage_key)
                )
                """
            )
            conn.commit()

    @staticmethod
    def _validate_key(key: str) -> str:
        clean = (key or "").strip()
        if not clean or not _STORAGE_KEY_RE.match(clean):
            raise ValueError("存储键名仅允许 1~64 位字母、数字、点、下划线、冒号或短横线")
        return clean

    def get_value(self, app_id: str, user_id: str, key: str) -> dict[str, Any]:
        clean_aid = sanitize_game_id(app_id)
        clean_uid = (user_id or "").strip()[:64]
        clean_key = self._validate_key(key)
        if not clean_uid:
            raise ValueError("缺少用户标识")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value_json, updated_at FROM app_storage WHERE app_id = ? AND user_id = ? AND storage_key = ?",
                (clean_aid, clean_uid, clean_key),
            ).fetchone()
        if not row:
            return {"exists": False, "key": clean_key, "value": None, "updated_at": None}
        try:
            val = json.loads(row["value_json"])
        except Exception:
            val = row["value_json"]
        return {"exists": True, "key": clean_key, "value": val, "updated_at": str(row["updated_at"])}

    def set_value(self, app_id: str, user_id: str, key: str, value: Any) -> dict[str, Any]:
        clean_aid = sanitize_game_id(app_id)
        clean_uid = (user_id or "").strip()[:64]
        clean_key = self._validate_key(key)
        if not clean_uid:
            raise ValueError("缺少用户标识")
        serialized = json.dumps(value, ensure_ascii=False)
        if len(serialized.encode("utf-8")) > MAX_STORAGE_VALUE_BYTES:
            raise ValueError("单条云端存档不能超过 64 KB")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM app_storage WHERE app_id = ? AND user_id = ? AND storage_key = ?",
                (clean_aid, clean_uid, clean_key),
            ).fetchone()
            if not exists:
                cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM app_storage WHERE app_id = ? AND user_id = ?",
                        (clean_aid, clean_uid),
                    ).fetchone()[0]
                )
                if cnt >= MAX_STORAGE_KEYS_PER_USER_APP:
                    raise ValueError(f"单个应用最多保存 {MAX_STORAGE_KEYS_PER_USER_APP} 个云端存档键")
            conn.execute(
                """
                INSERT INTO app_storage (app_id, user_id, storage_key, value_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(app_id, user_id, storage_key)
                DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (clean_aid, clean_uid, clean_key, serialized, now),
            )
            conn.commit()
        return {"ok": True, "key": clean_key, "updated_at": now}

    def delete_value(self, app_id: str, user_id: str, key: str) -> dict[str, Any]:
        clean_aid = sanitize_game_id(app_id)
        clean_uid = (user_id or "").strip()[:64]
        clean_key = self._validate_key(key)
        if not clean_uid:
            raise ValueError("缺少用户标识")
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM app_storage WHERE app_id = ? AND user_id = ? AND storage_key = ?",
                (clean_aid, clean_uid, clean_key),
            )
            conn.commit()
        return {"ok": True, "key": clean_key}


@dataclass
class _RoomPeer:
    player_id: str
    player_name: str
    player_index: int
    websocket: WebSocket
    is_host: bool = False
    msg_timestamps: deque[float] = field(default_factory=deque)

    def public_info(self) -> dict[str, Any]:
        return {
            "player_id": self.player_id,
            "player_name": self.player_name,
            "player_index": self.player_index,
            "is_host": self.is_host,
        }


@dataclass
class _GameRoom:
    game_id: str
    room_code: str
    max_players: int = 2
    creator_ip: str = ""
    created_at: float = field(default_factory=time.monotonic)
    peers: dict[str, _RoomPeer] = field(default_factory=dict)

    def roster(self) -> list[dict[str, Any]]:
        return [p.public_info() for p in sorted(self.peers.values(), key=lambda x: x.player_index)]


MAX_ROOMS_PER_IP = 6


class GameRoomManager:
    """异步内存 WebSocket 联机对战房间中心（支持 2~8 人实时低延迟转发）。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._rooms: dict[tuple[str, str], _GameRoom] = {}

    async def join_room(
        self,
        *,
        game_id: str,
        room_code: str,
        player_id: str,
        player_name: str,
        websocket: WebSocket,
        max_players: int = 2,
        client_ip: str = "",
    ) -> tuple[_GameRoom, _RoomPeer]:
        clean_gid = sanitize_game_id(game_id)
        clean_code = sanitize_room_code(room_code)
        cap = max(2, min(MAX_ROOM_PLAYERS, int(max_players or 2)))
        clean_pid = (player_id or f"p_{secrets.token_hex(4)}").strip()[:48]
        clean_name = (player_name or "旅人").strip()[:24] or "旅人"
        clean_ip = (client_ip or "").strip()[:64]

        async with self._lock:
            key = (clean_gid, clean_code)
            room = self._rooms.get(key)
            if room is None:
                now_m = time.monotonic()
                if len(self._rooms) >= MAX_ACTIVE_ROOMS:
                    # 回收最老的空房或超过 2 小时的僵尸房
                    stale = [k for k, r in self._rooms.items() if not r.peers or (now_m - r.created_at) > 7200]
                    for k in stale:
                        self._rooms.pop(k, None)
                    if len(self._rooms) >= MAX_ACTIVE_ROOMS:
                        raise RuntimeError("当前活跃联机房间已达上限，请稍后再试")
                if clean_ip and clean_ip != "unknown":
                    ip_rooms = sum(1 for r in self._rooms.values() if r.creator_ip == clean_ip and r.peers)
                    if ip_rooms >= MAX_ROOMS_PER_IP:
                        raise RuntimeError(f"当前网络同时开启的联机房间过多（上限 {MAX_ROOMS_PER_IP} 个），请关闭旧房间后再试")
                room = _GameRoom(game_id=clean_gid, room_code=clean_code, max_players=cap, creator_ip=clean_ip)
                self._rooms[key] = room

            # 同 player_id 重连：替换旧连接
            if clean_pid in room.peers:
                old = room.peers[clean_pid]
                peer = _RoomPeer(
                    player_id=clean_pid,
                    player_name=clean_name,
                    player_index=old.player_index,
                    websocket=websocket,
                    is_host=old.is_host,
                )
                room.peers[clean_pid] = peer
            else:
                if len(room.peers) >= room.max_players:
                    raise ValueError(f"房间 {clean_code} 已满（上限 {room.max_players} 人）")
                used_idx = {p.player_index for p in room.peers.values()}
                next_idx = next(i for i in range(room.max_players + 2) if i not in used_idx)
                is_host = len(room.peers) == 0
                peer = _RoomPeer(
                    player_id=clean_pid,
                    player_name=clean_name,
                    player_index=next_idx,
                    websocket=websocket,
                    is_host=is_host,
                )
                room.peers[clean_pid] = peer
            return room, peer

    async def leave_room(self, game_id: str, room_code: str, player_id: str) -> tuple[list[WebSocket], dict[str, Any] | None]:
        key = (game_id, room_code)
        async with self._lock:
            room = self._rooms.get(key)
            if not room or player_id not in room.peers:
                return [], None
            leaving = room.peers.pop(player_id)
            if not room.peers:
                self._rooms.pop(key, None)
                return [], None
            new_host_id = ""
            if leaving.is_host:
                next_host = min(room.peers.values(), key=lambda p: p.player_index)
                next_host.is_host = True
                new_host_id = next_host.player_id
            else:
                host = next((p for p in room.peers.values() if p.is_host), None)
                new_host_id = host.player_id if host else ""
            targets = [p.websocket for p in room.peers.values()]
            payload = {
                "type": "player_left",
                "room_code": room.room_code,
                "player_id": player_id,
                "new_host_id": new_host_id,
                "players": room.roster(),
            }
            return targets, payload

    async def get_broadcast_targets(
        self,
        game_id: str,
        room_code: str,
        *,
        exclude_player_id: str = "",
        only_player_id: str = "",
    ) -> list[WebSocket]:
        key = (game_id, room_code)
        async with self._lock:
            room = self._rooms.get(key)
            if not room:
                return []
            if only_player_id:
                p = room.peers.get(only_player_id)
                return [p.websocket] if p else []
            return [p.websocket for pid, p in room.peers.items() if pid != exclude_player_id]

    @staticmethod
    def check_peer_rate_limit(peer: _RoomPeer) -> bool:
        now = time.monotonic()
        dq = peer.msg_timestamps
        while dq and now - dq[0] > 1.0:
            dq.popleft()
        if len(dq) >= WS_RATE_LIMIT_PER_SEC:
            return False
        dq.append(now)
        return True

    def get_game_stats(self, game_id: str) -> dict[str, int]:
        clean = (game_id or "").strip()
        rooms = [r for (gid, _), r in self._rooms.items() if gid == clean and r.peers]
        return {
            "active_rooms": len(rooms),
            "online_players": sum(len(r.peers) for r in rooms),
        }
