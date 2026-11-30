"""本地/容器统一入口：waitress 提供生产级 WSGI 服务。"""
import os

from waitress import serve

from app import create_app
from app import repository as repo

app = create_app()

# 首次启动写入内置初始配置（一条主探针 + 两条备用探针，均指向内置 HTTP 样例）
with app.app_context():
    repo.seed_if_empty([
        {"name": "probe-main", "url": repo.sample_url("/sample/ok"),
         "role": repo.ROLE_PRIMARY},
        {"name": "probe-backup-a", "url": repo.sample_url("/sample/status/503"),
         "role": repo.ROLE_STANDBY},
        {"name": "probe-backup-b", "url": repo.sample_url("/sample/error"),
         "role": repo.ROLE_STANDBY},
    ])

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    # 探测已移到后台线程，但内置样例仍由本进程服务；给足工作线程，
    # 避免多个浏览器同时点击/慢样例占住线程，导致本该 200 的样例排不上队。
    serve(app, host="0.0.0.0", port=port, threads=app.config["WEB_THREADS"])