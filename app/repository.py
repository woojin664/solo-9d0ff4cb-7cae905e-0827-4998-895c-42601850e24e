"""探针资源的数据访问与业务规则。

一条自定义巡检资源由若干探针组成，其中恰好一台 primary（主探针），
其余为 standby（备用探针）。v1 旧表单只认打开时的那台探针，因此
保存时需要用稳定标识（name + created_at）判断它是否已被删除或同名重建。
"""
import sqlite3

from flask import current_app

from .db import get_db

ROLE_PRIMARY = "primary"
ROLE_STANDBY = "standby"
ROLES = (ROLE_PRIMARY, ROLE_STANDBY)

ROLE_LABELS = {ROLE_PRIMARY: "主探针", ROLE_STANDBY: "备用探针"}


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


# ----------------------------------------------------------------- 探测历史

def record_run(probe, ok, status_code, elapsed_ms, error):
    db = get_db()
    db.execute(
        "INSERT INTO probe_run "
        "(probe_name, probe_role, url, ok, status_code, elapsed_ms, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (probe["name"], probe["role"], probe["url"], int(ok),
         status_code, elapsed_ms, error),
    )
    db.commit()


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
