from __future__ import annotations

import base64
import socket
from typing import Any

import httpx

from app.workspace import WorkspaceManager


def get_lan_ip() -> str:
    """尝试获取本机局域网 IPv4（便于同一 Wi-Fi 下的手机扫码预览）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            return ip or "127.0.0.1"
    except OSError:
        return "127.0.0.1"


def publish_local(
    workspace_mgr: WorkspaceManager,
    project_id: str,
    base_url: str,
    port: int = 8000,
    is_public: bool = False,
) -> dict[str, Any]:
    """将当前 index.html 固化为干净的发布快照（不注入预览调试脚本）。"""
    workspace_mgr.copy_to_published(project_id)
    clean_base = base_url.rstrip("/")
    local_url = f"{clean_base}/published/{project_id}/"
    if is_public:
        # 公网/容器部署环境下不暴露容器内网 IP（如 172.17.x.x）
        return {
            "local_url": local_url,
            "lan_url": local_url,
            "public_url": local_url,
        }
    lan_ip = get_lan_ip()
    lan_url = f"http://{lan_ip}:{port}/published/{project_id}/" if lan_ip != "127.0.0.1" else local_url
    return {
        "local_url": local_url,
        "lan_url": lan_url,
        "public_url": None,
    }


async def publish_github_pages(
    workspace_mgr: WorkspaceManager,
    project_id: str,
    github_token: str,
    owner: str,
    repo: str,
    branch: str = "main",
) -> dict[str, Any]:
    """通过 GitHub Contents API 将发布快照推送至 GitHub Pages 仓库。"""
    published_file = workspace_mgr.get_published_path(project_id)
    if published_file is None:
        published_file = workspace_mgr.copy_to_published(project_id)

    html_bytes = published_file.read_bytes()
    encoded = base64.b64encode(html_bytes).decode("ascii")
    remote_path = f"projects/{project_id}/index.html"
    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{remote_path}"
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        existing_sha: str | None = None
        get_resp = await client.get(api_url, headers=headers, params={"ref": branch})
        if get_resp.status_code == 200:
            existing_sha = get_resp.json().get("sha")
        elif get_resp.status_code not in {404}:
            raise RuntimeError(f"查询 GitHub 仓库失败（HTTP {get_resp.status_code}）：{get_resp.text[:200]}")

        payload: dict[str, Any] = {
            "message": f"deploy: publish project {project_id}",
            "content": encoded,
            "branch": branch,
        }
        if existing_sha:
            payload["sha"] = existing_sha

        put_resp = await client.put(api_url, headers=headers, json=payload)
        if put_resp.status_code not in {200, 201}:
            raise RuntimeError(f"推送 GitHub Pages 失败（HTTP {put_resp.status_code}）：{put_resp.text[:200]}")

    public_url = f"https://{owner}.github.io/{repo}/projects/{project_id}/"
    workspace_mgr.update_meta(project_id, public_url=public_url)
    return {
        "public_url": public_url,
        "remote_path": remote_path,
    }
