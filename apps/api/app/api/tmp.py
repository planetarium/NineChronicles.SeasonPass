from fastapi import APIRouter, Depends, Security
from fastapi.security import HTTPBearer
from shared.models.season_pass import Level
from shared.models.user import UserSeasonPass
from shared.utils.season_pass import get_pass
from sqlalchemy import desc, select

from app.dependencies import session
from app.exceptions import SeasonNotFoundError, UserNotFoundError
from app.schemas.season_pass import SeasonPassSchema
from app.schemas.tmp import (
    ExpRequestSchema,
    PremiumRequestSchema,
    RegisterRequestSchema,
    SeasonChangeRequestSchema,
)
from app.schemas.user import UserSeasonPassSchema
from app.utils import verify_admin_token

# Test helpers, mounted outside mainnet only (app/api/__init__.py). They flip premium,
# add exp and move season dates for any avatar, and the internal host is public, so they
# take the operator token like /api/admin.
router = APIRouter(
    prefix="/tmp",
    tags=["Temp"],
    dependencies=[Depends(verify_admin_token), Security(HTTPBearer())],
)


@router.post("/register", response_model=UserSeasonPassSchema)
def register_user(request: RegisterRequestSchema, sess=Depends(session)):
    try:
        target_season = get_pass(sess, request.pass_type, request.season_index)
        if not target_season:
            raise SeasonNotFoundError(
                f"{request.pass_type}:{request.season_index} not found"
            )
        existing_data = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.planet_id == request.planet_id,
                UserSeasonPass.agent_addr == request.agent_addr,
                UserSeasonPass.avatar_addr == request.avatar_addr,
                UserSeasonPass.season_pass_id == target_season.id,
            )
        )
        if existing_data:
            return existing_data

        new_data = UserSeasonPass(
            planet_id=request.planet_id,
            agent_addr=request.agent_addr,
            avatar_addr=request.avatar_addr,
            season_pass_id=target_season.id,
        )
        sess.add(new_data)
        sess.commit()
        sess.refresh(new_data)
        return new_data
    except Exception:
        sess.rollback()
        raise


@router.post("/premium", response_model=UserSeasonPassSchema)
def set_premium(request: PremiumRequestSchema, sess=Depends(session)):
    try:
        target_season = get_pass(
            sess, request.pass_type, season_index=request.season_index
        )
        if not target_season:
            raise SeasonNotFoundError(
                f"{request.pass_type}:{request.season_index} not found"
            )
        target_user = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.avatar_addr == request.avatar_addr,
                UserSeasonPass.planet_id == request.planet_id,
                UserSeasonPass.season_pass_id == target_season.id,
            )
        )
        if not target_user:
            raise UserNotFoundError(
                f"User {request.avatar_addr} not found. Register first."
            )

        target_user.is_premium = request.is_premium
        target_user.is_premium_plus = request.is_premium_plus
        if target_user.is_premium_plus:
            target_user.is_premium = True
        sess.add(target_user)
        sess.commit()
        sess.refresh(target_user)
        return target_user
    except Exception:
        sess.rollback()
        raise


@router.post("/add-exp", response_model=UserSeasonPassSchema)
def add_exp(request: ExpRequestSchema, sess=Depends(session)):
    try:
        target_season = get_pass(
            sess, request.pass_type, request.season_index, include_exp=True
        )
        if not target_season:
            raise SeasonNotFoundError(
                f"{request.pass_type}:{request.season_index} not found"
            )
        target_user = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.avatar_addr == request.avatar_addr,
                UserSeasonPass.planet_id == request.planet_id,
                UserSeasonPass.season_pass_id == target_season.id,
            )
        )
        if not target_user:
            raise UserNotFoundError(
                f"User {request.avatar_addr} not found. Register first."
            )
        target_user.exp += request.exp
        for lvl in sess.scalars(
            select(Level)
            .where(Level.pass_type == request.pass_type)
            .order_by(desc(Level.level))
        ).fetchall():
            if lvl.exp <= target_user.exp:
                target_user.level = lvl.level
                break
        sess.add(target_user)
        sess.commit()
        sess.refresh(target_user)
        return target_user
    except Exception:
        sess.rollback()
        raise


@router.post("/reset", response_model=UserSeasonPassSchema)
def reset(request: RegisterRequestSchema, sess=Depends(session)):
    try:
        target_season = get_pass(
            sess, request.pass_type, request.season_index, include_exp=True
        )
        if not target_season:
            raise SeasonNotFoundError(
                f"{request.pass_type}:{request.season_index} not found"
            )
        target_user = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.avatar_addr == request.avatar_addr,
                UserSeasonPass.planet_id == request.planet_id,
                UserSeasonPass.season_pass_id == target_season.id,
            )
        )
        if not target_user:
            raise UserNotFoundError(
                f"User {request.avatar_addr} not found. Register first."
            )

        target_user.level = 0
        target_user.exp = 0
        sess.add(target_user)
        sess.commit()
        sess.refresh(target_user)
        return target_user
    except Exception:
        sess.rollback()
        raise


@router.post("/change-pass-time", response_model=SeasonPassSchema)
def change_pass_time(request: SeasonChangeRequestSchema, sess=Depends(session)):
    try:
        target_season = get_pass(sess, request.pass_type, request.season_index)
        if not target_season:
            raise SeasonNotFoundError(
                f"{request.pass_type}:{request.season_index} not found"
            )

        target_season.start_timestamp = request.start_timestamp
        target_season.end_timestamp = request.end_timestamp
        sess.add(target_season)
        sess.commit()
        sess.refresh(target_season)
        return SeasonPassSchema(
            id=target_season.id,
            pass_type=target_season.pass_type,
            season_index=target_season.season_index,
            start_date=target_season.start_date,
            end_date=target_season.end_date,
            start_timestamp=target_season.start_timestamp,
            end_timestamp=target_season.end_timestamp,
            reward_list=[
                {
                    "level": reward["level"],
                    "normal": {
                        "item": [
                            {"id": x["ticker"].split("_")[-1], "amount": x["amount"]}
                            for x in reward["normal"]
                            if x["ticker"].startswith("Item_")
                        ],
                        "currency": [
                            {
                                "ticker": x["ticker"].split("__")[-1],
                                "amount": x["amount"],
                            }
                            for x in reward["normal"]
                            if x["ticker"].startswith("FAV__")
                        ],
                    },
                    "premium": {
                        "item": [
                            {"id": x["ticker"].split("_")[-1], "amount": x["amount"]}
                            for x in reward["premium"]
                            if x["ticker"].startswith("Item_")
                        ],
                        "currency": [
                            {
                                "ticker": x["ticker"].split("__")[-1],
                                "amount": x["amount"],
                            }
                            for x in reward["premium"]
                            if x["ticker"].startswith("FAV__")
                        ],
                    },
                }
                for reward in target_season.reward_list
            ],
            # Repeat last level reward for seasonal repeat type pass
            repeat_last_reward=target_season.start_timestamp is not None,
        )
    except Exception:
        sess.rollback()
        raise
