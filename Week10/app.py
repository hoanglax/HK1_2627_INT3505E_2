import os
import re
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from threading import Thread
from uuid import uuid4

import jwt
from dotenv import load_dotenv
from flask import Flask, g, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_talisman import Talisman
from prometheus_client import CollectorRegistry
from prometheus_flask_exporter import PrometheusMetrics
from sqlalchemy import DateTime, ForeignKey, String, create_engine, delete, or_, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.serving import make_server


SURROGATE = re.compile(r"[\ud800-\udfff]")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str]
    scope: Mapped[str] = mapped_column(default="posts:read posts:write")


class Post(Base):
    __tablename__ = "posts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    content: Mapped[str]
    visibility: Mapped[str] = mapped_column(default="public")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    def as_dict(self):
        return {
            "id": self.id,
            "author_id": self.author_id,
            "content": self.content,
            "visibility": self.visibility,
            "created_at": self.created_at.replace(tzinfo=UTC).isoformat(),
        }


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    jti: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[int]


def error(status, code, message):
    response = jsonify(code=code, message=message)
    if status == 401 and request.path.startswith("/posts"):
        response.headers["WWW-Authenticate"] = "Bearer"
    return response, status


def create_app(config=None):
    if os.getenv("APP_ENV", "local") == "local" and not (config or {}).get("TESTING"):
        load_dotenv(Path(__file__).with_name(".env"), interpolate=False)
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE_URL=os.getenv("DATABASE_URL", "sqlite:///baseline.db"),
        JWT_SECRET=os.getenv("JWT_SECRET", ""),
        APP_ENV=os.getenv("APP_ENV", "local"),
        REDIS_URL=os.getenv("REDIS_URL"),
        TRUST_PROXY=os.getenv("TRUST_PROXY") == "1",
        MAX_CONTENT_LENGTH=64 * 1024,
        ACCESS_TTL=900,
        REFRESH_TTL=7 * 24 * 3600,
    )
    if config:
        app.config.update(config)
    if app.config["APP_ENV"] not in {"local", "production"}:
        raise RuntimeError("APP_ENV must be local or production.")
    production = app.config["APP_ENV"] == "production"
    secret = app.config["JWT_SECRET"]
    if not isinstance(secret, str) or len(secret.encode()) < 32:
        raise RuntimeError("Set JWT_SECRET to a secret of at least 32 bytes.")
    redis_url = app.config["REDIS_URL"]
    if production:
        app.debug = False
        app.config.update(PROPAGATE_EXCEPTIONS=False, TRAP_HTTP_EXCEPTIONS=False)
    if (production or redis_url) and (
        not redis_url or not redis_url.startswith(("redis://", "rediss://"))
    ):
        raise RuntimeError("Set REDIS_URL to a Redis connection URL.")

    app.extensions["prometheus"] = PrometheusMetrics(
        app,
        path=None,
        registry=CollectorRegistry(),
        group_by="url_rule",
        excluded_paths=r"^/(healthz|metrics)$",
    )

    if app.config["TRUST_PROXY"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    @app.before_request
    def ignore_raw_forwarded_proto():
        # ProxyFix has already applied the configured proxy policy to request.scheme.
        request.environ.pop("HTTP_X_FORWARDED_PROTO", None)

    talisman = Talisman(
        app,
        force_https=production,
        force_https_permanent=True,
        strict_transport_security=production,
        strict_transport_security_max_age=31_536_000,
        strict_transport_security_include_subdomains=False,
        content_security_policy={
            "default-src": "'none'",
            "base-uri": "'none'",
            "frame-ancestors": "'none'",
        },
        frame_options="DENY",
        session_cookie_secure=production,
    )

    @app.after_request
    def prevent_sensitive_caching(response):
        if request.path.startswith(("/auth/", "/posts")):
            response.headers["Cache-Control"] = "no-store"
        return response

    dummy_password_hash = generate_password_hash(uuid4().hex)
    engine = create_engine(app.config["DATABASE_URL"])
    app.extensions["engine"] = engine
    app.extensions["db_session"] = sessionmaker(engine, expire_on_commit=False)

    @app.before_request
    def open_session():
        g.db = app.extensions["db_session"]()

    @app.teardown_request
    def close_session(_exception):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.errorhandler(HTTPException)
    def http_error(exception):
        response = exception.get_response()
        message = "Internal server error" if exception.code == 500 else exception.description
        response.set_data(app.json.dumps({"code": exception.name.upper().replace(" ", "_"),
                                          "message": message}))
        response.content_type = "application/json"
        return response

    @app.errorhandler(429)
    def rate_limit_error(_exception):
        return error(429, "RATE_LIMIT_EXCEEDED", "Too many requests")

    def issue_tokens(user):
        now = int(datetime.now(UTC).timestamp())
        access_ttl = app.config["ACCESS_TTL"]
        refresh_exp = now + app.config["REFRESH_TTL"]
        jti = uuid4().hex
        access = jwt.encode(
            {"sub": user.id, "exp": now + access_ttl, "type": "access", "scope": user.scope},
            secret, algorithm="HS256",
        )
        refresh = jwt.encode(
            {"sub": user.id, "exp": refresh_exp, "type": "refresh", "jti": jti},
            secret, algorithm="HS256",
        )
        g.db.add(RefreshToken(jti=jti, user_id=user.id, expires_at=refresh_exp))
        g.db.commit()
        return jsonify(access_token=access, refresh_token=refresh, token_type="Bearer",
                       expires_in=access_ttl, scope=user.scope)

    def decode_token(token, token_type):
        required = ["sub", "exp", "type", "jti" if token_type == "refresh" else "scope"]
        try:
            claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": required})
        except (TypeError, OverflowError) as exception:
            raise jwt.InvalidTokenError("Invalid token claims") from exception
        if (claims["type"] != token_type or not isinstance(claims["sub"], str)
                or not claims["sub"] or SURROGATE.search(claims["sub"])
                or type(claims["exp"]) is not int):
            raise jwt.InvalidTokenError("Invalid token claims")
        return claims

    def authenticate_access():
        header = request.headers.get("Authorization", "").split()
        if len(header) != 2 or header[0].lower() != "bearer" or len(header[1]) > 4096:
            return
        try:
            claims = decode_token(header[1], "access")
        except jwt.InvalidTokenError:
            return
        if isinstance(claims["scope"], str):
            g.user = g.db.get(User, claims["sub"])
            g.token_scope = claims["scope"]

    @app.before_request
    def authenticate_post_creation():
        if request.endpoint == "create_post":
            authenticate_access()

    limiter = Limiter(
        get_remote_address,
        app=app,
        default_limits=["120 per minute"],
        storage_uri="memory://" if app.testing else redis_url or "redis://127.0.0.1:6379/0",
        key_prefix="week10-social",
        headers_enabled=True,
    )

    def requires_scope(scope):
        def decorate(view):
            @wraps(view)
            def authorized(*args, **kwargs):
                if request.endpoint != "create_post":
                    authenticate_access()
                if g.get("user") is None:
                    return error(401, "INVALID_ACCESS_TOKEN", "Missing or invalid access token")
                if scope not in g.token_scope.split() or scope not in g.user.scope.split():
                    return error(403, "INSUFFICIENT_SCOPE", "Insufficient scope")
                return view(*args, **kwargs)
            return authorized
        return decorate

    @app.get("/healthz")
    @talisman(force_https=False)
    def health():
        return jsonify(status="ok")

    @app.post("/auth/login")
    @limiter.limit("5 per minute;20 per hour")
    def login():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.keys() - {"email", "password"}:
            return error(400, "INVALID_REQUEST", "Expected a JSON object")
        email, password = body.get("email"), body.get("password")
        if (not isinstance(email, str) or len(email) > 254
                or SURROGATE.search(email)
                or not re.fullmatch(r"[^@\s]+@[^@\s]+", email.strip())
                or not isinstance(password, str) or not 1 <= len(password) <= 1024
                or SURROGATE.search(password)):
            return error(400, "INVALID_REQUEST", "A valid email and password are required")
        user = g.db.scalar(select(User).where(User.email == email.strip().lower()))
        password_hash = user.password_hash if user else dummy_password_hash
        password_valid = check_password_hash(password_hash, password)
        if user is None or not password_valid:
            return error(401, "INVALID_CREDENTIALS", "Invalid email or password")
        return issue_tokens(user)

    @app.post("/auth/refresh")
    @limiter.limit("10 per minute;60 per hour")
    def refresh():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.keys() != {"refresh_token"}:
            return error(400, "INVALID_REQUEST", "Expected a refresh_token field")
        token = body["refresh_token"]
        if not isinstance(token, str) or len(token) > 4096 or not re.fullmatch(
            r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token
        ):
            return error(400, "INVALID_REQUEST", "Missing or malformed refresh token")
        try:
            claims = decode_token(token, "refresh")
        except jwt.DecodeError as exception:
            if not isinstance(exception, jwt.InvalidSignatureError):
                return error(400, "INVALID_REQUEST", "Malformed refresh token")
            return error(401, "INVALID_REFRESH_TOKEN", "Invalid refresh token")
        except jwt.InvalidTokenError:
            return error(401, "INVALID_REFRESH_TOKEN", "Invalid refresh token")
        if not isinstance(claims["jti"], str) or not claims["jti"] or SURROGATE.search(claims["jti"]):
            return error(401, "INVALID_REFRESH_TOKEN", "Invalid refresh token")
        # Consume the old token with one conditional write to prevent concurrent reuse.
        consumed = g.db.execute(delete(RefreshToken).where(
            RefreshToken.jti == claims["jti"],
            RefreshToken.user_id == claims["sub"],
            RefreshToken.expires_at > int(datetime.now(UTC).timestamp()),
        ))
        user = g.db.get(User, claims["sub"])
        if consumed.rowcount != 1 or user is None:
            g.db.rollback()
            return error(401, "INVALID_REFRESH_TOKEN", "Invalid, revoked or reused refresh token")
        return issue_tokens(user)

    def post_fields(partial=False):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body or body.keys() - {"content", "visibility"}:
            return None
        if "content" in body or not partial:
            content = body.get("content")
            if (not isinstance(content, str) or len(content) > 5000
                    or not content.strip() or SURROGATE.search(content)):
                return None
        if "visibility" in body and body["visibility"] not in ("public", "private"):
            return None
        return body

    @app.get("/posts")
    @requires_scope("posts:read")
    def list_posts():
        posts = g.db.scalars(select(Post).where(
            or_(Post.visibility == "public", Post.author_id == g.user.id)
        ).order_by(Post.created_at.desc(), Post.id))
        return jsonify([post.as_dict() for post in posts])

    @app.post("/posts")
    @limiter.limit("10 per minute", key_func=lambda: g.user.id,
                   exempt_when=lambda: g.get("user") is None, override_defaults=False)
    @requires_scope("posts:write")
    def create_post():
        fields = post_fields()
        if fields is None:
            return error(400, "INVALID_REQUEST", "Invalid post fields")
        post = Post(id=f"post_{uuid4().hex}", author_id=g.user.id, **fields)
        g.db.add(post)
        g.db.commit()
        return jsonify(post.as_dict()), 201, {"Location": f"/posts/{post.id}"}

    def post_by_id(id, write=False):
        if len(id) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", id):
            return None, error(400, "INVALID_POST_ID", "Invalid post ID")
        post = g.db.get(Post, id)
        if post is None:
            return None, error(404, "POST_NOT_FOUND", "Post not found")
        if post.author_id != g.user.id and (write or post.visibility == "private"):
            return None, error(403, "FORBIDDEN", "You do not have permission for this post")
        return post, None

    @app.get("/posts/<id>")
    @requires_scope("posts:read")
    def get_post(id):
        post, failure = post_by_id(id)
        return failure or jsonify(post.as_dict())

    @app.patch("/posts/<id>")
    @app.put("/posts/<id>")
    @requires_scope("posts:write")
    def update_post(id):
        post, failure = post_by_id(id, write=True)
        if failure:
            return failure
        fields = post_fields(partial=request.method == "PATCH")
        if fields is None:
            return error(400, "INVALID_REQUEST", "Invalid post fields")
        if request.method == "PUT":
            fields.setdefault("visibility", "public")
        for name, value in fields.items():
            setattr(post, name, value)
        g.db.commit()
        return jsonify(post.as_dict())

    @app.delete("/posts/<id>")
    @requires_scope("posts:write")
    def delete_post(id):
        post, failure = post_by_id(id, write=True)
        if failure:
            return failure
        g.db.delete(post)
        g.db.commit()
        return "", 204

    return app


def create_metrics_app(exporter):
    metrics_app = Flask("week10_metrics", static_folder=None)
    exporter.register_endpoint("/metrics", app=metrics_app)
    return metrics_app


def create_monitoring_app():
    """Compose entry point, run with one Gunicorn worker and no preload."""
    app = create_app()
    metrics_app = create_metrics_app(app.extensions["prometheus"])
    server = make_server("0.0.0.0", 9100, metrics_app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    return app


