"""Delphi Coding Agent 真实模型基准测试（效率 / 速度 / 产出质量）。

用法（需要 .env 中配置真实 LLM_API_KEY，会消耗少量额度）：
  python tests/agent_benchmark.py [--root <独立工作区目录>] [--quick]

对每个场景记录：首事件延迟、首个工具动效延迟、总耗时、LLM 轮数、工具调用序列、
Token 用量、validate_html 结果、产出行数/字节、内联脚本 node --check 语法检查、
以及按模式的需求覆盖清单（viewport / localStorage / e.code / 触控 / 无 alert 等）。
结果写入 <root>/_benchmark.json 并打印汇总表。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app.agent import CodingAgent  # noqa: E402
from app.config import resolve_llm_config  # noqa: E402
from app.usage import UsageTracker  # noqa: E402
from app.workspace import WorkspaceManager  # noqa: E402

SCENARIOS = [
    {"key": "game_new", "mode": "game", "prompt": "做一个打地鼠小游戏，有计时和最高分"},
    {"key": "app_new", "mode": "app", "prompt": "做一个记账本，可以记录收入支出并按分类统计"},
    {"key": "game_iterate", "mode": "game", "prompt": "把背景改成深蓝色，并加一个简单/困难难度选择", "base": "game_new"},
]

CHECKS = {
    "common": {
        "viewport": r'name=["\']viewport',
        "无原生 alert": None,  # 特殊处理
        "localStorage 持久化": r"localStorage",
        "localStorage try/catch": r"try\s*\{[^}]*localStorage",
    },
    "game": {
        "键盘 e.code 兼容": r"\.code\b",
        "触控操作": r"touchstart|pointerdown|touchend",
        "requestAnimationFrame/定时循环": r"requestAnimationFrame|setInterval",
        "暂停/重开": r"暂停|pause|重新开始|再来|restart",
        "最高分": r"最高|best|high",
    },
    "app": {
        "示例数据": r"(示例|sample|seed|默认).{0,40}|\[\s*\{",
        "删除操作": r"删除|delete|remove",
        "统计": r"统计|合计|总计|total|sum",
    },
}


def inline_script_syntax(html: str) -> tuple[bool, str]:
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html, re.IGNORECASE)
    if not scripts:
        return True, "无内联脚本"
    tmp = Path(tempfile.mkdtemp(prefix="bench_js_"))
    try:
        for i, s in enumerate(scripts):
            f = tmp / f"s{i}.js"
            f.write_text(s, encoding="utf-8")
            r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
            if r.returncode != 0:
                return False, (r.stderr or "").strip().splitlines()[-1][:160]
        return True, f"{len(scripts)} 段内联脚本语法通过"
    except FileNotFoundError:
        return True, "未安装 node，跳过"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def coverage(html: str, mode: str) -> dict[str, bool]:
    res: dict[str, bool] = {}
    for group in ("common", mode):
        for name, pat in CHECKS.get(group, {}).items():
            if pat is None:
                res[name] = "alert(" not in html
            else:
                res[name] = bool(re.search(pat, html, re.IGNORECASE))
    return res


async def run_scenario(agent: CodingAgent, ws: WorkspaceManager, usage: UsageTracker, sc: dict, pid: str, llm: dict) -> dict:
    before = usage.get_summary()
    t0 = time.perf_counter()
    first_evt = first_activity = None
    tools: list[str] = []
    tool_fail = 0
    llm_rounds = 0
    err = None
    async for evt in agent.run_stream(pid, sc["prompt"], sc["mode"], llm):
        now = time.perf_counter() - t0
        first_evt = first_evt if first_evt is not None else now
        et = evt.get("type")
        if et == "activity" and first_activity is None:
            first_activity = now
        elif et == "tool_call":
            tools.append(evt["name"])
        elif et == "tool_result" and not evt.get("ok"):
            tool_fail += 1
        elif et == "error":
            err = evt.get("message")
    total = time.perf_counter() - t0
    after = usage.get_summary()
    llm_rounds = after["total_calls"] - before["total_calls"]
    tokens = after["total_tokens"] - before["total_tokens"]
    html = ws.read_code(pid)
    val = ws.validate_html(html) if html else {"ok": False, "errors": ["无产出"], "warnings": []}
    syn_ok, syn_msg = inline_script_syntax(html) if html else (False, "无产出")
    cov = coverage(html, sc["mode"]) if html else {}
    return {
        "scenario": sc["key"],
        "project_id": pid,
        "prompt": sc["prompt"],
        "error": err,
        "ttfe_s": round(first_evt or 0, 2),
        "first_tool_activity_s": round(first_activity, 2) if first_activity is not None else None,
        "total_s": round(total, 1),
        "llm_rounds": llm_rounds,
        "tools": tools,
        "tool_failures": tool_fail,
        "used_patch": "patch_file" in tools,
        "tokens": tokens,
        "lines": len(html.splitlines()),
        "bytes": len(html.encode("utf-8")),
        "validate_ok": val["ok"],
        "validate_errors": val["errors"],
        "validate_warnings": val["warnings"],
        "js_syntax_ok": syn_ok,
        "js_syntax_msg": syn_msg,
        "coverage": cov,
        "coverage_rate": round(sum(cov.values()) / len(cov), 2) if cov else 0,
        "title": ws.get_meta(pid).get("title"),
    }


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="")
    ap.add_argument("--quick", action="store_true", help="只跑第一个场景")
    args = ap.parse_args()
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="delphi_bench_"))
    root.mkdir(parents=True, exist_ok=True)
    llm = resolve_llm_config()
    if not llm["api_key"]:
        print("未配置 LLM_API_KEY，无法进行真实基准测试")
        return 2
    ws = WorkspaceManager(root_dir=root)
    usage = UsageTracker(root_dir=root)
    agent = CodingAgent(ws, usage_tracker=usage)
    results: list[dict] = []
    pids: dict[str, str] = {}
    for sc in SCENARIOS[:1] if args.quick else SCENARIOS:
        pid = pids[sc["base"]] if sc.get("base") else ws.create_project(title="未命名项目", mode=sc["mode"])["id"]
        print(f"→ 运行场景 {sc['key']} ({llm['model']}) …", flush=True)
        res = await run_scenario(agent, ws, usage, sc, pid, llm)
        pids[sc["key"]] = pid
        results.append(res)
        print(json.dumps({k: res[k] for k in ("scenario", "total_s", "first_tool_activity_s", "llm_rounds", "tools", "tokens", "lines", "validate_ok", "js_syntax_ok", "coverage_rate", "error")}, ensure_ascii=False), flush=True)
    (root / "_benchmark.json").write_text(json.dumps({"model": llm["model"], "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n基准结果已写入 {root / '_benchmark.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
