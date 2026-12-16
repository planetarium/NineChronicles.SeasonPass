"""/claim-prev and /upgrade lock the user_season_pass row like /claim (real Postgres).

Each test holds the row lock from another connection until every request has
reached the row, then releases it and checks that the reward is granted once.
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from shared.enums import PassType, PlanetID
from shared.models.season_pass import Level, SeasonPass
from shared.models.user import Claim, UserSeasonPass
from sqlalchemy import select, text

from app.api import user as user_api
from app.exceptions import InvalidUpgradeRequestError
from app.schemas.user import ClaimRequestSchema, ClaimResultSchema, UpgradeRequestSchema
from tests.conftest import TestingSessionLocal, engine

CONCURRENCY = 8
AGENT = "0x" + "a" * 40
# avatar slot 0 of AGENT (Lib9c AddressExtension.Derive): status/claim refuse made-up pairs
AVATAR = "0x54de9d45ac8e81130468942886f64243333eee2a"
# 3 real levels + level 4 for the repeating reward (100 exp per repeat)
LEVELS = [(1, 0), (2, 100), (3, 200), (4, 300)]
REWARDS = [
    {
        "level": lvl,
        "normal": [{"ticker": "CRYSTAL", "amount": 10}],
        "premium": [{"ticker": "CRYSTAL", "amount": 100}],
    }
    for lvl, _ in LEVELS
]


def seed(prev: bool, usp: dict | None):
    now = datetime.now(tz=timezone.utc)
    start, end = (
        (now - timedelta(days=10), now - timedelta(days=1))
        if prev
        else (now - timedelta(days=1), now + timedelta(days=1))
    )
    with TestingSessionLocal() as s:
        s.add(
            SeasonPass(
                id=1,
                pass_type=PassType.COURAGE_PASS,
                season_index=1,
                start_timestamp=start,
                end_timestamp=end,
                instant_exp=150,
                reward_list=REWARDS,
            )
        )
        s.add_all(
            Level(pass_type=PassType.COURAGE_PASS, level=lvl, exp=exp)
            for lvl, exp in LEVELS
        )
        if usp is not None:
            s.add(
                UserSeasonPass(
                    planet_id=PlanetID.ODIN,
                    agent_addr=AGENT,
                    avatar_addr=AVATAR,
                    season_pass_id=1,
                    **usp,
                )
            )
        s.commit()


def hold_usp_lock():
    """Lock the user_season_pass row from another connection, as a racing writer would."""
    conn = engine.connect()
    trans = conn.begin()
    conn.execute(text("SELECT id FROM user_season_pass FOR UPDATE"))
    return conn, trans


def wait_lock_waiters(n: int, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as c:
            waiting = c.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting >= n:
            return
        time.sleep(0.05)
    raise AssertionError(f"expected {n} requests waiting on the row lock")


def run_concurrently(call, n: int = CONCURRENCY, while_locked=None):
    """Run `call(sess)` n times in parallel while the row is locked, then release it.

    `while_locked(conn)` runs on the lock holder once every request is waiting.
    """
    results = [None] * n
    conn, trans = hold_usp_lock()

    def worker(i):
        sess = TestingSessionLocal()
        try:
            results[i] = call(sess)
        except Exception as e:  # collected for assertions
            results[i] = e
        finally:
            sess.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    try:
        for t in threads:
            t.start()
        wait_lock_waiters(n)
        if while_locked:
            while_locked(conn)
    finally:
        trans.commit()
        conn.close()
    for t in threads:
        t.join(timeout=30)
    assert not [t for t in threads if t.is_alive()]
    return results


def claims():
    with TestingSessionLocal() as s:
        return s.scalars(select(Claim)).all()


def stored_usp() -> UserSeasonPass:
    with TestingSessionLocal() as s:
        return s.scalar(select(UserSeasonPass))


@pytest.fixture
def send_to_worker():
    with patch.object(user_api, "send_to_worker", return_value="task") as m:
        yield m


def claim_prev_request():
    return ClaimRequestSchema(
        planet_id=PlanetID.ODIN,
        agent_addr=AGENT,
        avatar_addr=AVATAR,
        pass_type=PassType.COURAGE_PASS,
        season_index=1,
        prev=True,
    )


def upgrade_request(**kwargs):
    return UpgradeRequestSchema(
        planet_id=PlanetID.ODIN,
        agent_addr=AGENT,
        avatar_addr=AVATAR,
        pass_type=PassType.COURAGE_PASS,
        season_index=1,
        g_sku="g",
        a_sku="a",
        reward_list=[{"ticker": "CRYSTAL", "amount": 1000, "decimal_places": 0}],
        **kwargs,
    )


@pytest.mark.parametrize(
    "usp,amount,exp_after",
    [
        # below max level: level 1~3, normal 10 + premium 100 each
        (dict(level=3, exp=250), 330, 250),
        # above max level: two repeats (100 exp each) are taken off exp once
        (dict(level=4, exp=450), 350, 250),
    ],
)
def test_claim_prev_concurrent_requests_create_one_claim(
    test_db, send_to_worker, usp, amount, exp_after
):
    seed(prev=True, usp=dict(is_premium=True, **usp))
    req = claim_prev_request()

    results = run_concurrently(lambda s: user_api.claim_prev_reward(req, sess=s))

    assert not [r for r in results if isinstance(r, Exception)]
    # exactly one Claim: the others found nothing left and stored no empty row
    created = claims()
    assert len(created) == 1
    assert created[0].reward_list == [
        {"ticker": "CRYSTAL", "decimal_places": 0, "amount": amount}
    ]
    assert send_to_worker.call_count == 1
    stored = stored_usp()
    assert (stored.last_normal_claim, stored.last_premium_claim) == (3, 3)
    assert (stored.level, stored.exp) == (3, exp_after)
    assert sorted(len(r.reward_list) for r in results) == [0] * (CONCURRENCY - 1) + [1]
    # every response carries the state after the claim
    assert {r.user.last_normal_claim for r in results} == {3}


def test_claim_prev_uses_state_committed_while_waiting(test_db, send_to_worker):
    """The reward is computed from the row as locked, even when the session already
    holds the object with older values."""
    seed(prev=True, usp=dict(is_premium=True, level=3, exp=250))
    req = claim_prev_request()

    def call(sess):
        loaded = sess.scalar(select(UserSeasonPass))
        assert loaded.last_normal_claim == 0
        return user_api.claim_prev_reward(req, sess=sess)

    (result,) = run_concurrently(
        call,
        n=1,
        while_locked=lambda conn: conn.execute(
            text(
                "UPDATE user_season_pass SET last_normal_claim = 3, last_premium_claim = 2"
            )
        ),
    )

    assert [x.amount for x in result.reward_list] == [100]
    (claim,) = claims()
    assert (claim.normal_levels, claim.premium_levels) == ([], [3])


def test_claim_prev_with_nothing_left_answers_like_claim(client, send_to_worker):
    """Nothing to reward: 200 in the same shape as /claim, without an empty Claim row."""
    seed(
        prev=True,
        usp=dict(
            is_premium=True, level=3, exp=250, last_normal_claim=3, last_premium_claim=3
        ),
    )

    resp = client.post(
        "/api/user/claim-prev",
        json={
            "planet_id": PlanetID.ODIN.value.decode(),
            "agent_addr": AGENT,
            "avatar_addr": AVATAR,
            "pass_type": PassType.COURAGE_PASS.value,
            "season_index": 1,
            "prev": True,
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == set(ClaimResultSchema.model_fields)
    assert body["reward_list"] == []
    assert body["user"]["level"] == 3
    assert body["user"]["avatar_addr"] == AVATAR
    assert claims() == []
    send_to_worker.assert_not_called()


def test_upgrade_concurrent_requests_create_one_claim(test_db, send_to_worker):
    seed(prev=False, usp=dict(is_premium=False, level=1, exp=50))
    req = upgrade_request(is_premium=True, is_premium_plus=True)

    results = run_concurrently(lambda s: user_api.upgrade_season_pass(req, sess=s))

    assert len(claims()) == 1
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == CONCURRENCY - 1
    assert all(isinstance(e, InvalidUpgradeRequestError) for e in errors)
    # a rejection IAP recognises as "nothing granted" (SEASON_PASS_REJECTED_BEFORE_GRANT)
    assert all("already purchased same or inclusive product" in str(e) for e in errors)
    assert send_to_worker.call_count == 1
    assert stored_usp().exp == 50 + 150


def test_upgrade_adds_exp_to_the_value_committed_while_waiting(test_db, send_to_worker):
    seed(prev=False, usp=dict(is_premium=True, level=1, exp=50))

    (result,) = run_concurrently(
        lambda s: user_api.upgrade_season_pass(
            upgrade_request(is_premium_plus=True), sess=s
        ),
        n=1,
        # e.g. the courage tracker adding 100 exp while the upgrade waits
        while_locked=lambda conn: conn.execute(
            text("UPDATE user_season_pass SET exp = exp + 100")
        ),
    )

    assert not isinstance(result, Exception), result
    assert stored_usp().exp == 50 + 100 + 150


def test_upgrade_concurrent_requests_without_row_create_one_claim(
    test_db, send_to_worker
):
    """First purchase before any activity: the row itself is created by the race."""
    seed(prev=False, usp=None)
    req = upgrade_request(is_premium=True, is_premium_plus=True)
    barrier = threading.Barrier(CONCURRENCY)
    real_default = user_api.get_default_usp
    results = [None] * CONCURRENCY

    def default_after_everyone_missed(*args, **kwargs):
        barrier.wait(timeout=10)
        return real_default(*args, **kwargs)

    def worker(i):
        with TestingSessionLocal() as sess:
            try:
                results[i] = user_api.upgrade_season_pass(req, sess=sess)
            except Exception as e:  # collected for assertions
                results[i] = e

    with patch.object(user_api, "get_default_usp", default_after_everyone_missed):
        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(CONCURRENCY)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == CONCURRENCY - 1
    assert all(isinstance(e, InvalidUpgradeRequestError) for e in errors), errors
    assert len(claims()) == 1
    stored = stored_usp()
    assert (stored.is_premium, stored.is_premium_plus) == (True, True)
    assert (stored.exp, stored.level) == (150, 2)
