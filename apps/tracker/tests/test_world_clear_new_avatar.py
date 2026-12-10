"""The world clear tracker creates the user_season_pass row of an avatar that has none.

/api/user/status no longer stores a WorldClearPass row for an avatar with no cleared
stage (anyone can call it with any address). Such an avatar keeps its progress only
because the tracker creates the row when the avatar plays a stage.

Needs Postgres: TRACKER_TEST_PG_DSN, or postgres:postgres@localhost/season_pass_tracker_test.
Skipped when the default DB is unreachable; never skipped when the env var is set (CI).
"""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from app.consumers import world_clear_consumer
from shared.enums import PassType, PlanetID
from shared.models.action import Block
from shared.models.base import Base
from shared.models.season_pass import Level, SeasonPass
from shared.models.user import UserSeasonPass
from shared.schemas.message import TrackerMessage
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

DSN = os.environ.get(
    "TRACKER_TEST_PG_DSN",
    "postgresql://postgres:postgres@localhost:5432/season_pass_tracker_test",
)
engine = create_engine(DSN)

PLANET = PlanetID.ODIN
AGENT = "0x" + "a" * 40
AVATAR = "0x" + "b" * 40


@pytest.fixture
def db(monkeypatch):
    try:
        with engine.connect():
            pass
    except OperationalError:
        if "TRACKER_TEST_PG_DSN" in os.environ:
            raise
        pytest.skip(f"Postgres not reachable at {DSN}")
    name = make_url(DSN).database or ""
    if "test" not in name:
        pytest.fail(f"DB name {name!r} has no 'test': refusing to drop_all")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(world_clear_consumer, "engine", engine)
    yield
    Base.metadata.drop_all(bind=engine)


def test_world_clear_tracker_creates_row_for_new_avatar(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    with Session(engine) as s:
        s.add(
            SeasonPass(
                id=1,
                pass_type=PassType.WORLD_CLEAR_PASS,
                season_index=1,
                start_timestamp=now - timedelta(days=1),
                end_timestamp=now + timedelta(days=1),
                instant_exp=0,
                reward_list=[],
            )
        )
        s.add_all(
            Level(pass_type=PassType.WORLD_CLEAR_PASS, level=lv, exp=e)
            for lv, e in ((1, 10), (2, 20), (3, 30))
        )
        s.add(
            Block(
                planet_id=PLANET,
                pass_type=PassType.WORLD_CLEAR_PASS,
                last_processed_index=0,
            )
        )
        s.commit()

    gql = MagicMock()
    gql.return_value.get_last_cleared_stage.return_value = (2, 25)
    monkeypatch.setattr(world_clear_consumer, "GQLClient", gql)

    world_clear_consumer.consume_world_clear_message(
        TrackerMessage(
            planet_id=PLANET.decode(),
            block=1,
            action_data={
                "hack_and_slash22": [
                    {
                        "tx_id": "tx",
                        "agent_addr": AGENT,
                        "avatar_addr": AVATAR,
                        "world_id": 2,
                        "stage_id": 25,
                    }
                ]
            },
        )
    )

    with Session(engine) as s:
        rows = s.scalars(select(UserSeasonPass)).all()
        assert [(r.avatar_addr, r.agent_addr, r.exp, r.level) for r in rows] == [
            (AVATAR, AGENT, 25, 2)
        ]
