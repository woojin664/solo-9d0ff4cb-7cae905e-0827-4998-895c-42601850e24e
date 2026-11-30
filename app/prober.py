"""按受理时的配置快照发起 HTTP 探测，并把整轮结果写入历史。

设计要点（与并发误报直接相关）：
  * 探测在**独立后台线程**里执行，且用独立的 Flask app context + SQLite 连接；
    HTTP 请求发出后立即返回，不再占用 Web 工作线程；
  * 轮次开始时把探针列表快照下来，后台整轮只用这份快照探测并写历史，
    期间 v2 改地址 / 换主不影响本轮；
  * 每轮一个 round_id，历史按轮次归档；同一实例同时只允许一轮 running。
"""
import logging
import threading
import time

import requests
from flask import current_app

from . import repository as repo

log = logging.getLogger(__name__)

SAMPLE_PATHS = ("/sample/ok", "/sample/slow", "/sample/status/503")

# 正在跑的后台线程（仅用于进程退出/测试时等待，不参与并发控制）
_active = {}


def probe_once(probe, timeout):
    """对单台探针发 GET（不落库），返回结果字典。

    timeout 由调用方从受理时的 app 配置传入：后台线程虽然有自己的
    app context，但显式传参让超时与轮次配置一一对应、便于测试。
    """
    start = time.monotonic()
    ok = False
    status_code = None
    error = None
    try:
        resp = requests.get(probe["url"], timeout=timeout)
        status_code = resp.status_code
        ok = resp.ok
    except requests.RequestException as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.monotonic() - start) * 1000)
    return {
        "name": probe["name"],
        "role": probe["role"],
        "url": probe["url"],
        "ok": ok,
        "status_code": status_code,
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


def _execute_round(app, round_id, probes, timeout):
    """在后台线程里跑完整一轮；任何异常都收敛为整轮 failed。"""
    try:
        with app.app_context():
            ok_count = 0
            try:
                for probe in probes:
                    # 若轮次已被判为中止（例如进程内看门狗收敛），不再续写
                    if not repo.round_is_running(round_id):
                        log.warning("巡检轮次 %s 已不在进行中，停止续写", round_id)
                        return
                    result = probe_once(probe, timeout)
                    repo.record_round_result(
                        round_id, probe, result["ok"], result["status_code"],
                        result["elapsed_ms"], result["error"],
                    )
                    if result["ok"]:
                        ok_count += 1
            except Exception as exc:  # noqa: BLE001 - 异常中止要显式落库
                log.exception("巡检轮次 %s 异常中止", round_id)
                try:
                    repo.finish_round(
                        round_id, "failed", ok_count,
                        error=f"本轮异常中止：{type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001
                    log.exception("巡检轮次 %s 连失败状态都没能落库", round_id)
                return

            total = len(probes)
            if total and ok_count == total:
                status = "success"
            elif ok_count:
                status = "partial"
            else:
                status = "failed"
            try:
                repo.finish_round(round_id, status, ok_count)
            except Exception:  # noqa: BLE001
                log.exception("巡检轮次 %s 收尾落库失败", round_id)
    finally:
        _active.pop(round_id, None)


def launch_round(payload):
    """受理成功后启动后台线程；返回 (round_id, 快照探针列表)。"""
    round_row = payload["round"]
    probes = payload["probes"]
    app = current_app._get_current_object()
    timeout = app.config["PROBE_TIMEOUT"]
    thread = threading.Thread(
        target=_execute_round,
        args=(app, round_row["id"], probes, timeout),
        name=f"probe-round-{round_row['id']}",
        daemon=True,
    )
    _active[round_row["id"]] = thread
    thread.start()
    return round_row["id"], probes


def wait_for_active(timeout=30):
    """等本进程内已启动的背景轮次结束（测试/优雅退出用）。"""
    for thread in list(_active.values()):
        thread.join(timeout)
    return not _active
