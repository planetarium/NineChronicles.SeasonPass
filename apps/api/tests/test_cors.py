"""CORS for the Verse8 web game (browser) — API_CORS_ALLOW_ORIGINS.

The web port of the client runs on *.verse8.games and calls this API straight
from the browser, so it needs Access-Control-Allow-Origin for its exact
origins. Mainnet keeps the env empty: no CORS middleware at all, so its
responses stay exactly as before.
"""
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.middleware.cors import CORSMiddleware

from app.config import Settings
from app.cors import parse_cors_origins, setup_cors

ALLOWED = "https://game.dev.verse8.games"
ALLOWED_2 = "http://localhost:8080"
OTHER = "https://evil.example.com"


class _Body(BaseModel):
    x: int = 0


def _app(raw: str) -> FastAPI:
    app = FastAPI()

    @app.get("/api/season-pass/current")
    def current():
        return {"ok": True}

    @app.post("/api/user/claim")
    def claim(body: _Body):
        return {"x": body.x}

    setup_cors(app, raw)
    return app


@pytest.fixture
def client():
    return TestClient(_app(f"{ALLOWED}, {ALLOWED_2}"))


def _preflight(client, origin, method="POST", headers="content-type"):
    return client.options(
        "/api/user/claim",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_get_from_allowed_origin_gets_acao(client):
    for origin in (ALLOWED, ALLOWED_2):
        r = client.get("/api/season-pass/current", headers={"Origin": origin})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == origin
        # No cookies / auth headers are used, so credentials stay off.
        assert "access-control-allow-credentials" not in r.headers


def test_post_from_allowed_origin_gets_acao(client):
    r = client.post("/api/user/claim", json={"x": 3}, headers={"Origin": ALLOWED})
    assert r.status_code == 200
    assert r.json() == {"x": 3}
    assert r.headers["access-control-allow-origin"] == ALLOWED


def test_preflight_from_allowed_origin(client):
    r = _preflight(client, ALLOWED)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ALLOWED
    methods = {m.strip() for m in r.headers["access-control-allow-methods"].split(",")}
    assert methods == {"GET", "POST", "OPTIONS"}
    assert "content-type" in r.headers["access-control-allow-headers"].lower()
    assert r.headers["access-control-max-age"] == "86400"


def test_preflight_rejects_other_method_and_header(client):
    assert _preflight(client, ALLOWED, method="DELETE").status_code == 400
    assert _preflight(client, ALLOWED, headers="authorization").status_code == 400


def test_other_origin_gets_no_acao(client):
    r = client.get("/api/season-pass/current", headers={"Origin": OTHER})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers

    r = _preflight(client, OTHER)
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_lookalike_origins_get_no_acao(client):
    for origin in (
        "https://game.dev.verse8.games.evil.com",
        "http://game.dev.verse8.games",
        "https://x.game.dev.verse8.games",
        "http://localhost:8081",
    ):
        r = client.get("/api/season-pass/current", headers={"Origin": origin})
        assert "access-control-allow-origin" not in r.headers, origin


def test_request_without_origin_unchanged(client):
    r = client.get("/api/season-pass/current")
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("raw", ["", "   ", ",", " , ,"])
def test_empty_env_adds_no_middleware(raw):
    app = _app(raw)
    assert not any(m.cls is CORSMiddleware for m in app.user_middleware)
    r = TestClient(app).get("/api/season-pass/current", headers={"Origin": ALLOWED})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers
    # Preflight is not answered by CORS either: the route has no OPTIONS handler.
    assert _preflight(TestClient(app), ALLOWED).status_code == 405


def test_wildcard_is_ignored_and_logged(caplog):
    with caplog.at_level(logging.WARNING):
        origins = parse_cors_origins(f"*, {ALLOWED}, https://*.verse8.games")
    assert origins == [ALLOWED]
    assert "*" in caplog.text

    client = TestClient(_app("*"))
    r = client.get("/api/season-pass/current", headers={"Origin": OTHER})
    assert "access-control-allow-origin" not in r.headers


def test_parse_trims_spaces_trailing_slash_and_duplicates():
    assert parse_cors_origins(f" {ALLOWED}/ ,{ALLOWED_2},, {ALLOWED} ") == [
        ALLOWED,
        ALLOWED_2,
    ]


def test_settings_reads_comma_list_from_env(monkeypatch):
    monkeypatch.setenv("API_CORS_ALLOW_ORIGINS", f"{ALLOWED},{ALLOWED_2}")
    assert parse_cors_origins(Settings().cors_allow_origins) == [ALLOWED, ALLOWED_2]

    monkeypatch.delenv("API_CORS_ALLOW_ORIGINS")
    assert Settings().cors_allow_origins == ""


def test_main_app_has_no_cors_when_env_empty():
    # tests/test.env does not set API_CORS_ALLOW_ORIGINS (mainnet default).
    from main import app

    assert not any(m.cls is CORSMiddleware for m in app.user_middleware)
