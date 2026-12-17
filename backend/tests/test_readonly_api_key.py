"""End-to-end check of READONLY_API_KEY (see auth.py's is_readonly_key_valid
and options-app.service): a GET-only bearer token that can read
account/position/order state without a real login, but can never place or
cancel an order or change the broker mode.
"""
from app.config import get_settings


def test_get_endpoints_accept_the_readonly_key_without_any_login(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("READONLY_API_KEY", "test-read-key-12345")
    get_settings.cache_clear()
    try:
        with TestClient(app) as anon:  # never logged in -- no session cookie at all
            headers = {"Authorization": "Bearer test-read-key-12345"}
            assert anon.get("/api/broker/status", headers=headers).status_code == 200
            assert anon.get("/api/account", headers=headers).status_code == 200
            assert anon.get("/api/positions", headers=headers).status_code == 200
            assert anon.get("/api/orders", headers=headers).status_code == 200
    finally:
        get_settings.cache_clear()


def test_post_endpoints_reject_the_same_key(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("READONLY_API_KEY", "test-read-key-12345")
    get_settings.cache_clear()
    try:
        with TestClient(app) as anon:
            headers = {"Authorization": "Bearer test-read-key-12345"}
            assert anon.post("/api/broker/mode", json={"mode": "paper"}, headers=headers).status_code == 401
            assert anon.post("/api/orders", json={}, headers=headers).status_code == 401
            assert anon.post("/api/orders/1/cancel", headers=headers).status_code == 401
    finally:
        get_settings.cache_clear()


def test_wrong_or_missing_key_is_still_401(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("READONLY_API_KEY", "test-read-key-12345")
    get_settings.cache_clear()
    try:
        with TestClient(app) as anon:
            assert anon.get("/api/positions").status_code == 401
            assert anon.get("/api/positions", headers={"Authorization": "Bearer nope"}).status_code == 401
    finally:
        get_settings.cache_clear()


def test_readonly_key_is_a_no_op_when_unset(fresh_db):
    from fastapi.testclient import TestClient

    from app.main import app

    assert get_settings().readonly_api_key == ""
    with TestClient(app) as anon:
        resp = anon.get("/api/positions", headers={"Authorization": "Bearer anything"})
        assert resp.status_code == 401
