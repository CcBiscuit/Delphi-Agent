<div align="center">
  <img src="web/assets/delphi-logo.svg" alt="Delphi" width="240" />
  <h1>Delphi · 应愿而生</h1>
  <p><strong>AI Coding Agent 全栈互动小游戏与轻量应用创作平台</strong></p>
  <p>
    <em>Seek the Oracle.</em> —— 用自然语言描述灵感，由 AI 助理 <strong>Pythia（皮提亚）</strong> 驱动 ReAct Coding Agent 自动规划、编码、静态校验、沙箱预览自修复，一键上架社区市场或打包为独立 PWA 应用。
  </p>
  <p>
    <a href="https://delphi-agent.fun"><strong>在线体验：https://delphi-agent.fun</strong></a>
    &nbsp;·&nbsp;
    <a href="DEPLOY.md">公网部署指南</a>
    &nbsp;·&nbsp;
    <a href="#五自动化验收安全与基准测试">测试与安全报告</a>
  </p>
</div>

---

## 一、项目概览

**Delphi** 是一套从零构建、已稳定运行在公网的全栈 AI Coding Agent 平台（PC 端与移动端全适配）。用户无需配置开发环境，只需用中文描述想法，即可在数十秒内产出可直接在浏览器或手机桌面运行的单文件互动小游戏与轻量工具应用，并内置**跨设备双人联机房间、全服排行榜、云端防丢存档、一键 PWA 独立安装、社区市场与可视化运营后台**。

### 系统架构

```mermaid
flowchart LR
    U["用户浏览器 (PC / 移动端 / PWA)"] -->|SSE 流式对话 / REST / WS| C["Caddy 2 (自动 HTTPS / 零缓冲 SSE)"]
    C --> API["FastAPI 后端 (app/main.py)"]
    API --> AG["ReAct Coding Agent (app/agent.py)"]
    AG -->|read / write / batch patch / validate| WS["多用户隔离工作区 (app/workspace.py)"]
    AG -->|OpenAI 兼容流式协议| LLM["主力大模型 + 辅助轻量模型分级路由"]
    API --> HUB["联机房间 & 全服榜 & 云端存档 (app/game_hub.py)"]
    API --> MKT["作品市场 & 智能封面 & PWA 打包 (market / cover / pwa)"]
    API --> AUTH["SQLite WAL 认证 / 每日免费配额 / 管理员后台"]
```

---

## 二、核心技术特性

### 1. 分级路由 ReAct / 多 Agent 引擎与后台断点续传（`app/agent.py`、`app/run_manager.py`、`app/prompts.py`、`app/workspace.py`）
- **复杂度分级多 Agent 协同**：简单需求直走单 ReAct Agent（零额外成本）；复杂多系统/状态机或 36KB+ 大文件重构自动路由至 **Planner（无写权限架构规划）→ Coder（支持 `read_file` 分片与原子批量 `patch_file`）→ Reviewer / Fixer（仅限 `patch_file` / `validate_html` 定点质检）** 三角色流水线，保持静态 `system` 前缀不破坏 KV Cache 并按角色记录用量。
- **后台任务化与 SSE `Last-Event-ID` 断点续传**：Agent 运行在独立 `asyncio.Task` 中与前端连接解耦，支持 15 秒 `: ping` 保活心跳、锁屏/切后台自动重连回放与切回项目无损接续进度流。
- **触发式双层上下文压缩**：
  - *单轮微折叠*：同一轮次中旧的大段 `read_file` / `write_file` 观察被后续改码取代后自动压缩为摘要，降低多轮迭代 Token 消耗；
  - *跨轮滚动摘要*：10 条消息内零开销保护 Prompt KV Cache，超出后按批次（每 4 条）增量滚动摘要并持久化至 `meta.json`。
- **生产级鲁棒性自愈**：分段读超时 + 轻量重试/非流式回退 + 总结轮平滑降级 + 残缺大文件拒写保护上一版可用代码 + 近 3 版自动快照裁剪。
- **大小模型分级路由**：代码生成走主力模型，封面绘制与提示词润色可独立配置轻量/免费 `AUX_LLM_*` 模型。

### 2. 零同源泄漏强沙箱、运行时自修复与动态 PWA 打包（`app/sandbox_shell.py`、`app/main.py`、`app/pwa.py`）
- **外层受信任强沙箱壳 + 严格 `sandbox` CSP + 独立沙箱域就绪**：预览态与独立访问 `/published/{id}/`、`/market-play/{id}/` 均强制通过无 `allow-same-origin` 的隔离沙箱运行，所有用户 HTML 响应附加 `Content-Security-Policy: sandbox ...; connect-src 'none'; form-action 'none'; base-uri 'none'; object-src 'none'`，彻底阻断主站登录态窃取；并支持通过 `SANDBOX_PUBLIC_BASE_URL` 切换独立沙箱域名。
- **一键独立安装（PWA）与源码下载分流**：为每个已发布/市场作品动态生成独立 `manifest.webmanifest`、离线 `sw.js` 与基于作品真实封面自动光栅化的 192/512 PNG 桌面图标，区分「安装应用」与「下载源码 `.html`」。

### 3. 轻游戏运行时生态 SDK：`window.DelphiGame`（`app/game_hub.py`）
- **跨设备双人联机**：基于 FastAPI WebSocket 实现 4 位房间号创建/加入、状态同步与掉线清理（内置双人联机示范作《奥林匹斯联机五子棋》）。
- **云端全服排行榜**：支持高分榜与自定义单位倒序榜（秒/步/胜），新窗口独立打开仍共享访客/账号身份并自动注入全服榜浮钮。
- **通用云端防丢存档**：轻量 App 与小游戏可调用云端键值存储，解决本地 `localStorage` 清理丢失问题。

### 4. 作品市场、多信号智能封面与社区互动（`app/market.py`、`app/cover.py`、`app/auth.py`）
- **多信号加权智能封面**：优先由模型生成 16:9 矢量 SVG 封面并通过 **XML AST 白名单清洗**（防 SVG XSS）；配额满或离线时结合「标题 + 原始需求 + 完整 `<body>` 可见文本」加权识别玩法主题（含三消/棋盘/战术撤离等 17 类专属模板）。
- **完整创作者闭环**：作品原地更新（保留原赞评与封面）、一键改编、创作者公开主页、站内私信、楼中楼评论与通知中心。
- **认证、配额与可视化管理后台**：SQLite WAL 模式 + PBKDF2-SHA256 密码存储，支持 SMTP 真实邮箱验证码 / Cloudflare Turnstile 人机验证与免配置演示双模；内置公网免费每日次数/Token 硬上限保护、BYOK 自带密钥放行与 `ADMIN_EMAILS` 鉴权管理后台。

### 5. 双端打磨与等待期体验（`web/index.html`、`app/icarus.py`）
- **桌面端 & 移动端原生体验**：支持浅色帕特农 / 黑曜石暗色双主题、全屏游玩模式、移动端底部毛玻璃原生 Tab Bar（零横向滚动）、全站自托管 `.woff2` 字体栈（国内 5G / 微信内置浏览器零阻塞秒开）。
- **等待期伊卡洛斯小游戏**：AI 生成代码期间可直接在输入框上方游玩无边框伊卡洛斯飞行小游戏（金羽无敌冲刺碎柱、彩羽满血、黑白羽叠层缩放、渐进变速与反作弊排行榜）。

---

## 三、项目结构

```text
coding-agent-mvp/
├── app/
│   ├── main.py             # FastAPI 应用入口、SSE/WS 路由、反代真实 IP、安全头与限流中间件
│   ├── agent.py            # 复杂度路由 ReAct / 三角色多 Agent 引擎、双层上下文压缩与自愈容错
│   ├── run_manager.py      # 后台异步 Agent 任务总线、Last-Event-ID 断点续传与 15s SSE 心跳
│   ├── sandbox_shell.py    # 独立作品页外层受信任强沙箱壳、postMessage RPC 代理与严格 CSP
│   ├── prompts.py          # 分模式 System Prompt、Planner/Reviewer 提示词与报错修复 Prompt
│   ├── workspace.py        # 多用户隔离工作区、批量原子 patch、3 版本快照裁剪与静态校验
│   ├── game_hub.py         # WebSocket 双人联机房间、全服排行榜与云端防丢存档管理
│   ├── pwa.py              # 动态 Manifest / 离线 Service Worker / PNG 图标与跨浏览器安装引导
│   ├── market.py           # 作品市场、预置种子作品自动迁移、原地更新、评论、私信与通知
│   ├── cover.py            # AI 矢量封面生成、XML AST SVG 清洗与 17 类多信号加权兜底封面
│   ├── auth.py             # SQLite WAL 认证体系、PBKDF2 哈希、双模核验与防爆破
│   ├── icarus.py           # 等待期伊卡洛斯小游戏排行榜与反作弊校验
│   ├── deploy.py           # 发布快照与可选 GitHub Pages 推送
│   ├── usage.py            # Token 统计、按日趋势与公网免费配额/Token 硬上限控制
│   └── config.py           # 环境变量解析、大小模型分级路由、管理员白名单与 SSRF 防护
├── web/
│   ├── index.html          # 响应式单页前端（PC + 移动端、浅/深双主题、互动新手引导）
│   └── assets/             # 自托管 woff2 字体栈、Pythia 头像与压缩后的预置作品封面
├── tests/
│   ├── test_smoke.py       # 24 项全链路自动化冒烟测试（离线 Mock，约 15 秒完成）
│   ├── security_probe.py   # 40 项 OWASP & AI Agent 安全红队自动化探测（0 漏洞）
│   └── agent_benchmark.py  # 真实模型效率、延迟、语法与需求覆盖率基准测试脚本
├── Dockerfile              # 生产镜像（Python 3.11-slim + CST-8 时区 + 健康检查）
├── docker-compose.yml      # 一键编排（默认绑定 127.0.0.1 + 可选 Caddy 自动 HTTPS）
├── Caddyfile               # Caddy 2 反向代理（自动 HTTPS、X-Real-IP、SSE 零缓冲）
├── .env.example            # 环境变量模板（不含任何真实密钥）
└── DEPLOY.md               # 云服务器与容器云公网部署说明
```

---

## 四、本地快速启动

### 方式 1：Python 虚拟环境运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env   # 可选：填入 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
.\.venv\Scripts\python.exe run.py
```

启动后访问 `http://127.0.0.1:8000`（也可不修改 `.env`，直接在页面「设置 → 模型配置」中填入自有 API Key）。

### 方式 2：Docker Compose 一键运行

```bash
cp .env.example .env
# 本地仅 HTTP 运行
docker compose up -d --build
# 生产环境配合 Caddy 自动 HTTPS 运行（需在 .env 配置 SITE_DOMAIN）
docker compose --profile https up -d --build
```

---

## 五、自动化验收、安全与基准测试

```powershell
# 1. 24 项全链路功能冒烟验收（离线 Mock，无需真实 API Key）
.\.venv\Scripts\python.exe tests/test_smoke.py

# 2. 40 项 OWASP & AI Agent 红队安全探测（路径穿越、SSRF、SVG XSS、同源沙箱隔离、越权等）
.\.venv\Scripts\python.exe tests/security_probe.py

# 3. 真实模型 Coding Agent 基准评测（需配置真实 LLM_API_KEY）
.\.venv\Scripts\python.exe tests/agent_benchmark.py --quick
```

---

## 六、公网部署

详细步骤请查看 **[DEPLOY.md](DEPLOY.md)**，推荐使用 **阿里云/腾讯云轻量服务器 + Docker Compose + Caddy 2 自动 HTTPS**（支持零缓冲 SSE 流式推送与持久化 `/app/workspaces` 数据卷）。
