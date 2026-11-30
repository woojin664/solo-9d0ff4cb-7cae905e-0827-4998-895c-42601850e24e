#!/usr/bin/env python3
"""进程内回归：并发受理只成功一轮、受理快照、异常中止收敛、成功后可再跑。

不起 HTTP 服务，直接用 Flask test client + 真实 SQLite，适合快速回归。
"""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app import prober, repository as repo


class StubProber:
    """把真实 HTTP 换成本地桩，可控快慢与异常。"""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.fail_names = set()
        self.raise_on = None

    def __call__(self, probe, timeout):
        with self.lock:
            self.calls.append((probe["name"], probe["url"], probe["role"], timeout))
        if probe["name"] in self.fail_names:
            return {"name": probe["name"], "role": probe["role"],
                    "url": probe["url"], "ok": False, "status_code": 503,
                    "elapsed_ms": 1, "error": "stub 503"}
        if self.raise_on and probe["name"] == self.raise_on:
            raise RuntimeError("模拟后台线程炸了")
        time.sleep(0.25)
        return {"name": probe["name"], "role": probe["role"],
                "url": probe["url"], "ok": True, "status_code": 200,
                "elapsed_ms": 250, "error": None}


def main():
    failures = []
    tmp = tempfile.mkdtemp(prefix="probe-unit-")
    app = create_app({
        "DB_PATH": os.path.join(tmp, "probe.db"),
        "SECRET_KEY": "t",
        "PROBE_TIMEOUT": 0.5,
    })
    with app.app_context():
        repo.seed_if_empty([
            {"name": "m", "url": "http://stub/ok", "role": "primary"},
            {"name": "a", "url": "http://stub/ok", "role": "standby"},
            {"name": "b", "url": "http://stub/503", "role": "standby"},
        ])

    stub = StubProber()
    stub.fail_names = {"b"}  # 备用 b 固定 503，便于验证 partial
    original = prober.probe_once
    prober.probe_once = stub
    try:
        # ---------------------------------------------------- 并发受理
        results = []
        lock = threading.Lock()
        gate = threading.Barrier(10)

        def click():
            c = app.test_client()
            gate.wait()
            c.post("/runs")
            with lock:
                with app.app_context():
                    results.append(repo.running_round() is not None)

        threads = [threading.Thread(target=click) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        prober.wait_for_active(10)
        with app.app_context():
            rounds = repo.recent_rounds()
            only_runs = repo.round_runs(rounds[0]["id"]) if rounds else []
        if len(rounds) != 1:
            failures.append(f"并发 10 次点击应只建 1 轮，实际 {len(rounds)}")
        if rounds and rounds[0]["status"] != "partial":
            failures.append(f"整轮状态应为 partial（2 成功 1 失败），实际 {rounds[0]['status']}")
        if len(only_runs) != 3:
            failures.append("一轮应恰好 3 条探针历史")
        if len(stub.calls) != 3:
            failures.append(f"后台只应按快照探测 3 次，实际 {len(stub.calls)}")
        if any(c[3] != 0.5 for c in stub.calls):
            failures.append(f"超时应取受理时配置 0.5s，实际 {stub.calls}")

        # ---------------------------------------------------- 受理快照
        with app.app_context():
            repo.update_probe_url("m", "http://stub/changed")
            payload, _ = repo.start_round()
            # 受理后立刻改地址/换主
            repo.update_probe_url("m", "http://stub/new")
            repo.switch_primary("b")
            rid = payload["round"]["id"]
            if payload["probes"][0]["url"] != "http://stub/changed":
                failures.append(f"受理快照应取旧地址，实际 {payload['probes'][0]}")
            prober.launch_round(payload)
        prober.wait_for_active(10)
        with app.app_context():
            runs = {r["probe_name"]: r for r in repo.round_runs(rid)}
        if runs["m"]["url"] != "http://stub/changed":
            failures.append(f"本轮应探测受理时地址，实际 {runs['m']['url']}")
        if runs["m"]["probe_role"] != "primary":
            failures.append("本轮应按受理时角色写历史")
        # 下一轮用新配置
        with app.app_context():
            payload2, _ = repo.start_round()
            prober.launch_round(payload2)
        prober.wait_for_active(10)
        with app.app_context():
            runs2 = {r["probe_name"]: r for r in repo.round_runs(payload2["round"]["id"])}
        if runs2["m"]["url"] != "http://stub/new":
            failures.append("下一轮应使用新地址")
        if runs2["b"]["probe_role"] != "primary":
            failures.append("下一轮应使用新主探针角色")

        # ---------------------------------------------------- 异常中止
        stub.raise_on = "b"
        stub.fail_names = set()
        with app.app_context():
            payload3, _ = repo.start_round()
            prober.launch_round(payload3)
        prober.wait_for_active(10)
        with app.app_context():
            bad = repo.get_round(payload3["round"]["id"])
        if bad["status"] != "failed":
            failures.append(f"异常中止应判 failed，实际 {bad['status']}")
        if "异常中止" not in (bad["error"] or ""):
            failures.append(f"失败应有说明，实际 {bad['error']}")
        # 中止后同一实例可再次受理
        stub.raise_on = None
        with app.app_context():
            payload4, existing = repo.start_round()
            if payload4 is None:
                failures.append("失败后应能再次受理")
            else:
                prober.launch_round(payload4)
        if payload4 is not None:
            prober.wait_for_active(10)
            with app.app_context():
                good = repo.get_round(payload4["round"]["id"])
            if good["status"] == "failed":
                failures.append(f"恢复后一轮应成功，实际 {good['status']}")

        # ---------------------------------------------------- 卡死轮次收敛
        stub.raise_on = None
        with app.app_context():
            stuck, _ = repo.start_round()
            # 不启动线程，模拟线程已死但轮次仍 running；把开始时间拨老
            from app.db import get_db
            get_db().execute(
                "UPDATE probe_round SET started_at = datetime('now', '-10 minutes') "
                "WHERE id = ?", (stuck["round"]["id"],))
            get_db().commit()
            n = repo.stale_rounds(timeout_seconds=0.5)
            row = repo.get_round(stuck["round"]["id"])
        if n != 1 or row["status"] != "failed":
            failures.append(f"超时轮次应收敛为 failed，n={n} status={row['status']}")
        if "中断" not in (row["error"] or ""):
            failures.append("收敛后的失败应有说明")
    finally:
        prober.probe_once = original
        shutil.rmtree(tmp, ignore_errors=True)

    if failures:
        print("\n".join("FAIL " + f for f in failures))
        return 1
    print("进程内回归全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
