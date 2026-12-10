"""Regression tests for the WorldClearPass exp/level backfill on the status
endpoints (`/api/user/status`, `/api/user/status/all`).

These guard the behaviour of the on-read backfill after it was reordered so the
`get_level()` SELECT runs *before* `target` is mutated (so SQLAlchemy autoflush
no longer takes the user_season_pass row lock across the rest of the block). The
reorder is behaviour-preserving; these tests pin that behaviour: a zero-exp
WorldClear row is backfilled to the RPC-reported cleared stage, the level is
derived from the level table, the value is persisted, and a non-zero row is left
untouched (and does not hit the RPC).
"""
from datetime import datetime, timedelta, timezone

from shared.enums import PassType, PlanetID
from shared.models.season_pass import Level
from shared.models.user import SeasonPass, UserSeasonPass

ODIN = "0x000000000000"
AGENT = "0xabc0000000000000000000000000000000000001"
# avatar slot 0 of AGENT (Lib9c AddressExtension.Derive): status/claim refuse made-up pairs
AVATAR = "0x2fbcb72f7767b784e613361bfb0491b2da0ccf52"


def _seed_worldclear(test_session, *, exp=0, level=0, season_index=1):
    season = SeasonPass(
        pass_type=PassType.WORLD_CLEAR_PASS,
        season_index=season_index,
        start_timestamp=datetime.now(tz=timezone.utc) - timedelta(days=1),
        end_timestamp=datetime.now(tz=timezone.utc) + timedelta(days=1),
        instant_exp=0,
        reward_list=[],
    )
    test_session.add(season)
    test_session.flush()

    # level thresholds: exp>=10 -> L1, >=20 -> L2, >=30 -> L3
    for lv, threshold in ((1, 10), (2, 20), (3, 30)):
        test_session.add(
            Level(pass_type=PassType.WORLD_CLEAR_PASS, level=lv, exp=threshold)
        )

    usp = UserSeasonPass(
        planet_id=PlanetID.ODIN,
        agent_addr=AGENT,
        avatar_addr=AVATAR,
        season_pass_id=season.id,
        exp=exp,
        level=level,
    )
    test_session.add(usp)
    test_session.commit()
    return season, usp


def _reload_usp(test_session, season_id):
    test_session.expire_all()
    return (
        test_session.query(UserSeasonPass)
        .filter(
            UserSeasonPass.season_pass_id == season_id,
            UserSeasonPass.avatar_addr == AVATAR,
        )
        .one()
    )


def test_status_worldclear_backfills_exp_and_level_when_zero(
    client, test_session, monkeypatch
):
    season, _ = _seed_worldclear(test_session, exp=0, level=0)

    calls = []

    def fake_fetch(planet_id, avatar_addr):
        calls.append((planet_id, avatar_addr))
        return 25  # cleared stage; with the seeded levels this maps to L2

    monkeypatch.setattr("app.api.user._fetch_cleared_stage", fake_fetch)

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["exp"] == 25
    assert body["level"] == 2
    assert len(calls) == 1  # RPC hit exactly once

    persisted = _reload_usp(test_session, season.id)
    assert persisted.exp == 25
    assert persisted.level == 2


def test_status_worldclear_no_backfill_when_exp_nonzero(
    client, test_session, monkeypatch
):
    season, _ = _seed_worldclear(test_session, exp=15, level=1)

    calls = []
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage",
        lambda planet_id, avatar_addr: calls.append(1) or 999,
    )

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["exp"] == 15  # untouched
    assert body["level"] == 1
    assert calls == []  # RPC must NOT be called when exp != 0

    persisted = _reload_usp(test_session, season.id)
    assert persisted.exp == 15
    assert persisted.level == 1


def test_status_worldclear_cleared_stage_zero_stays_zero(
    client, test_session, monkeypatch
):
    season, _ = _seed_worldclear(test_session, exp=0, level=0)

    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage", lambda planet_id, avatar_addr: 0
    )

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["exp"] == 0
    assert body["level"] == 0

    persisted = _reload_usp(test_session, season.id)
    assert persisted.exp == 0
    assert persisted.level == 0


def test_status_all_worldclear_backfills_exp_and_level(
    client, test_session, monkeypatch
):
    season, _ = _seed_worldclear(test_session, exp=0, level=0)

    calls = []

    def fake_fetch(planet_id, avatar_addr):
        calls.append((planet_id, avatar_addr))
        return 30  # maps to L3

    monkeypatch.setattr("app.api.user._fetch_cleared_stage", fake_fetch)

    resp = client.get(
        "/api/user/status/all",
        params={"planet_id": ODIN, "agent_addr": AGENT, "avatar_addr": AVATAR},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    wc = next(
        item for item in body if item["season_pass"]["pass_type"] == "WorldClearPass"
    )
    assert wc["exp"] == 30
    assert wc["level"] == 3
    assert len(calls) == 1

    persisted = _reload_usp(test_session, season.id)
    assert persisted.exp == 30
    assert persisted.level == 3


# --- Status endpoints must not store a WorldClearPass row with no progress ---
# Anyone can call /status and /status/all with any address. A WorldClearPass row is
# stored only when the chain reports a cleared stage; otherwise the endpoint answers
# with an unsaved default (same response shape). The tracker creates the row when
# the avatar clears a stage (apps/tracker verify_season_pass).

# AGENT's avatar slot 1: a real derivation, but no avatar there yet
NEW_AVATAR = "0x86f69d85fcc64e52617915fcc78ec0f410d97a9d"

STATUS_KEYS = {
    "planet_id",
    "agent_addr",
    "avatar_addr",
    "season_pass",
    "level",
    "exp",
    "is_premium",
    "is_premium_plus",
    "last_normal_claim",
    "last_premium_claim",
    "claim_limit_timestamp",
}


def _seed_season(test_session, pass_type, season_index, *, days_from_now=0):
    now = datetime.now(tz=timezone.utc) + timedelta(days=days_from_now)
    season = SeasonPass(
        pass_type=pass_type,
        season_index=season_index,
        start_timestamp=now - timedelta(days=1),
        end_timestamp=now + timedelta(days=1),
        instant_exp=0,
        reward_list=[],
    )
    test_session.add(season)
    return season


def _seed_wc_levels(test_session):
    for lv, threshold in ((1, 10), (2, 20), (3, 30)):
        test_session.add(
            Level(pass_type=PassType.WORLD_CLEAR_PASS, level=lv, exp=threshold)
        )


def _usp_count(test_session, avatar=None):
    test_session.expire_all()
    q = test_session.query(UserSeasonPass)
    if avatar is not None:
        q = q.filter(UserSeasonPass.avatar_addr == avatar)
    return q.count()


def test_status_worldclear_no_progress_does_not_store_row(
    client, test_session, monkeypatch
):
    season = _seed_season(test_session, PassType.WORLD_CLEAR_PASS, 1)
    _seed_wc_levels(test_session)
    test_session.commit()
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage", lambda planet_id, avatar_addr: 0
    )

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": NEW_AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == STATUS_KEYS
    assert body["avatar_addr"] == NEW_AVATAR
    assert body["agent_addr"] == AGENT
    assert body["season_pass"]["pass_type"] == "WorldClearPass"
    assert body["season_pass"]["season_index"] == season.season_index
    assert body["exp"] == 0
    assert body["level"] == 0
    assert body["is_premium"] is False
    assert body["is_premium_plus"] is False
    assert body["last_normal_claim"] == 0
    assert body["last_premium_claim"] == 0
    assert _usp_count(test_session) == 0


def test_status_worldclear_with_progress_stores_row(client, test_session, monkeypatch):
    season = _seed_season(test_session, PassType.WORLD_CLEAR_PASS, 1)
    _seed_wc_levels(test_session)
    test_session.commit()
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage", lambda planet_id, avatar_addr: 25
    )

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == STATUS_KEYS
    assert body["exp"] == 25
    assert body["level"] == 2
    assert body["is_premium"] is False

    persisted = _reload_usp(test_session, season.id)
    assert persisted.exp == 25
    assert persisted.level == 2
    assert persisted.agent_addr == AGENT
    assert persisted.is_premium is False


def _seed_all_current_and_prev(test_session):
    seasons = {}
    for pass_type in PassType:
        seasons[(pass_type, 2)] = _seed_season(test_session, pass_type, 2)
        # previous season, already over
        seasons[(pass_type, 1)] = _seed_season(
            test_session, pass_type, 1, days_from_now=-10
        )
    _seed_wc_levels(test_session)
    test_session.commit()
    return seasons


def test_status_all_no_progress_stores_nothing(client, test_session, monkeypatch):
    _seed_all_current_and_prev(test_session)
    calls = []
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage",
        lambda planet_id, avatar_addr: calls.append(1) or 0,
    )

    resp = client.get(
        "/api/user/status/all",
        params={"planet_id": ODIN, "agent_addr": AGENT, "avatar_addr": NEW_AVATAR},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    # current + prev for each of the three pass types
    assert len(body) == 6
    for item in body:
        assert set(item) == STATUS_KEYS
        assert item["avatar_addr"] == NEW_AVATAR
        assert item["exp"] == 0
        assert item["level"] == 0
    assert len(calls) == 2  # current and prev WorldClearPass
    assert _usp_count(test_session) == 0


def test_status_all_unsaved_defaults_not_flushed_by_worldclear_commit(
    client, test_session, monkeypatch
):
    """The WorldClear backfill commits in the middle of the /status/all loop, after
    the Courage/AdventureBoss defaults were built. Those defaults must not ride
    along with that commit."""
    seasons = _seed_all_current_and_prev(test_session)
    wc = seasons[(PassType.WORLD_CLEAR_PASS, 2)]
    test_session.add(
        UserSeasonPass(
            planet_id=PlanetID.ODIN,
            agent_addr=AGENT,
            avatar_addr=AVATAR,
            season_pass_id=wc.id,
            exp=0,
            level=0,
        )
    )
    test_session.commit()
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage", lambda planet_id, avatar_addr: 25
    )

    resp = client.get(
        "/api/user/status/all",
        params={"planet_id": ODIN, "agent_addr": AGENT, "avatar_addr": AVATAR},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 6
    test_session.expire_all()
    rows = test_session.query(UserSeasonPass).all()
    stored = sorted((r.season_pass.pass_type, r.season_pass.season_index) for r in rows)
    # backfilled current WorldClear row + prev WorldClear row (it has progress)
    assert stored == sorted(
        [(PassType.WORLD_CLEAR_PASS, 2), (PassType.WORLD_CLEAR_PASS, 1)]
    ), stored
    current = next(r for r in rows if r.season_pass_id == wc.id)
    assert current.exp == 25
    assert current.level == 2


def test_upgrade_worldclear_without_progress_still_stores_row(
    client, test_session, monkeypatch
):
    """/upgrade (IAP, token required) stores the unsaved default itself."""
    import jwt

    from tests.conftest import TEST_JWT_SECRET

    season = _seed_season(test_session, PassType.WORLD_CLEAR_PASS, 1)
    _seed_wc_levels(test_session)
    test_session.commit()
    monkeypatch.setattr(
        "app.api.user._fetch_cleared_stage", lambda planet_id, avatar_addr: 0
    )
    now = datetime.now(tz=timezone.utc)
    token = jwt.encode(
        {"iat": now, "exp": now + timedelta(minutes=10), "aud": "SeasonPass"},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    resp = client.post(
        "/api/user/upgrade",
        json={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": season.season_index,
            "is_premium": True,
            "g_sku": "g",
            "a_sku": "a",
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["is_premium"] is True
    persisted = _reload_usp(test_session, season.id)
    assert persisted.is_premium is True
    assert persisted.exp == 0


def test_status_worldclear_row_created_meanwhile_is_returned(
    client, test_session, monkeypatch
):
    """The tracker stores the same row while /status is reading the chain: the
    unique violation is answered with the stored row, not a 500."""
    from tests.conftest import TestingSessionLocal

    season = _seed_season(test_session, PassType.WORLD_CLEAR_PASS, 1)
    _seed_wc_levels(test_session)
    test_session.commit()
    season_id = season.id

    def tracker_wins(planet_id, avatar_addr):
        with TestingSessionLocal() as other:
            other.add(
                UserSeasonPass(
                    planet_id=PlanetID.ODIN,
                    agent_addr=AGENT,
                    avatar_addr=AVATAR,
                    season_pass_id=season_id,
                    exp=30,
                    level=3,
                )
            )
            other.commit()
        return 25

    monkeypatch.setattr("app.api.user._fetch_cleared_stage", tracker_wins)

    resp = client.get(
        "/api/user/status",
        params={
            "planet_id": ODIN,
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.WORLD_CLEAR_PASS.value,
            "season_index": 1,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["exp"], body["level"]) == (30, 3)  # the tracker's row
    assert _usp_count(test_session) == 1
