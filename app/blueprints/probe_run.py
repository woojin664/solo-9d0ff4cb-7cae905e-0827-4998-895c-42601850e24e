"""按当前配置执行探测并查看历史结果。

POST /runs 只做“受理”：快照当前配置、建一个 running 轮次，随后立即 302
回 /runs 并跳转本轮详情；真正探测在后台线程里跑。这样值班员点完按钮马上
回到结果页，刷新即可看到本轮状态从“进行中”变为最终结果。
"""
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    url_for,
)

from .. import prober, repository as repo

bp = Blueprint("run", __name__, url_prefix="/runs")

ROUND_LABELS = {
    "running": "进行中",
    "success": "成功",
    "partial": "部分失败",
    "failed": "失败",
}
ROUND_TAGS = {
    "running": "info",
    "success": "ok",
    "partial": "warn",
    "failed": "bad",
}


def _stale_after():
    return current_app.config["PROBE_TIMEOUT"]


@bp.get("")
def history():
    # 超过上限仍是 running 的轮次：后台已中断（如进程被杀），判失败
    repo.stale_rounds(_stale_after())
    current = repo.running_round()
    rounds = repo.recent_rounds()
    latest = None
    latest_runs = []
    if rounds:
        latest = repo.get_round(rounds[0]["id"])
        latest_runs = repo.round_runs(latest["id"])
    return render_template(
        "runs.html",
        probes=repo.list_probes(),
        rounds=rounds,
        current_round=current,
        latest_round=latest,
        latest_runs=latest_runs,
        round_labels=ROUND_LABELS,
        round_tags=ROUND_TAGS,
        version=repo.get_version(),
        timeout=current_app.config["PROBE_TIMEOUT"],
    )


@bp.get("/<int:round_id>")
def detail(round_id):
    repo.stale_rounds(_stale_after())
    round_row = repo.get_round(round_id)
    if round_row is None:
        flash("没有找到这一轮巡检记录。", "error")
        return redirect(url_for("run.history"))
    return render_template(
        "run_detail.html",
        round=round_row,
        runs=repo.round_runs(round_id),
        round_labels=ROUND_LABELS,
        round_tags=ROUND_TAGS,
    )


@bp.post("")
def run_now():
    # 先收敛“早已超时却没有收尾”的遗留轮次，避免它永久挡住新的受理
    repo.stale_rounds(_stale_after())
    payload, existing = repo.start_round()
    if payload is None:
        round_id = (existing or {}).get("id")
        flash(
            "本轮巡检进行中（轮次 #%s），请等待完成或刷新查看结果；"
            "本次点击不再写入历史。" % (round_id or "?"),
            "info",
        )
        return redirect(url_for("run.history"))

    round_id, probes = prober.launch_round(payload)
    flash(
        f"已受理本轮巡检（轮次 #{round_id}，{len(probes)} 台探针，"
        "按受理时的地址与角色探测）。刷新可查看本轮状态与结果。",
        "success",
    )
    return redirect(url_for("run.history"))
