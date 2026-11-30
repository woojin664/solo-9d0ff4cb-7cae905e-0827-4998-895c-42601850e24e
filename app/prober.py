"""按当前配置发起 HTTP 探测。"""
import time

import requests

from flask import current_app

from . import repository as repo

SAMPLE_PATHS = ("/sample/ok", "/sample/slow", "/sample/status/503")


def probe_once(probe):
    """对单台探针发 GET，返回结果字典并落一条历史。"""
    timeout = current_app.config["PROBE_TIMEOUT"]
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

    repo.record_run(probe, ok, status_code, elapsed_ms, error)
    return {
        "name": probe["name"],
        "role": probe["role"],
        "url": probe["url"],
        "ok": ok,
        "status_code": status_code,
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


def probe_all():
    """按当前资源配置逐台探测，主探针排在最前。"""
    results = []
    for probe in repo.list_probes():
        results.append(probe_once(dict(probe)))
    return results
