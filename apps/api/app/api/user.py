import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from shared.enums import PassType, PlanetID, TxStatus
from shared.models.season_pass import SeasonPass
from shared.models.user import Claim, UserSeasonPass
from shared.schemas.message import ClaimMessage
from shared.utils._graphql import GQLClient
from shared.utils.season_pass import get_level, get_max_level, get_pass
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.celery import send_to_worker
from app.config import config
from app.dependencies import session
from app.exceptions import (
    InvalidSeasonError,
    InvalidUpgradeRequestError,
    NotPremiumError,
    SeasonNotFoundError,
    ServerOverloadError,
)
from app.schemas.user import (
    ClaimRequestSchema,
    ClaimResultSchema,
    UpgradeRequestSchema,
    UserSeasonPassSchema,
)
from app.utils import (
    check_derived_avatar,
    is_admin_authorization,
    query_address,
    verify_token,
)

router = APIRouter(
    prefix="/user",
    tags=["User"],
)


def _fetch_cleared_stage(planet_id: PlanetID, avatar_addr: str) -> int:
    """Fetch the avatar's last cleared stage from headless (GQL).

    Deliberately takes NO DB session. Callers MUST release any open DB
    transaction (sess.rollback()/commit()) before calling this. Holding a
    pooled connection / row lock open across this network round-trip is what
    caused idle-in-transaction lock pile-ups and DB pool exhaustion when the
    RPC node was slow.
    """
    gql_client = GQLClient(
        config.converted_gql_url_map,
        config.jwt_secret,
        timeout=config.gql_timeout,
    )
    _, cleared_stage = gql_client.get_last_cleared_stage(
        planet_id, avatar_addr, timeout=1
    )
    return cleared_stage


def get_default_usp(
    sess,
    planet_id: PlanetID,
    agent_addr: str,
    avatar_addr: str,
    season_pass: SeasonPass,
) -> UserSeasonPass:
    try:
        match season_pass.pass_type:
            case PassType.WORLD_CLEAR_PASS:
                # Capture scalars, then release the read connection BEFORE the
                # RPC call so we don't pin a pooled connection / hold a lock
                # open across the (possibly slow) network round-trip.
                season_pass_id = season_pass.id
                pass_type = season_pass.pass_type
                sess.rollback()

                cleared_stage = _fetch_cleared_stage(planet_id, avatar_addr)

                if cleared_stage <= 0:
                    # No progress on chain (or no such avatar). Callers of /status
                    # are not authenticated and may pass any address, so answer
                    # with an unsaved default instead of storing a row per address.
                    # Nothing is lost: the tracker creates the row once the avatar
                    # plays a stage (verify_season_pass), and the next call here
                    # reads the chain again.
                    usp = UserSeasonPass(
                        planet_id=planet_id,
                        agent_addr=agent_addr,
                        avatar_addr=avatar_addr,
                        season_pass=season_pass,
                        exp=0,
                        level=0,
                        is_premium=False,
                        is_premium_plus=False,
                        last_normal_claim=0,
                        last_premium_claim=0,
                    )
                else:
                    usp = UserSeasonPass(
                        planet_id=planet_id,
                        agent_addr=agent_addr,
                        avatar_addr=avatar_addr,
                        season_pass_id=season_pass_id,
                        exp=cleared_stage,
                        level=get_level(sess, pass_type, cleared_stage),
                    )
                    sess.add(usp)
                    try:
                        sess.commit()
                        sess.refresh(usp)
                    except IntegrityError:
                        # The tracker (or a concurrent /status) stored the same
                        # (planet, season, avatar) meanwhile: answer with that row
                        # instead of a 500, like /upgrade does.
                        sess.rollback()
                        logging.warning(
                            "%s::%s::%s already exists.",
                            planet_id.value.decode(),
                            avatar_addr,
                            season_pass_id,
                        )
                        usp = sess.scalar(
                            select(UserSeasonPass).where(
                                UserSeasonPass.planet_id == planet_id,
                                UserSeasonPass.season_pass_id == season_pass_id,
                                UserSeasonPass.avatar_addr == avatar_addr,
                            )
                        )
                        if usp is None:
                            raise

            case PassType.COURAGE_PASS | PassType.ADVENTURE_BOSS_PASS:
                usp = UserSeasonPass(
                    planet_id=planet_id,
                    agent_addr=agent_addr,
                    avatar_addr=avatar_addr,
                    season_pass=season_pass,
                    exp=0,
                    level=0,
                    is_premium=False,
                    is_premium_plus=False,
                    last_normal_claim=0,
                    last_premium_claim=0,
                )

            case _:
                raise ValueError(
                    f"{season_pass.pass_type.name} is not valid pass type to create default UserSeasonPass"
                )

        return usp
    except Exception:
        sess.rollback()
        raise


@router.get("/status", response_model=UserSeasonPassSchema)
def user_status(
    planet_id: str,
    agent_addr: str,
    avatar_addr: str,
    pass_type: PassType,
    season_index: int,
    sess=Depends(session),
):
    agent_addr = query_address("agent_addr", agent_addr)
    avatar_addr = query_address("avatar_addr", avatar_addr)
    check_derived_avatar("status", agent_addr, avatar_addr)
    planet_id = PlanetID(bytes(planet_id, "utf-8"))
    target_pass = get_pass(sess, pass_type, season_index)
    if not target_pass:
        raise SeasonNotFoundError(
            f"Requested Season {pass_type}:{season_index} not exists."
        )

    now = datetime.now(tz=timezone.utc)
    if target_pass.start_timestamp and target_pass.start_timestamp > now:
        raise InvalidSeasonError(f"{pass_type}:{season_index} it not opened yet.")

    target = sess.scalar(
        select(UserSeasonPass).where(
            UserSeasonPass.planet_id == planet_id,
            UserSeasonPass.season_pass_id == target_pass.id,
            UserSeasonPass.avatar_addr == avatar_addr,
        )
    )
    if not target:
        target = get_default_usp(sess, planet_id, agent_addr, avatar_addr, target_pass)
    elif pass_type == PassType.WORLD_CLEAR_PASS and target.exp == 0:
        # 0 cleared stage is usually not normal data.
        # Capture scalars, release the read connection, then call the RPC with
        # no transaction held (see _fetch_cleared_stage).
        avatar = target.avatar_addr
        pass_type = target_pass.pass_type
        sess.rollback()

        cleared_stage = _fetch_cleared_stage(planet_id, avatar)
        # Resolve the level BEFORE mutating `target`. get_level() runs a SELECT,
        # and if `target` were already dirty the SELECT would autoflush it as an
        # UPDATE user_season_pass -- taking the row lock for the whole rest of the
        # block (and, under load, holding it while the connection sits idle).
        # Computing the level first means the only write is the single UPDATE at
        # commit, so the row lock is held for that flush alone.
        level = get_level(sess, pass_type, cleared_stage)
        target.exp = cleared_stage
        target.level = level
        sess.add(target)
        sess.commit()

    return target


@router.get("/status/all", response_model=List[UserSeasonPassSchema])
def all_user_status(
    planet_id: str, agent_addr: str, avatar_addr: str, sess=Depends(session)
):
    agent_addr = query_address("agent_addr", agent_addr)
    avatar_addr = query_address("avatar_addr", avatar_addr)
    check_derived_avatar("status/all", agent_addr, avatar_addr)
    planet_id = PlanetID(bytes(planet_id, "utf-8"))
    resp = []

    for pass_type in PassType:
        # Get current passes
        target_pass = get_pass(sess, pass_type, validate_current=True)
        if not target_pass:
            continue

        target = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.planet_id == planet_id,
                UserSeasonPass.season_pass_id == target_pass.id,
                UserSeasonPass.avatar_addr == avatar_addr,
            )
        )
        if not target:
            target = get_default_usp(
                sess, planet_id, agent_addr, avatar_addr, target_pass
            )
        elif pass_type == PassType.WORLD_CLEAR_PASS and target.exp == 0:
            # 0 cleared stage is usually not normal data.
            # Capture scalars, release the read connection, then call the RPC
            # with no transaction held (see _fetch_cleared_stage).
            avatar = target.avatar_addr
            pass_type = target_pass.pass_type
            sess.rollback()

            cleared_stage = _fetch_cleared_stage(planet_id, avatar)
            # Resolve the level BEFORE mutating `target` so get_level()'s SELECT
            # doesn't autoflush a dirtied `target` into an early UPDATE that holds
            # the user_season_pass row lock across the rest of the block. See the
            # matching note in user_status().
            level = get_level(sess, pass_type, cleared_stage)
            target.exp = cleared_stage
            target.level = level
            sess.add(target)
            sess.commit()

        resp.append(target)

        # Get prev. pass
        prev_pass = get_pass(sess, pass_type, season_index=target_pass.season_index - 1)
        if not prev_pass:
            continue

        prev = sess.scalar(
            select(UserSeasonPass).where(
                UserSeasonPass.planet_id == planet_id,
                UserSeasonPass.season_pass_id == prev_pass.id,
                UserSeasonPass.avatar_addr == avatar_addr,
            )
        )
        if not prev:
            prev = get_default_usp(sess, planet_id, agent_addr, avatar_addr, prev_pass)
        resp.append(prev)

    return resp


def check_upgrade_rewards(request: UpgradeRequestSchema) -> None:
    """Refuse a reward_list over config.upgrade_reward_limits (ticker -> max total amount).

    Runs before any write, and refuses with 400: IAP reads a 4xx as "rejected before
    grant" and does not confirm the purchase. No limits configured: nothing is checked
    here (the schema still checks the format)."""
    limits = config.upgrade_reward_limits
    if not limits or not request.reward_list:
        return
    totals = defaultdict(int)
    for reward in request.reward_list:
        totals[reward.ticker] += reward.amount
    problems = [
        f"{ticker}={amount}"
        + (" (not allowed)" if ticker not in limits else f" (max {limits[ticker]})")
        for ticker, amount in totals.items()
        if ticker not in limits or amount > limits[ticker]
    ]
    if not problems:
        return
    logging.warning(
        "upgrade reward_list over limits planet_id=%s avatar_addr=%s g_sku=%s "
        "enforce=%s: %s",
        request.planet_id.value.decode(),
        request.avatar_addr,
        request.g_sku,
        config.upgrade_reward_limits_enforce,
        ", ".join(problems),
    )
    if config.upgrade_reward_limits_enforce:
        raise HTTPException(
            status_code=400, detail="reward_list is not allowed for this upgrade."
        )


@router.post(
    "/upgrade",
    response_model=UserSeasonPassSchema,
    dependencies=[Depends(verify_token)],
)
def upgrade_season_pass(request: UpgradeRequestSchema, sess=Depends(session)):
    """
    # Upgrade SeasonPass status to premium or premium plus
    ---
    **NOTE** : This API is server-to-server API between IAP and SeasonPass. Do not call it directly.

    Upgrade user's season pass status to premium by purchasing IAP product.

    This API is not opened and should be verified using signed JWT. (See `verify_token` function for details.)

    This API does not handle thor specific changes due to IAP sends modified reward value.
    """
    if not (request.is_premium or request.is_premium_plus):
        raise InvalidUpgradeRequestError(
            f"Neither premium nor premium_plus requested. Please request at least one."
        )
    check_upgrade_rewards(request)

    target_pass = get_pass(
        sess,
        request.pass_type,
        season_index=request.season_index,
        validate_current=True,
    )
    if not target_pass:
        raise SeasonNotFoundError(
            f"[{request.planet_id}::{request.avatar_addr}]\n"
            f"Requested season {request.pass_type}:{request.season_index} not found or not current season."
        )
    # Lock the row like /claim: the duplicate-purchase check and the changes below
    # must work on one consistent state when requests overlap.
    usp_stmt = (
        select(UserSeasonPass)
        .where(
            UserSeasonPass.planet_id == request.planet_id,
            UserSeasonPass.agent_addr == request.agent_addr,
            UserSeasonPass.avatar_addr == request.avatar_addr,
            UserSeasonPass.season_pass_id == target_pass.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    target_usp = sess.scalar(usp_stmt)
    if not target_usp:
        # No row means no lock is held here: get_default_usp may call the node.
        target_usp = get_default_usp(
            sess,
            request.planet_id,
            request.agent_addr,
            request.avatar_addr,
            target_pass,
        )
        sess.add(target_usp)
        try:
            sess.commit()
        except IntegrityError:
            # Roll back first: reading target_pass.id on the failed transaction raises.
            sess.rollback()
            logging.warning(
                f"{request.planet_id.value}::{request.avatar_addr}::{target_pass.id} already exists."
            )
        # The row exists now (stored by us or by a concurrent request), but that
        # commit released it. Lock it before the checks and changes below.
        target_usp = sess.scalar(usp_stmt)

    # Not Premium and request only premium plus
    if not target_usp.is_premium and not request.is_premium:
        raise InvalidUpgradeRequestError(
            f"Avatar {target_usp.avatar_addr} is not in premium and doesn't request premium."
        )
    # Premium and not request premium plus
    if (
        target_usp.is_premium
        and not target_usp.is_premium_plus
        and not request.is_premium_plus
    ):
        raise InvalidUpgradeRequestError(
            f"Avatar {target_usp.avatar_addr} is in premium and doesn't request premium plus."
        )
    # Request same or inclusive upgrade
    if (target_usp.is_premium and request.is_premium) or (
        target_usp.is_premium_plus and request.is_premium_plus
    ):
        raise InvalidUpgradeRequestError(
            f"Avatar {target_usp.avatar_addr} already purchased same or inclusive product. Duplicated purchase."
        )

    if request.is_premium:
        target_usp.is_premium = request.is_premium
    if request.is_premium_plus:
        target_usp.is_premium_plus = request.is_premium_plus
        target_usp.exp += target_pass.instant_exp
        target_usp.level = get_level(sess, target_pass.pass_type, target_usp.exp)

    if request.reward_list:
        # ClaimItems
        claim = Claim(
            uuid=str(uuid4()),
            season_pass_id=target_usp.season_pass_id,
            planet_id=request.planet_id,
            agent_addr=request.agent_addr,
            avatar_addr=request.avatar_addr,
            # NOTE: reward_list is already modified from IAP service. Do not modify this.
            reward_list=[
                {
                    "ticker": x.ticker,
                    "amount": x.amount,
                    "decimal_places": x.decimal_places,
                }
                for x in request.reward_list
            ],
        )
        try:
            sess.add(claim)
            sess.commit()
            sess.refresh(claim)

            # Send task to Celery worker
            claim_message = ClaimMessage(uuid=claim.uuid)
            task_id = send_to_worker(
                "season_pass.process_claim", claim_message.model_dump()
            )
            logging.debug(
                f"Task for claim {claim.uuid} sent to Celery worker with task_id: {task_id}"
            )
        except Exception:
            sess.rollback()
            raise

    try:
        sess.add(target_usp)
        sess.commit()
        sess.refresh(target_usp)
        return target_usp
    except Exception:
        sess.rollback()
        raise


def create_claim(sess, target_pass: SeasonPass, user_season: UserSeasonPass) -> Claim:
    available_rewards = user_season.available_rewards(sess)
    max_level, repeat_exp = get_max_level(sess, target_pass.pass_type)
    reward_coef = 1

    reward_dict = {x["level"]: x for x in target_pass.reward_list}
    target_reward_dict = defaultdict(int)
    for reward_level in available_rewards["normal"]:
        reward = reward_dict[reward_level]
        for item in reward["normal"]:
            target_reward_dict[(item["ticker"], item.get("decimal_places", 0))] += (
                item["amount"] * reward_coef
            )
    for reward_level in available_rewards["premium"]:
        reward = reward_dict[reward_level]
        for item in reward["premium"]:
            target_reward_dict[(item["ticker"], item.get("decimal_places", 0))] += (
                item["amount"] * reward_coef
            )

    claim = Claim(
        uuid=str(uuid4()),
        season_pass_id=user_season.season_pass_id,
        planet_id=user_season.planet_id,
        agent_addr=user_season.agent_addr.lower(),
        avatar_addr=user_season.avatar_addr.lower(),
        reward_list=[
            {"ticker": k[0], "decimal_places": k[1], "amount": v}
            for k, v in target_reward_dict.items()
        ],
        normal_levels=available_rewards["normal"],
        premium_levels=available_rewards["premium"],
    )
    user_season.last_normal_claim = min(user_season.level, max_level.level)
    if user_season.is_premium:
        user_season.last_premium_claim = min(user_season.level, max_level.level)

    # Get repeating reward when user is above max level
    if user_season.level > max_level.level:
        user_season.exp -= repeat_exp * available_rewards["normal"].count(
            max_level.level + 1
        )
        user_season.level = max_level.level

    sess.add(claim)
    sess.add(user_season)
    return claim


def refuse_agent_mismatch(sess, user_season: UserSeasonPass, request) -> None:
    """With config.claim_require_agent_match, a row stored for another agent is answered
    like a missing row (404). Rows without an agent are let through."""
    if not config.claim_require_agent_match:
        return
    stored = (user_season.agent_addr or "").lower()
    if stored and stored != request.agent_addr:
        logging.warning(
            "claim agent mismatch planet_id=%s avatar_addr=%s stored=%s requested=%s",
            request.planet_id.value.decode(),
            request.avatar_addr,
            stored,
            request.agent_addr,
        )
        sess.rollback()  # release the row lock
        raise SeasonNotFoundError(
            f"No activity recorded for season {user_season.season_pass_id} for avatar {request.avatar_addr}"
        )


@router.post("/claim", response_model=ClaimResultSchema)
def claim_reward(
    request: ClaimRequestSchema,
    sess=Depends(session),
    authorization: Annotated[Optional[str], Header()] = None,
):
    # force is for operators (checked below) and may name any pair: log only.
    check_derived_avatar(
        "claim",
        request.agent_addr,
        request.avatar_addr,
        loc="body",
        enforce=False if request.force else None,
    )
    if request.force:
        # force skips the active-season checks below: operators only (2026-12-07 probe
        # sent force=true without any token). The game client always sends false.
        if not is_admin_authorization(authorization):
            raise HTTPException(status_code=403, detail="force is for operators only.")
        target_pass = get_pass(sess, request.pass_type, request.season_index)
        if not target_pass:
            # Return 404
            raise SeasonNotFoundError(
                f"Requested season {request.pass_type}:{request.season_index} does not exist."
            )
    else:
        today = datetime.now(tz=timezone.utc).date()
        target_pass = get_pass(
            sess, request.pass_type, request.season_index, validate_current=True
        )
        if not target_pass or (
            target_pass.pass_type != PassType.WORLD_CLEAR_PASS
            and not (target_pass.start_date <= today <= target_pass.end_date)
        ):
            # Return 404
            raise SeasonNotFoundError(
                f"Requested season {request.pass_type}:{request.season_index} does not exist or not active."
            )

    user_season = sess.scalar(
        select(UserSeasonPass)
        .where(
            UserSeasonPass.planet_id == request.planet_id,
            UserSeasonPass.avatar_addr == request.avatar_addr,
            UserSeasonPass.season_pass_id == target_pass.id,
        )
        .with_for_update()
    )
    if not user_season:
        # No action executed about season pass.
        raise SeasonNotFoundError(
            f"No activity recorded for season {target_pass.id} for avatar {request.avatar_addr}"
        )
    refuse_agent_mismatch(sess, user_season, request)

    # Short-circuit no-op claims: nothing to reward means no Claim row and
    # no worker dispatch are needed, so we can skip the row lock and commit.
    available = user_season.available_rewards(sess)
    if not available["normal"] and not available["premium"]:
        return ClaimResultSchema(user=user_season, reward_list=[])

    inprogress_claim_count = sess.scalar(
        select(func.count()).where(
            Claim.reward_list != [],
            or_(
                Claim.tx_status == TxStatus.STAGED, Claim.tx_status == TxStatus.INVALID
            ),
        )
    )

    if inprogress_claim_count > 50:
        raise ServerOverloadError("NOTIFICATION_SEASONPASS_REWARD_CLAIMED_FAIL")

    try:
        claim = create_claim(sess, target_pass, user_season)
        sess.commit()
        sess.refresh(user_season)

        if claim.reward_list:
            claim_message = ClaimMessage(uuid=claim.uuid)
            task_id = send_to_worker(
                "season_pass.process_claim", claim_message.model_dump()
            )
            logging.debug(
                f"Task for claim {claim.uuid} sent to Celery worker with task_id: {task_id}"
            )

        # Return result
        return ClaimResultSchema(
            user=user_season,
            reward_list=claim.reward_list,
        )
    except Exception:
        sess.rollback()
        raise


@router.post("/claim-prev", response_model=ClaimResultSchema)
def claim_prev_reward(request: ClaimRequestSchema, sess=Depends(session)):
    check_derived_avatar(
        "claim-prev", request.agent_addr, request.avatar_addr, loc="body"
    )
    # Validation
    if request.pass_type == PassType.WORLD_CLEAR_PASS:
        raise InvalidSeasonError(
            "You can claim WorldClearPass only with `/api/claim` API"
        )
    if not request.prev:
        raise InvalidSeasonError(
            "This API is only for prev. season. Please use `/api/claim` for current season."
        )

    target_pass = get_pass(sess, request.pass_type, request.season_index)
    if not target_pass:
        raise SeasonNotFoundError(
            f"Requested pass {request.pass_type}::{request.season_index} not found"
        )

    now = datetime.now(tz=timezone.utc)
    if target_pass.end_timestamp >= now:
        raise InvalidSeasonError(
            f"Target season {target_pass.pass_type}:{target_pass.season_index} is not finished."
        )

    if target_pass.end_timestamp + timedelta(days=7) < now:
        raise InvalidSeasonError(
            f"Season {target_pass.pass_type}:{target_pass.season_index} finished over one week ago. Cannot claim."
        )

    # Lock the row like /claim, so each level is paid once when requests overlap.
    # populate_existing: use the values as locked, not ones this session read earlier.
    user_season = sess.scalar(
        select(UserSeasonPass)
        .where(
            UserSeasonPass.planet_id == request.planet_id,
            UserSeasonPass.season_pass_id == target_pass.id,
            UserSeasonPass.avatar_addr == request.avatar_addr,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not user_season:
        raise SeasonNotFoundError(
            f"Season {target_pass.pass_type}:{target_pass.season_index} for avatar {request.avatar_addr} "
            f"in planet {request.planet_id} not found"
        )
    refuse_agent_mismatch(sess, user_season, request)
    if not user_season.is_premium:
        raise NotPremiumError(f"Prev. season claim is only allowed for premium users.")

    # Same as /claim: nothing to reward means no Claim row and no worker dispatch.
    available = user_season.available_rewards(sess)
    if not available["normal"] and not available["premium"]:
        return ClaimResultSchema(user=user_season, reward_list=[])

    # Claim
    try:
        claim = create_claim(sess, target_pass, user_season)
        sess.commit()
        sess.refresh(user_season)

        if claim.reward_list:
            claim_message = ClaimMessage(uuid=claim.uuid)
            task_id = send_to_worker(
                "season_pass.process_claim", claim_message.model_dump()
            )
            logging.debug(
                f"Task for claim {claim.uuid} sent to Celery worker with task_id: {task_id}"
            )

        # Return result
        return ClaimResultSchema(
            reward_list=claim.reward_list,
            user=user_season,
            # Deprecated: For backward compatibility
            items=[],
            currencies=[],
        )
    except Exception:
        sess.rollback()
        raise
