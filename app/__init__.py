import os

from flask import Flask

from .db import close_db, init_db
from .blueprints.sample import bp as sample_bp
from .blueprints.probes_v1 import bp as v1_bp
from .blueprints.probes_v2 import bp as v2_bp
from .blueprints.probe_run import bp as run_bp


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-drill-secret"),
        DB_PATH=os.environ.get("DB_PATH", os.path.join(app.instance_path, "probes.db")),
        SAMPLE_BASE_URL=os.environ.get("SAMPLE_BASE_URL", "http://localhost:8000"),
        PROBE_TIMEOUT=float(os.environ.get("PROBE_TIMEOUT", "4")),
        WEB_THREADS=int(os.environ.get("WEB_THREADS", "16")),
    )
    if test_config:
        app.config.update(test_config)

    os.makedirs(os.path.dirname(app.config["DB_PATH"]) or ".", exist_ok=True)

    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()
        # 上个进程遗留的 running 轮次不可能再推进，启动时判为异常中止
        from . import repository as repo
        repo.recover_stale_rounds()

    app.register_blueprint(sample_bp)
    app.register_blueprint(v1_bp)
    app.register_blueprint(v2_bp)
    app.register_blueprint(run_bp)

    @app.get("/")
    def index():
        from flask import redirect, url_for

        return redirect(url_for("v2.resource_view"))

    return app
