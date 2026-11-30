"""v1 旧控制台：打开时只显示主探针地址，保存只认打开时那台探针。"""
from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from .. import repository as repo

bp = Blueprint("v1", __name__, url_prefix="/v1")


@bp.get("/probes")
def resource_view():
    primary = repo.primary_probe()
    if primary is None:
        # 理论上不会发生：主探针不允许删除
        flash("当前资源没有主探针，请在 v2 控制台修复配置。", "error")
        return render_template("v1/view.html", primary=None)
    return render_template(
        "v1/view.html",
        primary=primary,
        # 稳定标识随表单一起回传，用于识别删除/同名重建/地址被他人改动
        opened_created_at=primary["created_at"],
        opened_url=primary["url"],
        version=repo.get_version(),
    )


@bp.post("/probes/save")
def save():
    opened_name = (request.form.get("opened_name") or "").strip()
    opened_created_at = (request.form.get("opened_created_at") or "").strip()
    opened_url = (request.form.get("opened_url") or "").strip()
    raw_url = request.form.get("url") or ""

    try:
        new_url = repo.validate_url(raw_url)
    except ValueError as exc:
        flash(f"保存被拒绝：{exc}。当前生效配置未改动，请刷新页面后重试。", "error")
        return redirect(url_for("v1.resource_view"))

    try:
        action, payload = repo.v1_save(
            opened_name, opened_created_at, opened_url, new_url
        )
    except repo.ConflictError as exc:
        flash(f"保存冲突：{exc}。生效配置保持原样，请刷新页面。", "error")
        return redirect(url_for("v1.resource_view"))

    label = repo.ROLE_LABELS
    if action == "updated":
        role = label[payload["role"]]
        flash(
            f"已保存：修改的是打开时的探针「{payload['name']}」，"
            f"它当前的角色是【{role}】，新地址 {payload['url']}。",
            "success",
        )
    elif action == "unchanged":
        role = label[payload["role"]]
        flash(
            f"地址没有变化，未产生改动。探针「{payload['name']}」"
            f"当前角色是【{role}】。",
            "info",
        )
    elif action == "changed":
        role = label[payload["role"]]
        flash(
            f"保存未生效：探针「{payload['name']}」的地址在你打开表单后已被其他控制台改动"
            f"（当前地址 {payload['url']}，当前角色【{role}】）。"
            "请刷新页面获取最新配置后再编辑；生效配置保持原样。",
            "error",
        )
    elif action == "missing":
        flash(
            f"保存未生效：你打开时编辑的探针「{opened_name}」已从当前资源中删除。"
            "请刷新页面获取最新配置（刷新后将显示现在的主探针）。",
            "error",
        )
    elif action == "recreated":
        current = repo.get_probe_by_name(opened_name)
        flash(
            f"保存未生效：探针「{opened_name}」曾被删除并同名重建，"
            "你表单里的不是同一台探针。请刷新页面后再编辑；当前生效配置保持原样。",
            "error",
        )
        if current is not None:
            flash(
                f"当前同名探针「{current['name']}」的角色是"
                f"【{label[current['role']]}】，地址 {current['url']}。",
                "info",
            )
    return redirect(url_for("v1.resource_view"))
