#!/usr/bin/env python3
"""并发演练：多线程同时换主 / 同时 v1 保存，验证写串行化与乐观锁。

用 Flask test client 在进程内并发打请求，数据库放临时目录。
"""
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app import repository as repo


def main():
    tmp = tempfile.mkdtemp(prefix="probe-conc-")
    app = create_app({
        "DB_PATH": os.path.join(tmp, "probe.db"),
        "SAMPLE_BASE_URL": "http://localhost:8000",
        "SECRET_KEY": "t",
    })
    with app.app_context():
        repo.seed_if_empty([
            {"name": "probe-main", "url": "http://x/1", "role": "primary"},
            {"name": "probe-backup-a", "url": "http://x/2", "role": "standby"},
            {"name": "probe-backup-b", "url": "http://x/3", "role": "standby"},
        ])

    failures = []

    def switch_repeatedly(name, n):
        client = app.test_client()
        for _ in range(n):
            client.post(f"/v2/probes/{name}/switch")

    t1 = threading.Thread(target=switch_repeatedly, args=("probe-backup-a", 20))
    t2 = threading.Thread(target=switch_repeatedly, args=("probe-backup-b", 20))
    t1.start(); t2.start(); t1.join(); t2.join()

    with app.app_context():
        probes = repo.list_probes()
        primaries = [p["name"] for p in probes if p["role"] == "primary"]
        print("并发换主 40 次后主探针：", primaries)
        if len(primaries) != 1:
            failures.append(f"主探针数量异常: {primaries}")

    # 并发 v1 保存同一台探针：只有第一个提交能成功，其余应命中
    # “地址已被其他控制台改动”，且最终地址唯一确定
    client = app.test_client()
    html = client.get("/v1/probes").get_data(as_text=True)
    import re
    def field(n):
        m = re.search(r'<input[^>]*name="%s"[^>]*value="([^"]*)"' % n, html)
        return m.group(1)
    snap = {k: field(k) for k in ("opened_name", "opened_created_at", "opened_url")}

    outcomes = []
    lock = threading.Lock()

    def v1_save(tag):
        c = app.test_client()
        resp = c.post("/v1/probes/save", data={**snap, "url": f"http://x/new-{tag}"},
                      follow_redirects=True)
        body = resp.get_data(as_text=True)
        with lock:
            if "已保存" in body:
                outcomes.append(("saved", tag))
            elif "已被其他控制台改动" in body:
                outcomes.append(("rejected", tag))
            else:
                outcomes.append(("other", tag))

    threads = [threading.Thread(target=v1_save, args=(str(i),)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()

    saved = [o for o in outcomes if o[0] == "saved"]
    rejected = [o for o in outcomes if o[0] == "rejected"]
    print(f"并发 v1 保存：成功 {len(saved)}，乐观锁拒绝 {len(rejected)}，其他 {len(outcomes)-len(saved)-len(rejected)}")
    if len(saved) != 1:
        failures.append(f"应恰好 1 个保存成功，实际 {len(saved)}")
    if len(rejected) != 7:
        failures.append(f"应恰好 7 个被乐观锁拒绝，实际 {len(rejected)}")

    with app.app_context():
        final = repo.primary_probe()
        print("最终主探针地址：", final["url"])
        if final["url"] != f"http://x/new-{saved[0][1]}":
            failures.append("最终地址与唯一成功的提交不一致")

    shutil.rmtree(tmp, ignore_errors=True)
    if failures:
        print("\n".join("FAIL " + f for f in failures))
        raise SystemExit(1)
    print("\n并发演练全部通过")


if __name__ == "__main__":
    main()
