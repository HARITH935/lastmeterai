import os
import threading
from flask import Flask, jsonify
from .extensions import db, jwt, socketio, bcrypt, migrate, limiter
from .config import config


def create_app(config_name: str | None = None) -> Flask:
    """Application factory."""
    if config_name is None:
        config_name = os.environ.get("FLASK_ENV", "default")

    app = Flask(__name__)
    app.config.from_object(config[config_name])

    # ── Extensions ────────────────────────────────────────────────────────────
    db.init_app(app)
    jwt.init_app(app)
    bcrypt.init_app(app)
    migrate.init_app(app, db)
    limiter.init_app(app)

    # ── CORS ──────────────────────────────────────────────────────────────────
    # Parse once, reuse for both Flask-CORS (REST) and Flask-SocketIO (WebSocket).
    # Flask-SocketIO requires a list or the bare string "*" — it does NOT split
    # comma-separated strings the way Flask-CORS does, so passing the raw env
    # string causes every WebSocket handshake to fail with a CORS error.
    from flask_cors import CORS
    cors_origin_str = app.config.get("CORS_ORIGINS", "http://localhost:5173")
    cors_origins = [o.strip() for o in cors_origin_str.split(",")]
    # Flask-SocketIO treats the bare string "*" as allow-all; a list ["*"] also works.
    socket_origins = "*" if cors_origins == ["*"] else cors_origins

    socketio.init_app(
        app,
        cors_allowed_origins=socket_origins,
        async_mode="eventlet",
    )

    # supports_credentials is intentionally omitted: auth is Bearer-token-only
    # (JWT in the Authorization header, stored in localStorage — no cookies,
    # frontend never sends `credentials: 'include'`). Combining a wildcard
    # origin with supports_credentials=True is invalid per the CORS spec and
    # makes flask-cors reflect the request's Origin instead of sending "*",
    # effectively allowing any site to receive credentialed responses. Without
    # it, CORS_ORIGINS="*" behaves as a plain, safe wildcard.
    CORS(
        app,
        origins=cors_origins,
        allow_headers=["Authorization", "Content-Type"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        max_age=3600,
    )

    # ── Rate limit error handler ──────────────────────────────────────────────
    from flask_limiter.errors import RateLimitExceeded

    @app.errorhandler(RateLimitExceeded)
    def handle_rate_limit(e):
        return jsonify({
            "error": "RATE_LIMIT_EXCEEDED",
            "message": "Too many messages. Please wait a moment before sending again.",
        }), 429

    # ── JWT callbacks ─────────────────────────────────────────────────────────
    from app.services.auth_service import is_token_revoked

    @jwt.token_in_blocklist_loader
    def check_if_revoked(jwt_header, jwt_payload):
        return is_token_revoked(jwt_header, jwt_payload)

    @jwt.expired_token_loader
    def expired_token_callback(jwt_header, jwt_payload):
        return jsonify({"error": "TOKEN_EXPIRED", "message": "Token has expired.", "details": {}}), 401

    @jwt.invalid_token_loader
    def invalid_token_callback(error):
        return jsonify({"error": "TOKEN_INVALID", "message": "Token is invalid.", "details": {}}), 401

    @jwt.unauthorized_loader
    def unauthorized_callback(error):
        return jsonify({"error": "UNAUTHORIZED", "message": "Authorization token required.", "details": {}}), 401

    @jwt.revoked_token_loader
    def revoked_token_callback(jwt_header, jwt_payload):
        return jsonify({"error": "TOKEN_REVOKED", "message": "Token has been revoked.", "details": {}}), 401

    # ── Import models so SQLAlchemy registers them before create_all ──────────
    with app.app_context():
        from .models import (  # noqa: F401
            User, Order, Decision, Notification,
            AuditLog, ModelMetadata, AgentLocation, ChatHistory,
        )
        # Register Socket.IO event handlers after models so ORM classes are
        # fully defined when the handlers' module-level code runs.
        from .sockets import events as _socket_events  # noqa: F401

    # ── Blueprints ────────────────────────────────────────────────────────────
    from .routes import register_blueprints
    register_blueprints(app)

    # ── RAG model warmup ──────────────────────────────────────────────────────
    # Local models are module-level singletons, so touching them once in a
    # daemon thread moves the ~11s load off the first user's question. Failures
    # are logged and ignored: the lazy load on first use is still there.
    # Nothing to warm when embeddings come from the API — there is no model to
    # load, and a warmup call would just spend quota on every boot.
    _warms_a_local_model = (
        app.config.get("RAG_EMBEDDING_PROVIDER", "gemini").lower() == "local"
        or (app.config.get("RAG_RERANK_ENABLED") and not app.config.get("COHERE_API_KEY"))
    )
    if app.config.get("RAG_WARM_ON_BOOT") and _warms_a_local_model and not app.config.get("TESTING"):
        # With the debug reloader the parent process would load a second copy.
        is_reloader_parent = app.debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true"
        if not is_reloader_parent:
            def _warm_rag_models():
                try:
                    if app.config.get("RAG_EMBEDDING_PROVIDER", "gemini").lower() == "local":
                        from app.rag.vectorstore import get_embeddings
                        get_embeddings().embed_query("warmup")
                    if app.config.get("RAG_RERANK_ENABLED") and not app.config.get("COHERE_API_KEY"):
                        from app.rag.reranker import _get_model
                        _get_model().predict([("warmup", "warmup")])
                    app.logger.info("RAG models warm.")
                except Exception as exc:
                    app.logger.warning("RAG warmup skipped: %s", exc)

            threading.Thread(target=_warm_rag_models, daemon=True).start()

    # ── CLI ───────────────────────────────────────────────────────────────────
    @app.cli.command("rag-reindex")
    def rag_reindex_command():
        """Full rebuild of both RAG indexes (SOP docs + decision log)."""
        from app.rag.reindex import reindex_all
        counts = reindex_all()
        print(f"Indexed {counts['sop_chunks']} SOP chunks, {counts['decisions']} decisions.")

    return app
