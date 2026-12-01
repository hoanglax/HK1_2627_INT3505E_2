from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import jwt
import pytest
from werkzeug.security import check_password_hash

from app import User, create_app
from seed import revoke_refresh_tokens, seed


SECRET = "pytest-only-secret-12345678901234567890"
PASSWORD = "DemoPassword123"


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    database = tmp_path_factory.mktemp("baseline") / "test.db"
    application = create_app({"TESTING": True, "JWT_SECRET": SECRET,
                              "DATABASE_URL": f"sqlite:///{database.as_posix()}"})
    seed(application)
    yield application
    application.extensions["engine"].dispose()


@pytest.fixture
def client(app):
    return app.test_client()


def login(client, name="alice"):
    response = client.post("/auth/login", json={"email": f"{name}@example.com",
                                                "password": PASSWORD})
    assert response.status_code == 200
    return response.json


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def refresh(client, token):
    return client.post("/auth/refresh", json={"refresh_token": token})


def test_health(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}


def test_seed_and_login(app, client):
    seed(app)
    with app.extensions["db_session"]() as db:
        password_hash = db.get(User, "user_alice").password_hash
        assert password_hash != PASSWORD
        assert check_password_hash(password_hash, PASSWORD)
    tokens = login(client)
    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 900
    assert set(tokens["scope"].split()) == {"posts:read", "posts:write"}


@pytest.mark.parametrize("body", [None, [], {}, {"email": "alice", "password": "x"}])
def test_invalid_login(client, body):
    assert client.post("/auth/login", json=body).status_code == 400


def test_invalid_credentials_have_same_response(client):
    responses = [client.post("/auth/login", json={"email": email, "password": "wrong"})
                 for email in ("alice@example.com", "unknown@example.com")]
    assert [response.status_code for response in responses] == [401, 401]
    assert responses[0].json == responses[1].json


def test_refresh_rotation_and_revocation(app, client):
    initial = login(client)
    assert refresh(client, "not-a-jwt").status_code == 400
    assert refresh(client, initial["access_token"]).status_code == 401
    updated = refresh(client, initial["refresh_token"])
    assert updated.status_code == 200
    assert updated.json["refresh_token"] != initial["refresh_token"]
    assert client.get("/posts", headers=bearer(updated.json["access_token"])).status_code == 200
    assert refresh(client, initial["refresh_token"]).status_code == 401
    assert revoke_refresh_tokens(app, "alice@example.com") >= 1
    assert refresh(client, updated.json["refresh_token"]).status_code == 401


def test_concurrent_refresh_only_succeeds_once(app, client):
    token = login(client)["refresh_token"]

    def rotate():
        with app.test_client() as worker:
            return refresh(worker, token).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(rotate) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == [200, 401]


@pytest.mark.parametrize("changes,secret", [
    ({}, "different-secret-12345678901234567890"),
    ({"exp": 0}, SECRET),
    ({"exp": None}, SECRET),
    ({"sub": ""}, SECRET),
    ({"sub": 42}, SECRET),
    ({"sub": "missing_user"}, SECRET),
    ({"type": "refresh"}, SECRET),
])
def test_invalid_access_token_claims_and_signature(client, changes, secret):
    claims = {"sub": "user_alice", "exp": int(datetime.now(UTC).timestamp()) + 300,
              "type": "access", "scope": "posts:read"}
    claims.update(changes)
    token = jwt.encode(claims, secret, algorithm="HS256")
    assert client.get("/posts", headers=bearer(token)).status_code == 401


def test_missing_token_and_missing_scope(client):
    assert client.get("/posts").status_code == 401
    token = jwt.encode({"sub": "user_alice", "exp": int(datetime.now(UTC).timestamp()) + 300,
                        "type": "access", "scope": "posts:read"}, SECRET, algorithm="HS256")
    response = client.post("/posts", json={"content": "Hello"}, headers=bearer(token))
    assert response.status_code == 403
    assert response.json["code"] == "INSUFFICIENT_SCOPE"


def test_post_visibility_and_ownership(client):
    headers = bearer(login(client, "bob")["access_token"])
    assert client.get("/posts/post_alice_public", headers=headers).status_code == 200
    assert client.get("/posts/post_alice_private", headers=headers).status_code == 403
    assert client.get("/posts/post_bob_private", headers=headers).status_code == 200
    visible = {post["id"] for post in client.get("/posts", headers=headers).json}
    assert {"post_alice_public", "post_bob_private"} <= visible
    assert "post_alice_private" not in visible
    for method in (client.patch, client.put, client.delete):
        response = method("/posts/post_alice_public", json={"content": "Changed"},
                          headers=headers)
        assert response.status_code == 403
    assert client.get("/posts/post_alice_public", headers=headers).json["content"] == "Alice's public post"


def test_post_validation_and_crud(client):
    headers = bearer(login(client)["access_token"])
    for body in ({}, {"content": " "}, {"content": "Hello", "author_id": "user_bob"},
                 {"content": "Hello", "visibility": "invalid"}):
        assert client.post("/posts", json=body, headers=headers).status_code == 400
    assert client.get("/posts/!", headers=headers).status_code == 400
    created = client.post("/posts", json={"content": "New post", "visibility": "private"},
                          headers=headers)
    assert created.status_code == 201
    assert created.json["author_id"] == "user_alice"
    location = created.headers["Location"]
    assert client.get(location, headers=headers).json == created.json
    updated = client.patch(location, json={"content": "Updated"}, headers=headers)
    assert updated.status_code == 200
    assert updated.json["content"] == "Updated"
    assert updated.json["visibility"] == "private"
    replacement = client.put(location, json={"content": "Replaced"}, headers=headers)
    assert replacement.status_code == 200
    assert replacement.json["visibility"] == "public"
    assert client.delete(location, headers=headers).status_code == 204
    assert client.get(location, headers=headers).status_code == 404


def test_expired_refresh_token(client):
    token = login(client)["refresh_token"]
    claims = jwt.decode(token, SECRET, algorithms=["HS256"])
    claims["exp"] = 0
    expired = jwt.encode(claims, SECRET, algorithm="HS256")
    assert refresh(client, expired).status_code == 401
