"""Coding Agent MVP (Route A) 自动化冒烟验收脚本。

使用确定性 Mock LLM Client（无需真实 API Key），验证：
1. 健康检查接口
2. 项目 CRUD
3. WorkspaceManager 版本快照 / patch_code 唯一匹配 / 回滚
4. validate_html 静态完整性校验
5. ReAct Agent SSE 工具调用闭环（write_file -> validate_html -> 最终回复）
6. 无工具调用时的 Markdown HTML 兜底提取
7. 运行时报错自动修复闭环（/fix-runtime -> patch_file）
8. 预览注入报错监听脚本 vs 发布版纯净 HTML
9. HTML 附件下载与项目删除清理
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import config as app_config
from app import main as app_main
from app.agent import CodingAgent
from app.auth import AuthManager
from app.cover import sanitize_svg
from app.icarus import IcarusLeaderboardManager
from app.market import MarketManager
from app.usage import DailyFreeQuotaManager, UsageTracker
from app.workspace import WorkspaceManager

SAMPLE_HTML_V1 = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>测试小游戏</title>
</head>
<body>
  <h1 id="title">Hello Game</h1>
  <script>
    console.log("game ready");
  </script>
</body>
</html>"""

SAMPLE_HTML_BUGGY = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Buggy Game</title>
</head>
<body>
  <h1 id="title">Buggy</h1>
  <script>
    nonExistentFunc();
  </script>
</body>
</html>"""


class MockCompletions:
    def __init__(self, script_responses: list[SimpleNamespace]) -> None:
        self._responses = list(script_responses)
        self._idx = 0

    async def create(self, **kwargs) -> SimpleNamespace:
        if self._idx >= len(self._responses):
            return _msg_response("已完成。")
        resp = self._responses[self._idx]
        self._idx += 1
        return resp


class MockClient:
    def __init__(self, script_responses: list[SimpleNamespace]) -> None:
        self.chat = SimpleNamespace(completions=MockCompletions(script_responses))


def _tool_call_response(calls: list[tuple[str, str, dict]]) -> SimpleNamespace:
    tcs = [
        SimpleNamespace(
            id=cid,
            function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
        )
        for cid, name, args in calls
    ]
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=tcs))]
    )


def _msg_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))]
    )


def _parse_sse(raw_text: str) -> list[dict]:
    events: list[dict] = []
    for block in raw_text.split("\n\n"):
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


def run_all_tests() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="coding_agent_mvp_test_"))
    orig_ws = app_main.workspace_mgr
    orig_agent = app_main.coding_agent
    orig_market = app_main.market_mgr
    orig_usage = app_main.usage_tracker
    orig_quota = app_main.free_quota_mgr
    orig_user_lim = app_main.free_daily_user_limit
    orig_global_lim = app_main.free_daily_global_limit
    orig_default_key = app_config.DEFAULT_LLM_API_KEY
    orig_admin_emails = set(app_config.ADMIN_EMAILS)
    orig_auth = app_main.auth_mgr
    orig_icarus = app_main.icarus_mgr

    try:
        ws = WorkspaceManager(root_dir=tmp_dir)
        usage = UsageTracker(root_dir=tmp_dir)
        quota = DailyFreeQuotaManager(root_dir=tmp_dir)
        mkt = MarketManager(root_dir=tmp_dir)
        icarus = IcarusLeaderboardManager(root_dir=tmp_dir)
        auth = AuthManager(
            db_path=tmp_dir / "_auth.db",
            avatars_dir=tmp_dir / "_avatars",
            code_cooldown_seconds=0,
        )
        app_main.workspace_mgr = ws
        app_main.usage_tracker = usage
        app_main.free_quota_mgr = quota
        app_main.free_daily_user_limit = 0
        app_main.free_daily_global_limit = 0
        app_main.market_mgr = mkt
        app_main.auth_mgr = auth
        app_main.icarus_mgr = icarus
        app_main.rate_limiter.reset()
        client = TestClient(app_main.app)

        def _solve_challenge() -> str:
            ch = client.post("/api/auth/challenge").json()
            assert ch["mode"] == "builtin"
            bad = client.post(
                "/api/auth/challenge/verify",
                json={"challenge_id": ch["challenge_id"], "slider_pct": 5.0},
            )
            assert bad.status_code == 400
            ok = client.post(
                "/api/auth/challenge/verify",
                json={"challenge_id": ch["challenge_id"], "slider_pct": ch["target_pct"]},
            )
            assert ok.status_code == 200 and ok.json()["ok"] is True
            return ok.json()["human_token"]

        def _register_user(email: str, password: str, name: str, claim_guest_id: str = "") -> dict:
            chk = client.post("/api/auth/check-email", json={"email": email})
            assert chk.status_code == 200 and chk.json()["exists"] is False
            ht = _solve_challenge()
            sc = client.post(
                "/api/auth/send-code",
                json={"email": email, "human_token": ht, "purpose": "register"},
            )
            assert sc.status_code == 200 and sc.json()["delivery"] == "simulated"
            code = sc.json()["dev_code"]
            reg = client.post(
                "/api/auth/register",
                json={
                    "email": email,
                    "password": password,
                    "code": code,
                    "display_name": name,
                    "claim_guest_id": claim_guest_id,
                },
            )
            assert reg.status_code == 200, reg.text
            return reg.json()

        # 1. 健康检查与首页
        r = client.get("/api/health")
        assert r.status_code == 200, r.text
        health = r.json()
        assert health["status"] == "ok"
        assert "llm_configured" in health and "github_deploy_configured" in health
        r_home = client.get("/")
        assert r_home.status_code == 200 and "Delphi" in r_home.text
        r_logo = client.get("/assets/delphi-logo.svg")
        assert r_logo.status_code == 200 and "image/svg+xml" in r_logo.headers.get("content-type", "")
        print("[PASS] 1. 健康检查、Delphi 首页与艺术字 Logo 资源加载正常")

        # 2. 项目 CRUD
        r = client.post("/api/projects", json={"title": "冒烟测试项目", "mode": "game"})
        assert r.status_code == 200, r.text
        pid = r.json()["meta"]["id"]
        assert any(p["id"] == pid for p in client.get("/api/projects").json()["projects"])
        assert client.get(f"/api/projects/{pid}").status_code == 200
        # 路径穿越防护
        assert client.get("/api/projects/..%2Fetc").status_code in {400, 404}
        print("[PASS] 2. 项目 CRUD 与路径安全校验通过")

        # 3. WorkspaceManager 版本与 patch_code
        w1 = ws.write_code(pid, SAMPLE_HTML_V1, summary="初始版本")
        assert w1["version"] == 1
        p_ok = ws.patch_code(pid, "Hello Game", "Hello Snake", summary="改标题")
        assert p_ok["ok"] and p_ok["version"] == 2
        assert "Hello Snake" in ws.read_code(pid)

        p_miss = ws.patch_code(pid, "NOT_EXISTS_TOKEN", "X")
        assert not p_miss["ok"] and "未在 index.html 中找到" in p_miss["error"]
        assert "Hello Snake" in ws.read_code(pid)  # 未破坏原文件

        p_dup = ws.patch_code(pid, "script", "X")
        assert not p_dup["ok"] and "不够唯一" in p_dup["error"]

        rb = ws.rollback(pid, 1)
        assert rb["meta"]["current_version"] == 3
        assert "Hello Game" in rb["code"]
        # 仅保留当前版本 + 最多前 2 个历史版本（共 3 份快照）
        ws.write_code(pid, SAMPLE_HTML_V1.replace("Hello Game", "V4"), summary="第4版")
        ws.write_code(pid, SAMPLE_HTML_V1.replace("Hello Game", "V5"), summary="第5版")
        proj_pruned = ws.get_project(pid)
        kept_vers = [v["version"] for v in proj_pruned["meta"]["versions"]]
        assert kept_vers == [3, 4, 5], f"expected [3,4,5], got {kept_vers}"
        vdir = tmp_dir / pid / "versions"
        assert sorted(p.name for p in vdir.glob("v*.html")) == ["v3.html", "v4.html", "v5.html"]
        print("[PASS] 3. 版本快照（仅保留当前+前2版）、patch_code 精确替换与无损回滚通过")

        # 4. validate_html 静态校验
        assert ws.validate_html(SAMPLE_HTML_V1)["ok"] is True
        assert ws.validate_html("<!DOCTYPE html><html><body><div>truncated")["ok"] is False
        assert ws.validate_html("```html\n" + SAMPLE_HTML_V1 + "\n```")["ok"] is False
        assert ws.validate_html("")["ok"] is False
        print("[PASS] 4. validate_html 静态检查逻辑通过")

        # 5. Mock ReAct Agent 工具调用 SSE 闭环
        pid_react = client.post("/api/projects", json={"title": "未命名项目", "mode": "game"}).json()["meta"]["id"]
        mock_react = MockClient(
            [
                _tool_call_response([("tc_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "生成测试游戏"})]),
                _tool_call_response([("tc_2", "validate_html", {})]),
                _msg_response("已为你生成测试小游戏并通过校验！"),
            ]
        )
        app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_react, usage_tracker=usage)

        r_chat = client.post(
            f"/api/projects/{pid_react}/chat",
            json={"message": "帮我做一个测试小游戏", "mode": "game"},
        )
        assert r_chat.status_code == 200
        events = _parse_sse(r_chat.text)
        types = [e["type"] for e in events]
        assert "tool_call" in types and "tool_result" in types and "code_updated" in types and "done" in types
        assert ws.get_meta(pid_react)["current_version"] == 1
        assert ws.get_meta(pid_react)["title"] == "测试小游戏"
        print("[PASS] 5. ReAct Agent SSE 工具调用闭环通过")

        # 6. Mock 兜底 HTML 文本提取
        pid_fb = client.post("/api/projects", json={"title": "兜底提取测试", "mode": "auto"}).json()["meta"]["id"]
        mock_fb = MockClient([_msg_response("这是你要的页面：\n```html\n" + SAMPLE_HTML_V1 + "\n```\n请查收。")])
        app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_fb)
        r_fb = client.post(f"/api/projects/{pid_fb}/chat", json={"message": "写一个页面", "mode": "auto"})
        fb_events = _parse_sse(r_fb.text)
        assert any(e["type"] == "code_updated" for e in fb_events)
        assert "Hello Game" in ws.read_code(pid_fb)
        print("[PASS] 6. 无工具调用 HTML 兜底提取通过")

        # 7. 运行时报错自动修复闭环
        ws.write_code(pid_fb, SAMPLE_HTML_BUGGY, summary="写入含报错版本")
        mock_fix = MockClient(
            [
                _tool_call_response([("fx_1", "read_file", {"with_line_numbers": True})]),
                _tool_call_response([("fx_2", "patch_file", {"old_str": "nonExistentFunc();", "new_str": "console.log('fixed');", "summary": "修复未定义函数"})]),
                _tool_call_response([("fx_3", "validate_html", {})]),
                _msg_response("已定位并修复 nonExistentFunc 未定义报错。"),
            ]
        )
        app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_fix)
        r_fix = client.post(
            f"/api/projects/{pid_fb}/fix-runtime",
            json={"error_message": "ReferenceError: nonExistentFunc is not defined", "mode": "game"},
        )
        fix_events = _parse_sse(r_fix.text)
        assert any(e["type"] == "code_updated" for e in fix_events)
        assert "console.log('fixed');" in ws.read_code(pid_fb)
        print("[PASS] 7. 运行时报错自动修复闭环（/fix-runtime）通过")

        # 8. 预览注入监控脚本 vs 发布版纯净 HTML
        r_prev = client.get(f"/preview/{pid_fb}/")
        assert r_prev.status_code == 200
        assert "PREVIEW_RUNTIME_ERROR" in r_prev.text

        assert client.get(f"/published/{pid_fb}/").status_code == 404
        r_dep = client.post(f"/api/projects/{pid_fb}/deploy", json={})
        assert r_dep.status_code == 200 and r_dep.json()["ok"] is True
        assert r_dep.json()["is_public_deployment"] is False

        # 反代 X-Forwarded-* 公网域名识别与防 Host 注入校验
        r_dep_pub = client.post(
            f"/api/projects/{pid_fb}/deploy",
            json={},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "delphi.example.com"},
        )
        assert r_dep_pub.status_code == 200
        dep_pub_data = r_dep_pub.json()
        assert dep_pub_data["is_public_deployment"] is True
        assert dep_pub_data["public_url"] == f"https://delphi.example.com/published/{pid_fb}/"
        assert dep_pub_data["lan_url"] == dep_pub_data["public_url"]

        r_dep_bad = client.post(
            f"/api/projects/{pid_fb}/deploy",
            json={},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.com/inject"},
        )
        assert r_dep_bad.status_code == 200
        assert "evil.com" not in (r_dep_bad.json().get("local_url") or "")

        r_pub = client.get(f"/published/{pid_fb}/")
        assert r_pub.status_code == 200
        assert "PREVIEW_RUNTIME_ERROR" not in r_pub.text
        assert 'id="delphiSandboxFrame"' in r_pub.text and "allow-same-origin" not in r_pub.text
        r_pub_embed = client.get(f"/published/{pid_fb}/?embed=1")
        assert r_pub_embed.status_code == 200
        assert "PREVIEW_RUNTIME_ERROR" not in r_pub_embed.text
        assert "console.log('fixed');" in r_pub_embed.text
        pub_csp = (r_pub_embed.headers.get("content-security-policy") or "").lower()
        assert "sandbox" in pub_csp and "allow-same-origin" not in pub_csp and "connect-src 'none'" in pub_csp
        print("[PASS] 8. 预览注入监控脚本 & 发布版外层强沙箱壳与严格 CSP 隔离通过")

        # 9. 项目目录树与单文件安全读取
        r_files = client.get(f"/api/projects/{pid_fb}/files")
        assert r_files.status_code == 200
        tree = r_files.json()["files"]
        top_names = [n["name"] for n in tree]
        assert "index.html" in top_names and "versions" in top_names and "published" in top_names
        r_one = client.get(f"/api/projects/{pid_fb}/file", params={"path": "published/index.html"})
        assert r_one.status_code == 200 and "console.log('fixed');" in r_one.json()["content"]
        assert client.get(f"/api/projects/{pid_fb}/file", params={"path": "../meta.json"}).status_code == 400
        print("[PASS] 9. 项目目录树列表与安全文件读取接口通过")

        # 10. 用户认证体系、双模人机/邮箱核验、头像上传与多用户项目隔离
        guest_headers = {"X-Guest-Id": "guest_alpha_1"}
        r_guest_proj = client.post(
            "/api/projects",
            json={"title": "访客体验项目", "mode": "game"},
            headers=guest_headers,
        )
        assert r_guest_proj.status_code == 200
        guest_pid = r_guest_proj.json()["meta"]["id"]

        # 访客在市场互动（点赞/评论/发布）应被 401 拦截引导登录
        r_mkt_guest = client.get("/api/market", params={"tab": "recommend"}, headers=guest_headers)
        assert r_mkt_guest.status_code == 200 and len(r_mkt_guest.json()["items"]) >= 6
        seed_item = r_mkt_guest.json()["items"][0]
        seed_id = seed_item["id"]
        assert client.post(f"/api/market/{seed_id}/like", json={}).status_code == 401
        assert client.post(f"/api/market/{seed_id}/comments", json={"content": "未登录评论"}).status_code == 401
        assert client.post("/api/market/publish", json={"project_id": pid_fb}).status_code == 401

        # Alice 完成两步注册并自动认领访客与历史本地项目
        alice_auth = _register_user("alice@delphi.dev", "secret123", "林同学", claim_guest_id="guest_alpha_1")
        alice_headers = {"Authorization": f"Bearer {alice_auth['token']}"}
        assert guest_pid in alice_auth["claimed_projects"]
        assert pid_fb in alice_auth["claimed_projects"]
        assert client.get("/api/auth/me", headers=alice_headers).json()["authenticated"] is True

        # Bob 注册为独立账号：看不到 Alice 的私有项目且无法跨账号访问
        bob_auth = _register_user("bob@delphi.dev", "bobpass99", "小雅")
        bob_headers = {"Authorization": f"Bearer {bob_auth['token']}"}
        assert client.get("/api/projects", headers=bob_headers).json()["projects"] == []
        assert client.get(f"/api/projects/{pid_fb}", headers=bob_headers).status_code == 403
        assert client.delete(f"/api/projects/{pid_fb}", headers=bob_headers).status_code == 403

        # 个人资料修改、PNG 头像上传、修改密码、登出与新密码重登
        r_prof = client.patch(
            "/api/auth/profile",
            json={"display_name": "林同学Pro", "avatar_color": "#426348", "avatar_url": "preset:laurel"},
            headers=alice_headers,
        )
        assert r_prof.status_code == 200 and r_prof.json()["user"]["display_name"] == "林同学Pro"
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
        r_av = client.post(
            "/api/auth/avatar",
            json={"data_url": f"data:image/png;base64,{tiny_png_b64}"},
            headers=alice_headers,
        )
        assert r_av.status_code == 200 and r_av.json()["user"]["avatar_url"].startswith("/api/auth/avatars/")
        assert client.get(r_av.json()["user"]["avatar_url"]).status_code == 200

        assert client.post(
            "/api/auth/password",
            json={"old_password": "secret123", "new_password": "newsecret456"},
            headers=alice_headers,
        ).status_code == 200
        assert client.post("/api/auth/logout", headers=alice_headers).status_code == 200
        assert client.get("/api/auth/me", headers=alice_headers).json()["authenticated"] is False

        ht_login = _solve_challenge()
        r_relogin = client.post(
            "/api/auth/login",
            json={"email": "alice@delphi.dev", "password": "newsecret456", "human_token": ht_login},
        )
        assert r_relogin.status_code == 200
        alice_headers = {"Authorization": f"Bearer {r_relogin.json()['token']}"}
        print("[PASS] 10. 认证登录注册、人机/邮箱核验、头像上传与多用户项目隔离通过")

        # 11. 作品市场闭环（预置作品封面、试玩、点赞/收藏/足迹、自动生成封面发布、复刻、评论区互动与通知中心）
        assert seed_item["cover_url"].startswith("/assets/covers/")
        r_seed_cov = client.get(seed_item["cover_url"])
        assert r_seed_cov.status_code == 200
        r_play = client.get(f"/market-play/{seed_id}/")
        assert r_play.status_code == 200 and "<html" in r_play.text.lower()

        r_lk = client.post(f"/api/market/{seed_id}/like", json={}, headers=alice_headers)
        assert r_lk.status_code == 200 and r_lk.json()["item"]["liked"] is True
        r_fv = client.post(f"/api/market/{seed_id}/favorite", json={}, headers=alice_headers)
        assert r_fv.status_code == 200 and r_fv.json()["item"]["favorited"] is True
        r_vs = client.post(f"/api/market/{seed_id}/visit", json={}, headers=alice_headers)
        assert r_vs.status_code == 200
        assert len(client.get("/api/market", params={"tab": "history"}, headers=alice_headers).json()["items"]) == 1

        # SVG 封面安全过滤校验
        dirty_svg = '<svg viewBox="0 0 640 360" onclick="alert(1)"><script>alert(1)</script><rect width="640" height="360" fill="#222"/><circle cx="320" cy="180" r="80" fill="#e6c275"/><path d="M100 100 L540 260" stroke="#fff" stroke-width="6"/></svg>'
        cleaned_svg = sanitize_svg(dirty_svg)
        assert cleaned_svg is not None and "<script" not in cleaned_svg.lower() and "onclick" not in cleaned_svg.lower()

        # 发布时自动生成封面图
        mock_cover_llm = MockClient([_msg_response(dirty_svg)])
        app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_cover_llm, usage_tracker=usage)
        r_pub_mkt = client.post(
            "/api/market/publish",
            json={
                "project_id": pid_fb,
                "title": "测试上架作品",
                "description": "自动化测试上架",
                "category": "game",
            },
            headers=alice_headers,
        )
        assert r_pub_mkt.status_code == 200 and r_pub_mkt.json()["ok"] is True
        pub_item = r_pub_mkt.json()["item"]
        my_item_id = pub_item["id"]
        assert pub_item["cover_url"].startswith("/api/market/covers/")
        r_gen_cov = client.get(pub_item["cover_url"])
        assert r_gen_cov.status_code == 200 and "image/svg+xml" in r_gen_cov.headers.get("content-type", "")
        assert "<script" not in r_gen_cov.text.lower()
        assert len(client.get("/api/market", params={"tab": "mine"}, headers=alice_headers).json()["items"]) == 1

        # 评论区：Bob 评论、Alice 楼中楼回复、点赞评论、通知触发、删除权限校验
        r_cmt1 = client.post(
            f"/api/market/{my_item_id}/comments",
            json={"content": "手感很棒，推荐加一个排行榜！"},
            headers=bob_headers,
        )
        assert r_cmt1.status_code == 200
        cmt1_id = r_cmt1.json()["comment"]["id"]

        r_reply = client.post(
            f"/api/market/{my_item_id}/comments",
            json={
                "content": "收到，马上安排！",
                "parent_id": cmt1_id,
                "reply_to_comment_id": cmt1_id,
            },
            headers=alice_headers,
        )
        assert r_reply.status_code == 200
        reply_id = r_reply.json()["comment"]["id"]

        r_cmt_like = client.post(
            f"/api/market/{my_item_id}/comments/{cmt1_id}/like",
            json={},
            headers=alice_headers,
        )
        assert r_cmt_like.status_code == 200 and r_cmt_like.json()["comment"]["liked"] is True

        r_cmts = client.get(f"/api/market/{my_item_id}/comments", params={"sort": "hot"}, headers=alice_headers)
        assert r_cmts.status_code == 200 and r_cmts.json()["total_count"] == 2
        assert len(r_cmts.json()["comments"][0]["replies"]) == 1

        # 通知中心验证：作品作者 Alice 收到上架 + 评论通知；评论者 Bob 收到回复 + 点赞评论通知
        r_ntf_owner = client.get("/api/notifications", headers=alice_headers)
        assert r_ntf_owner.status_code == 200 and r_ntf_owner.json()["unread_count"] >= 2
        assert any(n["kind"] == "comment" for n in r_ntf_owner.json()["notifications"])

        r_ntf_p2 = client.get("/api/notifications", params={"kind": "comment"}, headers=bob_headers)
        assert r_ntf_p2.status_code == 200 and any(n["kind"] == "reply" for n in r_ntf_p2.json()["notifications"])
        r_ntf_p2_like = client.get("/api/notifications", params={"kind": "like"}, headers=bob_headers)
        assert r_ntf_p2_like.status_code == 200 and any(n["kind"] == "comment_like" for n in r_ntf_p2_like.json()["notifications"])

        r_read = client.post("/api/notifications/read", json={"mark_all": True}, headers=alice_headers)
        assert r_read.status_code == 200 and r_read.json()["unread_count"] == 0

        assert client.delete(f"/api/market/{my_item_id}/comments/{reply_id}", headers=bob_headers).status_code == 403
        assert client.delete(f"/api/market/{my_item_id}/comments/{reply_id}", headers=alice_headers).status_code == 200

        r_remix = client.post(f"/api/market/{my_item_id}/remix", headers=bob_headers)
        assert r_remix.status_code == 200 and "console.log('fixed');" in r_remix.json()["code"]
        assert r_remix.json()["meta"]["owner_id"] == bob_auth["user"]["id"]

        assert client.delete(f"/api/market/{my_item_id}", headers=bob_headers).status_code == 403
        assert client.delete(f"/api/market/{my_item_id}", headers=alice_headers).status_code == 200
        print("[PASS] 11. 作品市场（封面自动生成/试玩/评论互动/通知中心/点赞收藏/复刻下架）闭环通过")

        # 12. 用量统计与工作区概览
        r_usage = client.get("/api/usage")
        assert r_usage.status_code == 200 and r_usage.json()["total_calls"] >= 1 and r_usage.json()["total_tokens"] > 0
        r_stats = client.get("/api/workspace/stats", headers=alice_headers)
        assert r_stats.status_code == 200 and r_stats.json()["project_count"] >= 2
        print("[PASS] 12. 用量统计与工作区存储管理接口通过")

        # 13. 下载鉴权（拒绝匿名越权下载私有项目）与清理
        assert client.get(f"/api/projects/{pid_fb}/download").status_code == 403
        r_dl = client.get(f"/api/projects/{pid_fb}/download", headers=alice_headers)
        assert r_dl.status_code == 200
        assert "attachment" in r_dl.headers.get("content-disposition", "").lower()
        assert "console.log('fixed');" in r_dl.text

        # 验证批量局部 patch_code_batch（多处编辑原子合并为 1 个版本快照）
        batch_res = ws.patch_code_batch(
            pid_fb,
            [
                {"old_str": "Buggy Game", "new_str": "Fixed Game"},
                {"old_str": "console.log('fixed');", "new_str": "console.log('batch-fixed');"},
            ],
            summary="批量测试修改",
        )
        assert batch_res["ok"] is True and batch_res["applied_edits"] == 2
        assert "Fixed Game" in ws.read_code(pid_fb) and "batch-fixed" in ws.read_code(pid_fb)

        assert client.delete(f"/api/projects/{pid}", headers=alice_headers).status_code == 200
        assert client.get(f"/api/projects/{pid}", headers=alice_headers).status_code == 404
        print("[PASS] 13. HTML 下载与项目删除清理通过")

        # 14. 伊卡洛斯小游戏排行榜与成绩提交校验
        r_lb0 = client.get("/api/minigame/icarus/leaderboard", headers=alice_headers)
        assert r_lb0.status_code == 200 and len(r_lb0.json()["entries"]) >= 5
        r_cheat = client.post(
            "/api/minigame/icarus/score",
            json={"score": 80, "duration_ms": 500},
            headers=alice_headers,
        )
        assert r_cheat.status_code == 400
        r_sub = client.post(
            "/api/minigame/icarus/score",
            json={"score": 32, "duration_ms": 18000},
            headers=alice_headers,
        )
        assert r_sub.status_code == 200
        lb_data = r_sub.json()
        assert lb_data["is_new_record"] is True and lb_data["my_best"] == 32 and lb_data["my_rank"] == 1
        print("[PASS] 14. 伊卡洛斯等待小游戏排行榜与反作弊校验通过")

        # 15. 公网免费体验每日限额 + 自带 API Key（BYOK）无限放行
        app_config.DEFAULT_LLM_API_KEY = "sk-server-default-demo"
        app_main.free_daily_user_limit = 2
        app_main.free_daily_global_limit = 5
        app_main.free_quota_mgr.reset()
        app_main.coding_agent = CodingAgent(
            ws,
            client_factory=lambda _cfg: MockClient([_msg_response("润色后的需求说明")] * 5),
            usage_tracker=usage,
        )
        r_q1 = client.post(f"/api/projects/{pid_fb}/polish", json={"prompt": "做一个拼图", "mode": "game"}, headers=alice_headers)
        r_q2 = client.post(f"/api/projects/{pid_fb}/polish", json={"prompt": "做一个拼图", "mode": "game"}, headers=alice_headers)
        r_q3 = client.post(f"/api/projects/{pid_fb}/polish", json={"prompt": "做一个拼图", "mode": "game"}, headers=alice_headers)
        assert r_q1.status_code == 200 and r_q2.status_code == 200
        assert r_q3.status_code == 429 and "免费体验额度已用完" in r_q3.json()["detail"]
        # 填入自有 API Key 后立即跳过免费限额
        byok_headers = {**alice_headers, "X-LLM-API-Key": "sk-user-own-key"}
        r_byok = client.post(f"/api/projects/{pid_fb}/polish", json={"prompt": "做一个拼图", "mode": "game"}, headers=byok_headers)
        assert r_byok.status_code == 200
        h_q = client.get("/api/health", headers=alice_headers).json()["free_quota"]
        assert h_q["enabled"] is True and h_q["user_used"] == 2 and h_q["user_remaining"] == 0
        print("[PASS] 15. 公网免费体验每日配额与自带 API Key（BYOK）放行通过")

        # 16. 管理员后台鉴权、封禁踢出会话、作品下架、配额重置与删除测试账号
        app_config.ADMIN_EMAILS.clear()
        app_config.ADMIN_EMAILS.add("alice@delphi.dev")
        assert client.get("/api/admin/overview").status_code == 401
        assert client.get("/api/admin/overview", headers=bob_headers).status_code == 403
        r_adm = client.get("/api/admin/overview", headers=alice_headers)
        assert r_adm.status_code == 200, r_adm.text
        adm_data = r_adm.json()
        assert adm_data["summary"]["total_users"] >= 2
        assert len(adm_data["usage_trend"]) == 14
        assert adm_data["free_quota"]["global_used"] == 2
        # 不能封禁或删除当前管理员自己
        assert client.post(f"/api/admin/users/{alice_auth['user']['id']}/ban", json={"banned": True}, headers=alice_headers).status_code == 400
        assert client.delete(f"/api/admin/users/{alice_auth['user']['id']}", headers=alice_headers).status_code == 400
        # 封禁 Bob：立刻吊销旧会话且阻止再次登录
        r_ban = client.post(f"/api/admin/users/{bob_auth['user']['id']}/ban", json={"banned": True}, headers=alice_headers)
        assert r_ban.status_code == 200 and r_ban.json()["user"]["banned"] is True
        assert client.get("/api/auth/me", headers=bob_headers).json()["authenticated"] is False
        ht_ban = _solve_challenge()
        r_ban_login = client.post(
            "/api/auth/login",
            json={"email": "bob@delphi.dev", "password": "bobpass99", "human_token": ht_ban},
        )
        assert r_ban_login.status_code == 403
        # 解封 Bob 后可重新登录
        assert client.post(f"/api/admin/users/{bob_auth['user']['id']}/ban", json={"banned": False}, headers=alice_headers).status_code == 200
        ht_unban = _solve_challenge()
        r_bob_relogin = client.post(
            "/api/auth/login",
            json={"email": "bob@delphi.dev", "password": "bobpass99", "human_token": ht_unban},
        )
        assert r_bob_relogin.status_code == 200
        bob_headers = {"Authorization": f"Bearer {r_bob_relogin.json()['token']}"}

        # 17. 作品原地更新（保留赞与封面）、市场作者真实头像、创作者主页与站内私信闭环
        r_pub_a = client.post(
            "/api/market/publish",
            json={"project_id": pid_fb, "title": "原地更新测试v1", "description": "初版", "category": "game"},
            headers=alice_headers,
        )
        assert r_pub_a.status_code == 200
        item_a = r_pub_a.json()["item"]
        assert item_a.get("author_avatar") is not None and item_a.get("author_color")
        orig_cover_url = item_a["cover_url"]
        # Bob 点赞后，Alice 修改代码并原地更新，验证点赞数与封面完整保留
        assert client.post(f"/api/market/{item_a['id']}/like", json={}, headers=bob_headers).status_code == 200
        r_edit = client.post(f"/api/market/{item_a['id']}/edit", headers=alice_headers)
        assert r_edit.status_code == 200 and r_edit.json()["project_id"] == pid_fb and r_edit.json()["reused"] is True
        assert client.post(f"/api/market/{item_a['id']}/edit", headers=bob_headers).status_code == 403
        ws.write_code(pid_fb, SAMPLE_HTML_V1.replace("Hello Game", "Hello Game v2"), summary="升级v2")
        r_upd_a = client.post(
            "/api/market/publish",
            json={"project_id": pid_fb, "target_item_id": item_a["id"], "title": "原地更新测试v2", "description": "新版", "category": "game"},
            headers=alice_headers,
        )
        assert r_upd_a.status_code == 200 and r_upd_a.json()["is_update"] is True
        upd_item = r_upd_a.json()["item"]
        assert upd_item["id"] == item_a["id"] and upd_item["likes_count"] == 1 and upd_item["cover_url"] == orig_cover_url
        assert "Hello Game v2" in mkt.get_item_html(item_a["id"])
        # 创作者公开主页
        r_prof = client.get(f"/api/users/{alice_auth['user']['id']}/profile", headers=bob_headers)
        assert r_prof.status_code == 200 and r_prof.json()["profile"]["can_dm"] is True and len(r_prof.json()["items"]) >= 1
        # 站内私信：Bob 给 Alice 发私信 -> Alice 未读=1 -> 打开对话自动标已读 -> 未读=0
        assert client.post("/api/dm/send", json={"recipient_id": alice_auth["user"]["id"], "content": "hi"}).status_code == 401
        assert client.post("/api/dm/send", json={"recipient_id": bob_auth["user"]["id"], "content": "self"}, headers=bob_headers).status_code == 400
        r_dm_send = client.post(
            "/api/dm/send",
            json={"recipient_id": alice_auth["user"]["id"], "content": "你做的新版很好玩！"},
            headers=bob_headers,
        )
        assert r_dm_send.status_code == 200
        r_conv_a = client.get("/api/dm/conversations", headers=alice_headers)
        assert r_conv_a.status_code == 200 and r_conv_a.json()["total_unread"] == 1
        r_msgs_a = client.get(f"/api/dm/messages/{bob_auth['user']['id']}", headers=alice_headers)
        assert r_msgs_a.status_code == 200 and len(r_msgs_a.json()["messages"]) == 1
        assert client.get("/api/dm/conversations", headers=alice_headers).json()["total_unread"] == 0
        print("[PASS] 17. 作品原地更新、真实作者头像、创作者主页与站内私信闭环通过")

        # 管理员重置今日免费配额 & 强下架作品 & 删除测试账号 Bob
        r_rst = client.post("/api/admin/quota/reset", headers=alice_headers)
        assert r_rst.status_code == 200 and r_rst.json()["free_quota"]["global_used"] == 0
        seed_id = adm_data["market_items"][-1]["id"]
        assert client.delete(f"/api/admin/market/{seed_id}", headers=alice_headers).status_code == 200
        assert client.delete(f"/api/admin/users/{bob_auth['user']['id']}", headers=alice_headers).status_code == 200
        print("[PASS] 16. 管理员后台鉴权、封禁踢出会话、下架作品、重置配额与删除账号通过")

        # 18. 双层触发式上下文压缩（单轮旧代码观察微折叠 + 跨轮超 10 条批量滚动摘要）
        import asyncio
        from app.agent import COMPACT_BATCH_SIZE, HISTORY_WINDOW, _compact_stale_turn_observations

        huge_html = "<!doctype html><html><body>" + ("<div>line</div>\n" * 200) + "</body></html>"
        turn_msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "改一下游戏"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc_w1",
                        "type": "function",
                        "function": {"name": "write_file", "arguments": json.dumps({"content": huge_html, "summary": "v1"})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tc_w1", "content": json.dumps({"ok": True, "version": 1})},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc_r1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "tc_r1", "content": json.dumps({"ok": True, "content": huge_html})},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc_p1", "type": "function", "function": {"name": "patch_file", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "tc_p1", "content": json.dumps({"ok": True, "version": 2})},
        ]
        saved = _compact_stale_turn_observations(turn_msgs)
        assert saved > 4000, f"expected >4000 chars folded, got {saved}"
        assert "已折叠历史 write_file" in turn_msgs[2]["tool_calls"][0]["function"]["arguments"]
        assert "已折叠过期 read_file" in turn_msgs[5]["content"]
        assert json.loads(turn_msgs[7]["content"])["version"] == 2

        compact_calls: list[list[dict]] = []

        class _CompactMockCompletions:
            async def create(self, **kwargs):
                compact_calls.append(kwargs["messages"])
                return _msg_response(f"- 核心目标：古希腊贪吃蛇（第 {len(compact_calls)} 次压缩）\n- 禁忌：不要红色按钮")

        class _CompactMockClient:
            def __init__(self):
                self.chat = SimpleNamespace(completions=_CompactMockCompletions())

        compact_agent = CodingAgent(ws, client_factory=lambda _cfg: _CompactMockClient(), usage_tracker=usage)
        p_cmp = ws.create_project(title="长对话压缩测试", mode="game", owner_id=alice_auth["user"]["id"])["id"]
        # <= 10 条历史：零开销不触发压缩
        for i in range(HISTORY_WINDOW // 2):
            ws.append_message(p_cmp, "user", f"第{i+1}轮需求：不要红色按钮")
            ws.append_message(p_cmp, "assistant", f"第{i+1}轮已完成")
        s0 = asyncio.run(compact_agent._maybe_compact_history(p_cmp, {"model": "mock", "api_key": "k", "base_url": "https://x"}))
        assert s0 == "" and len(compact_calls) == 0

        # 超过 10 条（12 条，溢出 2 条）：首次触发压缩并落盘 meta.json
        ws.append_message(p_cmp, "user", "第6轮需求：加音效")
        ws.append_message(p_cmp, "assistant", "第6轮已加音效")
        s1 = asyncio.run(compact_agent._maybe_compact_history(p_cmp, {"model": "mock", "api_key": "k", "base_url": "https://x"}))
        assert "古希腊贪吃蛇" in s1 and len(compact_calls) == 1
        assert ws.get_meta(p_cmp).get("context_summary_count") == 2
        built = compact_agent._build_history_messages(p_cmp, "继续优化", "game", False, history_summary=s1)
        assert "早期对话记忆摘要" in built[0]["content"] and len(built) == 1 + HISTORY_WINDOW + 1

        # 再多 2 条（delta=2 < COMPACT_BATCH_SIZE=4）：直接复用缓存摘要，保护前缀缓存不重压
        ws.append_message(p_cmp, "user", "第7轮需求：调快速度")
        ws.append_message(p_cmp, "assistant", "第7轮已调快")
        s2 = asyncio.run(compact_agent._maybe_compact_history(p_cmp, {"model": "mock", "api_key": "k", "base_url": "https://x"}))
        assert s2 == s1 and len(compact_calls) == 1

        # 再多 2 条（累计 delta=4 >= COMPACT_BATCH_SIZE）：触发第二次增量批量压缩
        ws.append_message(p_cmp, "user", "第8轮需求：加双人模式")
        ws.append_message(p_cmp, "assistant", "第8轮已加双人")
        s3 = asyncio.run(compact_agent._maybe_compact_history(p_cmp, {"model": "mock", "api_key": "k", "base_url": "https://x"}))
        assert len(compact_calls) == 2 and "第 2 次压缩" in s3
        assert ws.get_meta(p_cmp).get("context_summary_count") == 2 + COMPACT_BATCH_SIZE
        print("[PASS] 18. 双层触发式上下文压缩（单轮微折叠 + 跨轮批量滚动摘要与缓存保护）通过")

        # 19. 动态 PWA 自动打包（平台本身 + 已发布作品 + 市场作品 Manifest / SW / PNG 图标）
        r_root_mf = client.get("/manifest.webmanifest")
        assert r_root_mf.status_code == 200 and r_root_mf.json()["display"] == "standalone"
        r_root_sw = client.get("/sw.js")
        assert r_root_sw.status_code == 200 and "serviceWorker" not in r_root_sw.text and "caches.open" in r_root_sw.text
        r_root_png = client.get("/pwa/icon-192.png")
        assert r_root_png.status_code == 200 and r_root_png.content.startswith(b"\x89PNG\r\n\x1a\n")

        r_pub_html = client.get(f"/published/{pid_fb}/")
        assert r_pub_html.status_code == 200 and f"/published/{pid_fb}/manifest.webmanifest" in r_pub_html.text
        assert "PREVIEW_RUNTIME_ERROR" not in r_pub_html.text
        r_pub_mf = client.get(f"/published/{pid_fb}/manifest.webmanifest")
        assert r_pub_mf.status_code == 200 and r_pub_mf.json()["start_url"] == f"/published/{pid_fb}/"
        r_pub_sw = client.get(f"/published/{pid_fb}/sw.js")
        assert r_pub_sw.status_code == 200 and r_pub_sw.headers.get("service-worker-allowed") == f"/published/{pid_fb}/"
        r_pub_png = client.get(f"/published/{pid_fb}/icon-512.png")
        assert r_pub_png.status_code == 200 and r_pub_png.content.startswith(b"\x89PNG\r\n\x1a\n")

        r_mkt_mf = client.get(f"/market-play/{item_a['id']}/manifest.webmanifest")
        assert r_mkt_mf.status_code == 200 and r_mkt_mf.json()["name"] == "原地更新测试v2"
        r_mkt_sw = client.get(f"/market-play/{item_a['id']}/sw.js")
        assert r_mkt_sw.status_code == 200 and "caches.open" in r_mkt_sw.text
        r_mkt_png = client.get(f"/market-play/{item_a['id']}/icon-192.png")
        assert r_mkt_png.status_code == 200 and r_mkt_png.content.startswith(b"\x89PNG\r\n\x1a\n")
        print("[PASS] 19. 动态 PWA 自动打包（独立 Manifest / 离线 Service Worker / PNG 桌面图标）通过")

        # 20. 真实封面复用桌面图标 + 小游戏全服排行榜 + WebSocket 双人联机房间 + Token 硬上限/分级路由 + 云端防丢存档
        import base64
        from app.game_hub import AppCloudStorageManager, GameLeaderboardManager, GameRoomManager
        from app.pwa import generate_pwa_icon_png

        orig_game_lb = app_main.game_lb_mgr
        orig_game_room = app_main.game_room_mgr
        orig_app_storage = app_main.app_storage_mgr
        app_main.game_lb_mgr = GameLeaderboardManager(tmp_dir)
        app_main.game_room_mgr = GameRoomManager()
        app_main.app_storage_mgr = AppCloudStorageManager(tmp_dir)
        try:
            # 20a) 预置精选作品的 .jpg 封面直接作为 PWA 图标；自定义作品上传封面 PNG 后同步到市场与发布页图标
            r_seed_mf = client.get("/market-play/seed-neon-snake/manifest.webmanifest")
            assert r_seed_mf.status_code == 200
            assert r_seed_mf.json()["icons"][0]["src"].endswith("game-snake.jpg")
            r_seed_html = client.get("/market-play/seed-neon-snake/")
            assert r_seed_html.status_code == 200 and 'id="delphiSandboxFrame"' in r_seed_html.text and "game-snake.jpg" in r_seed_html.text and "allow-same-origin" not in r_seed_html.text
            r_seed_embed = client.get("/market-play/seed-neon-snake/?embed=1")
            assert r_seed_embed.status_code == 200 and "window.DelphiGame" in r_seed_embed.text

            custom_png = generate_pwa_icon_png(128, "#3B6E5C")
            b64_png = "data:image/png;base64," + base64.b64encode(custom_png).decode("ascii")
            r_up_icon = client.post(
                f"/api/market/{item_a['id']}/icon-png",
                json={"icon_png": b64_png},
                headers=alice_headers,
            )
            assert r_up_icon.status_code == 200
            assert client.get(f"/market-play/{item_a['id']}/icon-192.png").content == custom_png
            # 关联的 /published/{pid_fb}/ 自动沿用该市场作品的真实封面 PNG 与裁剪正方形封面 SVG
            assert client.get(f"/published/{pid_fb}/icon-512.png").content == custom_png
            r_pub_svg = client.get(f"/published/{pid_fb}/icon.svg")
            assert r_pub_svg.status_code == 200 and 'preserveAspectRatio="xMidYMid slice"' in r_pub_svg.text

            # 20b) 平台级小游戏全服排行榜（个人最佳保留 + 排名 + 头像水合）
            r_s1 = client.post(
                f"/api/market/{item_a['id']}/leaderboard",
                json={"score": 180},
                headers=alice_headers,
            )
            assert r_s1.status_code == 200 and r_s1.json()["is_new_best"] is True and r_s1.json()["my_rank"] == 1
            r_s2 = client.post(
                f"/api/market/{item_a['id']}/leaderboard",
                json={"score": 260, "player_name": "挑战者游客"},
                headers={"X-Guest-Id": "g_challenger"},
            )
            assert r_s2.status_code == 200 and r_s2.json()["my_rank"] == 1 and r_s2.json()["total_players"] == 2
            r_lb = client.get(f"/api/market/{item_a['id']}/leaderboard", headers=alice_headers)
            assert r_lb.status_code == 200 and r_lb.json()["my_rank"] == 2 and r_lb.json()["entries"][0]["score"] == 260

            # 20c) 真实 WebSocket 双人联机房间（建房 -> 好友凭 4 位码加入 -> 实时状态转发 -> 房主断线自动迁移）
            gid_ws = f"market:{item_a['id']}"
            with client.websocket_connect(f"/ws/game/{gid_ws}/NEW?player_id=p1&player_name=Alice") as ws1:
                joined1 = ws1.receive_json()
                assert joined1["type"] == "room_joined" and joined1["is_host"] is True and joined1["player_index"] == 0
                code = joined1["room_code"]
                assert len(code) == 4
                with client.websocket_connect(f"/ws/game/{gid_ws}/{code}?player_id=p2&player_name=Bob") as ws2:
                    joined2 = ws2.receive_json()
                    assert joined2["type"] == "room_joined" and joined2["is_host"] is False and joined2["player_index"] == 1
                    p1_notice = ws1.receive_json()
                    assert p1_notice["type"] == "player_joined" and len(p1_notice["players"]) == 2
                    ws1.send_json({"type": "game_msg", "payload": {"move": [7, 7], "stone": "black"}})
                    relayed = ws2.receive_json()
                    assert relayed["type"] == "game_msg" and relayed["from_player_index"] == 0
                    assert relayed["payload"] == {"move": [7, 7], "stone": "black"}
                    ws1.close()
                    left_evt = ws2.receive_json()
                    assert left_evt["type"] == "player_left" and left_evt["new_host_id"] == "p2"

            # 20d) 全站免费每日 Token 硬上限熔断校验
            quota.reset()
            quota.add_free_tokens(150000)
            ok_tok, msg_tok, _ = quota.check_and_consume(
                ["ip:127.0.0.1"], user_limit=5, global_limit=50, global_token_limit=100000
            )
            assert ok_tok is False and "Token" in msg_tok
            print("[PASS] 20. 真实封面桌面图标、小游戏全服排行榜、WebSocket 双人联机与 Token 硬上限通过")

            # 21. 竞速倒序自定义单位榜（秒）+ 软件/闯关通用云端防丢 KV 存储（严格登录隔离 + 64KB 限制）
            r_sp1 = client.post(
                "/api/games/market:seed-speedrun/leaderboard",
                json={"score": 42.5, "lower_is_better": True, "unit": "秒"},
                headers=alice_headers,
            )
            assert r_sp1.status_code == 200 and r_sp1.json()["unit"] == "秒"
            r_sp2 = client.post(
                "/api/games/market:seed-speedrun/leaderboard",
                json={"score": 31.2, "lower_is_better": True, "unit": "秒", "player_name": "速通玩家"},
                headers={"X-Guest-Id": "g_speedrunner"},
            )
            assert r_sp2.status_code == 200 and r_sp2.json()["my_rank"] == 1
            r_sp_get = client.get("/api/games/market:seed-speedrun/leaderboard")
            assert r_sp_get.status_code == 200 and r_sp_get.json()["entries"][0]["score"] == 31.2 and r_sp_get.json()["entries"][0]["unit"] == "秒"

            # 未登录访问云端存档返回 401（游客在前端 SDK 无感降级 localStorage）
            assert client.get("/api/apps/market:seed-ledger/storage/bills").status_code == 401
            assert client.put("/api/apps/market:seed-ledger/storage/bills", json={"value": []}).status_code == 401
            # Alice 写入、读取、删除云端存档，且超 64KB 被拒
            r_put = client.put(
                "/api/apps/market:seed-ledger/storage/bills",
                json={"value": [{"title": "午饭", "amount": 28}]},
                headers=alice_headers,
            )
            assert r_put.status_code == 200 and r_put.json()["cloud"] is True
            r_get = client.get("/api/apps/market:seed-ledger/storage/bills", headers=alice_headers)
            assert r_get.status_code == 200 and r_get.json()["exists"] is True and r_get.json()["value"][0]["amount"] == 28
            assert client.put(
                "/api/apps/market:seed-ledger/storage/too_big",
                json={"value": "x" * (65 * 1024)},
                headers=alice_headers,
            ).status_code == 400
            assert client.delete("/api/apps/market:seed-ledger/storage/bills", headers=alice_headers).status_code == 200
            assert client.get("/api/apps/market:seed-ledger/storage/bills", headers=alice_headers).json()["exists"] is False
            print("[PASS] 21. 自定义单位倒序榜（秒/步/胜）与软件/游戏通用云端防丢存档 SDK 通过")

            # 22. 内置双人联机五子棋、新窗口 SDK 身份一致/全服榜浮钮、静态强缓存与 XFF 防伪造
            r_gomoku_html = client.get("/market-play/seed-olympus-gomoku/")
            assert r_gomoku_html.status_code == 200
            assert "delphi_guest_id_v1" in r_gomoku_html.text
            assert "SHOW_LB_PILL = true" in r_gomoku_html.text
            assert 'id="delphiSandboxFrame"' in r_gomoku_html.text and "allow-same-origin" not in r_gomoku_html.text
            r_gomoku_embed = client.get("/market-play/seed-olympus-gomoku/?embed=1")
            assert r_gomoku_embed.status_code == 200 and "window.DelphiGame.room.create" in r_gomoku_embed.text
            r_gomoku_cov = client.get("/assets/covers/game-gomoku.svg")
            assert r_gomoku_cov.status_code == 200 and "max-age=604800" in (r_gomoku_cov.headers.get("cache-control") or "")
            # 验证 _extract_client_ip 拒信非私网客户端伪造的 X-Forwarded-For，并信任反代注入的 X-Real-IP
            assert app_main._extract_client_ip("198.51.100.9", {"x-forwarded-for": "1.2.3.4"}) == "198.51.100.9"
            assert app_main._extract_client_ip("172.18.0.2", {"x-real-ip": "203.0.113.8", "x-forwarded-for": "1.2.3.4, 203.0.113.8"}) == "203.0.113.8"
            assert app_main._extract_client_ip("172.18.0.2", {"x-forwarded-for": "1.2.3.4, 203.0.113.9"}) == "203.0.113.9"
            # 22b) 断网重连「继续」合并历史原需求（防止连续 user 丢上下文或跑偏生成示例游戏）
            pid_rec = app_main.workspace_mgr.create_project(title="未命名项目", mode="game")["id"]
            app_main.workspace_mgr.append_message(pid_rec, "user", "帮我做一个折纸小鸟对对碰双人消除游戏")
            merged_msgs = app_main.coding_agent._build_history_messages(pid_rec, "继续", "game", False)
            user_msgs = [m for m in merged_msgs if m["role"] == "user"]
            assert len(user_msgs) == 1 and "折纸小鸟对对碰" in user_msgs[0]["content"] and "继续" in user_msgs[0]["content"]
            # 22c) 封面主题识别（防「折纸小鸟对对碰」误判飞鸟穿柱、防大 <style> 截断 <body> 可见文字）
            from app.cover import _detect_theme, build_fallback_cover_svg, extract_html_visual_hints
            big_css = "body { color: #ff6b81; background: #1e2749; }\n" * 600  # ~26KB CSS
            match3_html = f"<!doctype html><html><head><title>折纸小鸟·对对碰</title><style>{big_css}</style></head><body><h1>三消对决</h1><canvas></canvas></body></html>"
            hints = extract_html_visual_hints(match3_html)
            assert "三消对决" in hints["visible_text"] and "background:" not in hints["visible_text"] and hints["has_canvas"] is True
            assert _detect_theme("mock折纸小鸟对对碰", "", "game", "原创", match3_html) == "match3"
            assert _detect_theme("mock折纸小鸟对对碰", "", "game", "原创", "") == "match3"
            assert _detect_theme("三角洲行动·情报撤离", "", "game", "原创", "") == "tactical"
            assert _detect_theme("奥林匹斯联机五子棋", "", "game", "原创", "") == "board"
            assert _detect_theme("像素鸟大冒险", "", "game", "原创", "") == "bird"
            assert sanitize_svg(build_fallback_cover_svg(title="mock折纸小鸟对对碰", html=match3_html)) is not None
            assert sanitize_svg(build_fallback_cover_svg(title="三角洲行动·情报撤离")) is not None
            assert sanitize_svg(build_fallback_cover_svg(title="奥林匹斯联机五子棋")) is not None
            print("[PASS] 22. 内置双人联机五子棋、新窗口全服榜浮钮、静态资源强缓存、XFF 防伪造、断网续传恢复与智能封面主题识别通过")

            # 23. 线上 P0 修复验收：正常落盘不触发中断兜底、总结轮平滑降级、失败分类落盘、大文件残缺覆盖保护与 SSE 心跳
            # 23a) 正常完成：messages.json 必须保存正式回复，绝不能落入「意外中断」兜底
            pid_p0_ok = client.post("/api/projects", json={"title": "正常落盘测试", "mode": "game"}).json()["meta"]["id"]
            mock_p0_ok = MockClient(
                [
                    _tool_call_response([("p0_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "生成游戏"})]),
                    _tool_call_response([("p0_2", "validate_html", {})]),
                    _msg_response("正式完成的回复内容：祝你玩得开心！"),
                ]
            )
            app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_p0_ok, usage_tracker=usage)
            byok_h = {"X-LLM-Api-Key": "sk-test-p0-byok"}
            r_p0_ok = client.post(f"/api/projects/{pid_p0_ok}/chat", json={"message": "做个小游戏", "mode": "game"}, headers=byok_h)
            assert r_p0_ok.status_code == 200
            evts_ok = _parse_sse(r_p0_ok.text)
            assert any(e.get("type") == "done" for e in evts_ok)
            msgs_ok = ws.get_messages(pid_p0_ok)
            assert msgs_ok[-1]["role"] == "assistant"
            assert "正式完成的回复内容" in msgs_ok[-1]["content"] and "意外中断" not in msgs_ok[-1]["content"]

            # 23b) 收尾总结轮超时：代码已落盘且 validate_html 通过，必须平滑降级为正常 done（不报 error）
            class _FlakySummaryClient:
                def __init__(self, seq):
                    self._seq = list(seq)
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs):
                    nxt = self._seq.pop(0)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

            pid_p0_deg = client.post("/api/projects", json={"title": "总结降级测试", "mode": "game"}).json()["meta"]["id"]
            mock_p0_deg = _FlakySummaryClient(
                [
                    _tool_call_response([("deg_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "写入游戏"})]),
                    _tool_call_response([("deg_2", "validate_html", {})]),
                    TimeoutError("summary turn timed out"),
                ]
            )
            app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_p0_deg, usage_tracker=usage)
            r_p0_deg = client.post(f"/api/projects/{pid_p0_deg}/chat", json={"message": "做个贪吃蛇", "mode": "game"}, headers=byok_h)
            assert r_p0_deg.status_code == 200
            evts_deg = _parse_sse(r_p0_deg.text)
            assert not any(e.get("type") == "error" for e in evts_deg), f"should not emit error: {evts_deg}"
            assert any(e.get("type") == "done" for e in evts_deg)
            msgs_deg = ws.get_messages(pid_p0_deg)
            assert msgs_deg[-1]["role"] == "assistant" and "v1" in msgs_deg[-1]["content"] and "意外中断" not in msgs_deg[-1]["content"]

            # 23c) 写入前超时失败：SSE 返回带 code 的 error 且 messages.json 必须持久化错误分类记录（不能空白）
            pid_p0_err = client.post("/api/projects", json={"title": "异常落盘测试", "mode": "game"}).json()["meta"]["id"]
            mock_p0_err = _FlakySummaryClient([TimeoutError("upstream timed out"), TimeoutError("upstream timed out")])
            app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_p0_err, usage_tracker=usage)
            r_p0_err = client.post(f"/api/projects/{pid_p0_err}/chat", json={"message": "继续优化", "mode": "game"}, headers=byok_h)
            assert r_p0_err.status_code == 200
            evts_err = _parse_sse(r_p0_err.text)
            err_evts = [e for e in evts_err if e.get("type") == "error"]
            assert err_evts and err_evts[0].get("code") == "timeout"
            msgs_err = ws.get_messages(pid_p0_err)
            assert msgs_err[-1]["role"] == "assistant" and "[timeout]" in msgs_err[-1]["content"]

            # 23d) 大文件残缺输出覆盖保护：已有可用代码时，write_file 写入截断 HTML 必须被拒绝且原文件完好
            pid_p0_prot = ws.create_project(title="保护原版测试", mode="game")["id"]
            ws.write_code(pid_p0_prot, SAMPLE_HTML_V1, summary="v1可用")
            res_prot, ev_prot = app_main.coding_agent._execute_tool(
                pid_p0_prot, "write_file", {"content": "<!DOCTYPE html><html><body><div>truncated", "summary": "残缺覆写"}
            )
            assert res_prot["ok"] is False and ev_prot is None and "拒绝覆盖" in res_prot["error"]
            assert "Hello Game" in ws.read_code(pid_p0_prot, with_line_numbers=False)

            # 23e) SSE 心跳保活：长耗时等待期间定时发出 `: ping\n\n` 且不丢业务事件
            import asyncio as _asyncio

            async def _test_hb():
                async def _slow_gen():
                    yield {"type": "status", "message": "start"}
                    await _asyncio.sleep(0.08)
                    yield {"type": "done", "reply": "ok"}

                chunks = []
                async for c in app_main._sse_stream_with_heartbeat(_slow_gen(), heartbeat_interval=0.03):
                    chunks.append(c)
                return chunks

            hb_chunks = _asyncio.run(_test_hb())
            assert ": ping\n\n" in hb_chunks
            assert any('"type": "done"' in c for c in hb_chunks)
            print("[PASS] 23. 正常落盘防误触发兜底、总结轮平滑降级、异常分类落盘、残缺覆盖保护与 SSE 心跳通过")

            # 24. 后台任务化 SSE 断线重连、复杂任务多 Agent 协同路由、外层强沙箱壳与独立沙箱域配置验收
            # 24a) 后台任务 + Last-Event-ID 断点回放 + 跨用户隔离
            pid_bg = client.post("/api/projects", json={"title": "后台续传测试", "mode": "game"}, headers=alice_headers).json()["meta"]["id"]
            mock_bg = MockClient(
                [
                    _tool_call_response([("bg_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "后台写入"})]),
                    _tool_call_response([("bg_2", "validate_html", {})]),
                    _msg_response("后台任务顺利完成！"),
                ]
            )
            app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_bg, usage_tracker=usage)
            r_bg = client.post(
                f"/api/projects/{pid_bg}/chat",
                json={"message": "做个简单接球游戏", "mode": "game"},
                headers={**alice_headers, **byok_h},
            )
            assert r_bg.status_code == 200
            bg_run_id = r_bg.headers.get("x-delphi-run-id")
            assert bg_run_id and "id: 1\n" in r_bg.text
            # 凭 Last-Event-ID 回放断点之后的全部事件（跳过 id=1 的 run_started，但仍包含 done）
            r_replay = client.get(
                f"/api/runs/{bg_run_id}/events",
                headers={**alice_headers, "Last-Event-ID": "1"},
            )
            assert r_replay.status_code == 200
            replay_evts = _parse_sse(r_replay.text)
            assert not any(e.get("type") == "run_started" for e in replay_evts)
            assert any(e.get("type") == "done" and "后台任务顺利完成" in e.get("reply", "") for e in replay_evts)
            # 跨用户窃听拦截：Bob 无法订阅 Alice 的后台 run 或查询 active-run
            assert client.get(f"/api/runs/{bg_run_id}/events", headers=bob_headers).status_code == 403
            assert client.get(f"/api/projects/{pid_bg}/active-run", headers=bob_headers).status_code == 403
            assert client.get(f"/api/projects/{pid_bg}/active-run", headers=alice_headers).status_code == 200

            # 24b) 复杂度分级路由（simple 单 Agent vs complex Planner -> Coder -> Reviewer）
            from app.agent import classify_task_complexity
            assert classify_task_complexity("做个贪吃蛇小游戏") == "simple"
            assert classify_task_complexity("把背景颜色改成深蓝色") == "simple"
            assert classify_task_complexity("帮我做一个标准版三国杀卡牌对战游戏") == "complex"
            assert classify_task_complexity("按标准版继续优化界面与出牌逻辑", existing_code="x" * 40_000) == "complex"

            pid_cx = client.post("/api/projects", json={"title": "复杂多Agent测试", "mode": "game"}, headers=alice_headers).json()["meta"]["id"]
            mock_cx = MockClient(
                [
                    # 1. Planner 输出结构化架构清单
                    _msg_response("1. 状态机：准备/发牌/出牌/结算；2. 武将技能与手牌数据结构；3. PC+手机双端布局；4. 边界防空判。"),
                    # 2. Coder 写入首版并校验
                    _tool_call_response([("cx_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "三国杀首版"})]),
                    _tool_call_response([("cx_2", "validate_html", {})]),
                    _msg_response("已完成标准版三国杀初版实现。"),
                    # 3. Reviewer 发现标题细节并用 patch_file 定点修补 + validate_html
                    _tool_call_response([("rev_1", "patch_file", {"old_str": "Hello Game", "new_str": "标准版三国杀", "summary": "质检补齐标题"})]),
                    _tool_call_response([("rev_2", "validate_html", {})]),
                    _msg_response("质检已补齐页面标题并确认校验通过。"),
                ]
            )
            app_main.coding_agent = CodingAgent(ws, client_factory=lambda cfg: mock_cx, usage_tracker=usage)
            r_cx = client.post(
                f"/api/projects/{pid_cx}/chat",
                json={"message": "帮我做一个标准版三国杀卡牌对战游戏", "mode": "game"},
                headers={**alice_headers, **byok_h},
            )
            assert r_cx.status_code == 200
            cx_evts = _parse_sse(r_cx.text)
            cx_roles = {e.get("role") for e in cx_evts if e.get("type") == "status" and e.get("role")}
            assert {"planner", "coder", "reviewer"}.issubset(cx_roles), f"missing roles: {cx_roles}"
            assert "标准版三国杀" in ws.read_code(pid_cx, with_line_numbers=False)
            usage_actions = {r.get("action") for r in usage.get_summary().get("recent", [])}
            assert {"plan", "chat", "review"}.issubset(usage_actions), f"missing usage actions: {usage_actions}"

            # 24c) 独立沙箱域开关（SANDBOX_PUBLIC_BASE_URL）与预览/发布严格 CSP 核验
            orig_sandbox_url = app_main.SANDBOX_PUBLIC_BASE_URL
            try:
                app_main.SANDBOX_PUBLIC_BASE_URL = "https://play.delphi-sandbox.fun"
                r_dep_sb = client.post(f"/api/projects/{pid_cx}/deploy", json={}, headers=alice_headers)
                assert r_dep_sb.status_code == 200
                assert r_dep_sb.json()["public_url"] == f"https://play.delphi-sandbox.fun/published/{pid_cx}/"
                assert client.get("/api/health").json().get("sandbox_base_url") == "https://play.delphi-sandbox.fun"
            finally:
                app_main.SANDBOX_PUBLIC_BASE_URL = orig_sandbox_url

            cx_proj = client.get(f"/api/projects/{pid_cx}", headers=alice_headers).json()
            r_prev_csp = client.get(f"/preview/{pid_cx}/", params={"pt": cx_proj.get("preview_token", "")})
            assert r_prev_csp.status_code == 200
            prev_csp = (r_prev_csp.headers.get("content-security-policy") or "").lower()
            assert "sandbox" in prev_csp and "allow-same-origin" not in prev_csp and "form-action 'none'" in prev_csp and "base-uri 'none'" in prev_csp and "object-src 'none'" in prev_csp
            print("[PASS] 24. 后台任务化 SSE 断线重连、复杂任务多 Agent 协同、外层强沙箱壳与独立沙箱域验证通过")

            # 25. 模型层 429/5xx 自动降级切换、并发排队闸门、三层混合多 Agent 检测与运行时质检升级验收
            from app.agent import classify_task_complexity_detail, reset_model_cooldowns
            from app.config import resolve_fallback_llm_config
            from app.run_manager import BackgroundRunManager

            # 25a) 局部微调防误判白名单 + 多机制特征识别
            d_micro = classify_task_complexity_detail("把三国杀的标题改颜色改成红色", existing_code="x" * 45_000)
            assert d_micro["tier"] == "simple" and d_micro["reason"] == "micro_edit", d_micro
            d_multi = classify_task_complexity_detail("帮我模仿折纸小鸟对对碰做一个双人对战消除游戏，要有小鸟选择和道具选择")
            assert d_multi["tier"] == "complex", d_multi
            d_gray = classify_task_complexity_detail(
                "帮我做一个界面非常精致的复古像素风音乐节拍器与合成器网页，支持调节节拍速度、切换多种音色并带可视化波形和节拍闪烁动画"
            )
            assert d_gray["tier"] == "simple" and d_gray["ambiguous"] is True, d_gray

            # 25b) 模型层 429 自动故障转移 + 冷却期复用 + BYOK 严禁静默切服务端备用 Key
            orig_fb_model = app_config.FALLBACK_LLM_MODEL
            orig_fb_key = app_config.FALLBACK_LLM_API_KEY
            orig_fb_url = app_config.FALLBACK_LLM_BASE_URL
            try:
                app_config.FALLBACK_LLM_MODEL = "qwen-turbo-fallback"
                app_config.FALLBACK_LLM_API_KEY = "sk-fallback-test"
                app_config.FALLBACK_LLM_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
                primary_cfg = {"base_url": "https://api.deepseek.com/v1", "api_key": "sk-primary-test", "model": "deepseek-chat"}
                fb_resolved = resolve_fallback_llm_config(primary_cfg, is_byok=False)
                assert fb_resolved is not None and fb_resolved["model"] == "qwen-turbo-fallback"
                assert resolve_fallback_llm_config(primary_cfg, is_byok=True) is None
            finally:
                app_config.FALLBACK_LLM_MODEL = orig_fb_model
                app_config.FALLBACK_LLM_API_KEY = orig_fb_key
                app_config.FALLBACK_LLM_BASE_URL = orig_fb_url

            reset_model_cooldowns()
            pid_fb_429 = client.post("/api/projects", json={"title": "429降级测试", "mode": "game"}, headers=alice_headers).json()["meta"]["id"]
            called_models: list[str] = []

            class _RateLimit429Error(Exception):
                status_code = 429

            class _FailoverMockCompletions:
                def __init__(self, model_name: str, fallback_script: list[Any]) -> None:
                    self._model_name = model_name
                    self._script = fallback_script

                async def create(self, **kwargs: Any) -> Any:
                    m = kwargs.get("model") or self._model_name
                    called_models.append(str(m))
                    if m == "deepseek-primary":
                        raise _RateLimit429Error("Error code: 429 - rate limit exceeded")
                    return self._script.pop(0)

            class _FailoverMockClient:
                def __init__(self, model_name: str, fallback_script: list[Any]) -> None:
                    self.chat = SimpleNamespace(completions=_FailoverMockCompletions(model_name, fallback_script))

            fb_script = [
                _tool_call_response([("fb_1", "write_file", {"content": SAMPLE_HTML_V1, "summary": "备用模型写入"})]),
                _tool_call_response([("fb_2", "validate_html", {})]),
                _msg_response("备用模型已完成生成。"),
            ]
            fb_agent = CodingAgent(
                ws,
                client_factory=lambda cfg: _FailoverMockClient(cfg["model"], fb_script),
                usage_tracker=usage,
            )

            async def _run_fb_test() -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                async for evt in fb_agent.run_stream(
                    project_id=pid_fb_429,
                    user_message="做个简单点豆子游戏",
                    mode="game",
                    llm_config={"base_url": "https://api.deepseek.com/v1", "api_key": "sk-p", "model": "deepseek-primary"},
                    fallback_llm_config={"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api_key": "sk-fb", "model": "qwen-backup"},
                ):
                    out.append(evt)
                return out

            fb_evts = _asyncio.run(_run_fb_test())
            assert "deepseek-primary" in called_models and "qwen-backup" in called_models
            assert any(e.get("type") == "status" and e.get("fallback_model") == "qwen-backup" for e in fb_evts)
            assert any(e.get("type") == "done" and "备用模型已完成生成" in e.get("reply", "") for e in fb_evts)
            recent_recs = usage.get_summary().get("recent", [])
            assert any(r.get("action") == "chat_fallback" and r.get("model") == "qwen-backup" for r in recent_recs)
            reset_model_cooldowns()

            # 25c) 运行时自适应升级（simple 任务连续 patch 失败 2 次后自动拉起 Reviewer 修复）
            pid_esc = client.post("/api/projects", json={"title": "运行时升级测试", "mode": "game"}, headers=alice_headers).json()["meta"]["id"]
            ws.write_code(pid_esc, SAMPLE_HTML_V1, summary="初始版本")
            esc_mock = MockClient(
                [
                    _tool_call_response([("e1", "patch_file", {"old_str": "NOT_EXIST_1", "new_str": "X", "summary": "尝试1"})]),
                    _tool_call_response([("e2", "patch_file", {"old_str": "NOT_EXIST_2", "new_str": "Y", "summary": "尝试2"})]),
                    _tool_call_response([("e3", "patch_file", {"old_str": "Hello Game", "new_str": "Mid Game", "summary": "尝试3"})]),
                    _tool_call_response([("e4", "validate_html", {})]),
                    _msg_response("先完成基础修改。"),
                    # Runtime Escalation 自动拉起 Reviewer
                    _tool_call_response([("er1", "patch_file", {"old_str": "Mid Game", "new_str": "Escalated Game", "summary": "质检兜底"})]),
                    _tool_call_response([("er2", "validate_html", {})]),
                    _msg_response("质检已接管并完成修复。"),
                ]
            )
            esc_agent = CodingAgent(ws, client_factory=lambda cfg: esc_mock, usage_tracker=usage)

            async def _run_esc_test() -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                async for evt in esc_agent.run_stream(
                    project_id=pid_esc,
                    user_message="优化一下这个小游戏的标题显示",
                    mode="game",
                    llm_config={"base_url": "https://api.deepseek.com/v1", "api_key": "sk-p", "model": "deepseek-primary"},
                ):
                    out.append(evt)
                return out

            esc_evts = _asyncio.run(_run_esc_test())
            assert any(e.get("type") == "status" and e.get("role") == "reviewer" and e.get("escalated") is True for e in esc_evts)
            assert "Escalated Game" in ws.read_code(pid_esc, with_line_numbers=False)

            # 25d) 并发限流排队闸门（max_concurrent_runs=1 时第 2 个并发任务进入队列并推送排队进度）
            async def _run_queue_test() -> list[dict[str, Any]]:
                q_mgr = BackgroundRunManager(max_concurrent_runs=1)
                gate = _asyncio.Event()

                async def _g1() -> Any:
                    yield {"type": "status", "message": "g1 running"}
                    await gate.wait()
                    yield {"type": "done", "reply": "g1 done"}

                async def _g2() -> Any:
                    yield {"type": "done", "reply": "g2 done"}

                r1 = q_mgr.start_run(project_id="p1", owner_id="u1", kind="chat", raw_gen=_g1())
                await _asyncio.sleep(0.02)
                r2 = q_mgr.start_run(project_id="p2", owner_id="u2", kind="chat", raw_gen=_g2())
                await _asyncio.sleep(0.02)
                assert q_mgr.get_stats()["queued_runs"] >= 1
                gate.set()
                evts_r2: list[dict[str, Any]] = []
                async for chunk in q_mgr.subscribe(r2.run_id, after_id=0, heartbeat_interval=5.0):
                    evts_r2.extend(_parse_sse(chunk))
                await r1.task
                return evts_r2

            q_evts = _asyncio.run(_run_queue_test())
            assert any(e.get("type") == "status" and "排队" in e.get("message", "") for e in q_evts)
            assert any(e.get("type") == "done" and e.get("reply") == "g2 done" for e in q_evts)
            assert "concurrency" in client.get("/api/health").json()
            print("[PASS] 25. 模型层 429 自动降级、并发排队闸门、微调防误判、灰区检测与运行时质检升级验收通过")

            # 26. 大文件渐进式加载（>=800行自动大纲过滤 CSS 噪音）、search_code 级联引用检索、行切片读取与防只读折叠死循环验收
            pid_big = client.post("/api/projects", json={"title": "大文件渐进读取测试", "mode": "game"}, headers=alice_headers).json()["meta"]["id"]
            css_noise = "\n".join(f".css-noise-rule-{i} {{ margin: {i % 12}px; padding: 2px; }}" for i in range(1, 820))
            big_html = "\n".join(
                [
                    "<!DOCTYPE html>",
                    "<html lang=\"zh-CN\">",
                    "<head><meta charset=\"UTF-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\"><title>三国杀标准版</title>",
                    "<style>",
                    css_noise,
                    "</style>",
                    "</head>",
                    "<body>",
                    "<main id=\"battleArena\"><div id=\"handZone\"></div><div id=\"logPanel\"></div></main>",
                    "<script>",
                    "const GAME_STATE = { phase: 'play', players: [], turn: 0 };",
                    "const HERO_HOOKS = { onCardLost: [], onHpChange: [] };",
                    "function emitHook(hookName, ctx) {",
                    "  const list = HERO_HOOKS[hookName] || [];",
                    "  list.forEach(fn => fn(ctx));",
                    "}",
                    "function transferCards(fromPlayer, toPlayer, cards) {",
                    "  emitHook('onCardLost', { from: fromPlayer, cards });",
                    "  return cards.length;",
                    "}",
                    "function skillRende(liubei, target, cards) {",
                    "  const moved = transferCards(liubei, target, cards);",
                    "  if (moved >= 2) { liubei.hp += 1; emitHook('onHpChange', { target: liubei }); }",
                    "}",
                    "function handleTurnEnd(player) {",
                    "  if (player.hand && player.hand.length > player.hp) { transferCards(player, null, []); }",
                    "}",
                    "</script>",
                    "</body>",
                    "</html>",
                ]
            )
            ws.write_code(pid_big, big_html, summary="写入600+行大文件")
            probe_agent = CodingAgent(ws, usage_tracker=usage)

            # 26a) 小文件仍返回全量，>=600行大文件未传行范围时自动返回结构大纲且过滤 CSS 噪音
            r_small_read, _ = probe_agent._execute_tool(pid_esc, "read_file", {})
            assert r_small_read.get("mode") == "full"

            r_outline, _ = probe_agent._execute_tool(pid_big, "read_file", {})
            assert r_outline.get("ok") is True and r_outline.get("mode") == "outline", r_outline
            outline_body = r_outline.get("content", "")
            assert len(outline_body) < len(big_html) // 3, "大纲未能显著压缩超大 CSS 噪音"
            assert "css-noise-rule-300" not in outline_body
            assert "battleArena" in outline_body and "GAME_STATE" in outline_body
            assert "emitHook" in outline_body and "transferCards" in outline_body and "skillRende" in outline_body

            # 26b) search_code 精准检索全部引用处 + 行范围切片读取
            r_search, _ = probe_agent._execute_tool(pid_big, "search_code", {"query": "transferCards", "context_lines": 1})
            assert r_search.get("ok") is True and r_search.get("total_matches") == 3, r_search
            assert len(r_search.get("match_lines", [])) == 3
            assert ">>>" in r_search.get("content", "") and "skillRende" in r_search.get("content", "")

            first_hit = r_search["match_lines"][0]
            r_slice, _ = probe_agent._execute_tool(pid_big, "read_file", {"start_line": str(first_hit), "end_line": str(first_hit + 12)})
            assert r_slice.get("ok") is True and r_slice.get("mode") == "slice", r_slice
            assert "function transferCards" in r_slice.get("content", "")
            assert "css-noise-rule-1" not in r_slice.get("content", "")

            # 26c) 端到端链路核验：assistant 带 tool_calls 的消息 content 使用 "" 而非 None（兼容千问/中转网关）
            seen_assistant_contents: list[Any] = []

            class _GatewayCheckCompletions:
                def __init__(self, script_responses: list[Any]) -> None:
                    self._script = list(script_responses)

                async def create(self, **kwargs: Any) -> Any:
                    for m in kwargs.get("messages") or []:
                        if m.get("role") == "assistant" and m.get("tool_calls"):
                            seen_assistant_contents.append(m.get("content"))
                    return self._script.pop(0)

            class _GatewayCheckClient:
                def __init__(self, script_responses: list[Any]) -> None:
                    self.chat = SimpleNamespace(completions=_GatewayCheckCompletions(script_responses))

            gw_client = _GatewayCheckClient(
                [
                    _msg_response("1. 锚点：skillRende 仁德回血上限检查；2. 局部 patch_file 修正。"),
                    _tool_call_response([("gw_1", "read_file", {})]),
                    _tool_call_response([("gw_2", "search_code", {"query": "transferCards", "context_lines": 2})]),
                    _tool_call_response([("gw_3", "patch_file", {"old_str": "if (moved >= 2) { liubei.hp += 1;", "new_str": "if (moved >= 2 && liubei.hp < 4) { liubei.hp += 1;", "summary": "修正仁德回血上限"})]),
                    _tool_call_response([("gw_4", "validate_html", {})]),
                    _msg_response("已按引用检索核对并修正仁德回血上限。"),
                    _msg_response("PASS"),
                ]
            )
            gw_agent = CodingAgent(ws, client_factory=lambda cfg: gw_client, usage_tracker=usage)

            async def _run_gw_test() -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                async for evt in gw_agent.run_stream(
                    project_id=pid_big,
                    user_message="修复仁德回血上限",
                    mode="game",
                    llm_config={"base_url": "https://api.deepseek.com/v1", "api_key": "sk-p", "model": "deepseek-chat"},
                ):
                    out.append(evt)
                return out

            gw_evts = _asyncio.run(_run_gw_test())
            assert any(e.get("type") == "done" and "修正仁德回血上限" in e.get("reply", "") for e in gw_evts)
            assert seen_assistant_contents and all(c == "" for c in seen_assistant_contents), seen_assistant_contents
            assert "liubei.hp < 4" in ws.read_code(pid_big, with_line_numbers=False)

            # 26d) 真实 AsyncOpenAI 客户端构造回归测试 + 只读切片绝不被微压缩提前抹除（防 8 步空转死循环）
            real_client_agent = CodingAgent(ws, client_factory=None, usage_tracker=usage)
            real_client = real_client_agent._create_client(
                {"api_key": "sk-smoke-dummy", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
            )
            assert real_client is not None and getattr(real_client, "timeout", None) is not None

            ro_only_msgs = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "看两段大文件"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "ro_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                        {"id": "ro_2", "type": "function", "function": {"name": "search_code", "arguments": '{"query":"transferCards"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "ro_1", "content": json.dumps({"ok": True, "content": "O" * 3000})},
                {"role": "tool", "tool_call_id": "ro_2", "content": json.dumps({"ok": True, "content": "S" * 3000})},
            ]
            assert _compact_stale_turn_observations(ro_only_msgs) == 0, "未发生写/改文件前严禁折叠只读切片/大纲"
            assert "O" * 3000 in ro_only_msgs[3]["content"]
            print("[PASS] 26. 大文件大纲、search_code 检索、真实 AsyncOpenAI 客户端与防只读微压缩死循环验证通过")
        finally:
            app_main.game_lb_mgr = orig_game_lb
            app_main.game_room_mgr = orig_game_room
            app_main.app_storage_mgr = orig_app_storage

        print("\n全部 26 项冒烟验收测试通过！")
    finally:
        app_main.workspace_mgr = orig_ws
        app_main.coding_agent = orig_agent
        app_main.market_mgr = orig_market
        app_main.usage_tracker = orig_usage
        app_main.free_quota_mgr = orig_quota
        app_main.free_daily_user_limit = orig_user_lim
        app_main.free_daily_global_limit = orig_global_lim
        app_config.DEFAULT_LLM_API_KEY = orig_default_key
        app_config.ADMIN_EMAILS.clear()
        app_config.ADMIN_EMAILS.update(orig_admin_emails)
        app_main.auth_mgr = orig_auth
        app_main.icarus_mgr = orig_icarus
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_all_tests()
