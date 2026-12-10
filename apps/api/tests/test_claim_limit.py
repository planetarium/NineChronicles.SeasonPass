"""/api/user/claim refuses new claims (ServerOverloadError, 503) once more than 50 claims with rewards
are STAGED or INVALID. The count is per planet: on 2026-11-16 Odin's chain halt
left 51 INVALID Odin claims and the global count refused Heimdall claims too.
"""
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from shared.enums import PassType, PlanetID, TxStatus
from shared.models.season_pass import Level, SeasonPass
from shared.models.user import Claim, UserSeasonPass

from app.api import user as user_api
from app.exceptions import ServerOverloadError
from main import app

AGENT = "0xc1a20000000000000000000000000000000000a1"
# avatar slot 0 of AGENT (Lib9c AddressExtension.Derive): status/claim refuse made-up pairs
AVATAR = "0x1a49e10e8aab6985af1c51ea399056fe31290acd"
REWARD = [{"ticker": "CRYSTAL", "amount": 1, "decimal_places": 0}]


@pytest.fixture
def claimable(test_session, monkeypatch):
    """A current Courage pass with level 1 claimable for AVATAR on Odin and Heimdall."""
    monkeypatch.setattr(user_api, "send_to_worker", lambda *a, **kw: "task")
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
    for level, exp in ((1, 0), (2, 100), (3, 200)):
        test_session.add(Level(pass_type=PassType.COURAGE_PASS, level=level, exp=exp))
    for planet in (PlanetID.ODIN, PlanetID.HEIMDALL):
        test_session.add(
            UserSeasonPass(
                planet_id=planet,
                agent_addr=AGENT,
                avatar_addr=AVATAR,
                season_pass_id=1,
                level=1,
                exp=0,
            )
        )
    test_session.commit()


def _stuck(test_session, planet, count, tx_status=TxStatus.INVALID):
    for i in range(count):
        test_session.add(
            Claim(
                uuid=f"stuck-{planet.name}-{tx_status.name}-{i}",
                agent_addr=AGENT,
                avatar_addr=AVATAR,
                planet_id=planet,
                reward_list=REWARD,
                tx_status=tx_status,
            )
        )
    test_session.commit()


def _claim(client, planet):
    return client.post(
        "/api/user/claim",
        json={
            "planet_id": planet.value.decode(),
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
        },
    )


def test_other_planet_stuck_claims_do_not_block(client, test_session, claimable):
    _stuck(test_session, PlanetID.ODIN, 51)

    resp = _claim(client, PlanetID.HEIMDALL)
    assert resp.status_code == 200, resp.text
    assert [r["ticker"] for r in resp.json()["reward_list"]] == ["CRYSTAL"]


def test_same_planet_over_limit_is_refused(client, test_session, claimable):
    _stuck(test_session, PlanetID.HEIMDALL, 26)
    _stuck(test_session, PlanetID.HEIMDALL, 25, TxStatus.STAGED)

    with pytest.raises(ServerOverloadError):
        _claim(client, PlanetID.HEIMDALL)
    # The default TestClient re-raises; without that the app answers 503 (main.py).
    with TestClient(app, raise_server_exceptions=False) as raw:
        assert _claim(raw, PlanetID.HEIMDALL).status_code == 503


def test_same_planet_at_limit_is_allowed(client, test_session, claimable):
    _stuck(test_session, PlanetID.HEIMDALL, 50)

    resp = _claim(client, PlanetID.HEIMDALL)
    assert resp.status_code == 200, resp.text


def test_inprogress_claim_count_per_planet(test_session):
    _stuck(test_session, PlanetID.ODIN, 3)
    _stuck(test_session, PlanetID.ODIN, 2, TxStatus.STAGED)
    _stuck(test_session, PlanetID.ODIN, 4, TxStatus.SUCCESS)
    _stuck(test_session, PlanetID.HEIMDALL, 1)
    test_session.add(
        Claim(
            uuid="no-reward",
            agent_addr=AGENT,
            avatar_addr=AVATAR,
            planet_id=PlanetID.ODIN,
            reward_list=[],
            tx_status=TxStatus.INVALID,
        )
    )
    test_session.commit()

    assert user_api.inprogress_claim_count(test_session, PlanetID.ODIN) == 5
    assert user_api.inprogress_claim_count(test_session, PlanetID.HEIMDALL) == 1
    assert user_api.inprogress_claim_count(test_session, PlanetID.THOR) == 0


def test_refusal_log_names_planet_and_count(client, test_session, claimable, caplog):
    # Rides on the exception handler's existing error line; the 503 body is still
    # the client's L10n key.
    _stuck(test_session, PlanetID.HEIMDALL, 51)
    caplog.set_level(logging.ERROR)

    with TestClient(app, raise_server_exceptions=False) as raw:
        resp = _claim(raw, PlanetID.HEIMDALL)

    assert resp.status_code == 503
    assert resp.json() == "NOTIFICATION_SEASONPASS_REWARD_CLAIMED_FAIL"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == [
        "NOTIFICATION_SEASONPASS_REWARD_CLAIMED_FAIL planet_id=0x000000000001 count=51"
    ]
