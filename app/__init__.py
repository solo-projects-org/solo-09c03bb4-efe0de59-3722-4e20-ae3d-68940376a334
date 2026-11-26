"""Flask 应用工厂。"""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from . import storage


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / "templates"),
        static_folder=str(Path(__file__).parent / "static"),
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-audit-secret-key")
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # CSV 上限 2 MB
    if db_path:
        app.config["AUDIT_DB_PATH"] = db_path

    storage.init_app(app)

    from .routes import register_routes

    register_routes(app)

    @app.template_filter("dt")
    def _fmt_dt(value: str | None) -> str:
        if not value:
            return ""
        # 2026-11-27T04:00:37+00:00 -> 2026-11-27 04:00 UTC
        return value.replace("T", " ")[:16] + " UTC"

    from .core import format_liters

    @app.template_filter("liters")
    def _fmt_liters(value) -> str:
        return format_liters(value)

    return app


# 兼容 `from app import app`、`flask --app app run` 等调用方式；
# Docker / 测试通常通过 create_app(...) 或 wsgi:app 使用。
app = create_app()
