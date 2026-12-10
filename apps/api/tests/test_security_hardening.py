"""Hardening after the 2026-12-07 probing (fake addresses, SQL/GraphQL injection strings,
forged JWTs on /upgrade and /admin, force claims).

- Addresses must be 0x + 40 hex (the probe left rows like `0x1"` and `' or '1'='1`).
- /claim `force` is for operators (admin token) only.
- Admin APIs can use their own secret (API_ADMIN_JWT_SECRET); the IAP secret keeps working
  there until API_ADMIN_ACCEPT_LEGACY_JWT_SECRET=false.
- /upgrade reward_list is checked (format always, per-ticker caps when configured).
- /api/tmp needs the admin token.
- Unexpected 500s no longer return the exception text; our own errors keep theirs (IAP
  reads InvalidUpgradeRequestError text to tell "rejected before grant").
- /docs and /openapi.json are off on mainnet.
"""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from shared.enums import PassType, PlanetID
from shared.models.season_pass import Level, SeasonPass
from shared.models.user import Claim, UserSeasonPass
from sqlalchemy import func, select

import main
from app.api import user as user_api
from app.config import config
from app.exceptions import InvalidUpgradeRequestError
from tests.conftest import TEST_JWT_SECRET

ODIN = "0x000000000000"
AGENT = "0x" + "a1" * 20
# avatar slot 0 of AGENT (Lib9c AddressExtension.Derive): status/claim refuse made-up pairs
AVATAR = "0x767a028de175fa160a7f964324d4d31443e09a19"
OTHER_AGENT = "0x" + "c3" * 20
ADMIN_SECRET = "test_admin_secret"
REWARD = [{"ticker": "CRYSTAL", "amount": 1, "decimal_places": 0}]

BAD_ADDRESSES = [
    '0x1"',
    "0x1;--",
    "' or '1'='1",
    "0x" + "a" * 39,
    "0x" + "a" * 41,
    "0x" + "g" * 40,
    "0x" + "a" * 38 + '")',
    # `$` in a regex also matches before a final newline
    "0x" + "a" * 40 + "\n",
    "0x" + "a" * 40 + "\r\n",
    " 0x" + "a" * 40,
]


def token(secret=TEST_JWT_SECRET, **claims):
    now = datetime.now(tz=timezone.utc)
    payload = {"iat": now, "exp": now + timedelta(minutes=10), "aud": "SeasonPass"}
    payload.update(claims)
    return jwt.encode(payload, secret, algorithm="HS256")


def bearer(secret=TEST_JWT_SECRET):
    return {"Authorization": f"Bearer {token(secret)}"}


def seed_courage(test_session, *, usp=True, usp_agent=AGENT, level=1):
    now = datetime.now(tz=timezone.utc)
    test_session.add(
        SeasonPass(
            id=1,
            pass_type=PassType.COURAGE_PASS,
            season_index=1,
            start_timestamp=now - timedelta(days=1),
            end_timestamp=now + timedelta(days=1),
            instant_exp=0,
            reward_list=[{"level": 1, "normal": REWARD, "premium": []}],
        )
    )
    for lv, exp in ((1, 0), (2, 100), (3, 200)):
        test_session.add(Level(pass_type=PassType.COURAGE_PASS, level=lv, exp=exp))
    if usp:
        test_session.add(
            UserSeasonPass(
                planet_id=PlanetID.ODIN,
                agent_addr=usp_agent,
                avatar_addr=AVATAR,
                season_pass_id=1,
                level=level,
                exp=0,
            )
        )
    test_session.commit()


def count(test_session, model):
    test_session.expire_all()
    return test_session.scalar(select(func.count()).select_from(model))


@pytest.fixture
def no_worker(monkeypatch):
    monkeypatch.setattr(user_api, "send_to_worker", lambda *a, **kw: "task")


@pytest.fixture
def soft_client(client):
    """`client` with handled exceptions (404/503 via main.handle_exceptions) returned as
    responses instead of re-raised."""
    with TestClient(main.app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def admin_secret(monkeypatch):
    monkeypatch.setattr(config, "admin_jwt_secret", ADMIN_SECRET)


# --- address format -------------------------------------------------------------------


@pytest.mark.parametrize("bad", BAD_ADDRESSES)
@pytest.mark.parametrize("field", ["agent_addr", "avatar_addr"])
def test_status_all_rejects_bad_address_without_writing(
    client, test_session, monkeypatch, bad, field
):
    seed_courage(test_session, usp=False)
    called = []
    monkeypatch.setattr(
        user_api, "_fetch_cleared_stage", lambda *a: called.append(a) or 0
    )
    params = {"planet_id": ODIN, "agent_addr": AGENT, "avatar_addr": AVATAR}
    params[field] = bad

    resp = client.get("/api/user/status/all", params=params)

    assert resp.status_code == 422
    assert count(test_session, UserSeasonPass) == 0
    assert called == []


@pytest.mark.parametrize("bad", BAD_ADDRESSES)
def test_status_rejects_bad_address(client, test_session, bad):
    seed_courage(test_session, usp=False)
    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": bad,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
        },
    )
    assert resp.status_code == 422
    assert count(test_session, UserSeasonPass) == 0


def test_status_accepts_checksum_case_and_missing_prefix(client, test_session):
    seed_courage(test_session)
    mixed = "0x" + AVATAR[2:].upper()
    for avatar in (mixed, AVATAR[2:]):
        resp = client.get(
            "/api/user/status",
            params={
                "planet_id": ODIN,
                "agent_addr": AGENT.upper().replace("0X", "0x"),
                "avatar_addr": avatar,
                "pass_type": PassType.COURAGE_PASS.value,
                "season_index": 1,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["avatar_addr"] == AVATAR


@pytest.mark.parametrize("bad", BAD_ADDRESSES)
@pytest.mark.parametrize("path", ["/api/user/claim", "/api/user/claim-prev"])
def test_claim_rejects_bad_address(client, test_session, no_worker, bad, path):
    seed_courage(test_session)
    resp = client.post(
        path,
        json={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": bad,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
            "prev": path.endswith("prev"),
        },
    )
    assert resp.status_code == 422
    assert count(test_session, Claim) == 0


@pytest.mark.parametrize("bad", BAD_ADDRESSES)
def test_upgrade_rejects_bad_address(client, test_session, no_worker, bad):
    seed_courage(test_session, usp=False)
    resp = client.post(
        "/api/user/upgrade",
        json=upgrade_body(avatar_addr=bad),
        headers=bearer(),
    )
    assert resp.status_code == 422
    assert count(test_session, UserSeasonPass) == 0
    assert count(test_session, Claim) == 0


# --- /claim force ---------------------------------------------------------------------


def claim_body(**kw):
    body = {
        "planet_id": ODIN,
        "agent_addr": AGENT,
        "avatar_addr": AVATAR,
        "pass_type": PassType.COURAGE_PASS.value,
        "season_index": 1,
    }
    body.update(kw)
    return body


def test_claim_force_without_token_is_refused(client, test_session, no_worker):
    seed_courage(test_session)
    resp = client.post("/api/user/claim", json=claim_body(force=True))
    assert resp.status_code == 403
    assert count(test_session, Claim) == 0


def test_claim_force_with_forged_token_is_refused(client, test_session, no_worker):
    seed_courage(test_session)
    resp = client.post(
        "/api/user/claim",
        json=claim_body(force=True),
        headers=bearer("guessed-secret"),
    )
    assert resp.status_code == 403
    assert count(test_session, Claim) == 0


def test_claim_force_with_iap_token_refused_once_admin_secret_split(
    client, test_session, no_worker, admin_secret, monkeypatch
):
    monkeypatch.setattr(config, "admin_accept_legacy_jwt_secret", False)
    seed_courage(test_session)
    resp = client.post("/api/user/claim", json=claim_body(force=True), headers=bearer())
    assert resp.status_code == 403


def test_claim_force_with_admin_token_works(
    client, test_session, no_worker, admin_secret
):
    seed_courage(test_session)
    resp = client.post(
        "/api/user/claim",
        json=claim_body(force=True),
        headers=bearer(ADMIN_SECRET),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reward_list"][0]["ticker"] == "CRYSTAL"


def test_claim_without_force_needs_no_token(client, test_session, no_worker):
    seed_courage(test_session)
    resp = client.post("/api/user/claim", json=claim_body())
    assert resp.status_code == 200, resp.text
    assert count(test_session, Claim) == 1


def test_claim_unknown_season_is_404_not_500(soft_client, test_session, no_worker):
    """Not current / missing season used to hit `None.pass_type` (500, exception text)."""
    seed_courage(test_session)
    resp = soft_client.post("/api/user/claim", json=claim_body(season_index=2))
    assert resp.status_code == 404
    assert "NoneType" not in resp.text


# --- agent / avatar match ---------------------------------------------------------------


def test_claim_agent_mismatch_allowed_by_default(client, test_session, no_worker):
    seed_courage(test_session, usp_agent=OTHER_AGENT)
    resp = client.post("/api/user/claim", json=claim_body())
    assert resp.status_code == 200


def test_claim_agent_mismatch_refused_when_enabled(
    soft_client, test_session, no_worker, monkeypatch
):
    monkeypatch.setattr(config, "claim_require_agent_match", True)
    seed_courage(test_session, usp_agent=OTHER_AGENT)
    resp = soft_client.post("/api/user/claim", json=claim_body())
    assert resp.status_code == 404
    assert count(test_session, Claim) == 0


def test_claim_agent_match_passes_when_enabled(
    client, test_session, no_worker, monkeypatch
):
    monkeypatch.setattr(config, "claim_require_agent_match", True)
    seed_courage(test_session)
    resp = client.post("/api/user/claim", json=claim_body())
    assert resp.status_code == 200


# --- admin secret split -----------------------------------------------------------------


def test_admin_accepts_iap_secret_by_default(client, test_db):
    resp = client.get("/api/admin/seasons", headers=bearer())
    assert resp.status_code == 200


def test_admin_accepts_both_secrets_during_migration(client, test_db, admin_secret):
    assert client.get("/api/admin/seasons", headers=bearer()).status_code == 200
    assert (
        client.get("/api/admin/seasons", headers=bearer(ADMIN_SECRET)).status_code
        == 200
    )


def test_admin_refuses_iap_secret_after_migration(
    client, test_db, admin_secret, monkeypatch
):
    monkeypatch.setattr(config, "admin_accept_legacy_jwt_secret", False)
    assert client.get("/api/admin/seasons", headers=bearer()).status_code == 401
    assert (
        client.get("/api/admin/seasons", headers=bearer(ADMIN_SECRET)).status_code
        == 200
    )


def test_admin_burn_refuses_iap_secret_after_migration(
    client, test_db, admin_secret, monkeypatch
):
    monkeypatch.setattr(config, "admin_accept_legacy_jwt_secret", False)
    resp = client.post(
        "/api/admin/burn-asset",
        json={"ticker": "NCG", "amount": "1"},
        headers=bearer(),
    )
    assert resp.status_code == 401


def test_upgrade_does_not_accept_admin_secret(client, test_session, admin_secret):
    seed_courage(test_session, usp=False)
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(), headers=bearer(ADMIN_SECRET)
    )
    assert resp.status_code == 401


def test_default_secret_refused_on_mainnet(client, test_db, monkeypatch):
    monkeypatch.setattr(config, "stage", "mainnet")
    monkeypatch.setattr(config, "jwt_secret", "default_secret_key")
    resp = client.get("/api/admin/seasons", headers=bearer("default_secret_key"))
    assert resp.status_code == 401


# --- /upgrade reward_list -----------------------------------------------------------------


def upgrade_body(**kw):
    body = {
        "planet_id": ODIN,
        "agent_addr": AGENT,
        "avatar_addr": AVATAR,
        "pass_type": PassType.COURAGE_PASS.value,
        "season_index": 1,
        "is_premium": True,
        "is_premium_plus": False,
        "g_sku": "g",
        "a_sku": "a",
        "reward_list": REWARD,
    }
    body.update(kw)
    return body


@pytest.mark.parametrize(
    "reward",
    [
        {"ticker": "CRYSTAL", "amount": 0, "decimal_places": 0},
        {"ticker": "CRYSTAL", "amount": -5, "decimal_places": 0},
        {"ticker": "CRYSTAL", "amount": 1, "decimal_places": 19},
        {"ticker": "CRYSTAL", "amount": 1, "decimal_places": -1},
        {"ticker": 'CRYSTAL"', "amount": 1, "decimal_places": 0},
        {"ticker": "", "amount": 1, "decimal_places": 0},
    ],
)
def test_upgrade_rejects_malformed_reward(client, test_session, no_worker, reward):
    seed_courage(test_session, usp=False)
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=[reward]), headers=bearer()
    )
    assert resp.status_code == 422
    assert count(test_session, Claim) == 0


def test_upgrade_rejects_too_many_rewards(client, test_session, no_worker):
    seed_courage(test_session, usp=False)
    rewards = [
        {"ticker": f"Item_NT_{i}", "amount": 1, "decimal_places": 0} for i in range(51)
    ]
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=rewards), headers=bearer()
    )
    assert resp.status_code == 422


def test_upgrade_without_limits_keeps_iap_rewards(client, test_session, no_worker):
    seed_courage(test_session, usp=False)
    rewards = [
        {"ticker": "Item_NT_500000", "amount": 30, "decimal_places": 0},
        {"ticker": "CRYSTAL", "amount": 3000000, "decimal_places": 18},
    ]
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=rewards), headers=bearer()
    )
    assert resp.status_code == 200, resp.text
    claim = test_session.scalar(select(Claim))
    assert claim.reward_list == rewards


@pytest.mark.parametrize(
    "rewards",
    [
        # ticker not in the table
        [{"ticker": "Item_NT_999999", "amount": 1, "decimal_places": 0}],
        # over the cap
        [{"ticker": "Item_NT_500000", "amount": 61, "decimal_places": 0}],
        # over the cap in total
        [
            {"ticker": "Item_NT_500000", "amount": 40, "decimal_places": 0},
            {"ticker": "Item_NT_500000", "amount": 40, "decimal_places": 0},
        ],
    ],
)
def test_upgrade_reward_over_limits_refused_before_grant(
    client, test_session, no_worker, monkeypatch, rewards
):
    monkeypatch.setattr(
        config, "upgrade_reward_limits", {"Item_NT_500000": 60, "CRYSTAL": 3000000}
    )
    seed_courage(test_session, usp=False)
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=rewards), headers=bearer()
    )
    # 4xx: IAP treats it as "rejected before grant" (season_pass_rejected_before_grant)
    assert resp.status_code == 400
    assert count(test_session, Claim) == 0
    test_session.expire_all()
    assert not test_session.scalar(
        select(func.count())
        .select_from(UserSeasonPass)
        .where(UserSeasonPass.is_premium.is_(True))
    )


def test_upgrade_reward_within_limits(client, test_session, no_worker, monkeypatch):
    monkeypatch.setattr(
        config, "upgrade_reward_limits", {"Item_NT_500000": 60, "CRYSTAL": 3000000}
    )
    seed_courage(test_session, usp=False)
    rewards = [
        {"ticker": "Item_NT_500000", "amount": 60, "decimal_places": 0},
        {"ticker": "CRYSTAL", "amount": 3000000, "decimal_places": 18},
    ]
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=rewards), headers=bearer()
    )
    assert resp.status_code == 200, resp.text


def test_upgrade_reward_limits_warn_only(client, test_session, no_worker, monkeypatch):
    monkeypatch.setattr(config, "upgrade_reward_limits", {"CRYSTAL": 1})
    monkeypatch.setattr(config, "upgrade_reward_limits_enforce", False)
    seed_courage(test_session, usp=False)
    rewards = [{"ticker": "Item_NT_999999", "amount": 5, "decimal_places": 0}]
    resp = client.post(
        "/api/user/upgrade", json=upgrade_body(reward_list=rewards), headers=bearer()
    )
    assert resp.status_code == 200, resp.text
    assert count(test_session, Claim) == 1


# --- /api/tmp -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/tmp/register",
        "/api/tmp/premium",
        "/api/tmp/add-exp",
        "/api/tmp/reset",
        "/api/tmp/change-pass-time",
    ],
)
def test_tmp_requires_admin_token(client, test_db, path):
    assert client.post(path, json={}).status_code == 403
    assert (
        client.post(path, json={}, headers=bearer("guessed-secret")).status_code == 401
    )


def test_tmp_works_with_admin_token(client, test_session, admin_secret):
    seed_courage(test_session, usp=False)
    resp = client.post(
        "/api/tmp/register",
        json={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
        },
        headers=bearer(ADMIN_SECRET),
    )
    assert resp.status_code == 200, resp.text


# --- error bodies -------------------------------------------------------------------------


def test_unexpected_500_hides_exception_text(test_session, monkeypatch):
    def boom(*a, **kw):
        raise AttributeError("'NoneType' object has no attribute 'secret_internal'")

    monkeypatch.setattr(user_api, "get_pass", boom)
    with TestClient(main.app, raise_server_exceptions=False) as c:
        resp = c.post("/api/user/claim", json=claim_body())
    assert resp.status_code == 500
    assert "secret_internal" not in resp.text
    assert "NoneType" not in resp.text


def test_unexpected_500_logs_traceback(test_session, monkeypatch, caplog):
    """The sync handler runs in the threadpool, where sys.exc_info() is empty: the log
    must carry the exception itself, not `NoneType: None`."""

    def boom(*a, **kw):
        raise AttributeError("boom-for-log")

    monkeypatch.setattr(user_api, "get_pass", boom)
    with caplog.at_level("ERROR"):
        with TestClient(main.app, raise_server_exceptions=False) as c:
            c.post("/api/user/claim", json=claim_body())
    records = [
        r for r in caplog.records if "Unhandled AttributeError" in r.getMessage()
    ]
    assert records
    assert records[0].exc_info and records[0].exc_info[0] is AttributeError


def test_upgrade_rejection_text_kept_for_iap(test_session, monkeypatch):
    """IAP's SEASON_PASS_REJECTED_BEFORE_GRANT matches these 500 bodies."""

    def dup(*a, **kw):
        raise InvalidUpgradeRequestError(
            "Avatar 0x.. already purchased same or inclusive product. Duplicated purchase."
        )

    monkeypatch.setattr(user_api, "get_pass", dup)
    with TestClient(main.app, raise_server_exceptions=False) as c:
        resp = c.post("/api/user/upgrade", json=upgrade_body(), headers=bearer())
    assert resp.status_code == 500
    assert "Duplicated purchase" in resp.text


# --- docs -----------------------------------------------------------------------------------


def test_docs_off_on_mainnet():
    assert main.docs_urls("mainnet", None) == {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }
    assert main.docs_urls("internal", None) == {}
    assert main.docs_urls("mainnet", True) == {}
    assert main.docs_urls("internal", False)["openapi_url"] is None


def test_docs_served_off_mainnet(client):
    # tests run with API_STAGE=test
    assert client.get("/openapi.json").status_code == 200
