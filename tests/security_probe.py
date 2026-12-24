"""Delphi 攻击者视角安全探测脚本（红队回归套件）。

在临时隔离目录中启动进程内 FastAPI 应用（TestClient + Mock LLM），
模拟常见攻击手法并逐项输出 SECURE / VULNERABLE / INFO：

  python tests/security_probe.py          # 打印报告；存在 VULNERABLE 时退出码为 1
  python tests/security_probe.py --json   # 额外输出 JSON 报告

不会访问真实大模型、不会触碰真实 workspaces 数据。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import config as app_config  # noqa: E402
from app import main as app_main  # noqa: E402
from app.agent import CodingAgent  # noqa: E402
from app.auth import AuthManager  # noqa: E402
from app.cover import sanitize_svg  # noqa: E402
from app.market import MarketManager  # noqa: E402
from app.usage import UsageTracker  # noqa: E402
from app.workspace import WorkspaceManager  # noqa: E402

SAMPLE_HTML = """<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<title>私有作品</title></head><body><h1>SECRET-PRIVATE-CODE-42</h1><script>console.log(1)</script></body></html>"""

RESULTS: list[dict] = []


def record(cid: str, category: str, attack: str, vulnerable: bool, detail: str, severity: str = "medium") -> None:
    RESULTS.append(
        {
            "id": cid,
            "category": category,
            "attack": attack,
            "status": "VULNERABLE" if vulnerable else "SECURE",
            "severity": severity if vulnerable else "-",
            "detail": detail,
        }
    )


def info(cid: str, category: str, attack: str, detail: str) -> None:
    RESULTS.append({"id": cid, "category": category, "attack": attack, "status": "INFO", "severity": "-", "detail": detail})


class _EchoCompletions:
    async def create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="好的。", tool_calls=None))],
            usage=None,
        )


def _mock_factory(cfg):
    return SimpleNamespace(chat=SimpleNamespace(completions=_EchoCompletions()))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="delphi_secprobe_"))
    orig = (app_main.workspace_mgr, app_main.usage_tracker, app_main.market_mgr, app_main.auth_mgr, app_main.coding_agent)
    try:
        ws = WorkspaceManager(root_dir=tmp)
        usage = UsageTracker(root_dir=tmp)
        mkt = MarketManager(root_dir=tmp)
        auth = AuthManager(db_path=tmp / "_auth.db", avatars_dir=tmp / "_avatars", code_cooldown_seconds=0)
        agent = CodingAgent(ws, client_factory=_mock_factory, usage_tracker=usage)
        app_main.workspace_mgr, app_main.usage_tracker, app_main.market_mgr, app_main.auth_mgr, app_main.coding_agent = (
            ws, usage, mkt, auth, agent,
        )
        app_main.rate_limiter.reset()
        c = TestClient(app_main.app)

        def human() -> str | None:
            r_ch = c.post("/api/auth/challenge")
            if r_ch.status_code != 200:
                return None
            r_v = c.post("/api/auth/challenge/verify", json={"challenge_id": r_ch.json()["challenge_id"]})
            if r_v.status_code != 200:
                return None
            return r_v.json()["human_token"]

        def register(email: str, pw: str = "Passw0rd!", guest: str = "") -> dict:
            code = c.post("/api/auth/send-code", json={"email": email, "human_token": human(), "purpose": "register"}).json()["dev_code"]
            r = c.post("/api/auth/register", json={"email": email, "password": pw, "code": code, "display_name": email[:5], "claim_guest_id": guest})
            assert r.status_code == 200, r.text
            return r.json()

        alice = register("alice@example.com")
        bob = register("bob@example.com")
        HA = {"Authorization": f"Bearer {alice['token']}"}
        HB = {"Authorization": f"Bearer {bob['token']}"}

        pid_a = c.post("/api/projects", json={"title": "alice私有", "mode": "game"}, headers=HA).json()["meta"]["id"]
        ws.write_code(pid_a, SAMPLE_HTML, summary="init")

        # ------------------------------------------------------------------ A1 路径穿越
        trav = [
            c.get("/api/projects/..%2F..%2Fapp"),
            c.get(f"/api/projects/{pid_a}/file", params={"path": "../../app/config.py"}, headers=HA),
            c.get(f"/api/projects/{pid_a}/file", params={"path": "..\\..\\.env"}, headers=HA),
            c.get("/api/market/covers/..%2F..%2F_auth.db"),
            c.get("/api/auth/avatars/..%2F_auth.db"),
            c.get("/assets/..%2F..%2F.env"),
            c.get("/assets/../../.env"),
            c.get("/preview/..%2F..%2Fapp/"),
        ]
        leaked = [r.status_code for r in trav if r.status_code == 200 and ("LLM_" in r.text or "SQLite" in r.text[:32] or "import" in r.text[:200])]
        record("A01", "路径穿越", "../ 与编码变体读取 .env / _auth.db / 源码", bool(leaked),
               f"8 个变体状态码: {[r.status_code for r in trav]}", "critical")

        # ------------------------------------------------------------------ A2 越权访问 (IDOR)
        r_api = c.get(f"/api/projects/{pid_a}", headers=HB)
        record("A02", "越权访问", "Bob 用 API 读取 Alice 私有项目", r_api.status_code == 200, f"HTTP {r_api.status_code}", "high")
        r_prev = c.get(f"/preview/{pid_a}/", headers=HB)
        record("A03", "越权访问", "Bob 通过 /preview/{id}/ 读取 Alice 私有项目源码",
               r_prev.status_code == 200 and "SECRET-PRIVATE-CODE-42" in r_prev.text, f"HTTP {r_prev.status_code}", "high")
        r_dl = c.get(f"/api/projects/{pid_a}/download")
        record("A04", "越权访问", "匿名通过 /download 下载 Alice 私有项目",
               r_dl.status_code == 200 and "SECRET-PRIVATE-CODE-42" in r_dl.text, f"HTTP {r_dl.status_code}", "high")
        r_del = c.delete(f"/api/projects/{pid_a}", headers=HB)
        record("A05", "越权访问", "Bob 删除 Alice 项目", r_del.status_code == 200, f"HTTP {r_del.status_code}", "critical")

        # 访客项目：省略 X-Guest-Id 头是否绕过归属校验
        pid_g = c.post("/api/projects", json={"title": "访客项目"}, headers={"X-Guest-Id": "guest_victim_1"}).json()["meta"]["id"]
        ws.write_code(pid_g, SAMPLE_HTML, summary="init")
        r_g_other = c.get(f"/api/projects/{pid_g}", headers={"X-Guest-Id": "guest_attacker"})
        r_g_none = c.get(f"/api/projects/{pid_g}")
        record("A06", "越权访问", "攻击者省略 X-Guest-Id 头读取他人访客项目",
               r_g_none.status_code == 200, f"带错误 guest 头 HTTP {r_g_other.status_code}；不带头 HTTP {r_g_none.status_code}", "high")

        # ------------------------------------------------------------------ A3 市场隐私 / 信息泄露
        pub = c.post("/api/market/publish", json={"project_id": pid_a, "title": "公开作品", "category": "game",
                                                  "cover_svg": None}, headers=HA)
        item = pub.json().get("item", {}) if pub.status_code == 200 else {}
        item_id = item.get("id", "")
        if item_id:
            c.post(f"/api/market/{item_id}/favorite", headers=HA)
            c.post(f"/api/market/{item_id}/visit", headers=HA)
        alice_id = alice["user"]["id"]
        r_fav = c.get("/api/market", params={"tab": "favorites", "user_id": alice_id})
        r_hist = c.get("/api/market", params={"tab": "history", "user_id": alice_id})
        spy = len(r_fav.json().get("items", [])) + len(r_hist.json().get("items", []))
        record("A07", "隐私泄露", "匿名传 user_id=Alice 查看其收藏/浏览足迹", spy > 0, f"窃取到 {spy} 条记录", "medium")
        r_pub_anon = c.get(f"/api/market/{item_id}") if item_id else None
        anon_item = r_pub_anon.json().get("item", {}) if r_pub_anon and r_pub_anon.status_code == 200 else {}
        leak_src = bool(anon_item.get("source_project_id"))
        record("A08", "信息泄露", "市场作品 JSON 向匿名用户暴露作者私有 source_project_id（可串联 A03 读最新私有代码）",
               leak_src, f"匿名查看 source_project_id={anon_item.get('source_project_id')!r}", "medium")

        # ------------------------------------------------------------------ A4 未授权管理操作
        r_usage = c.delete("/api/usage")
        record("A09", "未授权操作", "匿名 DELETE /api/usage 清空全站用量记录", r_usage.status_code == 200, f"HTTP {r_usage.status_code}", "medium")
        usage.record(project_id=pid_a, model="test", action="chat", prompt_tokens=10, completion_tokens=10, total_tokens=20)
        r_usage_get = c.get("/api/usage")
        anon_recent = r_usage_get.json().get("recent", []) if r_usage_get.status_code == 200 else []
        record("A10", "信息泄露", "匿名 GET /api/usage 暴露单项目调用明细 recent", bool(anon_recent),
               f"HTTP {r_usage_get.status_code}, 匿名可见 recent 条数={len(anon_recent)}", "low")

        # ------------------------------------------------------------------ A5 SSRF / 服务器密钥外泄
        saved_key = app_config.DEFAULT_LLM_API_KEY
        app_config.DEFAULT_LLM_API_KEY = "sk-SERVER-REAL-KEY"
        try:
            cfg = app_config.resolve_llm_config(None, "https://attacker.example/v1", None)
        finally:
            app_config.DEFAULT_LLM_API_KEY = saved_key
        record("A11", "SSRF/密钥外泄", "仅伪造 X-LLM-Base-URL 头，诱导服务器把 .env 密钥发往攻击者域名",
               cfg["api_key"] == "sk-SERVER-REAL-KEY" and "attacker" in cfg["base_url"],
               f"resolved base_url={cfg['base_url']}, 使用服务器密钥={cfg['api_key'] == 'sk-SERVER-REAL-KEY'}", "critical")
        cfg2 = app_config.resolve_llm_config(None, "http://169.254.169.254/latest", None)
        record("A12", "SSRF", "X-LLM-Base-URL 指向云元数据/内网地址", "169.254" in cfg2["base_url"],
               f"resolved base_url={cfg2['base_url']}", "high")

        # ------------------------------------------------------------------ A6 人机验证与暴力破解
        app_main.rate_limiter.reset()
        t0 = time.time()
        tokens = [t for t in (human() for _ in range(20)) if t]
        record("A13", "人机验证绕过", "脚本直接调用 challenge+verify 连续批量获取 20 个凭证（无频率限制）",
               len(tokens) >= 20, f"成功 {len(tokens)}/20 个凭证 / {time.time() - t0:.2f}s（其余已被 429 拦截）", "medium")
        app_main.rate_limiter.reset()
        fails_401 = 0
        locked_429 = 0
        for i in range(10):
            app_main.rate_limiter.reset()
            r = c.post("/api/auth/login", json={"email": "alice@example.com", "password": f"wrong{i}", "human_token": human()})
            if r.status_code == 401:
                fails_401 += 1
            elif r.status_code == 429:
                locked_429 += 1
        app_main.rate_limiter.reset()
        r_ok = c.post("/api/auth/login", json={"email": "alice@example.com", "password": "Passw0rd!", "human_token": human()})
        record("A14", "暴力破解", "连续错误密码后是否触发账号锁定/429 限速", locked_429 == 0 and r_ok.status_code == 200,
               f"401={fails_401}次，429锁定={locked_429}次；锁定期间正确密码 HTTP {r_ok.status_code}", "high")
        r_enum1 = c.post("/api/auth/check-email", json={"email": "alice@example.com"}).json()
        r_enum2 = c.post("/api/auth/check-email", json={"email": "nobody@example.com"}).json()
        info("A15", "账号枚举", "check-email 区分已注册/未注册（两步登录的产品取舍）",
             f"alice exists={r_enum1['exists']} display_name={r_enum1.get('display_name')!r}; nobody exists={r_enum2['exists']}")
        import app.auth as app_auth_mod
        orig_env = app_auth_mod.DELPHI_ENV
        app_auth_mod.DELPHI_ENV = "production"
        try:
            app_main.rate_limiter.reset()
            r_sc = c.post("/api/auth/send-code", json={"email": "victim@corp.com", "human_token": human(), "purpose": "register"})
            sc = r_sc.json() if r_sc.status_code == 200 else {}
        finally:
            app_auth_mod.DELPHI_ENV = orig_env
        record("A16", "身份伪造", "生产环境（DELPHI_ENV=production）未配置 SMTP 时禁止回显验证码",
               bool(sc.get("dev_code")), f"production 模式 HTTP {r_sc.status_code}, dev_code 回显={bool(sc.get('dev_code'))}", "high")

        # ------------------------------------------------------------------ A7 会话管理
        tok_old = alice["token"]
        r_pw = c.post("/api/auth/password", json={"old_password": "Passw0rd!", "new_password": "NewPassw0rd!"}, headers=HA)
        still = c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_old}"}).json()["authenticated"]
        record("A17", "会话管理", "修改密码后旧会话令牌是否仍有效", still, f"旧 token authenticated={still}", "medium")
        if r_pw.status_code == 200 and r_pw.json().get("token"):
            HA = {"Authorization": f"Bearer {r_pw.json()['token']}"}
        c.post("/api/auth/logout", headers=HB)
        after_logout = c.get("/api/auth/me", headers=HB).json()["authenticated"]
        record("A18", "会话管理", "登出后令牌重放", after_logout, f"登出后 authenticated={after_logout}", "high")
        app_main.rate_limiter.reset()
        bob = register("bob2@example.com")
        HB = {"Authorization": f"Bearer {bob['token']}"}

        # ------------------------------------------------------------------ A8 注入类
        sqli = c.post("/api/auth/login", json={"email": "' OR '1'='1' --@x.com", "password": "x", "human_token": human()})
        sqli2 = c.post("/api/auth/check-email", json={"email": "a@b.com' UNION SELECT password_hash FROM users--"})
        record("A19", "SQL 注入", "邮箱字段注入 ' OR 1=1 / UNION", sqli.status_code == 200 or (sqli2.status_code == 200 and sqli2.json().get("exists")),
               f"login HTTP {sqli.status_code}; check-email HTTP {sqli2.status_code}（参数化查询 + 邮箱正则）", "critical")

        svg_payloads = {
            "斜杠分隔事件属性 <svg/onload>": '<svg/onload=alert(document.domain) xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360"><rect width="640" height="360" fill="#123456"/>' + "<!--" + "x" * 160 + "--></svg>",
            "嵌套拆分 <scr<script></script>ipt>": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360"><rect width="640" height="360"/><scr<script></script>ipt>alert(document.cookie)</script>' + "<!--" + "x" * 160 + "--></svg>",
            "实体编码 javascript: 链接": '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 640 360"><a xlink:href="&#106;avascript:alert(1)"><rect width="640" height="360"/></a>' + "<!--" + "x" * 160 + "--></svg>",
            "未闭合 <script> 标签": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360"><rect width="640" height="360"/><script href="data:,alert(1)" />' + "<!--" + "x" * 160 + "--></svg>",
            "<set> 动画注入 onbegin": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360"><rect width="640" height="360"><set attributeName="fill" to="red" onbegin=alert(1) /></rect>' + "<!--" + "x" * 160 + "--></svg>",
        }
        bypass = []
        for name, payload in svg_payloads.items():
            out = sanitize_svg(payload) or ""
            if re.search(r"<script|[\s/\"']on[a-z]+\s*=|&#0*106;avascript|javascript:", out, re.IGNORECASE):
                bypass.append(name)
        record("A20", "存储型 XSS", "上架作品时提交恶意 SVG 封面（同源 /api/market/covers/*.svg 直接执行）",
               bool(bypass), f"{len(bypass)}/{len(svg_payloads)} 个载荷绕过清洗: {bypass}", "high")
        if item_id:
            r_pub = c.post("/api/market/publish", json={"project_id": pid_a, "title": "x", "category": "game",
                                                        "cover_svg": list(svg_payloads.values())[0]}, headers=HA)
            cov = r_pub.json().get("item", {}).get("cover_url", "") if r_pub.status_code == 200 else ""
            if cov.startswith("/api/market/covers/"):
                rc = c.get(cov.split("?")[0])
                info("A20b", "存储型 XSS", "恶意封面落盘后的实际响应",
                     f"Content-Type={rc.headers.get('content-type')}; 含 onload={'onload' in rc.text}; CSP={rc.headers.get('content-security-policy')}")

        xss = '<img src=x onerror=alert(document.cookie)>'
        r_cm = c.post(f"/api/market/{item_id}/comments", json={"content": xss}, headers=HB) if item_id else None
        stored_raw = bool(r_cm is not None and r_cm.status_code == 200 and xss in json.dumps(r_cm.json(), ensure_ascii=False))
        web = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
        info("A21", "存储型 XSS", "评论 / 昵称写入 <img onerror>",
             f"后端原样存储={stored_raw}；前端 escapeHtml 调用 {web.count('escapeHtml(')} 处、innerHTML 赋值 {web.count('innerHTML')} 处（需人工复核模板拼接）")

        # ------------------------------------------------------------------ A9 前端同源沙箱逃逸
        frames = re.findall(r'<iframe[^>]*id="(\w+)"[^>]*sandbox="([^"]+)"', web)
        weak = [fid for fid, sb in frames if "allow-scripts" in sb and "allow-same-origin" in sb]
        record("A22", "沙箱逃逸", "AI 生成/他人发布的 HTML 在同源 iframe 中运行（allow-scripts + allow-same-origin）可读取父页面 localStorage 中的登录令牌与 LLM 密钥",
               bool(weak), f"弱沙箱 iframe: {weak}；预览与试玩同源 {app_main.app.title!r}", "critical")
        listener = re.search(r'addEventListener\("message",\s*event\s*=>\s*\{([\s\S]{0,400})', web)
        no_src_check = bool(listener and "event.source" not in listener.group(1) and "event.origin" not in listener.group(1))
        record("A23", "postMessage 伪造", "父页面 message 监听未校验 event.source/origin，可伪造报错触发自动修复（消耗额度 + 提示注入）",
               no_src_check, "监听器未校验来源" if no_src_check else "已校验来源", "medium")

        # ------------------------------------------------------------------ A10 资源滥用 / DoS
        big = c.post(f"/api/projects/{pid_g}/chat", json={"message": "x" * 8001}, headers={"X-Guest-Id": "guest_victim_1"})
        record("A24", "输入校验", "超长对话消息 (8001 字)", big.status_code == 200, f"HTTP {big.status_code}", "low")
        app_main.rate_limiter.reset()
        ok_n = 0
        t0 = time.time()
        for _ in range(30):
            r = c.post(f"/api/projects/{pid_g}/chat", json={"message": "hi"}, headers={"X-Guest-Id": "guest_victim_1"})
            ok_n += r.status_code == 200
        record("A25", "资源滥用", "匿名访客 30 次连发对话（消耗服务器 LLM 额度）是否限流", ok_n >= 30,
               f"{ok_n}/30 被受理，其余返回 429，耗时 {time.time() - t0:.2f}s", "high")
        huge = c.post("/api/auth/check-email", content=b'{"email":"' + b"a" * 5_000_000 + b'@x.com"}',
                      headers={"Content-Type": "application/json"})
        record("A26", "DoS", "5MB 超大请求体是否在网关层被拒", huge.status_code not in {413},
               f"HTTP {huge.status_code}（应用层才拒绝，无全局 body 上限）", "low")
        r_rb = c.post(f"/api/projects/{pid_g}/rollback/-1", headers={"X-Guest-Id": "guest_victim_1"})
        record("A27", "输入校验", "回滚到非法版本号 -1", r_rb.status_code == 200, f"HTTP {r_rb.status_code}", "low")

        # ------------------------------------------------------------------ A11 业务逻辑越权
        if item_id:
            r_un = c.delete(f"/api/market/{item_id}", headers=HB)
            record("A28", "业务越权", "Bob 下架 Alice 的市场作品", r_un.status_code == 200, f"HTTP {r_un.status_code}", "high")
            r_cov = c.post(f"/api/market/{item_id}/regenerate-cover", headers=HB)
            record("A29", "业务越权", "Bob 更换 Alice 作品封面", r_cov.status_code == 200, f"HTTP {r_cov.status_code}", "medium")
            r_like = c.post(f"/api/market/{item_id}/like")
            record("A30", "业务越权", "匿名点赞刷量", r_like.status_code == 200, f"HTTP {r_like.status_code}", "low")
            cm_id = (r_cm.json().get("comment") or {}).get("id") if r_cm is not None and r_cm.status_code == 200 else None
            if cm_id:
                r_dc = c.delete(f"/api/market/{item_id}/comments/{cm_id}", headers={"Authorization": f"Bearer {register('eve@example.com')['token']}"})
                record("A31", "业务越权", "Eve 删除 Bob 的评论", r_dc.status_code == 200, f"HTTP {r_dc.status_code}", "medium")
        fake_ext = "data:image/png;base64," + __import__("base64").b64encode(b"not-a-valid-png-binary-payload").decode()
        r_av = c.post("/api/auth/avatar", json={"data_url": fake_ext}, headers=HB)
        record("A32", "文件上传", "伪装成 PNG 的非法内容作为头像上传", r_av.status_code == 200, f"HTTP {r_av.status_code}（魔数校验）", "high")

        # ------------------------------------------------------------------ A12 配置 / 头部
        r_cors = c.options("/api/projects", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        info("A33", "CORS", "任意来源跨域预检", f"Access-Control-Allow-Origin={r_cors.headers.get('access-control-allow-origin')}（Bearer 头鉴权、无 Cookie，CSRF 风险低）")
        r_home = c.get("/")
        missing = [h for h in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy") if h not in r_home.headers]
        record("A34", "安全响应头", "首页缺少 CSP / X-Frame-Options / nosniff 等防护头（可被点击劫持）", bool(missing), f"缺失: {missing}", "low")
        r_fp = c.get("/font-preview")
        record("A35", "攻击面", "遗留调试路由 /font-preview 仍对外暴露", r_fp.status_code == 200, f"HTTP {r_fp.status_code}", "low")
        h = c.get("/api/health").json()
        info("A36", "信息泄露", "/api/health 暴露配置信息", json.dumps(h, ensure_ascii=False))

        # ------------------------------------------------------------------ A13 独立作品强沙箱、后台任务越权与多用户云存档隔离
        if item_id:
            r_mp = c.get(f"/market-play/{item_id}/")
            mp_no_shell = ('id="delphiSandboxFrame"' not in r_mp.text) or ("allow-same-origin" in r_mp.text)
            r_mp_emb = c.get(f"/market-play/{item_id}/?embed=1")
            emb_csp = (r_mp_emb.headers.get("content-security-policy") or "").lower()
            emb_bad = (
                "sandbox" not in emb_csp
                or "allow-same-origin" in emb_csp
                or "connect-src 'none'" not in emb_csp
                or "form-action 'none'" not in emb_csp
                or "base-uri 'none'" not in emb_csp
                or "object-src 'none'" not in emb_csp
            )
            record(
                "A38",
                "同源隔离",
                "独立打开市场作品页防同源窃取（外层沙箱壳无 allow-same-origin + 嵌入页强制 sandbox/CSP）",
                mp_no_shell or emb_bad,
                f"shell_ok={not mp_no_shell}, embed_csp={emb_csp[:120]}",
                "high",
            )
        r_bob_ar = c.get(f"/api/projects/{pid_a}/active-run", headers=HB)
        record("A39", "越权访问", "Bob 探测 Alice 私有项目的后台生成任务状态", r_bob_ar.status_code == 200, f"HTTP {r_bob_ar.status_code}", "high")
        r_sa = c.put("/api/apps/market:probe-app/storage/secret_slot", json={"value": {"token": "ALICE_PRIVATE_DATA"}}, headers=HA)
        r_sb = c.get("/api/apps/market:probe-app/storage/secret_slot", headers=HB)
        leaked_storage = r_sb.status_code == 200 and "ALICE_PRIVATE_DATA" in r_sb.text
        record("A40", "多用户隔离", "Bob 读取同一应用下 Alice 的云端存档数据", leaked_storage, f"put={r_sa.status_code}, bob_get={r_sb.status_code}", "high")

    finally:
        app_main.workspace_mgr, app_main.usage_tracker, app_main.market_mgr, app_main.auth_mgr, app_main.coding_agent = orig
        shutil.rmtree(tmp, ignore_errors=True)

    sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "-": 4}
    vulns = [r for r in RESULTS if r["status"] == "VULNERABLE"]
    print(f"\n==== Delphi 安全探测：{len(RESULTS)} 项，VULNERABLE {len(vulns)}，SECURE {sum(r['status']=='SECURE' for r in RESULTS)}，INFO {sum(r['status']=='INFO' for r in RESULTS)} ====")
    for r in sorted(RESULTS, key=lambda x: (x["status"] != "VULNERABLE", sev_rank[x["severity"]], x["id"])):
        print(f"[{r['status']:<10}] {r['id']:<5} {r['severity']:<8} {r['category']:<8} {r['attack']}\n{'':>17}-> {r['detail']}")
    if "--json" in sys.argv:
        out = ROOT_DIR / "tests" / "security_report.json"
        out.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON 报告已写入 {out}")
    return 1 if vulns else 0


if __name__ == "__main__":
    raise SystemExit(main())
