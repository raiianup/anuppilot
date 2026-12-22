"""
AnupPilot - AI Career, Live Jobs & Internship Autopilot
Multi-user Flask web application entry point.
"""

import os
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask_login import LoginManager
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text

load_dotenv()

db = SQLAlchemy()
login_manager = LoginManager()


def _normalize_db_url(raw_url: str) -> str:
    """Convert legacy postgres:// URLs (Render/Heroku/Supabase) to postgresql://."""
    if not raw_url:
        return "sqlite:///anuppilot.db"
    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql://", 1)
    return raw_url


def _ensure_sqlite_columns(app: Flask) -> None:
    """Safely add new columns to existing local SQLite databases without wiping data."""
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if not uri.startswith("sqlite"):
        return

    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())

    migrations = {
        "users": {
            "full_name": "VARCHAR(120) DEFAULT ''",
            "resume_filename": "VARCHAR(256)",
            "resume_path": "VARCHAR(512)",
            "resume_data": "BLOB",
            "gmail_token_json": "TEXT",
            "default_template": "TEXT",
            "default_signature": "TEXT",
        },
        "applications": {
            "updated_at": "DATETIME",
            "notes": "TEXT",
            "source": "VARCHAR(50) DEFAULT 'manual'",
        },
    }

    with db.engine.begin() as conn:
        for table_name, cols in migrations.items():
            if table_name not in existing_tables:
                continue
            current_cols = {c["name"] for c in inspector.get_columns(table_name)}
            for col_name, col_def in cols.items():
                if col_name not in current_cols:
                    conn.execute(
                        text(f'ALTER TABLE "{table_name}" ADD COLUMN "{col_name}" {col_def}')
                    )


def _ensure_db_columns(app: Flask) -> None:
    """Safely add new columns on both SQLite and PostgreSQL without wiping data."""
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if uri.startswith("sqlite"):
        _ensure_sqlite_columns(app)
        return
    if uri.startswith("postgresql"):
        pg_cols = [
            ("users", "full_name", "VARCHAR(120) DEFAULT ''"),
            ("users", "resume_filename", "VARCHAR(256)"),
            ("users", "resume_path", "VARCHAR(512)"),
            ("users", "resume_data", "BYTEA"),
            ("users", "gmail_token_json", "TEXT"),
            ("users", "default_template", "TEXT"),
            ("users", "default_signature", "TEXT"),
            ("applications", "updated_at", "TIMESTAMP"),
            ("applications", "notes", "TEXT"),
            ("applications", "source", "VARCHAR(50) DEFAULT 'manual'"),
        ]
        with db.engine.begin() as conn:
            for tbl, col, cdef in pg_cols:
                conn.execute(text(f'ALTER TABLE "{tbl}" ADD COLUMN IF NOT EXISTS "{col}" {cdef}'))


def create_app(test_config: dict | None = None) -> Flask:
    """Application factory for AnupPilot."""
    app = Flask(__name__)

    default_db_url = _normalize_db_url(os.environ.get("DATABASE_URL", "sqlite:///anuppilot.db"))

    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587") or 587)
    except ValueError:
        smtp_port = 587

    try:
        otp_expiry = int(os.environ.get("OTP_EXPIRY_MINUTES", "10") or 10)
    except ValueError:
        otp_expiry = 10

    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "anuppilot-dev-key-change-in-production"),
        SQLALCHEMY_DATABASE_URI=default_db_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # 2 MB max upload
        IS_PRODUCTION=bool(os.getenv("RENDER") or os.getenv("IS_PRODUCTION", "").lower() in ("1", "true", "yes")),
        UPLOAD_FOLDER=os.path.join(app.root_path, "uploads"),
        TOKEN_FOLDER=os.path.join(app.root_path, "tokens"),
        # Email OTP (SMTP)
        SMTP_HOST=os.environ.get("SMTP_HOST", "").strip(),
        SMTP_PORT=smtp_port,
        SMTP_USER=os.environ.get("SMTP_USER", "").strip(),
        SMTP_PASS=os.environ.get("SMTP_PASS", "").strip(),
        SMTP_FROM=os.environ.get("SMTP_FROM", "").strip(),
        OTP_EXPIRY_MINUTES=otp_expiry,
        # Google Gmail OAuth 2.0
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        GOOGLE_REDIRECT_URI=os.environ.get(
            "GOOGLE_REDIRECT_URI", "http://127.0.0.1:5001/auth/google/callback"
        ).strip(),
        # Gemini API
        GEMINI_API_KEY=os.environ.get("GEMINI_API_KEY", "").strip(),
        GEMINI_MODEL=os.environ.get("GEMINI_MODEL", "gemini-1.5-flash").strip(),
        # Live Jobs APIs
        RAPIDAPI_KEY=os.environ.get("RAPIDAPI_KEY", "").strip(),
        ADZUNA_APP_ID=os.environ.get("ADZUNA_APP_ID", "").strip(),
        ADZUNA_APP_KEY=os.environ.get("ADZUNA_APP_KEY", "").strip(),
    )

    if test_config:
        app.config.update(test_config)
        if "SQLALCHEMY_DATABASE_URI" in test_config:
            app.config["SQLALCHEMY_DATABASE_URI"] = _normalize_db_url(
                test_config["SQLALCHEMY_DATABASE_URI"]
            )

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    os.makedirs(app.config["TOKEN_FOLDER"], exist_ok=True)

    # Extensions
    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "main.login"
    login_manager.login_message = "Please log in to access this page."
    login_manager.login_message_category = "error"

    from models import User

    @login_manager.user_loader
    def load_user(user_id):
        try:
            return db.session.get(User, int(user_id))
        except (ValueError, TypeError):
            return None

    @login_manager.unauthorized_handler
    def unauthorized():
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Please log in first."}), 401
        from flask import flash, redirect, url_for
        flash("Please log in to access this page.", "error")
        return redirect(url_for("main.login", next=request.full_path if request.query_string else request.path))

    # Respect Render reverse-proxy HTTPS headers for Google OAuth callbacks
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

    # Blueprints
    from routes import bp
    app.register_blueprint(bp)

    # Error handlers
    @app.errorhandler(404)
    def not_found(err):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Resource not found."}), 404
        return render_template("404.html"), 404

    @app.errorhandler(413)
    def file_too_large(err):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "File is too large. Maximum allowed size is 2 MB."}), 413
        from flask import flash, redirect, url_for
        flash("File is too large. Maximum allowed size is 2 MB.", "error")
        return redirect(url_for("main.dashboard", tab="settings"))

    # Create tables + safe SQLite column migration
    with app.app_context():
        db.create_all()
        _ensure_db_columns(app)

    return app


if __name__ == "__main__":
    import sys
    sys.modules.setdefault("app", sys.modules[__name__])
    app = create_app()
    port = int(os.getenv("PORT", "5001"))
    debug_mode = os.getenv("FLASK_DEBUG", "true").lower() in ("1", "true", "yes")
    host = "0.0.0.0" if os.getenv("RENDER") else "127.0.0.1"
    app.run(debug=debug_mode, host=host, port=port)
else:
    app = create_app()
