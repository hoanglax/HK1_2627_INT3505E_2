import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import jwt
import pytest
from prometheus_client.parser import text_string_to_metric_families
from werkzeug.security import check_password_hash

from app import User, create_app, create_metrics_app
from seed import revoke_refresh_tokens, seed


SECRET = "pytest-only-secret-12345678901234567890"
PASSWORD = "DemoPassword123"


@pytest.fixture
def app(tmp_path):
    database = tmp_path / "test.db"
    application = create_app({"TESTING": True, "APP_ENV": "local", "TRUST_PROXY": False,
                              "JWT_SECRET": SECRET,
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


def test_http_security_headers(client):
    for response in (client.get("/healthz"), client.get("/posts"),
                     client.get("/does-not-exist")):
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        assert "Strict-Transport-Security" not in response.headers
    login_response = client.post("/auth/login", json={"email": "alice@example.com",
                                                      "password": PASSWORD})
    assert login_response.headers["Cache-Control"] == "no-store"
    rotated = refresh(client, login_response.json["refresh_token"])
    assert rotated.headers["Cache-Control"] == "no-store"
    private = client.get("/posts/post_alice_private",
                         headers=bearer(rotated.json["access_token"]))
    assert private.status_code == 200
    assert private.headers["Cache-Control"] == "no-store"


def test_production_https_policy(monkeypatch):
    monkeypatch.setenv("FLASK_DEBUG", "1")
    app = create_app({"TESTING": True, "APP_ENV": "production", "JWT_SECRET": SECRET,
                      "REDIS_URL": "redis://unused:6379", "TRUST_PROXY": False,
                      "DATABASE_URL": "sqlite://"})
    assert not app.debug
    with pytest.raises(RuntimeError, match="Demo accounts"):
        seed(app)
    with app.test_client() as client:
        redirect = client.get("/posts", headers={"X-Forwarded-Proto": "https"})
        assert redirect.status_code == 301
        assert redirect.location.startswith("https://")
        assert "Strict-Transport-Security" not in redirect.headers
        assert client.get("/healthz").status_code == 200
        secure = client.get("/posts", base_url="https://localhost")
        assert secure.status_code == 401
        assert secure.headers["Strict-Transport-Security"] == "max-age=31536000"


def test_missing_secret_and_production_redis():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        create_app({"TESTING": True, "JWT_SECRET": ""})
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        create_app({"TESTING": True, "APP_ENV": "production", "JWT_SECRET": SECRET,
                    "REDIS_URL": "memory://"})


def test_login_rate_limit_ignores_untrusted_forwarded_for(client):
    for attempt in range(6):
        response = client.post("/auth/login", json={},
                               headers={"X-Forwarded-For": f"192.0.2.{attempt + 1}"})
        assert response.status_code == (400 if attempt < 5 else 429)
    assert response.json == {"code": "RATE_LIMIT_EXCEEDED", "message": "Too many requests"}
    assert response.headers["X-RateLimit-Limit"] == "5"
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert int(response.headers["X-RateLimit-Reset"]) > 0
    assert int(response.headers["Retry-After"]) > 0
    assert response.headers["Cache-Control"] == "no-store"


def test_refresh_and_default_rate_limits(client):
    for attempt in range(11):
        response = refresh(client, "invalid")
        assert response.status_code == (400 if attempt < 10 else 429)
    for attempt in range(121):
        response = client.get("/healthz")
        assert response.status_code == (200 if attempt < 120 else 429)


def test_login_hourly_rate_limit(client, monkeypatch):
    now = time.time()
    for minute in range(5):
        monkeypatch.setattr(time, "time", lambda: now + 61 * minute)
        for _ in range(5 if minute < 4 else 1):
            response = client.post("/auth/login", json={})
            assert response.status_code == (400 if minute < 4 else 429)
    assert response.headers["X-RateLimit-Limit"] == "20"


def test_post_limit_uses_verified_user_across_ips(client):
    alice = login(client)["access_token"]
    bob = login(client, "bob")["access_token"]
    forged = jwt.encode(jwt.decode(alice, SECRET, algorithms=["HS256"]),
                        "different-secret-12345678901234567890", algorithm="HS256")
    for _ in range(11):
        assert client.post("/posts", headers=bearer(forged), json={}).status_code == 401
    for attempt in range(11):
        response = client.post("/posts", headers=bearer(alice), json={"content": "Hello"},
                               environ_overrides={"REMOTE_ADDR": f"192.0.2.{attempt + 1}"})
        assert response.status_code == (201 if attempt < 10 else 429)
    assert response.headers["X-RateLimit-Limit"] == "10"
    assert client.post("/posts", headers=bearer(bob), json={"content": "Hi"}).status_code == 201


def test_validation_bounds_and_immutable_fields(client):
    for fields in ({"email": "a" * 253 + "@b", "password": "x"},
                   {"email": "alice@example.com", "password": "x" * 1025},
                   {"email": "alice@example.com", "password": "x", "scope": "posts:write"}):
        assert client.post("/auth/login", json=fields).status_code == 400
    assert client.post("/auth/refresh", json={"refresh_token": "x" * 4097}).status_code == 400
    headers = bearer(login(client)["access_token"])
    for fields in ({"content": 42}, {"content": "x" * 5001}, {"content": "\ud800"},
                   {"content": "x", "visibility": ["public"]}):
        assert client.post("/posts", headers=headers, json=fields).status_code == 400
    for method in (client.put, client.patch):
        response = method("/posts/post_alice_public", headers=headers,
                          json={"content": "x", "author_id": "user_bob"})
        assert response.status_code == 400
    assert client.get("/posts/" + "x" * 129, headers=headers).status_code == 400
    assert client.post("/posts", headers=headers, json={"content": "x" * 65536}).status_code == 413


def test_metrics_listener_is_separate_and_does_not_count_scrapes(app, client):
    scrape = create_metrics_app(app.extensions["prometheus"]).test_client()
    assert client.get("/metrics").status_code == 404
    assert client.get("/healthz").status_code == 200
    assert scrape.get("/posts").status_code == 404
    for _ in range(125):
        response = scrape.get("/metrics")
        assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert 'flask_http_request_total{' not in response.get_data(as_text=True)


def test_metrics_capture_status_latency_and_route_templates(app, client):
    @app.get("/test-unavailable")
    def unavailable():
        return "", 503

    token = login(client)["access_token"]
    assert client.get("/posts/post_alice_public", headers=bearer(token)).status_code == 200
    assert client.get("/posts/post_alice_private", headers=bearer(token)).status_code == 200
    assert client.get("/posts").status_code == 401
    assert client.get("/test-unavailable").status_code == 503
    for attempt in range(5):
        assert client.post("/auth/login", json={}).status_code == (400 if attempt < 4 else 429)

    scrape = create_metrics_app(app.extensions["prometheus"]).test_client()
    output = scrape.get("/metrics").get_data(as_text=True)
    for secret in (token, PASSWORD, SECRET, "user_alice", "post_alice_public", "post_alice_private"):
        assert secret not in output
    samples = {(sample.name, frozenset(sample.labels.items())): sample.value
               for family in text_string_to_metric_families(output) for sample in family.samples}
    for method, status, count in (("GET", "200", 2), ("GET", "401", 1), ("GET", "503", 1),
                                   ("POST", "429", 1)):
        labels = frozenset({"method": method, "status": status}.items())
        assert samples["flask_http_request_total", labels] == count
    for route, method, status, count in (("/posts/<id>", "GET", "200", 2),
                                          ("/auth/login", "POST", "429", 1)):
        labels = {"url_rule": route, "method": method, "status": status}
        assert samples["flask_http_request_duration_seconds_count",
                       frozenset(labels.items())] == count
        assert samples["flask_http_request_duration_seconds_bucket",
                       frozenset({**labels, "le": "+Inf"}.items())] == count
