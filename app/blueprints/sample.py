"""内置 HTTP 样例端点，供演练探测使用。"""
import time

from flask import Blueprint, jsonify

bp = Blueprint("sample", __name__, url_prefix="/sample")


@bp.get("/ok")
def ok():
    return jsonify(service="sample", endpoint="ok", message="healthy")


@bp.get("/slow")
def slow():
    time.sleep(8)  # 超过默认 4s 探测超时，用来制造超时样例
    return jsonify(service="sample", endpoint="slow")


@bp.get("/status/<int:code>")
def status(code):
    return jsonify(service="sample", endpoint=f"status-{code}"), code


@bp.get("/error")
def error():
    # 500 响应样例
    return jsonify(service="sample", endpoint="error"), 500
