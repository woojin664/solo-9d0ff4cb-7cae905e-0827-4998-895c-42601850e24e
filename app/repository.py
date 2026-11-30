"""探针资源的数据访问与业务规则。

一条自定义巡检资源由若干探针组成，其中恰好一台 primary（主探针），
其余为 standby（备用探针）。v1 旧表单只认打开时的那台探针，因此
保存时需要用稳定标识（name + created_at）判断它是否已被删除或同名重建。
"""
import sqlite3
from datetime import datetime, timezone

from flask import current_app

from .db import get_db

ROLE_PRIMARY = "primary"
ROLE_STANDBY = "standby"
ROLES = (ROLE_PRIMARY, ROLE_STANDBY)

ROLE_LABELS = {ROLE_PRIMARY: "主探针", ROLE_STANDBY: "备用探针"}

ROUND_RUNNING = "running"
ROUND_STATUSES = ("running", "success", "partial", "failed")


class ConflictError(Exception):
    """保存与当前配置冲突（探针被删、同名重建、资源已变更等）。"""


def list_probes():
    return get_db().execute(
        "SELECT * FROM probe ORDER BY role = 'primary' DESC, id ASC"
    ).fetchall()


def get_probe_by_name(name):
    return get_db().execute("SELECT * FROM probe WHERE name = ?", (name,)).fetchone()


def primary_probe():
    return get_db().execute(
        "SELECT * FROM probe WHERE role = 'primary'"
    ).fetchone()


def get_version():
    row = get_db().execute(
        "SELECT resource_version FROM config_meta WHERE id = 1"
    ).fetchone()
    return row["resource_version"] if row else 1


def _bump_version(db):
    db.execute(
        "INSERT INTO config_meta (id, resource_version) VALUES (1, 1) "
        "ON CONFLICT(id) DO UPDATE SET resource_version = resource_version + 1"
    )


def seed_if_empty(initial):
    """首次启动写入内置初始配置。"""
    db = get_db()
    if db.execute("SELECT 1 FROM probe LIMIT 1").fetchone():
        return
    for item in initial:
        db.execute(
            "INSERT INTO probe (name, url, role) VALUES (?, ?, ?)",
            (item["name"], item["url"], item["role"]),
        )
    _bump_version(db)
    db.commit()


# ---------------------------------------------------------------- v2 操作

def add_probe(name, url, role=ROLE_STANDBY):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM probe WHERE name = ?", (name,)).fetchone():
            raise ConflictError(f"探针名称 {name} 已存在")
        if role == ROLE_PRIMARY:
            db.execute("UPDATE probe SET role = ?", (ROLE_STANDBY,))
        db.execute(
            "INSERT INTO probe (name, url, role) VALUES (?, ?, ?)",
            (name, url, role),
        )
        _bump_version(db)
        db.commit()
    except Exception:
        db.rollback()
        raise


def update_probe_url(name, url):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            "UPDATE probe SET url = ?, updated_at = datetime('now') WHERE name = ?",
            (url, name),
        )
        if cur.rowcount == 0:
            raise ConflictError(f"探针 {name} 已不存在")
        _bump_version(db)
        db.commit()
    except Exception:
        db.rollback()
        raise


def delete_probe(name):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT role FROM probe WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ConflictError(f"探针 {name} 已不存在")
        if row["role"] == ROLE_PRIMARY:
            raise ConflictError("不能删除主探针，请先把其他探针切换为主探针")
        db.execute("DELETE FROM probe WHERE name = ?", (name,))
        _bump_version(db)
        db.commit()
    except Exception:
        db.rollback()
        raise


def switch_primary(name):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        target = db.execute(
            "SELECT * FROM probe WHERE name = ?", (name,)
        ).fetchone()
        if target is None:
            raise ConflictError(f"探针 {name} 已不存在")
        if target["role"] == ROLE_PRIMARY:
            db.rollback()
            return
        db.execute("UPDATE probe SET role = ? WHERE role = ?",
                   (ROLE_STANDBY, ROLE_PRIMARY))
        db.execute(
            "UPDATE probe SET role = ?, updated_at = datetime('now') WHERE name = ?",
            (ROLE_PRIMARY, name),
        )
        _bump_version(db)
        db.commit()
    except Exception:
        db.rollback()
        raise


# ------------------------------------------------------- v1 旧表单的保存语义

def v1_save(opened_name, opened_created_at, opened_url, new_url):
    """v1 保存：只改打开时那台探针的地址（乐观锁）。

    打开表单时快照 (name, created_at, url) 随表单回传：
      * 同一台探针仍存在、地址快照未被他人改动 -> 更新地址，
        即使它已被切换为备用也照改，回报其当前角色；
      * 地址已被他人改动 / 探针被删除 / 同名重建 -> 拒绝写入，
        生效配置照旧，由页面提示刷新。

    返回 (action, payload)：
      updated   -> {"probe": row}  地址已更新，附当前角色
      unchanged -> {"probe": row}  地址未变，仅回报当前角色
      changed   -> {"probe": row}  打开后地址被他人改过，拒绝写入
      missing   -> None            探针已被删除
      recreated -> None            同名探针是删除后重建的（created_at 对不上）
    """
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT * FROM probe WHERE name = ?", (opened_name,)
        ).fetchone()
        if row is None:
            db.rollback()
            return "missing", None

        if row["created_at"] != opened_created_at:
            # 同名但不是打开时的那台：删除后同名重建
            db.rollback()
            return "recreated", None

        if row["url"] != opened_url:
            # 同一台探针，但打开表单后地址被 v2 改过：不覆盖，交给用户刷新
            db.rollback()
            return "changed", _to_dict(row)

        if row["url"] == new_url:
            db.rollback()
            return "unchanged", _to_dict(row)

        db.execute(
            "UPDATE probe SET url = ?, updated_at = datetime('now') WHERE id = ?",
            (new_url, row["id"]),
        )
        _bump_version(db)
        db.commit()
        row = db.execute("SELECT * FROM probe WHERE id = ?", (row["id"],)).fetchone()
        return "updated", _to_dict(row)
    except sqlite3.Error:
        db.rollback()
        raise


def _to_dict(row):
    return {k: row[k] for k in row.keys()}


# ----------------------------------------------------------------- 探测轮次

def start_round():
    """受理一轮巡检：在事务里取配置快照并建 running 轮次。

    同一实例已有 running 轮次时返回 (None, existing_row)，由调用方提示
    “本轮进行中”，不写入历史。唯一索引 ux_probe_round_running 兜底，
    多个进程/线程同时受理也只会有一个成功。
    """
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT * FROM probe_round WHERE status = ?", (ROUND_RUNNING,)
        ).fetchone()
        if existing is not None:
            db.rollback()
            return None, _to_dict(existing)

        versions = db.execute(
            "SELECT name, url, role FROM probe "
            "ORDER BY role = 'primary' DESC, id ASC"
        ).fetchall()
        payload = [dict(row) for row in versions]
        version = db.execute(
            "SELECT resource_version FROM config_meta WHERE id = 1"
        ).fetchone()
        version = version["resource_version"] if version else 1

        cur = db.execute(
            "INSERT INTO probe_round (status, resource_version, total) "
            "VALUES (?, ?, ?)",
            (ROUND_RUNNING, version, len(payload)),
        )
        db.commit()
        round_row = db.execute(
            "SELECT * FROM probe_round WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return {"round": _to_dict(round_row), "probes": payload}, None
    except sqlite3.IntegrityError:
        # 唯一索引命中：另一路刚刚受理成功
        db.rollback()
        existing = get_db().execute(
            "SELECT * FROM probe_round WHERE status = ?", (ROUND_RUNNING,)
        ).fetchone()
        return None, _to_dict(existing) if existing else {}
    except sqlite3.Error:
        db.rollback()
        raise


def round_is_running(round_id):
    row = get_db().execute(
        "SELECT 1 FROM probe_round WHERE id = ? AND status = ?",
        (round_id, ROUND_RUNNING),
    ).fetchone()
    return row is not None


def record_round_result(round_id, probe, ok, status_code, elapsed_ms, error):
    db = get_db()
    db.execute(
        "INSERT INTO probe_run "
        "(round_id, probe_name, probe_role, url, ok, status_code, elapsed_ms, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (round_id, probe["name"], probe["role"], probe["url"], int(ok),
         status_code, elapsed_ms, error),
    )
    db.commit()


def finish_round(round_id, status, ok_count, error=None):
    """结束一轮；status 只能是 success / partial / failed。"""
    assert status in ("success", "partial", "failed")
    db = get_db()
    db.execute(
        "UPDATE probe_round SET status = ?, ok_count = ?, "
        "finished_at = COALESCE(finished_at, datetime('now')), error = ? "
        "WHERE id = ? AND status = ?",
        (status, ok_count, error, round_id, ROUND_RUNNING),
    )
    db.commit()


def get_round(round_id):
    row = get_db().execute(
        "SELECT * FROM probe_round WHERE id = ?", (round_id,)
    ).fetchone()
    return _to_dict(row) if row else None


def running_round():
    row = get_db().execute(
        "SELECT * FROM probe_round WHERE status = ?", (ROUND_RUNNING,)
    ).fetchone()
    return _to_dict(row) if row else None


def recent_rounds(limit=10):
    return get_db().execute(
        "SELECT * FROM probe_round ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def round_runs(round_id):
    return get_db().execute(
        "SELECT * FROM probe_run WHERE round_id = ? ORDER BY id ASC", (round_id,)
    ).fetchall()


def stale_rounds(timeout_seconds):
    """把卡死/进程中断遗留的 running 轮次收敛为 failed。

    按**该轮自己的**探针数与单台超时算上限（每台超时 × 台数 + 15 秒，
    至少 30 秒），避免把刚受理、正在探测的轮次误判为失败；按轮次自身
    的 total 计算也不会因为途中配置被改小而误杀正在跑的长轮次。
    """
    db = get_db()
    running = db.execute(
        "SELECT * FROM probe_round WHERE status = ?", (ROUND_RUNNING,)
    ).fetchall()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_ids = []
    for row in running:
        max_age = max(30, timeout_seconds * max(row["total"], 1) + 15)
        started = datetime.strptime(row["started_at"], "%Y-%m-%d %H:%M:%S")
        if (now - started).total_seconds() > max_age:
            stale_ids.append(row["id"])
    if not stale_ids:
        return 0
    marks = ",".join("?" for _ in stale_ids)
    cur = db.execute(
        "UPDATE probe_round SET status = 'failed', "
        "finished_at = COALESCE(finished_at, datetime('now')), "
        "error = COALESCE(error, '巡检进程被中断，本轮未正常完成') "
        f"WHERE status = ? AND id IN ({marks})",
        (ROUND_RUNNING, *stale_ids),
    )
    db.commit()
    return cur.rowcount


def recover_stale_rounds():
    """启动时调用：上个进程留下的 running 轮次一律判为异常中止。"""
    db = get_db()
    cur = db.execute(
        "UPDATE probe_round SET status = 'failed', "
        "finished_at = COALESCE(finished_at, datetime('now')), "
        "error = '巡检进程被中断，本轮未正常完成' WHERE status = ?",
        (ROUND_RUNNING,),
    )
    db.commit()
    return cur.rowcount


# ----------------------------------------------------------------- 探测历史
# 逐探针结果的写入/查询见上面的轮次函数（record_round_result / round_runs）。
# 这里仅保留“按探针看最近结果”的辅助查询。

def recent_runs(limit=20):
    return get_db().execute(
        "SELECT * FROM probe_run ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def validate_url(url):
    """只允许 http/https，避免演练表单被填成奇怪的东西。"""
    if not url or not url.strip():
        raise ValueError("地址不能为空")
    url = url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("地址必须以 http:// 或 https:// 开头")
    if len(url) > 500:
        raise ValueError("地址过长")
    return url


def validate_name(name):
    if not name or not name.strip():
        raise ValueError("探针名称不能为空")
    name = name.strip()
    if len(name) > 64:
        raise ValueError("探针名称过长")
    return name


def sample_url(path):
    base = current_app.config["SAMPLE_BASE_URL"].rstrip("/")
    return f"{base}{path}"
