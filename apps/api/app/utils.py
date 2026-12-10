import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

import jwt
from fastapi import Header, HTTPException
from jwt import ExpiredSignatureError

from app.config import config

# Settings default. Never accepted on mainnet: a deploy that lost its secret must not
# take tokens anyone can sign.
DEFAULT_JWT_SECRET = "default_secret_key"

ADDRESS_RE = re.compile(r"^0x[0-9a-f]{40}$")


def normalize_address(value: str) -> str:
    """Lowercase 0x + 40 hex. A missing 0x is added (IAP and the client send both forms).
    Anything else raises ValueError — the 2026-12-07 probe stored `0x1"`, `' or '1'='1`."""
    if not isinstance(value, str):
        raise ValueError("address must be a string")
    addr = value.lower()
    if not addr.startswith("0x"):
        addr = f"0x{addr}"
    # fullmatch: `$` with match() would also take a trailing newline.
    if not ADDRESS_RE.fullmatch(addr):
        raise ValueError("address must be 0x followed by 40 hex characters")
    return addr


def query_address(name: str, value: str) -> str:
    """normalize_address for query parameters: 422 like a schema error."""
    try:
        return normalize_address(value)
    except ValueError as e:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["query", name], "msg": str(e), "type": "value_error"}],
        )


AVATAR_DERIVE_FORMAT = "avatar-state-{}"  # Lib9c CreateAvatar.DeriveFormat
AVATAR_SLOT_COUNT = 3


def derived_avatar_addresses(agent_addr: str) -> list[str]:
    """The avatar addresses agent `agent_addr` can own: Lib9c AddressExtension.Derive,
    HMAC-SHA1(key=UTF-8 "avatar-state-{i}", msg=agent's 20 bytes) for slots 0..2."""
    agent = bytes.fromhex(normalize_address(agent_addr)[2:])
    return [
        "0x"
        + hmac.new(
            AVATAR_DERIVE_FORMAT.format(i).encode(), agent, hashlib.sha1
        ).hexdigest()
        for i in range(AVATAR_SLOT_COUNT)
    ]


def is_derived_avatar(agent_addr: str, avatar_addr: str) -> bool:
    """True if `avatar_addr` is one of `agent_addr`'s avatar addresses (case-insensitive).
    Needs no node or DB: a pair made up by the caller fails here."""
    try:
        avatar = normalize_address(avatar_addr)
        return avatar in derived_avatar_addresses(agent_addr)
    except ValueError:
        return False


def check_derived_avatar(
    path: str, agent_addr: str, avatar_addr: str, loc: str = "query", enforce=None
) -> bool:
    """For APIs that take an agent/avatar pair without authentication.

    A pair whose avatar is not derived from the agent is logged ([AVATAR_NOT_DERIVED])
    and, with config.avatar_derivation_enforce (or `enforce`), refused with 400 before
    any DB or node call. Returns True if the pair is derived."""
    if is_derived_avatar(agent_addr, avatar_addr):
        return True
    if enforce is None:
        enforce = config.avatar_derivation_enforce
    logging.warning(
        "[AVATAR_NOT_DERIVED] path=%s agent_addr=%s avatar_addr=%s enforce=%s",
        path,
        agent_addr,
        avatar_addr,
        enforce,
    )
    if enforce:
        raise HTTPException(
            status_code=400,
            detail=[
                {
                    "loc": [loc, "avatar_addr"],
                    "msg": "avatar_addr is not an avatar of agent_addr",
                    "type": "value_error",
                }
            ],
        )
    return False


def _usable(secrets: list[Optional[str]]) -> list[str]:
    usable = []
    for secret in secrets:
        if not secret:
            continue
        if config.stage == "mainnet" and secret == DEFAULT_JWT_SECRET:
            logging.error("JWT secret is the default value on mainnet; refusing it.")
            continue
        usable.append(secret)
    return usable


def _decode(body: str, secret: str) -> dict:
    now = datetime.now(tz=timezone.utc)
    token_data = jwt.decode(body, secret, audience="SeasonPass", algorithms=["HS256"])
    if (
        datetime.fromtimestamp(token_data["iat"], tz=timezone.utc) + timedelta(hours=1)
    ) < datetime.fromtimestamp(token_data["exp"], tz=timezone.utc):
        raise ExpiredSignatureError("Too long token lifetime")
    if datetime.fromtimestamp(token_data["iat"], tz=timezone.utc) > now:
        raise ExpiredSignatureError("Invalid token issue timestamp")
    if datetime.fromtimestamp(token_data["exp"], tz=timezone.utc) < now:
        raise ExpiredSignatureError("Token expired")
    return token_data


def _verify(authorization: Optional[str], secrets: list[Optional[str]]) -> bool:
    """True when `authorization` is a valid Bearer token signed by one of `secrets`."""
    try:
        if not authorization:
            raise Exception("No Authorization header")
        prefix, body = authorization.split(" ")
        if prefix != "Bearer":
            raise Exception("Invalid token type. Use `Bearer [TOKEN]`.")
        usable = _usable(secrets)
        if not usable:
            raise Exception("No usable JWT secret configured")
        last_error: Exception = Exception("Not Authorized")
        for secret in usable:
            try:
                _decode(body, secret)
                return True
            except Exception as e:
                last_error = e
        raise last_error
    except Exception as e:
        logging.warning(e)
        return False


def admin_secrets() -> list[Optional[str]]:
    """Secrets accepted on operator APIs. jwt_secret (shared with IAP) stays accepted until
    admin_jwt_secret is set and admin_accept_legacy_jwt_secret is turned off."""
    if not config.admin_jwt_secret:
        return [config.jwt_secret]
    if config.admin_accept_legacy_jwt_secret:
        return [config.admin_jwt_secret, config.jwt_secret]
    return [config.admin_jwt_secret]


def verify_token(authorization: Annotated[str, Header()]):
    """
    Verify required API must use this.
    This function verifies `Authorization` Bearer JWT type header.

    ### How to creat token
    1. Create token data
        ```
        now = datetime.now(tz=timezone.utc)
        data = {
            "iat": now,
            "exp": now + timedelta(hours=1),  # Header with longer lifetime than 1 hour is refused.
            "aud": "SeasonPass"  # Fixed value
        }
        ```
    2. Create JWT with given secret key
        ```
        token_secret = os.environ.get("JWT_TOKEN_SECRET")
        token = jwt.encode(data, token_secrete, algorithm="HS256")
        ```

    3. Use JWT as Bearer Authorization token
        ```
        headers = {
            "Authorization": "Barer {token}".format(token=token)
        }
        requests.post(URL, headers=headers)
        ```
    JWT verification will check these conditions:
    - Token must be encoded with given secret key
    - Token must be encoded using `HS256` algorithm
    - Token `iat` (Issued at) must be past timestamp
    - Token lifetime must be shorter than 1 hour
    - Token `exp` (Expires at) must be future timestamp
    - Token `aud` (Audience) must be `SeasonPass`

    API will return `401 Not Authorized` if any of these check fails.

    This one (IAP -> /api/user/upgrade) takes jwt_secret only. Operator APIs use
    `verify_admin_token`.
    """
    if not _verify(authorization, [config.jwt_secret]):
        raise HTTPException(status_code=401, detail="Not Authorized")


def verify_admin_token(authorization: Annotated[str, Header()]):
    """`verify_token` for operator APIs (/api/admin, /api/tmp): signed with
    admin_jwt_secret, or jwt_secret while the migration flag allows it."""
    if not _verify(authorization, admin_secrets()):
        raise HTTPException(status_code=401, detail="Not Authorized")


def is_admin_authorization(authorization: Optional[str]) -> bool:
    return _verify(authorization, admin_secrets())
