import uvicorn

from app.config import HOST, PORT
from app.deploy import get_lan_ip

if __name__ == "__main__":
    lan_ip = get_lan_ip()
    print("=" * 60)
    print("  DELPHI · 应愿而生 (Coding Agent MVP)")
    print(f"  本地访问:   http://127.0.0.1:{PORT}")
    if lan_ip != "127.0.0.1":
        print(f"  局域网访问: http://{lan_ip}:{PORT}")
    print("=" * 60)
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=True)
