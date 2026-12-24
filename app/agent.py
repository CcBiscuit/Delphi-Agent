from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, AsyncGenerator

import httpx
import openai
from openai import AsyncOpenAI

from app.prompts import (
    CONTEXT_COMPACT_SYSTEM_PROMPT,
    PLANNER_SYSTEM_PROMPT,
    POLISH_SYSTEM_PROMPT,
    REVIEWER_SYSTEM_PROMPT,
    build_runtime_fix_prompt,
    build_system_prompt,
)
from app.usage import UsageTracker
from app.workspace import WorkspaceManager, clean_prompt_title

logger = logging.getLogger("delphi.agent")

MAX_REACT_STEPS = 10
MAX_REACT_STEPS_COMPLEX = 16
HISTORY_WINDOW = 10
COMPACT_BATCH_SIZE = 4
MICRO_COMPACT_CHAR_THRESHOLD = 1600
LARGE_FILE_OUTLINE_LINES = 800
_LLM_RETRY_ATTEMPTS = 2
_PRIMARY_COOLDOWN_SECONDS = 45.0
_PRIMARY_COOLDOWN_UNTIL: dict[tuple[str, str], float] = {}


def reset_model_cooldowns() -> None:
    """清空模型限流冷却表（供测试或运维手动恢复使用）。"""
    _PRIMARY_COOLDOWN_UNTIL.clear()


def _classify_agent_error(exc: BaseException) -> tuple[str, str]:
    """将底层异常归一化为脱敏错误码与用户可读中文说明（不泄露密钥或内网地址）。"""
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        return "client_disconnect", "浏览器或代理连接提前断开"
    name = type(exc).__name__.lower()
    msg = str(exc or "").lower()
    status_code = getattr(exc, "status_code", None)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or "timeout" in name or "timed out" in msg:
        return "timeout", "模型响应超时"
    if status_code == 429 or "ratelimit" in name or "rate limit" in msg or "too many requests" in msg or "429" in msg:
        return "rate_limit", "模型接口触发限流"
    if (
        (isinstance(status_code, int) and 500 <= status_code <= 599)
        or "internalservererror" in name
        or "serviceunavailable" in name
        or "bad gateway" in msg
        or "service unavailable" in msg
        or "overloaded" in msg
        or any(code in msg for code in (" 500", " 502", " 503", " 504", "error 502", "error 503", "error 504"))
    ):
        return "upstream_5xx", "模型服务端临时过载"
    if (
        isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError))
        or "apiconnection" in name
        or "incomplete chunked" in msg
        or "peer closed" in msg
        or "connection reset" in msg
        or "server disconnected" in msg
    ):
        return "stream_drop", "模型流式连接中途断开"
    return "llm_error", "模型调用异常"


_MICRO_EDIT_SIGNALS = (
    "改颜色",
    "换颜色",
    "改成红",
    "改成蓝",
    "改成绿",
    "改成黑",
    "改成白",
    "换个颜色",
    "改配色",
    "配色",
    "字号",
    "字体",
    "调快",
    "调慢",
    "速度",
    "改大小",
    "大一点",
    "小一点",
    "位置",
    "间距",
    "边距",
    "改标题",
    "改文案",
    "改文字",
    "改名字",
    "标题改",
    "按钮改",
    "背景改",
    "静音",
    "音量",
    "透明度",
    "圆角",
    "阴影",
    "亮一点",
    "暗一点",
)

_STRUCTURAL_EXPANSION_SIGNALS = (
    "新增",
    "加入",
    "增加系统",
    "重构",
    "重写",
    "联机",
    "双人",
    "多人",
    "关卡",
    "角色",
    "武将",
    "技能",
    "道具",
    "排行榜",
    "商店",
    "背包",
    "装备",
    "状态机",
    "回合",
    "卡牌",
    "阵营",
    "ai对手",
    "大改",
    "多模块",
)

_MULTI_MECHANIC_SIGNALS = (
    "联机",
    "双人",
    "多人",
    "道具",
    "角色",
    "小鸟选择",
    "技能",
    "关卡",
    "商店",
    "排行榜",
    "存档",
    "回合",
    "卡牌",
    "阵营",
    "ai对手",
    "对战",
)

_COMPLEX_KEYWORDS = (
    "三国杀",
    "狼人杀",
    "杀戮尖塔",
    "肉鸽",
    "roguelike",
    "rpg",
    "卡牌对战",
    "回合制",
    "标准版",
    "武将",
    "技能树",
    "科技树",
    "经营模拟",
    "装备系统",
    "背包系统",
    "完整重构",
    "多角色",
    "多关卡",
    "多模块",
    "联机大厅",
    "联机对战",
    "双人对战",
    "角色选择",
    "道具选择",
    "消除比赛",
    "塔防",
    "战棋",
    "合成系统",
    "状态机",
)


def classify_task_complexity_detail(
    user_message: str,
    existing_code: str = "",
    *,
    is_runtime_fix: bool = False,
) -> dict[str, Any]:
    """
    三层混合检测的第一层（零成本启发式预筛）：
    1) 局部微调白名单防误判：哪怕大项目/名称带“三国杀”，只要是改颜色/字体/速度等单点微调，直接走 simple；
    2) 高复杂强信号直通：大系统关键词、多机制并发（>=2 项机制词）、36KB/850行+大文件深度迭代、160字+多条款规格 → complex；
    3) 灰区标记（ambiguous=True）：中等长度新需求若未命中明确规则，允许第二层轻量语义路由（AUX_LLM_MODEL）二次判别。
    """
    if is_runtime_fix:
        return {"tier": "simple", "reason": "runtime_fix", "ambiguous": False}
    msg = (user_message or "").strip()
    low = msg.lower()
    if len(msg) <= 4:
        return {"tier": "simple", "reason": "short_reply", "ambiguous": False}

    # 1) 局部微调防误判白名单（防止“把三国杀标题改成红色”这类 1 行改动误触发三角色）
    if (
        existing_code
        and len(msg) <= 60
        and any(sig in low for sig in _MICRO_EDIT_SIGNALS)
        and not any(exp in low for exp in _STRUCTURAL_EXPANSION_SIGNALS)
    ):
        return {"tier": "simple", "reason": "micro_edit", "ambiguous": False}

    # 2) 已有 36KB+ 或 850+ 行大文件的非微调深度迭代
    if existing_code and (len(existing_code) >= 36_000 or existing_code.count("\n") >= 850) and len(msg) >= 8:
        return {"tier": "complex", "reason": "large_file_iteration", "ambiguous": False}

    # 3) 明确命中多系统/复杂玩法关键词
    if any(kw in low for kw in _COMPLEX_KEYWORDS):
        return {"tier": "complex", "reason": "complex_keyword", "ambiguous": False}

    # 4) 多机制并发特征（如同时提到“双人/联机 + 道具/角色选择/技能/回合”）
    mechanic_hits = sum(1 for sig in _MULTI_MECHANIC_SIGNALS if sig in low)
    if mechanic_hits >= 2 and len(msg) >= 18:
        return {"tier": "complex", "reason": "multi_mechanic", "ambiguous": False}

    # 5) 超长多条款详细需求规格（>= 160 字且含 4 个以上功能分句）
    clauses = [c for c in re.split(r"[，。；;、\n]+", msg) if len(c.strip()) >= 6]
    if len(msg) >= 160 and len(clauses) >= 4:
        return {"tier": "complex", "reason": "dense_spec", "ambiguous": False}

    # 6) 灰区（中等长度功能需求，未命中明确规则，可交给可选轻量语义路由二判）
    return {"tier": "simple", "reason": "default_simple", "ambiguous": len(msg) >= 45}


def classify_task_complexity(
    user_message: str,
    existing_code: str = "",
    *,
    is_runtime_fix: bool = False,
) -> str:
    """返回 'simple' 或 'complex'（兼容对外调用）。"""
    return str(
        classify_task_complexity_detail(
            user_message,
            existing_code=existing_code,
            is_runtime_fix=is_runtime_fix,
        )["tier"]
    )


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取当前项目的 index.html 源码（带行号）。若文件小于 800 行，默认返回全量源码；若文件 >= 800 行且未传 start_line/end_line，自动返回零噪音的结构大纲（区块范围、DOM ID、全局状态与函数索引）。需要查看多个区间时，请在同一轮并行调用多个 read_file(start_line, end_line) 一次性读完，避免每轮只读一小段浪费步数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "with_line_numbers": {
                        "type": "boolean",
                        "description": "是否返回行号，默认为 true。",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "可选：起始行号（从 1 开始），用于大文件精准切片读取。",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "可选：结束行号（含），用于大文件精准切片读取。",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "在当前项目 index.html 中按函数名、状态字段或关键词精准检索全部引用位置及前后上下文行（类似 IDE Find All References）。修改共享状态（如 hand/hp/phase/score）或公共函数前，必须先用此工具排查全部联动引用，防止改 A 坏 B。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "要检索的函数名、变量名、状态字段、DOM ID 或关键字。",
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "每处命中前后展示的上下文行数，默认 3（0~8）。",
                    },
                    "max_matches": {
                        "type": "integer",
                        "description": "最多展示多少处命中，默认 25（1~40）。",
                    },
                    "case_sensitive": {
                        "type": "boolean",
                        "description": "是否区分大小写，默认 false。",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "将完整的单文件 HTML 写入 index.html 并自动保存版本快照。适用于全新生成或整体重写。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "完整可运行的单文件 HTML 内容（包含 <!DOCTYPE html> ... </html>）。",
                    },
                    "summary": {
                        "type": "string",
                        "description": "一句话说明本次生成或修改的内容（用于版本记录）。",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_file",
            "description": "对 index.html 做精确局部替换并自动保存单个版本快照。若一次需求需改多处，强烈建议用 edits 数组一次性提交全部改动（如 edits=[{\"old_str\":\"...\",\"new_str\":\"...\"}, ...]），可省一半以上 Token 并避免重复 read_file 与版本碎片化。",
            "parameters": {
                "type": "object",
                "properties": {
                    "old_str": {
                        "type": "string",
                        "description": "单处修改时：原文件中待替换的精确文本（必须在文件中唯一出现）。",
                    },
                    "new_str": {
                        "type": "string",
                        "description": "单处修改时：替换后的新文本。",
                    },
                    "edits": {
                        "type": "array",
                        "description": "多处修改时（强烈推荐）：按顺序一次性提交多组 {old_str, new_str}，原子应用并只生成一个版本。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_str": {"type": "string"},
                                "new_str": {"type": "string"},
                            },
                            "required": ["old_str", "new_str"],
                        },
                    },
                    "summary": {
                        "type": "string",
                        "description": "一句话说明本次修改的内容。",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "validate_html",
            "description": "对当前 index.html 执行静态完整性检查（根标签、闭合标签、代码截断、代码块标记混入等）。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]

_HTML_FENCE_RE = re.compile(r"```(?:html|htm)?\s*(<!doctype html[\s\S]*?</html>|<html[\s\S]*?</html>)\s*```", re.IGNORECASE)
_HTML_RAW_RE = re.compile(r"(<!doctype html[\s\S]*?</html>|<html[\s\S]*?</html>)", re.IGNORECASE)


def _extract_html_fallback(text: str) -> tuple[str | None, str]:
    """兜底：当模型未触发工具调用、直接把 HTML 吐在正文里时，自动提取 HTML 并清理回复文案。"""
    if not text:
        return None, ""
    match = _HTML_FENCE_RE.search(text)
    if match:
        html = match.group(1).strip()
        cleaned = (text[: match.start()] + "\n\n（作品已保存，可在右侧直接体验。）\n\n" + text[match.end() :]).strip()
        return html, cleaned
    match = _HTML_RAW_RE.search(text)
    if match and len(match.group(1)) > 80:
        html = match.group(1).strip()
        cleaned = (text[: match.start()] + "\n\n（作品已保存，可在右侧直接体验。）\n\n" + text[match.end() :]).strip()
        return html, cleaned
    return None, text.strip()


def _summarize_args(name: str, args: dict[str, Any]) -> str:
    if name == "write_file":
        summary = args.get("summary") or "写入完整页面"
        line_count = len((args.get("content") or "").splitlines())
        return f"{summary}（{line_count} 行）"
    if name == "patch_file":
        summary = args.get("summary") or "局部修改"
        edits = args.get("edits")
        if isinstance(edits, list) and edits:
            return f"{summary}（合并 {len(edits)} 处改动）"
        return f"{summary}"
    if name == "read_file":
        s_line = args.get("start_line")
        e_line = args.get("end_line")
        if isinstance(s_line, int) or isinstance(e_line, int):
            return f"阅读第 {s_line or 1}-{e_line or '末'} 行片段"
        return "读取当前作品内容"
    if name == "search_code":
        q = str(args.get("query") or "").strip()[:36]
        return f"检索「{q}」的全部引用" if q else "检索关联引用"
    if name == "validate_html":
        return "检查页面结构与完整性"
    return json.dumps(args, ensure_ascii=False)[:80]


def _is_user_readable_thought(text: str) -> bool:
    """过滤模型无空格粘连英文内部思考（如 'Theuser wants...'），避免直接暴露给终端用户。"""
    s = (text or "").strip()
    if not s:
        return False
    cjk = len(re.findall(r"[\u4e00-\u9fff]", s))
    # 若中文字符占比过低，说明是英文内部推理 CoT，隐藏原文改由友好中文状态条展示
    return cjk >= 6 and (cjk / max(1, len(s))) >= 0.15


def _get_message_reasoning(msg: Any) -> str:
    """兼容 DeepSeek-R1 等模型返回的 reasoning_content。"""
    reasoning = getattr(msg, "reasoning_content", None)
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning.strip()
    extra = getattr(msg, "model_extra", None) or {}
    if isinstance(extra, dict):
        rc = extra.get("reasoning_content")
        if isinstance(rc, str) and rc.strip():
            return rc.strip()
    return ""


def _fallback_compact_summary(existing_summary: str, new_messages: list[dict[str, Any]]) -> str:
    """当压缩摘要 LLM 调用失败或不可用时的零成本确定性兜底摘要。"""
    bullets: list[str] = []
    if existing_summary.strip():
        bullets.append(existing_summary.strip()[:500])
    for item in new_messages:
        role = item.get("role")
        content = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
        if not content:
            continue
        prefix = "用户需求" if role == "user" else "已完成"
        bullets.append(f"- {prefix}：{content[:120]}")
    merged = "\n".join(bullets)
    return merged[:900].strip()


def _compact_stale_turn_observations(messages: list[dict[str, Any]]) -> int:
    """
    单轮 ReAct 内微压缩（Micro-Compaction）：
    **仅在代码发生真实改写（write_file / patch_file）之后**，才原地折叠早于最近一次改写的过期
    read_file / search_code / write_file 大段输出；
    严禁因为连续调用多次只读切片（read_file 分段 / search_code）就互相覆盖折叠，避免模型陷入“刚读完就被删、被迫反复重读”的死循环！
    返回累计折叠省下的字符数。
    """
    tc_meta: dict[str, tuple[str, int, int]] = {}
    mutation_indices: list[int] = []

    for idx, msg in enumerate(messages):
        role = msg.get("role")
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc_i, tc in enumerate(msg["tool_calls"]):
                tc_id = str(tc.get("id") or "")
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                if tc_id and fn_name:
                    tc_meta[tc_id] = (fn_name, idx, tc_i)
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            fn_name = tc_meta.get(tc_id, ("", -1, -1))[0]
            if fn_name in {"write_file", "patch_file"}:
                try:
                    parsed = json.loads(str(msg.get("content") or "{}"))
                except Exception:
                    parsed = {}
                if isinstance(parsed, dict) and parsed.get("ok"):
                    mutation_indices.append(idx)

    if not mutation_indices:
        return 0

    latest_mutation_idx = mutation_indices[-1]
    saved_chars = 0

    # 1) 折叠早于最近一次写/改操作之前的旧 read_file / search_code 大段输出
    for idx, msg in enumerate(messages):
        if idx >= latest_mutation_idx or msg.get("role") != "tool":
            continue
        tc_id = str(msg.get("tool_call_id") or "")
        fn_name = tc_meta.get(tc_id, ("", -1, -1))[0]
        if fn_name not in {"read_file", "search_code"}:
            continue
        raw_content = str(msg.get("content") or "")
        if len(raw_content) < MICRO_COMPACT_CHAR_THRESHOLD:
            continue
        try:
            parsed = json.loads(raw_content)
        except Exception:
            continue
        code_text = parsed.get("content")
        if not isinstance(code_text, str) or len(code_text) < MICRO_COMPACT_CHAR_THRESHOLD:
            continue
        orig_len = len(code_text)
        orig_lines = len(code_text.splitlines())
        parsed["content"] = (
            f"[已折叠过期 {fn_name} 输出（改写前）：原 {orig_len} 字符 / {orig_lines} 行；"
            "文件已在后续步骤更新，若需查看最新内容请重新按行读取]"
        )
        new_raw = json.dumps(parsed, ensure_ascii=False)
        if len(new_raw) < len(raw_content):
            saved_chars += len(raw_content) - len(new_raw)
            msg["content"] = new_raw

    # 2) 折叠早于最近一次写/改操作之前的旧 assistant.write_file 大段参数正文
    for idx, msg in enumerate(messages):
        if idx >= latest_mutation_idx or msg.get("role") != "assistant":
            continue
        tcs = msg.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        for tc in tcs:
            fn = tc.get("function") or {}
            if fn.get("name") != "write_file":
                continue
            raw_args = fn.get("arguments")
            if not isinstance(raw_args, str) or len(raw_args) < MICRO_COMPACT_CHAR_THRESHOLD:
                continue
            try:
                parsed_args = json.loads(raw_args)
            except Exception:
                continue
            html_body = parsed_args.get("content")
            if not isinstance(html_body, str) or len(html_body) < MICRO_COMPACT_CHAR_THRESHOLD:
                continue
            orig_len = len(html_body)
            orig_lines = len(html_body.splitlines())
            parsed_args["content"] = (
                f"[已折叠历史 write_file 源码正文：原 {orig_len} 字符 / {orig_lines} 行，已落盘至 index.html]"
            )
            new_args = json.dumps(parsed_args, ensure_ascii=False)
            if len(new_args) < len(raw_args):
                saved_chars += len(raw_args) - len(new_args)
                fn["arguments"] = new_args

    return saved_chars


class CodingAgent:
    """单 ReAct Coding Agent：工具循环 + SSE 事件流 + 兜底 HTML 提取。"""

    def __init__(
        self,
        workspace_mgr: WorkspaceManager,
        client_factory: Any = None,
        usage_tracker: UsageTracker | None = None,
    ) -> None:
        self.workspace_mgr = workspace_mgr
        self._client_factory = client_factory
        self.usage_tracker = usage_tracker

    def _record_usage(
        self,
        *,
        project_id: str,
        model: str,
        action: str,
        response: Any,
        messages: list[dict[str, Any]],
        output_text: str,
    ) -> None:
        if self.usage_tracker is None:
            return
        usage = getattr(response, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        c_tok = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        t_tok = int(getattr(usage, "total_tokens", 0) or 0) if usage else 0
        estimated = False
        if t_tok <= 0 and (p_tok + c_tok) <= 0:
            # 兜底估算（约 1.6 字符 ≈ 1 token）
            in_chars = sum(len(str(m.get("content") or "")) for m in messages)
            out_chars = len(output_text or "")
            p_tok = max(1, in_chars // 2)
            c_tok = max(1, out_chars // 2)
            t_tok = p_tok + c_tok
            estimated = True
        try:
            self.usage_tracker.record(
                project_id=project_id,
                model=model,
                action=action,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                estimated=estimated,
            )
        except Exception:
            pass

    def _create_client(self, llm_config: dict[str, str]) -> Any:
        if self._client_factory is not None:
            return self._client_factory(llm_config)
        # 采用分段读超时（单块 90s）而非整请求总超时，避免 50KB+ 大文件持续流式输出被误杀；
        # 优先使用 openai.Timeout（兼容 openai 1.x 的 httpx 与 openai 3.x 的 httpx2），避免跨库类型冲突
        timeout_cls = getattr(openai, "Timeout", None) or httpx.Timeout
        try:
            timeout_cfg: Any = timeout_cls(90.0, connect=15.0, read=90.0, write=30.0, pool=15.0)
        except Exception:
            timeout_cfg = 90.0
        return AsyncOpenAI(
            api_key=llm_config["api_key"],
            base_url=llm_config["base_url"],
            timeout=timeout_cfg,
        )

    async def _maybe_compact_history(
        self,
        project_id: str,
        llm_config: dict[str, str],
    ) -> str:
        """
        跨轮触发式滚动摘要压缩（Cross-Turn Rolling Compaction）：
        - 对话 <= HISTORY_WINDOW(10) 条时：零开销直接返回空，不发额外 LLM 请求、不破坏前缀缓存；
        - 超出窗口时：仅当新滑出消息达到 COMPACT_BATCH_SIZE(4) 条（或首次溢出）时批量触发一次增量压缩，
          把压缩记忆持久化到 meta.json，确保长对话不“失忆”且连续多轮保持 KV Cache 稳定。
        """
        all_msgs = [
            m
            for m in self.workspace_mgr.get_messages(project_id)
            if m.get("role") in {"user", "assistant"} and str(m.get("content") or "").strip()
        ]
        if len(all_msgs) <= HISTORY_WINDOW:
            return ""

        overflow = all_msgs[:-HISTORY_WINDOW]
        meta = self.workspace_mgr.get_meta(project_id)
        prev_summary = str(meta.get("context_summary") or "").strip()
        prev_count = int(meta.get("context_summary_count") or 0)
        if prev_count > len(overflow):
            prev_count = 0
            prev_summary = ""

        delta = len(overflow) - prev_count
        if delta <= 0:
            return prev_summary
        if prev_summary and delta < COMPACT_BATCH_SIZE:
            return prev_summary

        pending = overflow[prev_count:]
        transcript_lines = []
        for item in pending:
            role_label = "用户" if item.get("role") == "user" else "助手"
            text = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()[:600]
            transcript_lines.append(f"{role_label}：{text}")
        user_payload = (
            (f"【已有早期记忆摘要】\n{prev_summary}\n\n" if prev_summary else "")
            + "【新增滑出窗口的对话记录】\n"
            + "\n".join(transcript_lines)
        )
        compact_messages = [
            {"role": "system", "content": CONTEXT_COMPACT_SYSTEM_PROMPT},
            {"role": "user", "content": user_payload},
        ]

        summary = ""
        if llm_config.get("api_key") or self._client_factory is not None:
            try:
                client = self._create_client(llm_config)
                resp = await client.chat.completions.create(
                    model=llm_config["model"],
                    messages=compact_messages,
                    temperature=0.2,
                    max_tokens=500,
                )
                summary = (resp.choices[0].message.content or "").strip()
                self._record_usage(
                    project_id=project_id,
                    model=llm_config["model"],
                    action="compact",
                    response=resp,
                    messages=compact_messages,
                    output_text=summary,
                )
            except Exception:
                summary = ""

        if not summary:
            summary = _fallback_compact_summary(prev_summary, pending)

        self.workspace_mgr.update_meta(
            project_id,
            context_summary=summary[:1200],
            context_summary_count=len(overflow),
        )
        return summary[:1200]

    def _build_history_messages(
        self,
        project_id: str,
        user_message: str,
        mode: str,
        is_runtime_fix: bool,
        history_summary: str = "",
    ) -> list[dict[str, Any]]:
        has_code = self.workspace_mgr.has_code(project_id)
        system_prompt = build_system_prompt(mode=mode, has_existing_code=has_code)
        if history_summary.strip():
            # 将早期压缩记忆附在单个 system 消息尾部：既兼容只支持单 system 的国产模型，
            # 又保持前置核心规则前缀不变以最大化 Prompt 前缀缓存命中率。
            system_prompt = (
                f"{system_prompt}\n\n"
                "## 早期对话记忆摘要（已自动压缩，最新源码请以工作区 index.html 为准）\n"
                f"{history_summary.strip()}"
            )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

        # 仅原样保留最近 HISTORY_WINDOW(10) 条自然语言历史，更早对话由上方摘要承接；
        # 若上一次请求因网络中断未能生成助手回复，历史末尾可能遗留一条悬空的 user 消息，
        # 这里必须合并连续同角色消息，避免部分大模型网关丢弃前一条 user 需求或错把「继续」当成全新无上下文请求！
        history = self.workspace_mgr.get_messages(project_id)[-HISTORY_WINDOW:]
        merged_history: list[dict[str, str]] = []
        for item in history:
            role = item.get("role")
            content = str(item.get("content") or "").strip()
            if role in {"user", "assistant"} and content:
                if merged_history and merged_history[-1]["role"] == role:
                    merged_history[-1]["content"] = f"{merged_history[-1]['content']}\n\n{content}"
                else:
                    merged_history.append({"role": role, "content": content})

        next_user_content = build_runtime_fix_prompt(user_message) if is_runtime_fix else str(user_message or "").strip()
        if merged_history and merged_history[-1]["role"] == "user" and not is_runtime_fix:
            prev_req = merged_history[-1]["content"]
            # 若用户发送的是短续传指令（如「继续」「接着做」「重试」），将其与上一次中断的完整需求合为单条清晰指令
            short_continue = len(next_user_content) <= 16 and bool(
                re.search(r"^(继续|接着|接着做|继续生成|继续完成|重试|重新生成|再来|continue|retry|go on)[\s!！。.~～]*$", next_user_content, re.IGNORECASE)
            )
            if short_continue:
                merged_history[-1]["content"] = (
                    f"{prev_req}\n\n（上一次请求因网络中断未能完成，用户回复「{next_user_content}」，请严格按以上原始需求继续实现，不要偏题或编造其他作品。）"
                )
            else:
                merged_history[-1]["content"] = f"{prev_req}\n\n（补充说明：{next_user_content}）"
            messages.extend(merged_history)
        else:
            messages.extend(merged_history)
            messages.append({"role": "user", "content": next_user_content})
        return messages

    def _execute_tool(
        self,
        project_id: str,
        name: str,
        args: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """执行单个工具，返回 (工具结果字典, 可选的 code_updated 事件)。"""
        if name == "read_file":
            with_lines = bool(args.get("with_line_numbers", True))
            raw_code = self.workspace_mgr.read_code(project_id, with_line_numbers=False)
            if not raw_code:
                return {"ok": True, "exists": False, "content": "", "summary": "当前工作区尚未生成 index.html"}, None
            raw_lines = raw_code.splitlines()
            total_lines = len(raw_lines)
            def _to_opt_int(val: Any) -> int | None:
                if isinstance(val, bool) or val is None:
                    return None
                if isinstance(val, int):
                    return val
                if isinstance(val, float):
                    return int(val)
                if isinstance(val, str) and val.strip().lstrip("-").isdigit():
                    return int(val.strip())
                return None

            start_line = _to_opt_int(args.get("start_line"))
            end_line = _to_opt_int(args.get("end_line"))
            has_range = start_line is not None or end_line is not None

            if not has_range and total_lines >= LARGE_FILE_OUTLINE_LINES:
                outline = self.workspace_mgr.extract_code_outline(raw_code)
                return {
                    "ok": True,
                    "exists": True,
                    "mode": "outline",
                    "total_lines": total_lines,
                    "total_bytes": len(raw_code.encode("utf-8")),
                    "content": outline,
                    "summary": f"已提取大文件结构大纲（共 {total_lines} 行）",
                    "hint": (
                        f"当前文件已有 {total_lines} 行，已自动启用大纲模式避免上下文过载与限流。"
                        "严禁整文件 write_file！请结合 search_code(query) 检索联动引用，并用 read_file(start_line, end_line) 切片读取目标代码后再批量 patch_file。"
                    ),
                }, None

            if has_range:
                s_idx = max(1, int(start_line or 1))
                default_end = min(total_lines, s_idx + 250) if end_line is None else int(end_line)
                e_idx = min(total_lines, default_end)
                if e_idx < s_idx:
                    e_idx = min(total_lines, s_idx + 200)
                if with_lines:
                    sliced = "\n".join(f"{ln:4d} | {raw_lines[ln - 1]}" for ln in range(s_idx, e_idx + 1))
                else:
                    sliced = "\n".join(raw_lines[s_idx - 1 : e_idx])
                res_read: dict[str, Any] = {
                    "ok": True,
                    "exists": True,
                    "mode": "slice",
                    "content": sliced,
                    "total_lines": total_lines,
                    "range": f"{s_idx}-{e_idx}",
                    "summary": f"已读取第 {s_idx}-{e_idx} 行（共 {total_lines} 行）",
                }
            else:
                full_content = (
                    "\n".join(f"{idx:4d} | {line}" for idx, line in enumerate(raw_lines, start=1))
                    if with_lines
                    else raw_code
                )
                res_read = {
                    "ok": True,
                    "exists": True,
                    "mode": "full",
                    "content": full_content,
                    "total_lines": total_lines,
                    "summary": f"已读取 {total_lines} 行代码",
                }
            if total_lines >= LARGE_FILE_OUTLINE_LINES:
                res_read["hint"] = (
                    f"当前文件已有 {total_lines} 行，整文件 write_file 极易触发输出长度截断失败。"
                    "若改动涉及共享状态或公共函数，请先用 search_code(query) 核查全部引用处，再使用 patch_file(edits=[{old_str, new_str}, ...]) 局部修改。"
                )
            return res_read, None

        if name == "search_code":
            res_search = self.workspace_mgr.search_code(
                project_id,
                query=str(args.get("query") or ""),
                context_lines=int(args.get("context_lines", 3) if isinstance(args.get("context_lines"), int) else 3),
                max_matches=int(args.get("max_matches", 25) if isinstance(args.get("max_matches"), int) else 25),
                case_sensitive=bool(args.get("case_sensitive", False)),
            )
            return res_search, None

        if name == "write_file":
            html = args.get("content", "")
            summary = args.get("summary") or "生成/更新 index.html"
            # 大文件覆盖保护：若工作区已有可用代码，写入前先做静态完整性校验，避免截断/残缺输出覆盖上一版可用代码
            if self.workspace_mgr.has_code(project_id):
                pre_val = self.workspace_mgr.validate_html(html)
                if not pre_val.get("ok"):
                    reasons = "；".join(pre_val.get("errors", [])[:2]) or "HTML 结构不完整"
                    return {
                        "ok": False,
                        "error": (
                            f"拒绝覆盖上一版可用代码：新写入的 HTML 未通过静态完整性校验（{reasons}）。"
                            "原有可用版本已完整保留！若是在修改已有大文件，请改用 patch_file(edits=[...]) 局部替换。"
                        ),
                        "summary": f"检测到输出不完整，已保护原版本（{reasons}）",
                    }, None
            try:
                res = self.workspace_mgr.write_code(project_id, html, summary=summary)
            except Exception as exc:
                return {"ok": False, "error": str(exc), "summary": f"写入失败：{exc}"}, None
            event = {
                "type": "code_updated",
                "version": res["version"],
                "line_count": res["line_count"],
                "summary": summary,
            }
            res["summary"] = f"已写入 index.html（v{res['version']}，{res['line_count']} 行）"
            return res, event

        if name == "patch_file":
            summary = args.get("summary") or "局部修改"
            edits = args.get("edits")
            if isinstance(edits, list) and edits:
                res = self.workspace_mgr.patch_code_batch(project_id, edits, summary=summary)
                if not res.get("ok"):
                    res["summary"] = res.get("error", "批量局部修改失败")
                    return res, None
                event = {
                    "type": "code_updated",
                    "version": res["version"],
                    "line_count": res["line_count"],
                    "summary": summary,
                }
                res["summary"] = f"批量修改 {res.get('applied_edits', len(edits))} 处成功（v{res['version']}，{res['line_count']} 行）"
                return res, event

            old_str = args.get("old_str", "")
            new_str = args.get("new_str", "")
            res = self.workspace_mgr.patch_code(project_id, old_str, new_str, summary=summary)
            if not res.get("ok"):
                res["summary"] = res.get("error", "局部修改失败")
                return res, None
            event = {
                "type": "code_updated",
                "version": res["version"],
                "line_count": res["line_count"],
                "summary": summary,
            }
            res["summary"] = f"局部修改成功（v{res['version']}，{res['line_count']} 行）"
            return res, event

        if name == "validate_html":
            code = self.workspace_mgr.read_code(project_id, with_line_numbers=False)
            res = self.workspace_mgr.validate_html(code)
            if res["ok"]:
                warn_tip = f"，{len(res['warnings'])} 条建议" if res["warnings"] else ""
                res["summary"] = f"校验通过（{res['line_count']} 行{warn_tip}）"
            else:
                res["summary"] = f"发现 {len(res['errors'])} 个问题：" + "；".join(res["errors"][:2])
            return res, None

        return {"ok": False, "error": f"未知工具: {name}", "summary": f"未知工具: {name}"}, None

    async def _semantic_route_complexity(
        self,
        *,
        project_id: str,
        user_message: str,
        existing_code: str,
        router_llm_config: dict[str, str],
    ) -> tuple[str, str]:
        """三层混合检测的第二层：仅对灰区需求调用轻量 AUX 模型做 40-token 语义判别，异常自动回退 simple。"""
        route_msgs = [
            {
                "role": "system",
                "content": (
                    "你是任务复杂度路由器。判断该前端单文件 HTML 生成/修改需求是否需要「先架构规划再编码再质检」的多角色流水线。\n"
                    "- 输出 complex：涉及多状态机、多角色/道具/技能联动、联机同步、复杂卡牌/策略规则、或多模块协同。\n"
                    "- 输出 simple：常规小游戏（如贪吃蛇/2048/打砖块）、常规工具页、或局部样式/参数修改。\n"
                    "只输出一行 JSON：{\"tier\":\"simple\"} 或 {\"tier\":\"complex\"}，不要输出多余文字。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"现有代码大小：{len(existing_code)} 字节\n"
                    f"用户需求：{user_message.strip()[:500]}"
                ),
            },
        ]
        try:
            r_client = self._create_client(router_llm_config)
            resp = await asyncio.wait_for(
                r_client.chat.completions.create(
                    model=router_llm_config["model"],
                    messages=route_msgs,
                    temperature=0.0,
                    max_tokens=40,
                ),
                timeout=5.0,
            )
            raw = (resp.choices[0].message.content or "").strip()
            self._record_usage(
                project_id=project_id,
                model=router_llm_config["model"],
                action="route",
                response=resp,
                messages=route_msgs,
                output_text=raw,
            )
            if "complex" in raw.lower():
                return "complex", "semantic_router"
            return "simple", "semantic_router"
        except Exception as exc:
            logger.warning("agent_semantic_router_skipped project=%s err=%s", project_id, type(exc).__name__)
            return "simple", "semantic_router_fallback"

    async def _run_planner(
        self,
        *,
        client: Any,
        project_id: str,
        user_message: str,
        existing_code: str,
        mode: str,
        llm_config: dict[str, str],
        using_fallback: bool = False,
    ) -> str:
        """复杂任务第 1 阶段：架构规划师（无写文件权限），输出紧凑模块与状态机清单。"""
        code_info = (
            f"已有代码规模：{len(existing_code)} 字节 / {existing_code.count(chr(10)) + 1} 行（请指导后续优先使用 patch_file 局部迭代）。"
            if existing_code
            else "工作区当前为空（全新创建）。"
        )
        plan_msgs = [
            {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"模式：{mode}\n{code_info}\n用户需求：{user_message.strip()[:1200]}",
            },
        ]
        try:
            resp = await client.chat.completions.create(
                model=llm_config["model"],
                messages=plan_msgs,
                temperature=0.25,
                max_tokens=1000,
            )
            plan_text = (resp.choices[0].message.content or "").strip()[:1400]
            self._record_usage(
                project_id=project_id,
                model=llm_config["model"],
                action="plan_fallback" if using_fallback else "plan",
                response=resp,
                messages=plan_msgs,
                output_text=plan_text,
            )
            return plan_text
        except Exception as exc:
            logger.warning("agent_planner_skipped project=%s err=%s", project_id, type(exc).__name__)
            return ""

    async def _run_reviewer(
        self,
        *,
        client: Any,
        project_id: str,
        plan_text: str,
        llm_config: dict[str, str],
        using_fallback: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """复杂任务第 3 阶段：质检与修复师（仅限只读检索 + patch_file / validate_html，严禁 write_file，最多 2 步）。"""
        reviewer_allowed = {"search_code", "read_file", "patch_file", "validate_html"}
        reviewer_tools = [t for t in TOOLS if t["function"]["name"] in reviewer_allowed]
        code_now = self.workspace_mgr.read_code(project_id, with_line_numbers=False)
        if not code_now.strip():
            return
        val_now = self.workspace_mgr.validate_html(code_now)
        # 截断超长源码的头尾关键结构，并附上零成本大纲，控制质检 Token 成本同时支持按需 search_code 精准定位
        if len(code_now) > 28_000:
            outline_now = self.workspace_mgr.extract_code_outline(code_now)
            code_excerpt = (
                f"{outline_now}\n\n"
                + code_now[:10_000]
                + f"\n<!-- ... 中间省略 {len(code_now) - 20_000} 字符，可用 search_code 或 read_file(start_line, end_line) 查核 ... -->\n"
                + code_now[-10_000:]
            )
        else:
            code_excerpt = code_now

        review_msgs: list[dict[str, Any]] = [
            {"role": "system", "content": REVIEWER_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"【架构规划清单】\n{plan_text or '无'}\n\n"
                    f"【当前静态校验】ok={val_now.get('ok')} errors={val_now.get('errors')} warnings={val_now.get('warnings')}\n\n"
                    f"【当前 index.html 源码】\n```html\n{code_excerpt}\n```\n\n"
                    "请快速核对：若无硬伤请直接回复 PASS；若有明确漏项或 Bug，请仅用一次批量 patch_file(edits=[...]) 修复并 validate_html。"
                ),
            },
        ]

        for r_step in range(1, 3):
            try:
                resp = await client.chat.completions.create(
                    model=llm_config["model"],
                    messages=review_msgs,
                    tools=reviewer_tools,
                    tool_choice="auto",
                    temperature=0.2,
                )
            except Exception as exc:
                logger.warning("agent_reviewer_skipped project=%s r_step=%s err=%s", project_id, r_step, type(exc).__name__)
                return

            msg = resp.choices[0].message
            r_content = (msg.content or "").strip()
            r_tcs = list(getattr(msg, "tool_calls", None) or [])
            out_preview = r_content + "".join((tc.function.arguments or "") for tc in r_tcs)
            self._record_usage(
                project_id=project_id,
                model=llm_config["model"],
                action="review_fallback" if using_fallback else "review",
                response=resp,
                messages=review_msgs,
                output_text=out_preview,
            )

            if not r_tcs:
                if r_content and r_content.upper() != "PASS" and _is_user_readable_thought(r_content):
                    yield {"type": "_review_note", "content": r_content[:300]}
                return

            review_msgs.append(
                {
                    "role": "assistant",
                    "content": r_content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments or "{}",
                            },
                        }
                        for tc in r_tcs
                    ],
                }
            )
            for tc in r_tcs:
                t_name = tc.function.name
                if t_name not in reviewer_allowed:
                    tool_res: dict[str, Any] = {"ok": False, "error": "质检阶段仅允许使用 search_code、read_file、patch_file 与 validate_html", "summary": "已拦截越权工具"}
                    code_ev = None
                    args_prev = t_name
                else:
                    try:
                        p_args = json.loads(tc.function.arguments or "{}")
                        if not isinstance(p_args, dict):
                            p_args = {}
                    except json.JSONDecodeError:
                        p_args = {}
                    args_prev = _summarize_args(t_name, p_args)
                    yield {"type": "tool_call", "name": t_name, "args_preview": f"复核润色 · {args_prev}"}
                    tool_res, code_ev = self._execute_tool(project_id, t_name, p_args)
                    yield {
                        "type": "tool_result",
                        "name": t_name,
                        "ok": bool(tool_res.get("ok", False)),
                        "summary": tool_res.get("summary", "复核润色完成"),
                    }
                    if code_ev is not None:
                        yield code_ev
                review_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(tool_res, ensure_ascii=False),
                    }
                )

    async def run_stream(
        self,
        project_id: str,
        user_message: str,
        mode: str,
        llm_config: dict[str, str],
        is_runtime_fix: bool = False,
        fallback_llm_config: dict[str, str] | None = None,
        router_llm_config: dict[str, str] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """以异步事件流的方式执行单/多角色 ReAct 循环（支持模型层 429/5xx 自动降级与运行时质检升级）。"""
        if not llm_config.get("base_url") and self._client_factory is None:
            yield {
                "type": "error",
                "message": "模型接口地址无效或不受支持，请检查设置中的接口地址。",
            }
            return
        if not llm_config.get("api_key") and self._client_factory is None:
            yield {
                "type": "error",
                "message": "尚未配置 AI 模型密钥，请点击左下角设置图标，在「模型配置」中填写后即可开始。",
            }
            return

        # 更新项目标题（若仍为默认标题且不是自动修 Bug）
        meta = self.workspace_mgr.get_meta(project_id)
        if not is_runtime_fix and meta.get("title") in {"未命名项目", "未铭神谕", "", None}:
            auto_title = clean_prompt_title(user_message)
            if auto_title:
                self.workspace_mgr.update_meta(project_id, title=auto_title, mode=mode)
        elif mode in {"auto", "game", "app"} and meta.get("mode") != mode:
            self.workspace_mgr.update_meta(project_id, mode=mode)

        active_llm_config: dict[str, str] = dict(llm_config)
        using_fallback = False
        primary_key_tuple = (
            (llm_config.get("base_url") or "").strip().rstrip("/"),
            (llm_config.get("model") or "").strip(),
        )
        proactive_fallback_notice = ""
        if fallback_llm_config and time.monotonic() < _PRIMARY_COOLDOWN_UNTIL.get(primary_key_tuple, 0.0):
            active_llm_config = dict(fallback_llm_config)
            using_fallback = True
            proactive_fallback_notice = "神殿主通道短暂休整中，已为你启用备用神谕通道…"

        history_summary = await self._maybe_compact_history(project_id, active_llm_config)
        messages = self._build_history_messages(
            project_id,
            user_message,
            mode,
            is_runtime_fix,
            history_summary=history_summary,
        )
        display_user_msg = f"自动修复预览报错：{user_message[:200]}" if is_runtime_fix else user_message
        self.workspace_mgr.append_message(project_id, "user", display_user_msg)

        steps_log: list[dict[str, Any]] = []
        any_tool_called = False
        final_reply = ""
        saved_assistant = False
        code_written_version = 0
        last_validate_ok = False
        truncation_hits = 0
        consecutive_patch_failures = 0
        max_consecutive_patch_failures = 0
        step_idx = 0
        terminal_error_code = ""
        terminal_error_zh = ""
        active_client = self._create_client(active_llm_config)

        existing_code_snapshot = self.workspace_mgr.read_code(project_id, with_line_numbers=False)
        route_detail = classify_task_complexity_detail(
            user_message,
            existing_code=existing_code_snapshot,
            is_runtime_fix=is_runtime_fix,
        )
        complexity = str(route_detail["tier"])
        route_reason = str(route_detail["reason"])
        if route_detail.get("ambiguous") and router_llm_config:
            complexity, route_reason = await self._semantic_route_complexity(
                project_id=project_id,
                user_message=user_message,
                existing_code=existing_code_snapshot,
                router_llm_config=router_llm_config,
            )
        logger.info(
            "agent_route_selected project=%s tier=%s reason=%s fallback=%s",
            project_id,
            complexity,
            route_reason,
            using_fallback,
        )
        plan_text = ""

        try:
            if proactive_fallback_notice:
                yield {
                    "type": "status",
                    "fallback_model": active_llm_config.get("model", ""),
                    "message": proactive_fallback_notice,
                }
            if complexity == "complex":
                yield {
                    "type": "status",
                    "role": "planner",
                    "message": "神殿启示：Pythia 正在勾勒星图与蓝图…",
                }
                plan_text = await self._run_planner(
                    client=active_client,
                    project_id=project_id,
                    user_message=user_message,
                    existing_code=existing_code_snapshot,
                    mode=mode,
                    llm_config=active_llm_config,
                    using_fallback=using_fallback,
                )
                if plan_text:
                    # 将架构清单追加到最后一条 user 消息尾部，严禁改动 system 前缀以保护 Prompt KV Cache
                    for i in range(len(messages) - 1, -1, -1):
                        if messages[i].get("role") == "user":
                            messages[i]["content"] = (
                                f"{messages[i]['content']}\n\n"
                                f"【架构规划师清单（请严格覆盖要点，大文件优先用 patch_file 局部迭代）】\n{plan_text}"
                            )
                            break
                    yield {"type": "thinking", "content": f"【神谕蓝图】\n{plan_text[:500]}"}
                    steps_log.append({"type": "thinking", "content": f"【神谕蓝图】\n{plan_text[:500]}"})
                yield {
                    "type": "status",
                    "role": "coder",
                    "message": "Pythia 正在依蓝图编织神谕…",
                }
            else:
                yield {
                    "type": "status",
                    "message": "Pythia 正在追寻异常并修复…" if is_runtime_fix else "Pythia 正在倾听祈愿并构思…",
                }

            max_attempts_per_step = _LLM_RETRY_ATTEMPTS + (1 if fallback_llm_config else 0)
            is_large_existing = bool(
                existing_code_snapshot
                and (len(existing_code_snapshot) >= 28_000 or existing_code_snapshot.count("\n") >= LARGE_FILE_OUTLINE_LINES)
            )
            step_limit = MAX_REACT_STEPS_COMPLEX if (complexity == "complex" or is_large_existing) else MAX_REACT_STEPS
            seen_readonly_calls: set[tuple[str, str]] = set()
            consecutive_readonly_steps = 0
            for step_idx in range(1, step_limit + 1):
                msg_content = ""
                reasoning = ""
                tool_calls_list: list[Any] = []
                raw_response_for_usage: Any = None
                step_llm_error: Exception | None = None

                for attempt in range(1, max_attempts_per_step + 1):
                    msg_content = ""
                    reasoning = ""
                    tool_calls_list = []
                    raw_response_for_usage = None
                    step_llm_error = None
                    try:
                        # 真实接口优先使用 stream=True，模型刚输出工具名就立刻通知前端切换动效（转述/解读/验证神谕）
                        # 若重试或已切备用降级，可按需降级非流式以最大化成功率
                        use_stream = self._client_factory is None and attempt == 1
                        if use_stream:
                            try:
                                stream = await active_client.chat.completions.create(
                                    model=active_llm_config["model"],
                                    messages=messages,
                                    tools=TOOLS,
                                    tool_choice="auto",
                                    temperature=0.3,
                                    stream=True,
                                    stream_options={"include_usage": True},
                                )
                            except Exception:
                                stream = await active_client.chat.completions.create(
                                    model=active_llm_config["model"],
                                    messages=messages,
                                    tools=TOOLS,
                                    tool_choice="auto",
                                    temperature=0.3,
                                    stream=True,
                                )

                            content_parts: list[str] = []
                            reasoning_parts: list[str] = []
                            tc_map: dict[int, dict[str, str]] = {}
                            announced_tools: set[int] = set()
                            usage_chunk: Any = None

                            async for chunk in stream:
                                if getattr(chunk, "usage", None) is not None:
                                    usage_chunk = chunk
                                choices = getattr(chunk, "choices", None) or []
                                if not choices:
                                    continue
                                delta = getattr(choices[0], "delta", None)
                                if delta is None:
                                    continue

                                d_reason = _get_message_reasoning(delta)
                                if d_reason:
                                    reasoning_parts.append(d_reason)

                                d_content = getattr(delta, "content", None)
                                if d_content:
                                    content_parts.append(d_content)

                                d_tcs = getattr(delta, "tool_calls", None) or []
                                for dtc in d_tcs:
                                    idx = int(getattr(dtc, "index", 0) or 0)
                                    slot = tc_map.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                                    if getattr(dtc, "id", None):
                                        slot["id"] = dtc.id
                                    fn = getattr(dtc, "function", None)
                                    if fn is not None:
                                        if getattr(fn, "name", None):
                                            slot["name"] += fn.name
                                        if getattr(fn, "arguments", None):
                                            slot["arguments"] += fn.arguments
                                    if slot["name"] in {"read_file", "search_code", "write_file", "patch_file", "validate_html"} and idx not in announced_tools:
                                        announced_tools.add(idx)
                                        yield {"type": "activity", "tool": slot["name"]}

                            msg_content = "".join(content_parts)
                            reasoning = "".join(reasoning_parts).strip()
                            raw_response_for_usage = usage_chunk
                            for idx in sorted(tc_map.keys()):
                                item = tc_map[idx]
                                tool_calls_list.append(
                                    type(
                                        "_StreamTC",
                                        (),
                                        {
                                            "id": item["id"] or f"call_{step_idx}_{idx}",
                                            "function": type(
                                                "_StreamFn",
                                                (),
                                                {"name": item["name"], "arguments": item["arguments"]},
                                            )(),
                                        },
                                    )()
                                )

                        if not (use_stream and (msg_content or reasoning or tool_calls_list)):
                            response = await active_client.chat.completions.create(
                                model=active_llm_config["model"],
                                messages=messages,
                                tools=TOOLS,
                                tool_choice="auto",
                                temperature=0.3,
                            )
                            choice = response.choices[0]
                            msg = choice.message
                            raw_response_for_usage = response
                            reasoning = _get_message_reasoning(msg)
                            tool_calls_list = list(getattr(msg, "tool_calls", None) or [])
                            msg_content = msg.content or ""
                        break
                    except Exception as exc:
                        step_llm_error = exc
                        err_code, _ = _classify_agent_error(exc)
                        logger.warning(
                            "agent_llm_attempt_failed project=%s step=%s attempt=%s/%s model=%s fallback=%s code=%s written_v=%s validated=%s err=%s",
                            project_id,
                            step_idx,
                            attempt,
                            max_attempts_per_step,
                            active_llm_config.get("model"),
                            using_fallback,
                            err_code,
                            code_written_version,
                            last_validate_ok,
                            type(exc).__name__,
                        )
                        # 代码已落盘且已通过 validate_html 后的收尾总结轮无需硬卡重试，直接平滑降级
                        if code_written_version > 0 and last_validate_ok:
                            break

                        # 模型层故障转移降级：主力遇到 429 限流或 5xx 过载时立即切换备用模型；超时/断流在原模型重试失败后切换
                        should_failover = (
                            fallback_llm_config is not None
                            and not using_fallback
                            and (
                                err_code in {"rate_limit", "upstream_5xx"}
                                or (err_code in {"timeout", "stream_drop"} and attempt >= _LLM_RETRY_ATTEMPTS)
                            )
                        )
                        if should_failover and fallback_llm_config is not None:
                            if err_code in {"rate_limit", "upstream_5xx"}:
                                _PRIMARY_COOLDOWN_UNTIL[primary_key_tuple] = time.monotonic() + _PRIMARY_COOLDOWN_SECONDS
                            old_model = active_llm_config.get("model")
                            active_llm_config = dict(fallback_llm_config)
                            active_client = self._create_client(active_llm_config)
                            using_fallback = True
                            logger.warning(
                                "agent_model_fallback project=%s step=%s reason=%s from_model=%s to_model=%s",
                                project_id,
                                step_idx,
                                err_code,
                                old_model,
                                active_llm_config.get("model"),
                            )
                            yield {
                                "type": "status",
                                "fallback_model": active_llm_config.get("model", ""),
                                "message": "神殿通道正忙，已自动为你切换备用神谕通道继续回应…",
                            }
                            continue

                        if attempt < max_attempts_per_step and err_code in {"timeout", "stream_drop", "rate_limit", "upstream_5xx"}:
                            await asyncio.sleep(0.05 if self._client_factory is not None else 1.2 * attempt)
                            continue
                        break

                if step_llm_error is not None:
                    err_code, _ = _classify_agent_error(step_llm_error)
                    if code_written_version > 0 and (last_validate_ok or any_tool_called):
                        logger.warning(
                            "agent_summary_degraded project=%s step=%s code=%s version=%s validated=%s",
                            project_id,
                            step_idx,
                            err_code,
                            code_written_version,
                            last_validate_ok,
                        )
                        val_note = "并通过静态校验" if last_validate_ok else ""
                        final_reply = f"已完成修改并保存为 v{code_written_version}{val_note}，你可以在右侧预览区直接体验；如需继续调整，随时告诉我。"
                        yield {"type": "assistant_delta", "content": final_reply}
                        break
                    raise step_llm_error

                out_preview = msg_content + "".join(
                    (tc.function.arguments or "") for tc in tool_calls_list
                )
                base_action = "fix_runtime" if is_runtime_fix else "chat"
                self._record_usage(
                    project_id=project_id,
                    model=active_llm_config["model"],
                    action=f"{base_action}_fallback" if using_fallback else base_action,
                    response=raw_response_for_usage,
                    messages=messages,
                    output_text=out_preview,
                )

                if reasoning and _is_user_readable_thought(reasoning):
                    yield {"type": "thinking", "content": reasoning}
                    steps_log.append({"type": "thinking", "content": reasoning[:600]})

                tool_calls = tool_calls_list
                assistant_content = msg_content

                if tool_calls:
                    any_tool_called = True
                    # 如有面向用户可读的中文伴随说明，再推送给用户作为过程思考
                    if assistant_content.strip() and _is_user_readable_thought(assistant_content):
                        yield {"type": "thinking", "content": assistant_content.strip()}
                        steps_log.append({"type": "thinking", "content": assistant_content.strip()[:400]})

                    # 将助手工具调用消息写入上下文（使用空字符串 "" 而非 None，确保兼容千问/Gemini/中转网关）
                    assistant_payload: dict[str, Any] = {
                        "role": "assistant",
                        "content": assistant_content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments or "{}",
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                    messages.append(assistant_payload)

                    step_had_mutation = False
                    for tc in tool_calls:
                        t_name = tc.function.name
                        raw_args = tc.function.arguments or "{}"
                        parse_failed = False
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                            if not isinstance(parsed_args, dict):
                                parsed_args = {}
                                parse_failed = True
                        except json.JSONDecodeError:
                            parsed_args = {}
                            parse_failed = True

                        args_preview = "参数过长被截断，准备改用局部修改" if parse_failed else _summarize_args(t_name, parsed_args)
                        yield {"type": "tool_call", "name": t_name, "args_preview": args_preview}
                        # 本地极速工具（读取/检索/校验）在真实运行时留 0.55s 展示动效，避免 1ms 一闪而过
                        if self._client_factory is None and not parse_failed and t_name in {"read_file", "search_code", "validate_html"}:
                            await asyncio.sleep(0.55)

                        ro_sig = (
                            (t_name, json.dumps(parsed_args, sort_keys=True, ensure_ascii=False))
                            if (not parse_failed and t_name in {"read_file", "search_code"})
                            else None
                        )
                        if parse_failed:
                            if t_name == "write_file":
                                truncation_hits += 1
                            if t_name == "write_file" and self.workspace_mgr.has_code(project_id):
                                tool_result = {
                                    "ok": False,
                                    "error": (
                                        "本次 write_file 的 JSON 参数因整文件过长被截断，未能写入。"
                                        "严禁继续整文件重写！请立即改用 patch_file(edits=[{old_str, new_str}, ...]) 仅替换需要改动的代码片段。"
                                    ),
                                    "summary": "整页内容过长已截断，自动切换为局部修改",
                                }
                            else:
                                tool_result = {
                                    "ok": False,
                                    "error": (
                                        "工具参数 JSON 解析失败（输出可能被截断或含非法转义）。"
                                        "请精简单次输出体积，若是在修改已有文件请改用 patch_file(edits=[...]) 局部替换。"
                                    ),
                                    "summary": "单次输出超长被截断，正在精简重试",
                                }
                            code_event = None
                        elif ro_sig is not None and ro_sig in seen_readonly_calls:
                            # 防重复空转：文件尚未改动却再次以完全相同参数读取/检索，直接提醒模型基于已有信息行动或回复
                            tool_result = {
                                "ok": True,
                                "cached": True,
                                "content": "（你刚才已获取过完全相同的读取/检索结果且文件尚未修改，请直接基于上文结果执行 patch_file 改动，或若无需修改请直接用中文回复用户，不要重复读取同一片段！）",
                                "summary": "复用刚读取的结果",
                            }
                            code_event = None
                        else:
                            tool_result, code_event = self._execute_tool(project_id, t_name, parsed_args)
                            if ro_sig is not None and tool_result.get("ok"):
                                seen_readonly_calls.add(ro_sig)
                        ok = bool(tool_result.get("ok", False))
                        summary = tool_result.get("summary", "执行完成" if ok else "执行失败")

                        if t_name in {"write_file", "patch_file"} and ok:
                            step_had_mutation = True
                            seen_readonly_calls.clear()

                        if t_name == "patch_file":
                            if not ok:
                                consecutive_patch_failures += 1
                                max_consecutive_patch_failures = max(
                                    max_consecutive_patch_failures, consecutive_patch_failures
                                )
                            else:
                                consecutive_patch_failures = 0

                        if t_name == "validate_html":
                            last_validate_ok = ok
                        elif code_event is not None:
                            last_validate_ok = False

                        yield {
                            "type": "tool_result",
                            "name": t_name,
                            "ok": ok,
                            "summary": summary,
                        }
                        steps_log.append(
                            {
                                "type": "tool",
                                "name": t_name,
                                "args_preview": args_preview,
                                "ok": ok,
                                "summary": summary,
                            }
                        )

                        if code_event is not None:
                            code_written_version = int(code_event.get("version") or code_written_version)
                            yield code_event

                        if not step_had_mutation and step_idx >= step_limit - 2 and code_written_version == 0:
                            tool_result["hint"] = (
                                f"【步数预警】本轮仅剩最后 {max(1, step_limit - step_idx)} 步，严禁继续只读探索！"
                                "请立刻基于已掌握的代码区间调用 patch_file(edits=[...]) 落实修改（能先改完的先保存），随后回复用户。"
                            )
                        elif not step_had_mutation and consecutive_readonly_steps >= 3 and t_name in {"read_file", "search_code"}:
                            tool_result["hint"] = (
                                "你已连续只读探索多步：若还需看其他区间请在同一轮并行读取，并尽快基于已有信息用 patch_file 完成修改；若用户并非要求改码，请直接中文回复结束本轮。"
                            )

                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(tool_result, ensure_ascii=False),
                            }
                        )

                    if step_had_mutation:
                        consecutive_readonly_steps = 0
                    else:
                        consecutive_readonly_steps += 1

                    # 仅在发生文件改写后折叠改写前的过期观察，绝不破坏当前轮次多片段只读记忆
                    if step_had_mutation:
                        _compact_stale_turn_observations(messages)

                    if step_idx < step_limit:
                        yield {"type": "status", "message": "Pythia 正在继续完善细节…"}
                    continue

                # 无工具调用：说明模型给出了最终答复
                if not any_tool_called:
                    extracted_html, cleaned_text = _extract_html_fallback(assistant_content)
                    if extracted_html:
                        res = self.workspace_mgr.write_code(project_id, extracted_html, summary="生成初始版本")
                        val = self.workspace_mgr.validate_html(extracted_html)
                        last_validate_ok = bool(val.get("ok"))
                        yield {
                            "type": "tool_call",
                            "name": "write_file",
                            "args_preview": f"保存作品内容（{res['line_count']} 行）",
                        }
                        yield {
                            "type": "tool_result",
                            "name": "write_file",
                            "ok": True,
                            "summary": f"已保存为 v{res['version']}",
                        }
                        code_written_version = int(res.get("version") or code_written_version)
                        yield {
                            "type": "code_updated",
                            "version": res["version"],
                            "line_count": res["line_count"],
                            "summary": "生成初始版本",
                        }
                        yield {
                            "type": "tool_result",
                            "name": "validate_html",
                            "ok": val["ok"],
                            "summary": "校验通过" if val["ok"] else "；".join(val["errors"][:2]),
                        }
                        steps_log.append(
                            {
                                "type": "tool",
                                "name": "write_file",
                                "args_preview": f"保存作品内容（{res['line_count']} 行）",
                                "ok": True,
                                "summary": f"已保存为 v{res['version']}",
                            }
                        )
                        final_reply = cleaned_text or "已为你生成并保存页面，可在右侧预览区直接体验！"
                    else:
                        final_reply = assistant_content.strip() or "已完成处理。"
                else:
                    final_reply = assistant_content.strip() or "已完成修改并保存到工作区，请在右侧预览区查看效果。"

                yield {"type": "assistant_delta", "content": final_reply}
                break
            else:
                if code_written_version > 0:
                    final_reply = (
                        f"本轮已为你完成主要修改并保存为 v{code_written_version}，可在右侧预览区先体验效果；"
                        "如果还有尚未覆盖的细节，回复「继续」我会接着完善。"
                    )
                else:
                    final_reply = (
                        "这次需要同时改动的模块比较多，Pythia 已定位完主要代码位置但本轮步数已用尽，尚未写入新版本。"
                        "建议将需求拆成 2～3 条分批发送（例如先改角色技能与掉落，再改地图陷阱与 Boss），修改会更快更稳。"
                    )
                yield {"type": "assistant_delta", "content": final_reply}

            # 复杂任务第 3 阶段 / 简单任务运行时自适应升级（Runtime Escalation）：
            # 若复杂任务产出代码，或简单任务中途遇到截断 / patch 连续受阻 / 实际静态校验未通过，自动拉起质检修复师兜底
            actual_html_invalid = False
            if complexity == "simple" and code_written_version > 0 and not last_validate_ok:
                latest_code = self.workspace_mgr.read_code(project_id, with_line_numbers=False)
                actual_html_invalid = not bool(self.workspace_mgr.validate_html(latest_code).get("ok", True))
            should_escalate_review = (
                complexity == "simple"
                and code_written_version > 0
                and (actual_html_invalid or truncation_hits >= 1 or max_consecutive_patch_failures >= 2)
            )
            if (complexity == "complex" and code_written_version > 0) or should_escalate_review:
                if should_escalate_review:
                    logger.info(
                        "agent_runtime_escalated project=%s validated=%s trunc=%s patch_fail=%s",
                        project_id,
                        last_validate_ok,
                        truncation_hits,
                        max_consecutive_patch_failures,
                    )
                    yield {
                        "type": "status",
                        "role": "reviewer",
                        "escalated": True,
                        "message": "神殿复核：察觉几处细微瑕疵，Pythia 正在自动润色修补…",
                    }
                else:
                    yield {
                        "type": "status",
                        "role": "reviewer",
                        "message": "神殿复核：Pythia 正在逐条校验细节…",
                    }
                review_notes: list[str] = []
                async for rev_evt in self._run_reviewer(
                    client=active_client,
                    project_id=project_id,
                    plan_text=plan_text,
                    llm_config=active_llm_config,
                    using_fallback=using_fallback,
                ):
                    if rev_evt.get("type") == "_review_note":
                        review_notes.append(str(rev_evt.get("content") or ""))
                        continue
                    if rev_evt.get("type") == "code_updated":
                        code_written_version = int(rev_evt.get("version") or code_written_version)
                    elif rev_evt.get("type") == "tool_result":
                        steps_log.append(
                            {
                                "type": "tool",
                                "name": rev_evt.get("name", "patch_file"),
                                "args_preview": "复核润色",
                                "ok": bool(rev_evt.get("ok", True)),
                                "summary": rev_evt.get("summary", ""),
                            }
                        )
                    yield rev_evt
                if review_notes:
                    final_reply = f"{final_reply}\n\n**复核补充**：{review_notes[-1]}"
                    yield {"type": "assistant_delta", "content": final_reply}

            # 关键：正常完成时必须在离开 try 块前落盘并标记 saved_assistant=True，
            # 否则 finally 会在正常退出时误判为“收尾阶段意外中断”并覆盖正式回复！
            current_meta = self.workspace_mgr.get_meta(project_id)
            if not saved_assistant:
                self.workspace_mgr.append_message(project_id, "assistant", final_reply, steps=steps_log)
                saved_assistant = True
            yield {
                "type": "done",
                "reply": final_reply,
                "version": current_meta.get("current_version", 0),
                "title": current_meta.get("title", "未命名项目"),
            }

        except (asyncio.CancelledError, GeneratorExit) as exc:
            terminal_error_code, terminal_error_zh = _classify_agent_error(exc)
            logger.warning(
                "agent_stream_cancelled project=%s step=%s code=%s written_v=%s validated=%s",
                project_id,
                step_idx,
                terminal_error_code,
                code_written_version,
                last_validate_ok,
            )
            raise
        except Exception as exc:
            terminal_error_code, terminal_error_zh = _classify_agent_error(exc)
            logger.exception(
                "agent_stream_error project=%s step=%s code=%s written_v=%s validated=%s",
                project_id,
                step_idx,
                terminal_error_code,
                code_written_version,
                last_validate_ok,
            )
            error_msg = f"{terminal_error_zh}（{terminal_error_code}）：{exc}"
            yield {"type": "error", "code": terminal_error_code, "message": error_msg}
            return
        finally:
            # 仅在异常/连接断开导致正常落盘未执行时触发兜底持久化，保证任何失败均可追溯且不留空白记录
            if not saved_assistant:
                reason_code = terminal_error_code or "client_disconnect"
                reason_zh = terminal_error_zh or "连接意外中断"
                if code_written_version > 0:
                    fallback_msg = (
                        f"已为你生成并保存作品（v{code_written_version}），可在右侧直接体验。"
                        f"（收尾阶段发生异常：{reason_zh} [{reason_code}]，如有需要可直接继续提出修改意见。）"
                    )
                else:
                    fallback_msg = (
                        f"本次处理未能完成（{reason_zh} [{reason_code}]）。"
                        "你可以直接点击「重新发送原需求」或补充精简后的修改要求继续。"
                    )
                try:
                    self.workspace_mgr.append_message(project_id, "assistant", fallback_msg, steps=steps_log)
                    saved_assistant = True
                except Exception:
                    logger.exception("agent_fallback_persist_failed project=%s code=%s", project_id, reason_code)

    async def polish_prompt(
        self,
        raw_prompt: str,
        mode: str,
        llm_config: dict[str, str],
    ) -> str:
        if not llm_config.get("api_key") and self._client_factory is None:
            raise ValueError("尚未配置大模型 API Key，请先在右上角「模型配置」中填写。")
        client = self._create_client(llm_config)
        mode_hint = {"game": "H5 小游戏", "app": "轻量 Web App / 工具"}.get(mode, "自动识别类型（小游戏或轻量 App）")
        polish_msgs = [
            {"role": "system", "content": POLISH_SYSTEM_PROMPT},
            {"role": "user", "content": f"目标类型：{mode_hint}\n原始需求：{raw_prompt.strip()}"},
        ]
        response = await client.chat.completions.create(
            model=llm_config["model"],
            messages=polish_msgs,
            temperature=0.5,
        )
        out_text = (response.choices[0].message.content or "").strip()
        self._record_usage(
            project_id="polish",
            model=llm_config["model"],
            action="polish",
            response=response,
            messages=polish_msgs,
            output_text=out_text,
        )
        return out_text or raw_prompt.strip()
