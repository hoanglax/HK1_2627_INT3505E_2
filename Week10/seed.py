from sqlalchemy import delete, select
from werkzeug.security import generate_password_hash

from app import Base, Post, RefreshToken, User, create_app


def seed(app):
    if app.config["APP_ENV"] == "production":
        raise RuntimeError("Demo accounts are available only in local mode.")
    Base.metadata.create_all(app.extensions["engine"])
    with app.extensions["db_session"].begin() as db:
        for name in ("alice", "bob"):
            user_id = f"user_{name}"
            if db.get(User, user_id) is None:
                db.add(User(id=user_id, email=f"{name}@example.com",
                            password_hash=generate_password_hash("DemoPassword123")))
        db.flush()
        for name in ("alice", "bob"):
            for visibility in ("public", "private"):
                post_id = f"post_{name}_{visibility}"
                if db.get(Post, post_id) is None:
                    db.add(Post(id=post_id, author_id=f"user_{name}",
                                content=f"{name.title()}'s {visibility} post", visibility=visibility))


def revoke_refresh_tokens(app, email):
    with app.extensions["db_session"].begin() as db:
        user_id = db.scalar(select(User.id).where(User.email == email.strip().lower()))
        if user_id is None:
            raise ValueError("No user found for that email")
        return db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id)).rowcount


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--revoke-refresh-tokens", metavar="EMAIL")
    action.add_argument("--init-db", action="store_true")
    args = parser.parse_args()
    app = create_app()
    if args.revoke_refresh_tokens:
        try:
            count = revoke_refresh_tokens(app, args.revoke_refresh_tokens)
        except ValueError as exception:
            parser.error(str(exception))
        print(f"Revoked {count} refresh token(s).")
    elif args.init_db:
        Base.metadata.create_all(app.extensions["engine"])
        print("Database schema initialized.")
    else:
        seed(app)
        print("Database initialized with demo users and posts.")
