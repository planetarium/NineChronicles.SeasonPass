import logging

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware


def parse_cors_origins(raw: str) -> list[str]:
    """Comma-separated exact origins -> list. Wildcards are never allowed.

    "*" (or any entry with "*", e.g. "https://*.verse8.games") is dropped with a
    warning: this API is public-facing and only the listed web game origins may
    read it from a browser. A trailing "/" is stripped because a browser's Origin
    header never has one.
    """
    origins: list[str] = []
    for entry in (raw or "").split(","):
        origin = entry.strip().rstrip("/")
        if not origin:
            continue
        if "*" in origin:
            logging.warning(
                f"[CORS] Ignoring wildcard origin {origin!r} in API_CORS_ALLOW_ORIGINS; "
                "list exact origins instead"
            )
            continue
        if origin not in origins:
            origins.append(origin)
    return origins


def setup_cors(app: FastAPI, raw: str) -> bool:
    """Add CORSMiddleware for the listed origins. Empty list: no middleware at all."""
    origins = parse_cors_origins(raw)
    if not origins:
        return False
    # The web game sends no cookies and no Authorization header, so credentials
    # stay off and only the headers a JSON fetch needs are allowed.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
        allow_credentials=False,
        max_age=86400,
    )
    logging.info(f"[CORS] Allowed origins: {origins}")
    return True
