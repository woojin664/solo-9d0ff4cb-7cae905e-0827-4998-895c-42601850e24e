#!/usr/bin/env python3
"""巡检并发 / 途中改配 / 失败重启 演练。

覆盖本次修复的要点，全部通过真实 HTTP + 真实 SQLite：
  A. 多浏览器窗口同时点“立即探测”：
     * 只有一轮被受理并写历史，其余收到“本轮进行中”；
     * 内置 /sample/ok 不会被误报超时（并发下仍判 200）；
     * 历史里没有重复轮次。
  B. 受理后立即改地址 / 换主：
     * 本轮仍按受理时的地址与角色探测并写历史；
     * v2 的新配置从下一轮开始生效。
  C. 慢探针仍按超时判失败。
  D. 整轮异常中止（模拟后台线程崩溃）：
     * 页面显示失败，值班员可再次受理并跑成功；
     * 进程崩溃遗留的 running 轮次在重启后判失败。

用法：
    python tests/round_drill.py            # 默认起服务并跑全部场景
仅用标准库；被测服务在子进程中运行，数据库放临时目录。
"""
import http.cookiejar
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def wait_ready(base, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/sample/ok", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, path):
        with self.opener.open(self.base + path, timeout=10) as r:
            return r.status, r.read().decode("utf-8")

    def post(self, path, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(
            self.base + path, data=data, method="POST"
        )
        with self.opener.open(req, timeout=10) as r:
            return r.status, r.geturl(), r.read().decode("utf-8")

    @staticmethod
    def flashes(html):
        return re.findall(r'<div class="flash [^"]*">(.*?)</div>', html, re.S)


def db(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def rounds(db_path):
    with db(db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM probe_round ORDER BY id")]


def runs_of(db_path, round_id=None):
    sql = "SELECT * FROM probe_run"
    args = ()
    if round_id is not None:
        sql += " WHERE round_id = ?"
        args = (round_id,)
    with db(db_path) as conn:
        return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]


def wait_finished(db_path, round_id, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = rounds(db_path)
        row = next((r for r in rows if r["id"] == round_id), None)
        if row and row["status"] != "running":
            return row
        time.sleep(0.15)
    return None


def wait_running(db_path, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = rounds(db_path)
        row = next((r for r in rows if r["status"] == "running"), None)
        if row:
            return row
        time.sleep(0.05)
    return None


def main():
    tmp = tempfile.mkdtemp(prefix="probe-round-")
    db_path = os.path.join(tmp, "test.db")
    port = 8767
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update({
        "DB_PATH": db_path,
        "SAMPLE_BASE_URL": base,
        "SECRET_KEY": "test-secret",
        "PORT": str(port),
        "PROBE_TIMEOUT": "2",
        "WEB_THREADS": "16",
        "PYTHONPATH": os.pathsep.join(
            p for p in (ROOT, os.environ.get("PYTHONPATH")) if p
        ),
    })
    log = open(os.path.join(tmp, "server.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "wsgi.py")],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        if not wait_ready(base):
            print("服务启动失败，日志：")
            print(open(log.name).read())
            return 1

        # ---------------------------------------------------------- 初始配置
        c = Client(base)
        # 种子数据已建好三台探针；这里显式改地址：
        # 两台慢探针把一轮拉长到约 4 秒（每台超时 2 秒），保证并发点击
        # 确实落在同一轮进行中；主探针用 200 样例验证不会被误报超时。
        for name, path in (("probe-main", "/sample/ok"),
                           ("probe-backup-a", "/sample/slow"),
                           ("probe-backup-b", "/sample/slow")):
            status, url, body = c.post(
                f"/v2/probes/{name}/url", {"url": base + path})
        c.post("/v2/probes/probe-main/switch", {})
        with db(db_path) as conn:
            primaries = conn.execute(
                "SELECT COUNT(*) FROM probe WHERE role='primary'").fetchone()[0]
            configured = {
                r["name"]: r["url"] for r in conn.execute(
                    "SELECT name, url FROM probe")
            }
        check("初始恰好一台主探针（200 样例）", primaries == 1)
        check("三台探针地址已按演练配置落库",
              configured["probe-main"].endswith("/sample/ok")
              and configured["probe-backup-a"].endswith("/sample/slow")
              and configured["probe-backup-b"].endswith("/sample/slow"),
              str(configured))

        print("== 场景 A：多窗口同时点击发起巡检 ==")
        clicks = 8
        results = []
        lock = threading.Lock()
        gate = threading.Barrier(clicks)

        def click(tag):
            cc = Client(base)
            gate.wait()
            status, url, body = cc.post("/runs", {})
            text = " ".join(cc.flashes(body))
            with lock:
                results.append((tag, status, text))

        threads = [threading.Thread(target=click, args=(i,)) for i in range(clicks)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        accepted = [r for r in results if "已受理本轮巡检" in r[2]]
        busy = [r for r in results if "本轮巡检进行中" in r[2]]
        check(f"{clicks} 次并发点击只受理 1 轮",
              len(accepted) == 1, f"受理 {len(accepted)} / 提示进行中 {len(busy)}")
        check("其余点击都只提示本轮进行中",
              len(busy) == clicks - 1, f"busy={len(busy)}")
        check("受理响应立即返回（未在请求内同步探测）",
              all(r[1] == 200 for r in results))

        # 等后台完成
        deadline = time.time() + 40
        live = None
        while time.time() < deadline:
            rs = rounds(db_path)
            if rs and all(r["status"] != "running" for r in rs):
                live = rs
                break
            time.sleep(0.15)
        check("后台一轮跑完", bool(live), str(rounds(db_path)))
        check("历史里只有 1 轮（并发点击不重复写）",
              len(live or []) == 1, str([r["id"] for r in (live or [])]))
        only = (live or [{}])[0]
        all_runs = runs_of(db_path)
        check("这一轮恰好写 3 条探针历史",
              len(all_runs) == 3 and all(r["round_id"] == only.get("id")
                                          for r in all_runs),
              f"runs={len(all_runs)}")
        ok_named = {r["probe_name"]: r for r in all_runs}
        check("并发下 200 样例没有被误报超时",
              ok_named["probe-main"]["ok"] == 1
              and ok_named["probe-main"]["status_code"] == 200
              and not ok_named["probe-main"]["error"],
              str(ok_named.get("probe-main")))
        check("慢探针在这一轮仍按超时判失败",
              ok_named["probe-backup-a"]["ok"] == 0
              and "Timeout" in (ok_named["probe-backup-a"]["error"] or ""),
              str(ok_named.get("probe-backup-a")))
        check("整轮状态为 partial（1 成功 2 失败）", only.get("status") == "partial",
              str(only))

        print("== 场景 B：受理后立即改地址 / 换主 ==")
        # 受理前把主探针地址设为慢样例（2 秒超时），受理后再改成 200 样例：
        # 若本轮误用新配置会得到 200；正确实现应按受理时快照记为超时。
        c.post("/v2/probes/probe-backup-a/url", {"url": base + "/sample/ok"})
        c.post("/v2/probes/probe-backup-b/url",
               {"url": base + "/sample/status/503"})
        c.post("/v2/probes/probe-main/url", {"url": base + "/sample/slow"})
        before_runs = len(runs_of(db_path))
        with db(db_path) as conn:
            version_at_accept = conn.execute(
                "SELECT resource_version FROM config_meta WHERE id=1"
            ).fetchone()[0]
        status, url, body = c.post("/runs", {})
        fl = " ".join(c.flashes(body))
        check("第二轮被受理", "已受理本轮巡检" in fl, fl)
        # 受理后立刻改：主探针地址改成 /sample/ok，并换主
        c.post("/v2/probes/probe-main/url", {"url": base + "/sample/ok"})
        c.post("/v2/probes/probe-backup-b/switch", {})
        # 等这一轮结束
        rs = rounds(db_path)
        rid = rs[-1]["id"]
        finished = wait_finished(db_path, rid)
        check("途中改配不影响本轮结束", finished is not None, str(finished))
        new_runs = runs_of(db_path, rid)
        check("本轮仍按受理时的 3 台快照写历史",
              len(new_runs) == 3 and len(runs_of(db_path)) == before_runs + 3,
              f"new={len(new_runs)}")
        main_run = next(r for r in new_runs if r["probe_name"] == "probe-main")
        check("主探针本轮用的是受理时的旧地址 /sample/slow，"
              "没有误用途中改成的 /sample/ok",
              main_run["url"].endswith("/sample/slow")
              and "Timeout" in (main_run["error"] or ""),
              f"{main_run['url']} {main_run['error']}")
        check("主探针本轮记录的角色仍是受理时的 primary",
              main_run["probe_role"] == "primary", main_run["probe_role"])
        b_run = next(r for r in new_runs if r["probe_name"] == "probe-backup-b")
        check("backup-b 本轮记录受理时的备用角色",
              b_run["probe_role"] == "standby", b_run["probe_role"])
        check("本轮快照版本号是受理时的版本（早于途中改配）",
              finished["resource_version"] == version_at_accept,
              f"{finished['resource_version']} vs {version_at_accept}")
        # 下一轮：用新配置
        status, url, body = c.post("/runs", {})
        check("改配后可再次受理新一轮", "已受理本轮巡检" in " ".join(c.flashes(body)))
        rs = rounds(db_path)
        rid2 = rs[-1]["id"]
        wait_finished(db_path, rid2)
        next_runs = {r["probe_name"]: r for r in runs_of(db_path, rid2)}
        check("下一轮主探针使用新地址 /sample/ok",
              next_runs["probe-main"]["url"].endswith("/sample/ok")
              and next_runs["probe-main"]["status_code"] == 200,
              str(next_runs.get("probe-main")))
        check("下一轮 backup-b 已变成主探针",
              next_runs["probe-backup-b"]["probe_role"] == "primary",
              next_runs["probe-backup-b"]["probe_role"])

        print("== 场景 C：慢探针超过时限仍报超时 ==")
        slow_runs = [r for r in runs_of(db_path)
                     if r["url"].endswith("/sample/slow")]
        check("慢探针结果均判失败",
              slow_runs and all(r["ok"] == 0 for r in slow_runs),
              str([(r["probe_name"], r["ok"]) for r in slow_runs]))
        timeouts = [r for r in slow_runs if "Timeout" in (r["error"] or "")]
        check("慢探针记录超时错误", len(timeouts) == len(slow_runs),
              str([r["error"] for r in slow_runs][:2]))

        print("== 场景 D：整轮异常中止 -> 页面失败 -> 可再次发起 ==")
        # 恢复成能跑成功的配置（主 200）
        c.post("/v2/probes/probe-main/switch", {})
        c.post("/v2/probes/probe-main/url", {"url": base + "/sample/ok"})
        c.post("/v2/probes/probe-backup-a/url", {"url": base + "/sample/ok"})
        c.post("/v2/probes/probe-backup-b/url", {"url": base + "/sample/ok"})
        # 注入故障：先停服务，再往库里塞一条 running，模拟上一进程在巡检
        # 途中被杀（后台线程不可能再推进）。同时给它写一条已完成的探针结果，
        # 验证“中止”轮次保留已有结果、其余为空。
        proc.terminate()
        proc.wait(timeout=10)
        with db(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO probe_round (status, resource_version, total, ok_count)"
                " VALUES ('running', 1, 3, 1)")
            stuck_id = cur.lastrowid
            conn.execute(
                "INSERT INTO probe_run "
                "(round_id, probe_name, probe_role, url, ok, status_code, elapsed_ms)"
                " VALUES (?, 'probe-main', 'primary', ?, 1, 200, 5)",
                (stuck_id, base + "/sample/ok"))
            conn.commit()
        # 重启服务：启动时应把遗留 running 判失败
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "wsgi.py")],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        check("重启后服务可用", wait_ready(base))
        recovered = next(r for r in rounds(db_path) if r["id"] == stuck_id)
        check("遗留 running 轮次被判定为失败",
              recovered["status"] == "failed", str(recovered.get("status")))
        check("失败有可读说明",
              "中断" in (recovered.get("error") or ""), recovered.get("error"))
        c = Client(base)
        status, html = c.get("/runs")
        check("页面显示该轮失败",
              "失败" in html and f"#{stuck_id}" in html)
        status, html = c.get(f"/runs/{stuck_id}")
        check("中止轮次详情页仍可见已完成的那条结果",
              "probe-main" in html and "成功" in html)
        status, url, body = c.post("/runs", {})
        fl = " ".join(c.flashes(body))
        check("失败后值班员可再次发起", "已受理本轮巡检" in fl, fl)
        rs = rounds(db_path)
        rerun_id = rs[-1]["id"]
        rerun = wait_finished(db_path, rerun_id)
        check("再次发起的一轮正常跑完", rerun and rerun["status"] == "success",
              str(rerun))
        check("成功一轮恰好 3 条结果", len(runs_of(db_path, rerun_id)) == 3)

        print("== 场景 E：kill -9 中断后重启（真实进程崩溃） ==")
        # 用慢配置让一轮停在 running，再直接杀进程，模拟真实崩溃
        c.post("/v2/probes/probe-main/url", {"url": base + "/sample/slow"})
        c.post("/runs", {})
        stuck = wait_running(db_path)
        check("受理后存在 running 轮次", stuck is not None, str(rounds(db_path)))
        proc.kill()
        proc.wait(timeout=10)
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "wsgi.py")],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        check("崩溃后重启服务可用", wait_ready(base))
        crashed = next(r for r in rounds(db_path) if r["id"] == (stuck or {}).get("id"))
        check("崩溃遗留轮次重启后判失败", crashed["status"] == "failed",
              str(crashed))
        c = Client(base)
        status, url, body = c.post("/runs", {})
        check("崩溃恢复后可再次发起",
              "已受理本轮巡检" in " ".join(c.flashes(body)))
        last = rounds(db_path)[-1]
        last_done = wait_finished(db_path, last["id"])
        check("恢复后新一轮正常完成", last_done and last_done["status"] != "failed",
              str(last_done))

        print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
        return 1 if FAIL else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        if FAIL:
            print("---- server.log (tail) ----")
            print(open(os.path.join(tmp, "server.log")).read()[-4000:])
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
