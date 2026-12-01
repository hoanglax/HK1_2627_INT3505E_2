import os
import re
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from uuid import uuid4

import jwt
from dotenv import load_dotenv
from flask import Flask, g, jsonify, request
from sqlalchemy import DateTime, ForeignKey, String, create_engine, delete, or_, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash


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
    load_dotenv(Path(__file__).with_name(".env"))
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE_URL=os.getenv("DATABASE_URL", "sqlite:///baseline.db"),
        JWT_SECRET=os.getenv("JWT_SECRET", ""),
        ACCESS_TTL=900,
        REFRESH_TTL=7 * 24 * 3600,
    )
    if config:
        app.config.update(config)
    secret = app.config["JWT_SECRET"]
    if len(secret.encode()) < 32:
        raise RuntimeError("Set JWT_SECRET to a secret of at least 32 bytes.")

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
        response = jsonify(access_token=access, refresh_token=refresh, token_type="Bearer",
                           expires_in=access_ttl, scope=user.scope)
        response.headers["Cache-Control"] = "no-store"
        return response

    def decode_token(token, token_type):
        required = ["sub", "exp", "type", "jti" if token_type == "refresh" else "scope"]
        try:
            claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": required})
        except (TypeError, OverflowError) as exception:
            raise jwt.InvalidTokenError("Invalid token claims") from exception
        if (claims["type"] != token_type or not claims["sub"]
                or type(claims["exp"]) is not int):
            raise jwt.InvalidTokenError("Invalid token claims")
        return claims

    def requires_scope(scope):
        def decorate(view):
            @wraps(view)
            def authorized(*args, **kwargs):
                header = request.headers.get("Authorization", "").split()
                try:
                    if len(header) != 2 or header[0].lower() != "bearer":
                        raise jwt.InvalidTokenError()
                    claims = decode_token(header[1], "access")
                    g.user = g.db.get(User, claims["sub"])
                    if g.user is None or not isinstance(claims["scope"], str):
                        raise jwt.InvalidTokenError()
                except jwt.InvalidTokenError:
                    return error(401, "INVALID_ACCESS_TOKEN", "Missing or invalid access token")
                if scope not in claims["scope"].split() or scope not in g.user.scope.split():
                    return error(403, "INSUFFICIENT_SCOPE", "Insufficient scope")
                return view(*args, **kwargs)
            return authorized
        return decorate

    @app.get("/healthz")
    def health():
        return jsonify(status="ok")

    @app.post("/auth/login")
    def login():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error(400, "INVALID_REQUEST", "Expected a JSON object")
        email, password = body.get("email"), body.get("password")
        if (not isinstance(email, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+", email.strip())
                or not isinstance(password, str) or not password):
            return error(400, "INVALID_REQUEST", "A valid email and password are required")
        user = g.db.scalar(select(User).where(User.email == email.strip().lower()))
        password_hash = user.password_hash if user else dummy_password_hash
        password_valid = check_password_hash(password_hash, password)
        if user is None or not password_valid:
            return error(401, "INVALID_CREDENTIALS", "Invalid email or password")
        return issue_tokens(user)

    @app.post("/auth/refresh")
    def refresh():
        body = request.get_json(silent=True)
        token = body.get("refresh_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not re.fullmatch(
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
        if not isinstance(claims["jti"], str) or not claims["jti"]:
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
            if not isinstance(content, str) or not content.strip():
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
        if not re.fullmatch(r"[A-Za-z0-9_-]+", id):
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


