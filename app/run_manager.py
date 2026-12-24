"""后台异步 Agent 任务管理器 + SSE 断线重连（Last-Event-ID 回放 + 心跳保活）。

将 Agent 执行生命周期与前端 HTTP SSE 连接彻底解耦：
- 用户发消息后，Agent 在后台独立 `asyncio.Task` 中持续运行至完成并落盘；
- 前端锁屏、切后台、切换项目或代理断流时，只断开当前订阅协程，不中断后端生成；
- 前端重连或切回项目时，凭 `run_id` + `Last-Event-ID`（或 `?after=N`）无损回放断点之后的全部 SSE 事件。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any, AsyncGenerator, Callable
import uuid

logger = logging.getLogger("delphi.run_manager")


def pack_sse_event(payload: dict[str, Any], event_id: int | None = None) -> str:
    data_line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    if event_id is not None and event_id > 0:
        return f"id: {event_id}\n{data_line}"
    return data_line


@dataclass
class BackgroundRun:
    run_id: str
    project_id: str
    owner_id: str
    kind: str
    status: str = "running"  # running | done | error
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    last_event_id: int = 0
    task: asyncio.Task[Any] | None = None
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)

    def to_summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "kind": self.kind,
            "status": self.status,
            "last_event_id": self.last_event_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class BackgroundRunManager:
    """进程内后台任务注册表、并发限流排队闸门与多订阅者 SSE 回放总线。"""

    def __init__(
        self,
        ttl_seconds: float = 1800.0,
        max_completed: int = 200,
        max_concurrent_runs: int = 6,
    ) -> None:
        self._runs: dict[str, BackgroundRun] = {}
        self._latest_by_project: dict[str, str] = {}
        self._ttl_seconds = ttl_seconds
        self._max_completed = max_completed
        self._max_concurrent_runs = max(0, int(max_concurrent_runs or 0))
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._active_count: int = 0
        self._queued_count: int = 0

    def _get_semaphore(self) -> asyncio.Semaphore | None:
        if self._max_concurrent_runs <= 0:
            return None
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self._max_concurrent_runs)
            self._sem_loop = loop
        return self._sem

    def get_stats(self) -> dict[str, int]:
        return {
            "active_runs": self._active_count,
            "queued_runs": self._queued_count,
            "max_concurrent_runs": self._max_concurrent_runs,
        }

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [
            rid
            for rid, run in self._runs.items()
            if run.status != "running" and (now - run.updated_at) > self._ttl_seconds
        ]
        for rid in expired:
            run = self._runs.pop(rid, None)
            if run and self._latest_by_project.get(run.project_id) == rid:
                self._latest_by_project.pop(run.project_id, None)

        completed = [r for r in self._runs.values() if r.status != "running"]
        if len(completed) > self._max_completed:
            completed.sort(key=lambda r: r.updated_at)
            for run in completed[: len(completed) - self._max_completed]:
                self._runs.pop(run.run_id, None)
                if self._latest_by_project.get(run.project_id) == run.run_id:
                    self._latest_by_project.pop(run.project_id, None)

    async def _push_event(self, run: BackgroundRun, evt: dict[str, Any]) -> int:
        async with run.cond:
            run.last_event_id += 1
            eid = run.last_event_id
            run.events.append((eid, evt))
            run.updated_at = time.time()
            run.cond.notify_all()
            return eid

    def start_run(
        self,
        *,
        project_id: str,
        owner_id: str,
        kind: str,
        raw_gen: AsyncGenerator[dict[str, Any], None],
        on_finish: Callable[[], None] | None = None,
    ) -> BackgroundRun:
        self._prune_expired()
        run_id = uuid.uuid4().hex[:16]
        run = BackgroundRun(
            run_id=run_id,
            project_id=project_id,
            owner_id=owner_id,
            kind=kind,
        )
        # 事件 #1 立即写入，确保首个订阅者立刻拿到 run_id 以支持断线重连
        run.last_event_id = 1
        run.events.append((1, {"type": "run_started", "run_id": run_id, "project_id": project_id, "kind": kind}))
        self._runs[run_id] = run
        self._latest_by_project[project_id] = run_id

        async def _runner() -> None:
            saw_error = False
            sem = self._get_semaphore()
            acquired = False
            try:
                if sem is not None:
                    if sem.locked():
                        self._queued_count += 1
                        ahead = self._queued_count
                        await self._push_event(
                            run,
                            {
                                "type": "status",
                                "message": f"圣殿访客较多，你的祈愿正在排队候席（前方约 {ahead} 位）…",
                            },
                        )
                        try:
                            await sem.acquire()
                            acquired = True
                        finally:
                            self._queued_count = max(0, self._queued_count - 1)
                        await self._push_event(
                            run,
                            {"type": "status", "message": "已轮到你的祈愿，Pythia 正在回应…"},
                        )
                    else:
                        await sem.acquire()
                        acquired = True
                self._active_count += 1
                async for evt in raw_gen:
                    if evt.get("type") == "error":
                        saw_error = True
                    await self._push_event(run, evt)
                async with run.cond:
                    run.status = "error" if saw_error else "done"
                    run.updated_at = time.time()
                    run.cond.notify_all()
            except Exception as exc:
                logger.exception("background_run_failed run_id=%s project=%s", run_id, project_id)
                await self._push_event(run, {"type": "error", "code": "run_error", "message": f"后台任务异常：{exc}"})
                async with run.cond:
                    run.status = "error"
                    run.updated_at = time.time()
                    run.cond.notify_all()
            finally:
                if acquired and sem is not None:
                    self._active_count = max(0, self._active_count - 1)
                    sem.release()
                elif sem is None:
                    self._active_count = max(0, self._active_count - 1)
                if on_finish is not None:
                    try:
                        on_finish()
                    except Exception:
                        logger.exception("background_run_on_finish_failed run_id=%s", run_id)

        run.task = asyncio.create_task(_runner())
        return run

    def get_run(self, run_id: str) -> BackgroundRun | None:
        return self._runs.get((run_id or "").strip())

    def get_active_run_for_project(self, project_id: str) -> BackgroundRun | None:
        rid = self._latest_by_project.get(project_id)
        if not rid:
            return None
        run = self._runs.get(rid)
        if run and run.status == "running":
            return run
        return None

    async def subscribe(
        self,
        run_id: str,
        *,
        after_id: int = 0,
        heartbeat_interval: float = 15.0,
    ) -> AsyncGenerator[str, None]:
        """订阅指定后台任务的事件流，支持断点续传（after_id）与定时 SSE 心跳保活。"""
        run = self._runs.get(run_id)
        if run is None:
            return

        cursor = max(0, int(after_id or 0))
        while True:
            batch: list[tuple[int, dict[str, Any]]] = []
            is_finished = False
            async with run.cond:
                if cursor < len(run.events):
                    batch = run.events[cursor:]
                    cursor = len(run.events)
                elif run.status != "running":
                    is_finished = True
                else:
                    try:
                        await asyncio.wait_for(run.cond.wait(), timeout=heartbeat_interval)
                    except asyncio.TimeoutError:
                        batch = []
                        # 唤醒超时则发出 SSE 注释心跳保活
                        yield ": ping\n\n"
                        continue
                    if cursor < len(run.events):
                        batch = run.events[cursor:]
                        cursor = len(run.events)
                    elif run.status != "running":
                        is_finished = True

            for eid, evt in batch:
                yield pack_sse_event(evt, event_id=eid)

            if is_finished:
                break
