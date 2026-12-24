from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any
import uuid

from app.config import WORKSPACES_DIR

_PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_GENERIC_HTML_TITLES = {
    "document", "untitled", "index", "app", "web app", "game", "mini game",
    "html", "page", "delphi", "my app", "my game", "新页面", "未命名", "未命名项目",
}
_PROMPT_PREFIX_RE = re.compile(
    r"^(?:请(?:你)?|麻烦(?:你)?|帮我|给我|我要|我想|想要|能否|可以|请你帮我|帮我做|做一?[个款套份]|写一?[个款套份]|生成一?[个款套份]?|制作一?[个款套份]?|设计一?[个款套份]?|开发一?[个款套份]?|创建一?[个款套份]?|实现一?[个款套份]?|build\s+(?:me\s+)?a?\s*|make\s+(?:me\s+)?a?\s*|create\s+a?\s*)",
    re.IGNORECASE,
)
_PROMPT_PHRASE_RE = re.compile(r"(?:类型的?|之类的?|相关的?|风格的?)(?:软件|程序|应用|工具|网页|页面|小游戏|游戏)$")


def _looks_like_prompt_title(title: str) -> bool:
    t = (title or "").strip()
    if not t or t in {"未命名项目", "新项目", "我的作品"}:
        return True
    if _PROMPT_PREFIX_RE.search(t) or _PROMPT_PHRASE_RE.search(t):
        return True
    if len(t) >= 18 and any(tok in t for tok in ("帮我", "做一个", "做个", "写一个", "生成", "实现一个", "软件", "需要一个")):
        return True
    return False


def _extract_html_title(html_content: str) -> str:
    if not html_content:
        return ""
    for pat in (r"<title[^>]*>(.*?)</title>", r"<h1[^>]*>(.*?)</h1>"):
        m = re.search(pat, html_content, re.IGNORECASE | re.DOTALL)
        if not m:
            continue
        raw = re.sub(r"<[^>]+>", " ", m.group(1))
        clean = re.sub(r"\s+", " ", html.unescape(raw)).strip(" -—·|•:：")
        # 去掉开头的纯符号/装饰字符
        clean = re.sub(r"^[^\w\u4e00-\u9fff]+", "", clean).strip()
        if not clean or clean.lower() in _GENERIC_HTML_TITLES or len(clean) < 2:
            continue
        return clean[:32].strip()
    return ""


def clean_prompt_title(prompt_text: str) -> str:
    """将口语化 prompt 清洗为简洁的项目初始名称（生成 HTML 后会进一步同步 <title>）。"""
    s = re.sub(r"\s+", " ", (prompt_text or "")).strip()
    for _ in range(3):
        nxt = _PROMPT_PREFIX_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    s = re.split(r"[，,。！？!?\n]", s, maxsplit=1)[0].strip()
    s = _PROMPT_PHRASE_RE.sub("", s).strip()
    s = re.sub(r"^(?:一个|一款|一套|一份|个|款)\s*", "", s).strip()
    return (s[:20].strip() if s else "") or "未命名项目"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class WorkspaceError(ValueError):
    """工作区参数或状态错误。"""


class WorkspaceManager:
    """管理每个项目的隔离工作区（代码、版本快照、对话记录与发布产物）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _project_dir(self, project_id: str) -> Path:
        if not project_id or not _PROJECT_ID_RE.match(project_id):
            raise WorkspaceError(f"非法的项目 ID: {project_id!r}")
        pdir = (self.root_dir / project_id).resolve()
        root_resolved = self.root_dir.resolve()
        if root_resolved not in pdir.parents:
            raise WorkspaceError("非法路径访问")
        return pdir

    def _ensure_exists(self, project_id: str) -> Path:
        pdir = self._project_dir(project_id)
        if not (pdir / "meta.json").is_file():
            raise FileNotFoundError(f"项目不存在: {project_id}")
        return pdir

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_json(self, path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        with self._lock:
            tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)

    def list_projects(
        self,
        owner_id: str | None = None,
        include_unowned: bool = False,
    ) -> list[dict[str, Any]]:
        projects: list[dict[str, Any]] = []
        for entry in self.root_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("_"):
                continue
            meta_file = entry / "meta.json"
            if meta_file.is_file():
                try:
                    meta = self._read_json(meta_file, {})
                except json.JSONDecodeError:
                    continue
                if owner_id is not None:
                    proj_owner = (meta.get("owner_id") or "").strip()
                    if proj_owner != owner_id and not (include_unowned and not proj_owner):
                        continue
                projects.append(meta)
        projects.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
        return projects

    def create_project(
        self,
        title: str = "未命名项目",
        mode: str = "auto",
        owner_id: str = "",
    ) -> dict[str, Any]:
        project_id = uuid.uuid4().hex[:12]
        pdir = self._project_dir(project_id)
        (pdir / "versions").mkdir(parents=True, exist_ok=True)
        (pdir / "published").mkdir(parents=True, exist_ok=True)

        now = _now_iso()
        clean_mode = mode if mode in {"auto", "game", "app"} else "auto"
        meta: dict[str, Any] = {
            "id": project_id,
            "title": (title or "未命名项目").strip()[:60],
            "mode": clean_mode,
            "owner_id": (owner_id or "").strip()[:64],
            "created_at": now,
            "updated_at": now,
            "current_version": 0,
            "versions": [],
            "published_at": None,
            "public_url": None,
        }
        self._write_json(pdir / "meta.json", meta)
        self._write_json(pdir / "messages.json", [])
        return meta

    def claim_guest_projects(
        self,
        guest_id: str,
        user_id: str,
        include_unowned: bool = True,
    ) -> list[str]:
        """将当前访客创建的本地项目（及历史无归属项目）认领到刚登录/注册的账号名下。"""
        clean_guest = (guest_id or "").strip()
        clean_user = (user_id or "").strip()
        if not clean_user:
            return []
        claimed: list[str] = []
        for entry in self.root_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("_"):
                continue
            meta_file = entry / "meta.json"
            if not meta_file.is_file():
                continue
            try:
                meta = self._read_json(meta_file, {})
            except json.JSONDecodeError:
                continue
            proj_owner = (meta.get("owner_id") or "").strip()
            should_claim = (clean_guest and proj_owner == clean_guest) or (
                include_unowned and not proj_owner
            )
            if should_claim:
                meta["owner_id"] = clean_user
                self._write_json(meta_file, meta)
                claimed.append(meta.get("id", entry.name))
        return claimed

    def can_access_project(self, project_id: str, actor_id: str | None) -> bool:
        """多用户与访客隔离校验：已有归属的项目仅允许归属本人访问/修改（禁止省略身份头绕过）。"""
        meta = self.get_meta(project_id)
        proj_owner = (meta.get("owner_id") or "").strip()
        if not proj_owner:
            return True
        clean_actor = (actor_id or "").strip()
        if not clean_actor:
            return False
        return clean_actor == proj_owner

    def delete_project(self, project_id: str) -> bool:
        pdir = self._project_dir(project_id)
        if not pdir.exists():
            return False
        shutil.rmtree(pdir)
        return True

    def get_meta(self, project_id: str) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        return self._read_json(pdir / "meta.json", {})

    def update_meta(self, project_id: str, **updates: Any) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        meta = self._read_json(pdir / "meta.json", {})
        meta.update(updates)
        meta["updated_at"] = _now_iso()
        self._write_json(pdir / "meta.json", meta)
        return meta

    def get_messages(self, project_id: str) -> list[dict[str, Any]]:
        pdir = self._ensure_exists(project_id)
        return self._read_json(pdir / "messages.json", [])

    MAX_RETAINED_VERSIONS = 3  # 仅保留当前版本 + 最多前 2 个历史版本（共 3 份快照）

    def _prune_old_versions(self, pdir: Path, meta: dict[str, Any]) -> bool:
        """裁剪过旧版本记录与磁盘上的 versions/v*.html 文件，仅保留最新 MAX_RETAINED_VERSIONS 个。"""
        versions = list(meta.get("versions") or [])
        changed = False
        if len(versions) > self.MAX_RETAINED_VERSIONS:
            versions = sorted(versions, key=lambda item: int(item.get("version", 0)))[-self.MAX_RETAINED_VERSIONS :]
            meta["versions"] = versions
            changed = True
        keep_nums = {int(item.get("version", 0)) for item in versions}
        vdir = pdir / "versions"
        if vdir.is_dir():
            files = []
            for vf in vdir.glob("v*.html"):
                m = re.fullmatch(r"v(\d+)\.html", vf.name)
                if m:
                    files.append((int(m.group(1)), vf))
            if not keep_nums and len(files) > self.MAX_RETAINED_VERSIONS:
                files.sort(key=lambda x: x[0])
                keep_nums = {num for num, _ in files[-self.MAX_RETAINED_VERSIONS :]}
            for num, vf in files:
                if keep_nums and num not in keep_nums:
                    try:
                        vf.unlink()
                        changed = True
                    except OSError:
                        pass
        return changed

    def get_project(self, project_id: str) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        meta = self._read_json(pdir / "meta.json", {})
        if self._prune_old_versions(pdir, meta):
            self._write_json(pdir / "meta.json", meta)
        messages = self._read_json(pdir / "messages.json", [])
        index_file = pdir / "index.html"
        code = index_file.read_text(encoding="utf-8") if index_file.is_file() else ""
        return {
            "meta": meta,
            "messages": messages,
            "code": code,
        }

    def append_message(
        self,
        project_id: str,
        role: str,
        content: str,
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        messages = self._read_json(pdir / "messages.json", [])
        record: dict[str, Any] = {
            "role": role,
            "content": content,
            "created_at": _now_iso(),
        }
        if steps:
            record["steps"] = steps
        messages.append(record)
        self._write_json(pdir / "messages.json", messages)
        self.update_meta(project_id)
        return record

    def has_code(self, project_id: str) -> bool:
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        return index_file.is_file() and bool(index_file.read_text(encoding="utf-8").strip())

    def read_code(self, project_id: str, with_line_numbers: bool = False) -> str:
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        if not index_file.is_file():
            return ""
        content = index_file.read_text(encoding="utf-8")
        if not with_line_numbers:
            return content
        lines = content.splitlines()
        return "\n".join(f"{idx:4d} | {line}" for idx, line in enumerate(lines, start=1))

    @staticmethod
    def extract_code_outline(html_content: str) -> str:
        """
        零成本纯 Python 提取大文件单页 HTML 的结构大纲（过滤海量 CSS/SVG 静态噪音）：
        - 标注 <head> / <style> / <body> / <script> 区块起止行；
        - 列出 <body> 关键 DOM 区块 ID；
        - 列出 <script> 全局状态/配置常量、事件钩子/派发器与全部 function/class/顶层箭头函数行号索引。
        """
        lines = (html_content or "").splitlines()
        total_lines = len(lines)
        total_bytes = len((html_content or "").encode("utf-8"))

        style_ranges: list[tuple[int, int]] = []
        script_ranges: list[tuple[int, int]] = []
        body_start: int | None = None
        body_end: int | None = None

        in_style = False
        style_s = 0
        in_script = False
        script_s = 0

        for idx, raw in enumerate(lines, start=1):
            low = raw.lower()
            if body_start is None and re.search(r"<body\b", low):
                body_start = idx
            if re.search(r"</body\s*>", low):
                body_end = idx

            if not in_style and re.search(r"<style\b", low):
                style_s = idx
                in_style = True
                if re.search(r"</style\s*>", low):
                    style_ranges.append((style_s, idx))
                    in_style = False
            elif in_style and re.search(r"</style\s*>", low):
                style_ranges.append((style_s, idx))
                in_style = False

            if not in_script and re.search(r"<script\b", low):
                # 忽略外链 CDN <script src="...">...</script> 的空单行，保留内联逻辑脚本
                has_src = bool(re.search(r"<script\b[^>]*\bsrc\s*=", low))
                if not has_src:
                    script_s = idx
                    in_script = True
                    if re.search(r"</script\s*>", low):
                        if idx > script_s:
                            script_ranges.append((script_s, idx))
                        in_script = False
            elif in_script and re.search(r"</script\s*>", low):
                script_ranges.append((script_s, idx))
                in_script = False

        if in_style:
            style_ranges.append((style_s, total_lines))
        if in_script:
            script_ranges.append((script_s, total_lines))

        def _in_ranges(ln: int, ranges: list[tuple[int, int]]) -> bool:
            return any(s <= ln <= e for s, e in ranges)

        # 1) 提取 <body> 中的主要 DOM 区块 ID（跳过 <style> / <script> / <svg> 内部细节）
        dom_ids: list[str] = []
        seen_ids: set[str] = set()
        in_svg = False
        b_start = body_start or 1
        b_end = body_end or total_lines
        dom_tag_re = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)\b[^>]*\bid\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
        for idx in range(b_start, min(b_end, total_lines) + 1):
            raw = lines[idx - 1]
            low = raw.lower()
            if _in_ranges(idx, style_ranges) or _in_ranges(idx, script_ranges):
                continue
            if "<svg" in low:
                in_svg = True
            if in_svg:
                if "</svg>" in low:
                    in_svg = False
                continue
            for tag, elem_id in dom_tag_re.findall(raw):
                if elem_id in seen_ids:
                    continue
                seen_ids.add(elem_id)
                dom_ids.append(f"L{idx} <{tag.lower()} id=\"{elem_id}\">")
                if len(dom_ids) >= 36:
                    break
            if len(dom_ids) >= 36:
                break

        # 2) 提取 <script> 内的全局状态/配置常量、事件钩子、函数与类定义
        state_items: list[str] = []
        hook_items: list[str] = []
        fn_items: list[str] = []

        re_state = re.compile(
            r"^\s{0,4}(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(\{|\[|new\s+(?:Map|Set|AudioContext)|document\.getElementById)"
        )
        re_fn = re.compile(r"^\s{0,6}(?:export\s+)?(async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)]{0,80})\)")
        re_class = re.compile(r"^\s{0,6}(?:export\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")
        re_arrow = re.compile(
            r"^\s{0,4}(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]{0,80}\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
        )
        re_hook = re.compile(
            r"\b(on[A-Z][A-Za-z0-9_]*|emit(?:Event|Hook)?|dispatch(?:Event|Hook)?|trigger(?:Hook|Skill|Event)|registerHook|EventBus|HOOKS|EVENTS)\b"
        )

        for s_start, s_end in script_ranges:
            for idx in range(s_start + 1, min(s_end, total_lines)):
                raw = lines[idx - 1]
                stripped = raw.strip()
                if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
                    continue

                m_class = re_class.match(raw)
                if m_class:
                    fn_items.append(f"L{idx} class {m_class.group(1)}")
                    continue

                m_fn = re_fn.match(raw)
                if m_fn:
                    prefix = "async " if m_fn.group(1) else ""
                    name = m_fn.group(2)
                    params = m_fn.group(3).strip()
                    sig = f"L{idx} {prefix}function {name}({params})"
                    fn_items.append(sig)
                    if re_hook.search(name) and len(hook_items) < 25:
                        hook_items.append(sig)
                    continue

                m_arrow = re_arrow.match(raw)
                if m_arrow:
                    name = m_arrow.group(1)
                    sig = f"L{idx} const {name} = (...) =>"
                    fn_items.append(sig)
                    if re_hook.search(name) and len(hook_items) < 25:
                        hook_items.append(sig)
                    continue

                m_state = re_state.match(raw)
                if m_state and len(state_items) < 35:
                    var_name = m_state.group(1)
                    kind = m_state.group(2)
                    preview = stripped[:90] + ("…" if len(stripped) > 90 else "")
                    state_items.append(f"L{idx} {var_name} ({kind}...) | {preview}")
                    if re_hook.search(var_name) and len(hook_items) < 25:
                        hook_items.append(f"L{idx} {var_name}")
                    continue

                if len(hook_items) < 25 and re_hook.search(stripped) and (
                    ":" in stripped or "function" in stripped or "=>" in stripped
                ):
                    hook_items.append(f"L{idx} {stripped[:85]}")

        out: list[str] = [
            f"# index.html 结构大纲（共 {total_lines} 行 / {total_bytes:,} 字节，已过滤 CSS/SVG 静态噪音）",
            "",
            "## 1. 文档区块行号范围",
        ]
        if style_ranges:
            style_desc = ", ".join(f"L{s}-L{e} ({e - s + 1}行)" for s, e in style_ranges)
            out.append(f"- <style> 样式区块：{style_desc}")
        if body_start is not None:
            out.append(f"- <body> 主体区域：L{body_start}-L{body_end or total_lines}")
        if script_ranges:
            script_desc = ", ".join(f"L{s}-L{e} ({e - s + 1}行)" for s, e in script_ranges)
            out.append(f"- <script> 逻辑区块：{script_desc}")

        if dom_ids:
            out.append("")
            out.append(f"## 2. DOM 主要区块 ID（{len(dom_ids)} 处）")
            out.extend(f"- {item}" for item in dom_ids)

        if state_items:
            out.append("")
            out.append(f"## 3. 全局状态与配置常量（{len(state_items)} 处）")
            out.extend(f"- {item}" for item in state_items)

        if hook_items:
            out.append("")
            out.append(f"## 4. 核心事件钩子 / 派发器线索（{len(hook_items)} 处）")
            out.extend(f"- {item}" for item in hook_items)

        if fn_items:
            shown_fns = fn_items[:90]
            out.append("")
            extra = f"（展示前 {len(shown_fns)} / 共 {len(fn_items)} 个）" if len(fn_items) > len(shown_fns) else f"（共 {len(fn_items)} 个）"
            out.append(f"## 5. 函数与类索引 {extra}")
            out.extend(f"- {item}" for item in shown_fns)

        out.append("")
        out.append(
            "💡 使用指南：请先用 search_code(query) 定位目标函数、共享状态字段（如 hand/hp/phase）的全部引用处，"
            "再用 read_file(start_line=..., end_line=...) 精准切片读取需要修改的代码区间，最后一次性用 patch_file(edits=[...]) 局部提交。"
        )
        return "\n".join(out)

    def search_code(
        self,
        project_id: str,
        query: str,
        *,
        context_lines: int = 3,
        max_matches: int = 25,
        case_sensitive: bool = False,
    ) -> dict[str, Any]:
        """在当前项目 index.html 中按关键词/符号名检索全部引用位置（类似 IDE Find All References）。"""
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        if not index_file.is_file():
            return {"ok": False, "error": "当前项目尚未生成 index.html。", "summary": "尚未生成页面"}

        q = (query or "").strip()
        if not q:
            return {"ok": False, "error": "query 不能为空，请提供要检索的函数名、状态字段或关键字。", "summary": "检索关键词为空"}

        ctx = max(0, min(8, int(context_lines if context_lines is not None else 3)))
        limit = max(1, min(40, int(max_matches if max_matches is not None else 25)))

        raw = index_file.read_text(encoding="utf-8")
        lines = raw.splitlines()
        total_lines = len(lines)

        needle = q if case_sensitive else q.lower()
        hit_indices: list[int] = []
        for idx, line in enumerate(lines, start=1):
            hay = line if case_sensitive else line.lower()
            if needle in hay:
                hit_indices.append(idx)

        total_matches = len(hit_indices)
        if total_matches == 0:
            return {
                "ok": True,
                "query": q,
                "total_matches": 0,
                "shown_matches": 0,
                "total_lines": total_lines,
                "match_lines": [],
                "content": f"未在 index.html（共 {total_lines} 行）中找到与「{q}」匹配的代码。",
                "summary": f"未找到「{q}」的引用",
            }

        shown_hits = hit_indices[:limit]
        hit_set = set(shown_hits)
        # 合并重叠上下文窗口，避免相邻命中重复输出源码行
        windows: list[tuple[int, int]] = []
        for ln in shown_hits:
            s = max(1, ln - ctx)
            e = min(total_lines, ln + ctx)
            if windows and s <= windows[-1][1] + 1:
                windows[-1] = (windows[-1][0], max(windows[-1][1], e))
            else:
                windows.append((s, e))

        blocks: list[str] = []
        total_chars = 0
        max_chars = 12_000
        truncated = False
        for w_start, w_end in windows:
            chunk_lines = [f"--- L{w_start}-L{w_end} ---"]
            for ln in range(w_start, w_end + 1):
                mark = ">>>" if ln in hit_set else "   "
                chunk_lines.append(f"{mark} {ln:4d} | {lines[ln - 1]}")
            block_str = "\n".join(chunk_lines)
            if total_chars + len(block_str) > max_chars and blocks:
                truncated = True
                break
            blocks.append(block_str)
            total_chars += len(block_str) + 2

        header = f"检索「{q}」：共命中 {total_matches} 处（行号：{', '.join(str(x) for x in shown_hits)}"
        if total_matches > len(shown_hits):
            header += f" … 仅展示前 {len(shown_hits)} 处"
        header += "）"
        if truncated:
            header += "（部分片段因长度上限已截断，请缩小关键词或用 read_file 按行读取）"

        return {
            "ok": True,
            "query": q,
            "total_matches": total_matches,
            "shown_matches": len(shown_hits),
            "total_lines": total_lines,
            "match_lines": shown_hits,
            "content": header + "\n\n" + "\n\n".join(blocks),
            "summary": f"检索「{q}」命中 {total_matches} 处（L{shown_hits[0]} 等）",
        }

    def write_code(
        self,
        project_id: str,
        html_content: str,
        summary: str = "更新代码",
    ) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        content = html_content.strip()
        if not content:
            raise WorkspaceError("HTML 内容不能为空")

        index_file = pdir / "index.html"
        index_file.write_text(content, encoding="utf-8")

        meta = self._read_json(pdir / "meta.json", {})
        next_version = int(meta.get("current_version", 0)) + 1
        version_file = pdir / "versions" / f"v{next_version}.html"
        version_file.parent.mkdir(parents=True, exist_ok=True)
        version_file.write_text(content, encoding="utf-8")

        now = _now_iso()
        versions = list(meta.get("versions", []))
        versions.append(
            {
                "version": next_version,
                "summary": (summary or "更新代码").strip()[:80],
                "created_at": now,
            }
        )
        meta["current_version"] = next_version
        meta["versions"] = versions
        meta["updated_at"] = now
        self._prune_old_versions(pdir, meta)
        # 若项目标题仍是未命名或原始口语 prompt，自动从生成出的 HTML <title>/<h1> 同步正式作品名
        if _looks_like_prompt_title(str(meta.get("title", ""))):
            inferred_title = _extract_html_title(content)
            if inferred_title:
                meta["title"] = inferred_title
        self._write_json(pdir / "meta.json", meta)

        return {
            "ok": True,
            "version": next_version,
            "line_count": len(content.splitlines()),
            "bytes": len(content.encode("utf-8")),
        }

    def patch_code(
        self,
        project_id: str,
        old_str: str,
        new_str: str,
        summary: str = "局部修改",
    ) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        if not index_file.is_file():
            return {"ok": False, "error": "当前项目尚未生成 index.html，请先使用 write_file。"}

        if not old_str:
            return {"ok": False, "error": "old_str 不能为空。"}

        current = index_file.read_text(encoding="utf-8")
        count = current.count(old_str)
        if count == 0:
            return {
                "ok": False,
                "error": "未在 index.html 中找到匹配的 old_str，请先调用 read_file 核对精确文本。",
            }
        if count > 1:
            return {
                "ok": False,
                "error": f"old_str 在 index.html 中匹配到 {count} 处，不够唯一，请包含更多上下文行。",
            }

        updated = current.replace(old_str, new_str, 1)
        result = self.write_code(project_id, updated, summary=summary)
        result["message"] = f"局部修改成功，已保存为 v{result['version']}。"
        return result

    def patch_code_batch(
        self,
        project_id: str,
        edits: list[dict[str, Any]],
        summary: str = "批量局部修改",
    ) -> dict[str, Any]:
        """原子应用多处精确替换，整批仅生成 1 个版本快照，避免碎片化 patch 刷爆版本与 Token。"""
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        if not index_file.is_file():
            return {"ok": False, "error": "当前项目尚未生成 index.html，请先使用 write_file。"}
        if not edits:
            return {"ok": False, "error": "edits 不能为空。"}

        updated = index_file.read_text(encoding="utf-8")
        applied = 0
        for idx, item in enumerate(edits, start=1):
            old_str = str(item.get("old_str") or "")
            new_str = str(item.get("new_str") or "")
            if not old_str:
                return {"ok": False, "error": f"第 {idx} 处编辑的 old_str 不能为空。"}
            count = updated.count(old_str)
            if count == 0:
                return {
                    "ok": False,
                    "error": f"第 {idx} 处编辑未在 index.html 中找到匹配的 old_str，本次批量修改未落盘，请先 read_file 核对。",
                }
            if count > 1:
                return {
                    "ok": False,
                    "error": f"第 {idx} 处编辑在 index.html 中匹配到 {count} 处，不够唯一，请包含更多上下文行。",
                }
            updated = updated.replace(old_str, new_str, 1)
            applied += 1

        result = self.write_code(project_id, updated, summary=summary)
        result["applied_edits"] = applied
        result["message"] = f"批量局部修改成功（共 {applied} 处），已合并保存为 v{result['version']}。"
        return result

    def rollback(self, project_id: str, version: int) -> dict[str, Any]:
        pdir = self._ensure_exists(project_id)
        version_file = pdir / "versions" / f"v{version}.html"
        if not version_file.is_file():
            raise FileNotFoundError(f"版本 v{version} 不存在")
        content = version_file.read_text(encoding="utf-8")
        self.write_code(project_id, content, summary=f"回滚至 v{version}")
        return self.get_project(project_id)

    def copy_to_published(self, project_id: str) -> Path:
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        if not index_file.is_file() or not index_file.read_text(encoding="utf-8").strip():
            raise FileNotFoundError("当前项目还没有可发布的 index.html，请先生成应用。")
        published_file = pdir / "published" / "index.html"
        published_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(index_file, published_file)
        self.update_meta(project_id, published_at=_now_iso())
        return published_file

    def get_published_path(self, project_id: str) -> Path | None:
        pdir = self._ensure_exists(project_id)
        published_file = pdir / "published" / "index.html"
        return published_file if published_file.is_file() else None

    def get_index_path(self, project_id: str) -> Path | None:
        pdir = self._ensure_exists(project_id)
        index_file = pdir / "index.html"
        return index_file if index_file.is_file() else None

    def list_files(self, project_id: str) -> list[dict[str, Any]]:
        """返回项目工作区的真实目录树结构（前端代码视图文件浏览器使用）。"""
        pdir = self._ensure_exists(project_id)

        def build_node(directory: Path, rel_prefix: str = "") -> list[dict[str, Any]]:
            entries = list(directory.iterdir())
            # 排序：index.html 最前，其次文件夹，再普通文件（版本号按数字倒序）
            def sort_key(p: Path) -> tuple[int, int, str]:
                if rel_prefix == "" and p.name == "index.html":
                    return (0, 0, p.name)
                if p.is_dir():
                    order = {"versions": 1, "published": 2}.get(p.name, 3)
                    return (1, order, p.name)
                m = re.match(r"^v(\d+)\.html$", p.name)
                if m:
                    return (2, -int(m.group(1)), p.name)
                return (2, 0, p.name)

            entries.sort(key=sort_key)
            nodes: list[dict[str, Any]] = []
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                if entry.is_dir():
                    children = build_node(entry, rel)
                    nodes.append(
                        {
                            "name": entry.name,
                            "path": rel,
                            "type": "dir",
                            "children": children,
                        }
                    )
                elif entry.is_file():
                    nodes.append(
                        {
                            "name": entry.name,
                            "path": rel,
                            "type": "file",
                            "size": entry.stat().st_size,
                        }
                    )
            return nodes

        return build_node(pdir)

    def read_workspace_file(self, project_id: str, rel_path: str) -> dict[str, Any]:
        """安全读取项目工作区内的任意文本文件。"""
        pdir = self._ensure_exists(project_id)
        clean_rel = (rel_path or "").replace("\\", "/").lstrip("/")
        if not clean_rel or ".." in clean_rel.split("/"):
            raise WorkspaceError("非法的文件路径")
        target = (pdir / clean_rel).resolve()
        if pdir.resolve() not in target.parents:
            raise WorkspaceError("非法路径访问")
        if not target.is_file():
            raise FileNotFoundError(f"文件不存在: {clean_rel}")
        content = target.read_text(encoding="utf-8", errors="replace")
        return {
            "path": clean_rel,
            "name": target.name,
            "content": content,
            "line_count": len(content.splitlines()),
            "bytes": target.stat().st_size,
        }

    def get_workspace_stats(
        self,
        owner_id: str | None = None,
        include_unowned: bool = False,
    ) -> dict[str, Any]:
        """统计当前用户可见项目的数量、版本号总数与磁盘占用，供设置页工作区管理使用。"""
        projects = self.list_projects(owner_id=owner_id, include_unowned=include_unowned)
        items: list[dict[str, Any]] = []
        total_bytes = 0
        total_versions = 0
        for meta in projects:
            pid = meta.get("id", "")
            pdir = self.root_dir / pid
            size_bytes = 0
            if pdir.is_dir():
                for fp in pdir.rglob("*"):
                    if fp.is_file():
                        try:
                            size_bytes += fp.stat().st_size
                        except OSError:
                            pass
            v_count = len(meta.get("versions", []))
            total_bytes += size_bytes
            total_versions += v_count
            items.append(
                {
                    "id": pid,
                    "title": meta.get("title", "未命名项目"),
                    "mode": meta.get("mode", "auto"),
                    "current_version": int(meta.get("current_version", 0)),
                    "version_count": v_count,
                    "size_bytes": size_bytes,
                    "updated_at": meta.get("updated_at", ""),
                    "published": bool(meta.get("published_at")),
                }
            )
        return {
            "project_count": len(items),
            "total_versions": total_versions,
            "total_bytes": total_bytes,
            "workspace_dir": str(self.root_dir.resolve()),
            "projects": items,
        }

    @staticmethod
    def validate_html(html_content: str) -> dict[str, Any]:
        """静态检查单文件 HTML 的完整性与常见生成缺陷。"""
        errors: list[str] = []
        warnings: list[str] = []

        if not html_content or not html_content.strip():
            return {
                "ok": False,
                "errors": ["HTML 内容为空"],
                "warnings": [],
                "line_count": 0,
            }

        text = html_content.strip()
        lower = text.lower()
        line_count = len(text.splitlines())

        if "```" in text:
            errors.append("检测到 Markdown 代码块标记 (```) 混入了 HTML 内容中")

        if "<!doctype html" not in lower and "<html" not in lower:
            errors.append("缺少 <!DOCTYPE html> 或 <html> 根标签")

        if "<html" in lower and "</html>" not in lower:
            errors.append("缺少闭合标签 </html>（代码可能被截断）")

        if "<body" not in lower or "</body>" not in lower:
            errors.append("缺少完整的 <body>...</body> 标签")

        script_open = len(re.findall(r"<script\b[^>]*>", lower))
        script_close = len(re.findall(r"</script\s*>", lower))
        if script_open != script_close:
            errors.append(f"<script> 标签不闭合（开标签 {script_open} 个，闭标签 {script_close} 个）")

        style_open = len(re.findall(r"<style\b[^>]*>", lower))
        style_close = len(re.findall(r"</style\s*>", lower))
        if style_open != style_close:
            errors.append(f"<style> 标签不闭合（开标签 {style_open} 个，闭标签 {style_close} 个）")

        if "viewport" not in lower:
            warnings.append("建议在 <head> 中添加 <meta name=\"viewport\" ...> 以适配移动端")

        if "alert(" in lower:
            warnings.append("检测到原生 alert() 调用，建议改用页面内弹窗/Toast 提示体验更好")

        return {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "line_count": line_count,
        }
