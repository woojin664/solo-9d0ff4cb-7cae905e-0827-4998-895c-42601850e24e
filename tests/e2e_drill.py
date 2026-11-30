#!/usr/bin/env python3
"""端到端演练：起一个真实 HTTP 服务，用 urllib 走完整表单流程。

覆盖需求要点：
  1. v1 打开只显示主探针；v2 增删备用、换主、改地址，两版共用一条资源；
  2. 换主后用旧 v1 表单保存 -> 改的是打开时那台（现已备用），提示当前角色；
  3. 旧表单打开后地址被 v2 改动 -> 拒绝保存、提示刷新、生效配置照旧；
  4. 探针被删除 -> 拒绝保存、提示刷新、生效配置照旧；
  5. 同名重建 -> created_at 对不上，拒绝保存、提示刷新；
  6. 按当前配置真实探测内置 HTTP 样例并查看历史（200/503/超时）。

仅用标准库；被测服务在子进程中运行，数据库放在临时目录。
"""
import http.cookiejar
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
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
        # 302 -> 手动跟随，flash 才能在下个页面读到
        with self.opener.open(req, timeout=10) as r:
            body = r.read().decode("utf-8")
            return r.status, r.geturl(), body

    @staticmethod
    def input_value(html, name):
        m = re.search(
            r'<input[^>]*name="%s"[^>]*value="([^"]*)"' % re.escape(name),
            html,
        )
        return m.group(1) if m else None

    @staticmethod
    def flashes(html):
        return re.findall(r'<div class="flash [^"]*">(.*?)</div>', html, re.S)


def db_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT name, url, role, created_at FROM probe ORDER BY id")]
    version = conn.execute(
        "SELECT resource_version FROM config_meta WHERE id=1").fetchone()[0]
    runs = [dict(r) for r in conn.execute(
        "SELECT probe_name, ok, status_code, error FROM probe_run ORDER BY id")]
    rounds = [dict(r) for r in conn.execute(
        "SELECT * FROM probe_round ORDER BY id")]
    conn.close()
    return rows, version, runs, rounds


def wait_rounds(db_path, count, timeout=30):
    """等轮次数量达到 count 且都不是 running；返回轮次行。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        *_, rounds = db_rows(db_path)
        if len(rounds) >= count and all(r["status"] != "running" for r in rounds):
            return rounds
        time.sleep(0.2)
    *_, rounds = db_rows(db_path)
    return rounds


def main():
    tmp = tempfile.mkdtemp(prefix="probe-drill-")
    db_path = os.path.join(tmp, "test.db")
    port = 8765
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update({
        "DB_PATH": db_path,
        "SAMPLE_BASE_URL": base,
        "SECRET_KEY": "test-secret",
        "PORT": str(port),
        "PROBE_TIMEOUT": "2",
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

        c = Client(base)
        print("== 场景 0：初始资源 ==")
        status, html = c.get("/v2/probes")
        check("v2 页面 200", status == 200)
        check("初始主探针为 probe-main", "probe-main" in html and "主探针" in html)
        check("初始有两条备用探针",
              html.count("备用探针") >= 2, html.count("备用探针"))
        rows, version, _, _ = db_rows(db_path)
        check("库里恰好三台探针", len(rows) == 3, str(rows))
        check("恰好一台主探针",
              [r["role"] for r in rows].count("primary") == 1)
        initial = {r["name"]: dict(r) for r in rows}

        print("== 场景 1：v1 打开只显示主探针地址 ==")
        status, html = c.get("/v1/probes")
        check("v1 页面 200", status == 200)
        check("v1 只出现主探针名 probe-main",
              html.count("probe-backup-a") == 0 and "probe-main" in html)
        snap_name = c.input_value(html, "opened_name")
        snap_created = c.input_value(html, "opened_created_at")
        snap_url = c.input_value(html, "opened_url")
        check("表单带稳定快照(name/created_at/url)",
              snap_name == "probe-main" and bool(snap_created) and
              snap_url == initial["probe-main"]["url"])
        new_url_a = base + "/sample/status/503"
        status, url, body = c.post("/v1/probes/save", {
            "opened_name": snap_name,
            "opened_created_at": snap_created,
            "opened_url": snap_url,
            "url": new_url_a,
        })
        check("保存后 302 回 v1 页面", url.endswith("/v1/probes"))
        fl = " ".join(c.flashes(body))
        check("提示修改了哪台及当前角色(主探针)",
              "probe-main" in fl and "主探针" in fl and new_url_a in fl, fl)
        rows, version, _, _ = db_rows(db_path)
        main_row = next(r for r in rows if r["name"] == "probe-main")
        check("地址确实落库", main_row["url"] == new_url_a)
        check("仍是主探针", main_row["role"] == "primary")

        print("== 场景 2：v2 换主后，用换主前打开的 v1 旧表单保存 ==")
        # 重新打开 v1，拿到 probe-main（此时还是主）的快照
        status, html = c.get("/v1/probes")
        snap_name = c.input_value(html, "opened_name")
        snap_created = c.input_value(html, "opened_created_at")
        snap_url = c.input_value(html, "opened_url")
        # v2 把 probe-backup-a 换成主探针
        status, url, body = c.post("/v2/probes/probe-backup-a/switch", {})
        fl = " ".join(c.flashes(body))
        check("v2 提示换主成功", "主探针已切换为「probe-backup-a」" in fl, fl)
        rows, ver_after_switch, _, _ = db_rows(db_path)
        roles = {r["name"]: r["role"] for r in rows}
        check("probe-backup-a 成为主探针", roles["probe-backup-a"] == "primary")
        check("probe-main 自动降为备用", roles["probe-main"] == "standby")
        check("仍恰好一台主探针",
              list(roles.values()).count("primary") == 1)
        # 旧表单提交：改的是打开时那台 probe-main（现在是备用）
        new_url_b = base + "/sample/error"
        status, url, body = c.post("/v1/probes/save", {
            "opened_name": snap_name,
            "opened_created_at": snap_created,
            "opened_url": snap_url,
            "url": new_url_b,
        })
        fl = " ".join(c.flashes(body))
        check("提示改了 probe-main 且当前角色是备用探针",
              "probe-main" in fl and "备用探针" in fl and new_url_b in fl, fl)
        rows, _, _, _ = db_rows(db_path)
        main_row = next(r for r in rows if r["name"] == "probe-main")
        check("旧表单的修改已落库到原探针", main_row["url"] == new_url_b)
        check("角色保持备用，没有被改回主", main_row["role"] == "standby")
        check("当前主探针仍是 probe-backup-a",
              next(r for r in rows if r["name"] == "probe-backup-a")["role"]
              == "primary")

        print("== 场景 3：旧表单打开后，地址被 v2 改动 -> 拒绝并提示刷新 ==")
        # 先把主探针切回 probe-main，让 v1 重新打开时固定到它
        c.post("/v2/probes/probe-main/switch", {})
        status, html = c.get("/v1/probes")
        snap = {
            "opened_name": c.input_value(html, "opened_name"),
            "opened_created_at": c.input_value(html, "opened_created_at"),
            "opened_url": c.input_value(html, "opened_url"),
        }
        check("v1 重新固定到当前主探针 probe-main",
              snap["opened_name"] == "probe-main")
        # v2 抢先改了同一台的地址
        changed_url = base + "/sample/ok"
        c.post("/v2/probes/probe-main/url", {"url": changed_url})
        # 旧表单带着过期快照保存
        status, url, body = c.post("/v1/probes/save", {
            **snap, "url": base + "/sample/status/503"})
        fl = " ".join(c.flashes(body))
        check("提示地址已被改动并要求刷新",
              "已被其他控制台改动" in fl and "刷新" in fl, fl)
        rows, _, _, _ = db_rows(db_path)
        main_row = next(r for r in rows if r["name"] == "probe-main")
        check("生效配置照旧：保留 v2 写入的地址",
              main_row["url"] == changed_url, main_row["url"])

        print("== 场景 4：打开时的探针已被删除 -> 拒绝并提示刷新 ==")
        # 让 v1 固定到一台备用探针：先把它切成主，再开 v1，再切回另一台主
        c.post("/v2/probes/probe-backup-b/switch", {})
        status, html = c.get("/v1/probes")
        snap = {
            "opened_name": c.input_value(html, "opened_name"),
            "opened_created_at": c.input_value(html, "opened_created_at"),
            "opened_url": c.input_value(html, "opened_url"),
        }
        check("v1 固定到 probe-backup-b", snap["opened_name"] == "probe-backup-b")
        # 主探针切回 probe-main，backup-b 变回备用后删除
        c.post("/v2/probes/probe-main/switch", {})
        status, url, body = c.post("/v2/probes/probe-backup-b/delete", {})
        fl = " ".join(c.flashes(body))
        check("v2 删除备用探针成功", "已删除" in fl, fl)
        status, url, body = c.post("/v1/probes/save", {
            **snap, "url": base + "/sample/ok"})
        fl = " ".join(c.flashes(body))
        check("提示探针已删除并要求刷新",
              "已从当前资源中删除" in fl and "刷新" in fl, fl)
        rows, _, _, _ = db_rows(db_path)
        check("库里确实没有该探针",
              all(r["name"] != "probe-backup-b" for r in rows))
        check("其余配置不受影响", len(rows) == 2)

        print("== 场景 5：同名重建 -> created_at 对不上，拒绝并提示刷新 ==")
        # 给 probe-main 造一个旧表单快照
        c.post("/v2/probes/probe-main/switch", {})
        status, html = c.get("/v1/probes")
        snap = {
            "opened_name": c.input_value(html, "opened_name"),
            "opened_created_at": c.input_value(html, "opened_created_at"),
            "opened_url": c.input_value(html, "opened_url"),
        }
        old_created = snap["opened_created_at"]
        # 先加一台备用并切成主，才能删掉 probe-main
        c.post("/v2/probes/add", {
            "name": "probe-tmp", "url": base + "/sample/ok"})
        c.post("/v2/probes/probe-tmp/switch", {})
        c.post("/v2/probes/probe-main/delete", {})
        # 同名重建
        status, url, body = c.post("/v2/probes/add", {
            "name": "probe-main", "url": base + "/sample/status/503"})
        fl = " ".join(c.flashes(body))
        check("同名探针重建成功", "已新增备用探针「probe-main」" in fl, fl)
        rows, _, _, _ = db_rows(db_path)
        recreated = next(r for r in rows if r["name"] == "probe-main")
        check("重建后 created_at 与旧快照不同",
              recreated["created_at"] != old_created,
              f"{recreated['created_at']} vs {old_created}")
        # 旧表单保存
        status, url, body = c.post("/v1/probes/save", {
            **snap, "url": base + "/sample/error"})
        fl = " ".join(c.flashes(body))
        check("提示同名重建并要求刷新",
              "同名重建" in fl and "刷新" in fl, fl)
        rows, _, _, _ = db_rows(db_path)
        main_now = next(r for r in rows if r["name"] == "probe-main")
        check("生效配置照旧：重建探针地址未被旧表单覆盖",
              main_now["url"] == base + "/sample/status/503", main_now["url"])

        print("== 场景 6：按当前配置真实探测内置 HTTP 样例 ==")
        # 整理成稳定的三台配置：主 200，备用 503，备用 slow(超时)
        c.post("/v2/probes/probe-main/switch", {})
        c.post("/v2/probes/probe-main/url", {"url": base + "/sample/ok"})
        c.post("/v2/probes/probe-backup-a/url",
               {"url": base + "/sample/status/503"})
        c.post("/v2/probes/probe-tmp/url", {"url": base + "/sample/slow"})
        status, url, body = c.post("/runs", {})
        fl = " ".join(c.flashes(body))
        check("受理后立即回到巡检页并提示本轮已受理", "已受理本轮巡检" in fl, fl)
        rounds = wait_rounds(db_path, 1)
        rows, version, runs, _ = db_rows(db_path)
        check("后台跑完一轮并给出最终状态",
              len(rounds) == 1 and rounds[0]["status"] == "partial",
              str(rounds))
        check("每台探针各写一条历史", len(runs) == len(rows) == 3,
              f"runs={len(runs)} rows={len(rows)}")
        by_name = {r["probe_name"]: r for r in runs}
        check("主探针 200 判定成功",
              by_name["probe-main"]["ok"] == 1
              and by_name["probe-main"]["status_code"] == 200)
        check("503 判定失败并记录状态码",
              by_name["probe-backup-a"]["ok"] == 0
              and by_name["probe-backup-a"]["status_code"] == 503)
        check("slow 端点超过时限仍判超时失败且有错误信息",
              by_name["probe-tmp"]["ok"] == 0
              and by_name["probe-tmp"]["status_code"] is None
              and "Timeout" in (by_name["probe-tmp"]["error"] or ""),
              by_name["probe-tmp"]["error"])
        status, html = c.get("/runs")
        check("结果页能看到成功/失败标签",
              html.count("tag ok") >= 1 and html.count("tag bad") >= 1)
        status, html = c.get(f"/runs/{rounds[0]['id']}")
        check("本轮详情页列出三条结果", html.count("<tr>") >= 4)

        print("== 场景 7：资源版本号随写操作递增 ==")
        check("config_meta 版本号已多次递增", version > 5, f"version={version}")

        print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
        return 1 if FAIL else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
