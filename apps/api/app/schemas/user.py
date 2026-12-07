from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel as BaseSchema
from pydantic import Field, model_validator
from shared.enums import PassType, PlanetID

from app.config import config
from app.schemas.season_pass import ClaimSchema, SimpleSeasonPassSchema
from app.utils import normalize_address

# A Lib9c currency ticker (Item_NT_500000, CRYSTAL, RUNESTONE_CRI, ...). The reward list
# goes into a ClaimItems tx as-is, so it is limited to what a ticker can look like.
TICKER_PATTERN = r"^[A-Za-z0-9_]{1,64}$"


class UserSeasonPassSchema(BaseSchema):
    planet_id: PlanetID
    agent_addr: str = ""
    avatar_addr: str
    season_pass: SimpleSeasonPassSchema
    level: int = 0
    exp: int = 0
    is_premium: bool = False
    is_premium_plus: bool = False
    last_normal_claim: int = 0
    last_premium_claim: int = 0
    claim_limit_timestamp: Optional[datetime] = None

    @model_validator(mode="after")
    def lowercase(self):
        self.agent_addr = self.agent_addr.lower()
        self.avatar_addr = self.avatar_addr.lower()
        return self

    class Config:
        from_attributes = True


class UpgradeRewardSchema(ClaimSchema):
    """One /upgrade reward. Format only; caps per ticker are config.upgrade_reward_limits."""

    ticker: str = Field(pattern=TICKER_PATTERN)
    amount: int = Field(gt=0)
    decimal_places: int = Field(default=0, ge=0, le=18)


class UpgradeRequestSchema(BaseSchema):
    planet_id: PlanetID | str = (
        PlanetID.ODIN if config.stage == "mainnet" else PlanetID.ODIN_INTERNAL
    )
    agent_addr: str
    avatar_addr: str
    pass_type: str | PassType
    season_index: int
    is_premium: bool = False
    is_premium_plus: bool = False
    g_sku: str
    a_sku: str
    reward_list: List[UpgradeRewardSchema] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def sanitize(self):
        self.agent_addr = normalize_address(self.agent_addr)
        self.avatar_addr = normalize_address(self.avatar_addr)

        if isinstance(self.planet_id, str):
            self.planet_id = PlanetID(bytes(self.planet_id, "utf-8"))

        if isinstance(self.pass_type, str):
            self.pass_type = PassType(self.pass_type)

        return self


class ClaimRequestSchema(BaseSchema):
    planet_id: PlanetID | str = (
        PlanetID.ODIN if config.stage == "mainnet" else PlanetID.ODIN_INTERNAL
    )
    agent_addr: str
    avatar_addr: str
    pass_type: PassType
    season_index: int
    force: bool = False
    prev: bool = False

    @model_validator(mode="after")
    def sanitize(self):
        self.agent_addr = normalize_address(self.agent_addr)
        self.avatar_addr = normalize_address(self.avatar_addr)
        if isinstance(self.planet_id, str):
            self.planet_id = PlanetID(bytes(self.planet_id, "utf-8"))
        return self


class ClaimResultSchema(BaseSchema):
    user: UserSeasonPassSchema
    reward_list: List[ClaimSchema] = []
