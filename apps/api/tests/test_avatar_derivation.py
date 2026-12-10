"""Unauthenticated APIs that take an agent/avatar pair refuse a pair whose avatar is
not derived from the agent (Lib9c CreateAvatar.DeriveFormat "avatar-state-{i}",
AddressExtension.Derive = HMAC-SHA1 over the agent's 20 bytes, slots 0..2).

The check needs no node or DB, so a made-up pair is refused before either is touched.
"""
from datetime import datetime, timedelta, timezone

import pytest
from shared.enums import PassType
from shared.models.season_pass import SeasonPass
from shared.models.user import Claim, UserSeasonPass
from sqlalchemy import func, select

from app.utils import derived_avatar_addresses, is_derived_avatar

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


# --- APIs ---------------------------------------------------------------------------


def _forbid_node(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("node must not be called for a made-up pair")

    monkeypatch.setattr("app.api.user._fetch_cleared_stage", boom)


def _count(test_session, model):
    test_session.expire_all()
    return test_session.scalar(select(func.count()).select_from(model))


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
def test_status_refuses_pair_not_derived(
    client, test_session, monkeypatch, path, extra, avatar
):
    _forbid_node(monkeypatch)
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


@pytest.mark.parametrize("path", ["/api/user/claim", "/api/user/claim-prev"])
def test_claim_refuses_pair_not_derived(client, test_session, monkeypatch, path):
    _forbid_node(monkeypatch)
    resp = client.post(
        path,
        json={
            "planet_id": ODIN,
            "agent_addr": HEADLESS_AGENT,
            "avatar_addr": DOCS_AVATAR,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
            "prev": path.endswith("prev"),
        },
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "avatar_addr"]
    assert _count(test_session, Claim) == 0


def test_status_accepts_derived_pair(client, test_session, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    test_session.add(
        SeasonPass(
            pass_type=PassType.COURAGE_PASS,
            season_index=1,
            start_timestamp=now - timedelta(days=1),
            end_timestamp=now + timedelta(days=1),
            instant_exp=0,
            reward_list=[],
        )
    )
    test_session.commit()
    _forbid_node(monkeypatch)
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
    assert resp.json()["avatar_addr"] == HEADLESS_AVATAR.lower()
