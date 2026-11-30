"""v2 新控制台：增删备用探针、切换主探针、修改地址。"""
from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from .. import repository as repo

bp = Blueprint("v2", __name__, url_prefix="/v2")


@bp.get("/probes")
def resource_view():
    return render_template(
        "v2/view.html",
        probes=repo.list_probes(),
        version=repo.get_version(),
    )


@bp.post("/probes/add")
def add():
    name = request.form.get("name") or ""
    url = request.form.get("url") or ""
    try:
        name = repo.validate_name(name)
        url = repo.validate_url(url)
        repo.add_probe(name, url, role=repo.ROLE_STANDBY)
        flash(f"已新增备用探针「{name}」。", "success")
    except (ValueError, repo.ConflictError) as exc:
        flash(f"新增失败：{exc}", "error")
    return redirect(url_for("v2.resource_view"))


@bp.post("/probes/<name>/url")
def update_url(name):
    url = request.form.get("url") or ""
    try:
        url = repo.validate_url(url)
        repo.update_probe_url(name, url)
        flash(f"探针「{name}」的地址已更新为 {url}。", "success")
    except (ValueError, repo.ConflictError) as exc:
        flash(f"更新失败：{exc}", "error")
    return redirect(url_for("v2.resource_view"))


@bp.post("/probes/<name>/switch")
def switch(name):
    try:
        repo.switch_primary(name)
        flash(f"主探针已切换为「{name}」，原主探针自动转为备用。", "success")
    except repo.ConflictError as exc:
        flash(f"切换失败：{exc}", "error")
    return redirect(url_for("v2.resource_view"))


@bp.post("/probes/<name>/delete")
def delete(name):
    try:
        repo.delete_probe(name)
        flash(f"备用探针「{name}」已删除。", "success")
    except repo.ConflictError as exc:
        flash(f"删除失败：{exc}", "error")
    return redirect(url_for("v2.resource_view"))
