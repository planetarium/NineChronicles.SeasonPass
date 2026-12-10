"""Avatar address derivation (Lib9c CreateAvatar.DeriveFormat "avatar-state-{i}",
AddressExtension.Derive = HMAC-SHA1 over the agent's 20 bytes, slots 0..2).

Unauthenticated APIs that take an agent/avatar pair (/status, /status/all, /claim
without force, /claim-prev) log a pair that is not derived ([AVATAR_NOT_DERIVED]) and
refuse it with 400 before any DB or node call. API_AVATAR_DERIVATION_ENFORCE=false
turns the refusal off (log only), in case a real avatar is not derived.
"""
import logging
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from shared.enums import PassType, PlanetID
from shared.models.season_pass import Level, SeasonPass
from shared.models.user import Claim, UserSeasonPass
from sqlalchemy import func, select

from app.config import config
from app.utils import derived_avatar_addresses, is_derived_avatar
from tests.conftest import TEST_JWT_SECRET

# Pairs fixed in other public repos, not computed here:
# NineChronicles.Headless tests (ShopItemTypeTest sellerAgent/sellerAvatar), slot 0
HEADLESS_AGENT = "0xfc2a412ea59122B114B672a5518Bc113955Dd2FE"
HEADLESS_AVATAR = "0x983c3Fbfe8243a0e36D55C6C1aE26A7c8Bb6CBd4"
# @planetarium/lib9c docs (actions.md sender/avatarAddress), slot 1
DOCS_AGENT = "0x2cBaDf26574756119cF705289C33710F27443767"
DOCS_AVATAR = "0xDE3873DB166647Cc3538ef64EAA8A0cCFD51B9fE"

FAKE_AVATAR = "0x" + "9" * 40
ODIN = "0x000000000000"


@pytest.mark.parametrize(
    "agent,avatar",
    [(HEADLESS_AGENT, HEADLESS_AVATAR), (DOCS_AGENT, DOCS_AVATAR)],
)
def test_real_pairs_pass(agent, avatar):
    assert is_derived_avatar(agent, avatar)


def test_case_and_prefix_do_not_matter():
    assert is_derived_avatar(HEADLESS_AGENT.lower(), HEADLESS_AVATAR.upper())
    assert is_derived_avatar(HEADLESS_AGENT.upper()[2:], HEADLESS_AVATAR.lower()[2:])


def test_three_slots():
    avatars = derived_avatar_addresses(DOCS_AGENT)
    assert len(avatars) == 3
    assert avatars[1] == DOCS_AVATAR.lower()
    assert all(is_derived_avatar(DOCS_AGENT, a) for a in avatars)


def test_fake_avatar_fails():
    assert not is_derived_avatar(HEADLESS_AGENT, FAKE_AVATAR)
    assert not is_derived_avatar(FAKE_AVATAR, FAKE_AVATAR)


def test_other_agents_avatar_fails():
    assert not is_derived_avatar(HEADLESS_AGENT, DOCS_AVATAR)
    assert not is_derived_avatar(DOCS_AGENT, HEADLESS_AVATAR)
    # reversed pair
    assert not is_derived_avatar(HEADLESS_AVATAR, HEADLESS_AGENT)


@pytest.mark.parametrize("bad", ['0x1"', "", "0x" + "a" * 39, None])
def test_malformed_is_not_derived(bad):
    assert not is_derived_avatar(bad, HEADLESS_AVATAR)
    assert not is_derived_avatar(HEADLESS_AGENT, bad)


# --- APIs: a pair that is not derived is logged, never refused ---------------------
# Avatars made by the early create_avatar (Lib9c CreateAvatar0) took any address from
# the client, so a real avatar may not be derived from its agent. Junk rows from
# made-up pairs are kept out by not storing a WorldClearPass row with no progress.

REWARD = [{"ticker": "CRYSTAL", "amount": 1, "decimal_places": 0}]


@pytest.fixture
def log_only(monkeypatch):
    monkeypatch.setattr(config, "avatar_derivation_enforce", False)


@pytest.fixture
def no_worker(monkeypatch):
    monkeypatch.setattr("app.api.user.send_to_worker", lambda *a, **kw: "task")


def _count(test_session, model):
    test_session.expire_all()
    return test_session.scalar(select(func.count()).select_from(model))


def _season(test_session, pass_type, *, ended=False, reward_list=()):
    now = datetime.now(tz=timezone.utc)
    if ended:
        start, end = now - timedelta(days=10), now - timedelta(days=1)
    else:
        start, end = now - timedelta(days=1), now + timedelta(days=1)
    season = SeasonPass(
        pass_type=pass_type,
        season_index=1,
        start_timestamp=start,
        end_timestamp=end,
        instant_exp=0,
        reward_list=list(reward_list),
    )
    test_session.add(season)
    for lv, exp in (
        ((1, 0), (2, 100), (3, 200))
        if pass_type == PassType.COURAGE_PASS
        else ((1, 10), (2, 20), (3, 30))
    ):
        test_session.add(Level(pass_type=pass_type, level=lv, exp=exp))
    test_session.commit()
    return season


def _not_derived_logged(caplog, path):
    return any(
        r.levelno == logging.WARNING
        and "[AVATAR_NOT_DERIVED]" in r.getMessage()
        and f"path={path} " in r.getMessage()
        for r in caplog.records
    )


def test_log_only_status_not_derived_with_progress_stores_row(
    client, test_session, monkeypatch, caplog, log_only
):
    season = _season(test_session, PassType.WORLD_CLEAR_PASS)
    monkeypatch.setattr("app.api.user._fetch_cleared_stage", lambda *a: 25)

    with caplog.at_level(logging.WARNING):
        resp = client.get(
            "/api/user/status",
            params={
                "planet_id": ODIN,
                "agent_addr": HEADLESS_AGENT,
                "avatar_addr": DOCS_AVATAR,
                "pass_type": PassType.WORLD_CLEAR_PASS.value,
                "season_index": 1,
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["avatar_addr"], body["exp"], body["level"]) == (
        DOCS_AVATAR.lower(),
        25,
        2,
    )
    test_session.expire_all()
    row = test_session.scalar(select(UserSeasonPass))
    assert (row.season_pass_id, row.agent_addr, row.avatar_addr, row.exp) == (
        season.id,
        HEADLESS_AGENT.lower(),
        DOCS_AVATAR.lower(),
        25,
    )
    assert _not_derived_logged(caplog, "status")


def test_log_only_status_all_not_derived_without_progress_stores_nothing(
    client, test_session, monkeypatch, caplog, log_only
):
    _season(test_session, PassType.WORLD_CLEAR_PASS)
    monkeypatch.setattr("app.api.user._fetch_cleared_stage", lambda *a: 0)

    with caplog.at_level(logging.WARNING):
        resp = client.get(
            "/api/user/status/all",
            params={
                "planet_id": ODIN,
                "agent_addr": HEADLESS_AGENT,
                "avatar_addr": FAKE_AVATAR,
            },
        )

    assert resp.status_code == 200, resp.text
    assert [(x["exp"], x["level"]) for x in resp.json()] == [(0, 0)]
    assert _count(test_session, UserSeasonPass) == 0
    assert _not_derived_logged(caplog, "status/all")


def test_status_derived_pair_is_not_logged(client, test_session, monkeypatch, caplog):
    _season(test_session, PassType.COURAGE_PASS)
    with caplog.at_level(logging.WARNING):
        resp = client.get(
            "/api/user/status",
            params={
                "planet_id": ODIN,
                "agent_addr": HEADLESS_AGENT.lower(),
                "avatar_addr": HEADLESS_AVATAR.upper().replace("0X", "0x"),
                "pass_type": PassType.COURAGE_PASS.value,
                "season_index": 1,
            },
        )
    assert resp.status_code == 200, resp.text
    assert not any("[AVATAR_NOT_DERIVED]" in r.getMessage() for r in caplog.records)


def _seed_claimable(test_session, prev):
    """A Courage row of the not-derived pair with one reward to claim."""
    season = _season(
        test_session,
        PassType.COURAGE_PASS,
        ended=prev,
        reward_list=[{"level": 1, "normal": REWARD, "premium": []}],
    )
    test_session.add(
        UserSeasonPass(
            planet_id=PlanetID.ODIN,
            agent_addr=HEADLESS_AGENT.lower(),
            avatar_addr=DOCS_AVATAR.lower(),
            season_pass_id=season.id,
            level=1,
            exp=0,
            is_premium=prev,  # /claim-prev is for premium users
        )
    )
    test_session.commit()


def _claim_body(prev, **kw):
    body = {
        "planet_id": ODIN,
        "agent_addr": HEADLESS_AGENT,
        "avatar_addr": DOCS_AVATAR,
        "pass_type": PassType.COURAGE_PASS.value,
        "season_index": 1,
        "prev": prev,
    }
    body.update(kw)
    return body


@pytest.mark.parametrize("path", ["/api/user/claim", "/api/user/claim-prev"])
def test_log_only_claim_not_derived_pair_is_not_blocked(
    client, test_session, no_worker, caplog, path, log_only
):
    prev = path.endswith("prev")
    _seed_claimable(test_session, prev)

    with caplog.at_level(logging.WARNING):
        resp = client.post(path, json=_claim_body(prev))

    assert resp.status_code == 200, resp.text
    assert [(r["ticker"], r["amount"]) for r in resp.json()["reward_list"]] == [
        ("CRYSTAL", 1)
    ]
    assert _count(test_session, Claim) == 1
    assert _not_derived_logged(caplog, path.removeprefix("/api/user/"))


# --- enforced (default) ---------------------------------------------------------------


def _forbid_node_and_worker(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("must not be called for a pair that is not derived")

    monkeypatch.setattr("app.api.user._fetch_cleared_stage", boom)
    monkeypatch.setattr("app.api.user.send_to_worker", boom)


def test_enforce_is_default():
    assert config.avatar_derivation_enforce is True


@pytest.mark.parametrize("avatar", [FAKE_AVATAR, DOCS_AVATAR])
@pytest.mark.parametrize(
    "path,extra",
    [
        (
            "/api/user/status",
            {"pass_type": PassType.WORLD_CLEAR_PASS.value, "season_index": 1},
        ),
        ("/api/user/status/all", {}),
    ],
)
def test_enforced_status_refuses_not_derived(
    client, test_session, monkeypatch, caplog, path, extra, avatar
):
    _season(test_session, PassType.WORLD_CLEAR_PASS)
    _forbid_node_and_worker(monkeypatch)

    with caplog.at_level(logging.WARNING):
        resp = client.get(
            path,
            params={
                "planet_id": ODIN,
                "agent_addr": HEADLESS_AGENT,
                "avatar_addr": avatar,
                **extra,
            },
        )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"][0]["loc"] == ["query", "avatar_addr"]
    assert _count(test_session, UserSeasonPass) == 0
    assert _not_derived_logged(caplog, path.removeprefix("/api/user/"))


@pytest.mark.parametrize("path", ["/api/user/claim", "/api/user/claim-prev"])
def test_enforced_claim_refuses_not_derived(
    client, test_session, monkeypatch, caplog, path
):
    prev = path.endswith("prev")
    _seed_claimable(test_session, prev)
    _forbid_node_and_worker(monkeypatch)

    with caplog.at_level(logging.WARNING):
        resp = client.post(path, json=_claim_body(prev))

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "avatar_addr"]
    assert _count(test_session, Claim) == 0
    row = test_session.scalar(select(UserSeasonPass))
    assert (row.level, row.last_normal_claim) == (1, 0)  # untouched
    assert _not_derived_logged(caplog, path.removeprefix("/api/user/"))


def test_enforced_force_claim_by_operator_is_not_refused(
    client, test_session, no_worker
):
    """force (operator token) may name any pair: only logged."""
    _seed_claimable(test_session, prev=False)
    now = datetime.now(tz=timezone.utc)
    token = jwt.encode(
        {"iat": now, "exp": now + timedelta(minutes=10), "aud": "SeasonPass"},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    resp = client.post(
        "/api/user/claim",
        json=_claim_body(False, force=True),
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 200, resp.text
    assert _count(test_session, Claim) == 1
