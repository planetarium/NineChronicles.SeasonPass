from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.enums import PlanetID


class Settings(BaseSettings):
    pg_dsn: str = "postgresql://local_test:password@127.0.0.1:5432/season_pass"
    celery_broker_url: str = "pyamqp://local_test:password@127.0.0.1:5672/"
    celery_result_backend: str = "redis://127.0.0.1:6379/0"
    jwt_secret: str = "default_secret_key"
    headless_jwt_secret: Optional[str] = None
    db_echo: bool = False
    stage: str = "development"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    timeout_keep_alive: int = 5
    # Max concurrent sync route handlers (anyio threadpool). Must stay <= the
    # SQLAlchemy pool in dependencies.py (pool_size 10 + max_overflow 20 = 30)
    # so a burst of sync requests cannot exhaust the DB pool and 500.
    thread_limit: int = 25
    gql_timeout: float = 5.0
    gql_url_map: dict[str, str] = {
        "0x000000000000": "https://odin-rpc.nine-chronicles.com/graphql",
        "0x000000000001": "https://heimdall-rpc.nine-chronicles.com/graphql",
        "0x000000000003": "https://thor-rpc.nine-chronicles.com/graphql",
    }
    enabled_planets: list[str] = [
        "0x000000000000",
        "0x000000000001",
        "0x000000000003",
    ]
    # /block-status asks these nodes for the tip too (in addition to gql_url_map,
    # which the trackers use) and takes the highest answer. A single node
    # restarting (e.g. the odin validator crashing on NetMQ) must not read as
    # "tracker lagging".
    tip_fallback_url_map: dict[str, list[str]] = {
        "0x000000000000": [
            "https://odin-rpc-1.nine-chronicles.com/graphql",
            "https://odin-gql.nine-chronicles.com/graphql",
        ],
        "0x000000000001": [
            "https://heimdall-rpc-1.nine-chronicles.com/graphql",
            "https://heimdall-gql.nine-chronicles.com/graphql",
        ],
    }
    tip_timeout: float = 2.0
    block_lag_threshold: int = (
        150  # blocks the tracker may trail the tip by (unchanged)
    )

    # Secret for operator APIs (/api/admin/*, /api/tmp/*, /api/user/claim with force).
    # Unset (default): jwt_secret, the one shared with IAP, as before. Once set, IAP's
    # secret can no longer reach these APIs after admin_accept_legacy_jwt_secret=false.
    admin_jwt_secret: Optional[str] = None
    # Migration: keep accepting jwt_secret on operator APIs until the backoffice signs
    # with admin_jwt_secret. Ignored while admin_jwt_secret is unset.
    admin_accept_legacy_jwt_secret: bool = True
    # /api/user/upgrade reward_list caps, ticker -> max total amount per request (Thor
    # rewards arrive doubled from IAP, so the cap must cover that). Empty (default): any
    # ticker passes, only the format is checked. When set, unknown tickers are refused too.
    upgrade_reward_limits: dict[str, int] = {}
    # false: a reward_list over the caps is only logged (to tune the caps before enforcing).
    upgrade_reward_limits_enforce: bool = True
    # /claim, /claim-prev: refuse when the stored row's agent differs from the request's.
    # Off by default: /status creates WorldClearPass rows with the agent the caller sends,
    # so a row made first with a wrong agent would lock the real owner out of claiming.
    claim_require_agent_match: bool = False
    # /status, /status/all, /claim (not force), /claim-prev: refuse (400) an avatar that
    # is not derived from the agent (Lib9c "avatar-state-{i}"), before any DB or node
    # call. false: only log [AVATAR_NOT_DERIVED] (the way back if a real avatar turns
    # out not to be derived, e.g. one made by the early create_avatar).
    avatar_derivation_enforce: bool = True
    # /docs, /redoc, /openapi.json. Unset: off on mainnet, on elsewhere.
    docs_enabled: Optional[bool] = None
    # Browser origins allowed to call this API (CORS), comma-separated exact origins,
    # e.g. the Verse8 web game "https://<verse>.verse8.games,https://<verse>.dev.verse8.games".
    # Empty (default, mainnet): no CORS middleware at all. "*" is ignored (app/cors.py).
    cors_allow_origins: str = ""

    @property
    def converted_gql_url_map(self) -> dict[PlanetID, str]:
        return {PlanetID(k.encode()): v for k, v in self.gql_url_map.items()}

    model_config = SettingsConfigDict(
        env_file=(".env"), env_prefix="API_", validate_default=True
    )


config = Settings()
