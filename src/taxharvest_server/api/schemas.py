"""Request schemas. Privacy by schema: only numbers, dates, enums and opaque ids.

There is deliberately no free-text field anywhere. Unknown fields are rejected
(`extra="forbid"`), so names, ISINs, folios or PANs can't slip in by accident.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, Strict, StringConstraints, model_validator

from ..engine.model import Friction, Kind, Lot, PanInput, PlanInput, Position, Venue

MAX_PANS = 3
MAX_POSITIONS = 3000
MAX_LOTS = 20000
MAX_PAISE = 10**13  # ₹1,000 crore

PositionId = Annotated[str, StringConstraints(pattern=r"^p[0-9]{1,5}$")]
Units = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,9}(\.[0-9]{1,3})?$")]
Price = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,9}(\.[0-9]{1,4})?$")]
Paise = Annotated[int, Strict(), Field(ge=0, le=MAX_PAISE)]
SignedPaise = Annotated[int, Strict(), Field(ge=-MAX_PAISE, le=MAX_PAISE)]
RulesVersion = Annotated[str, StringConstraints(pattern=r"^fy[0-9]{4}-[0-9]{2}\.r[0-9]{1,3}$")]
PanHash = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]  # base64url SHA-256


class _Strict(BaseModel):
    # Not globally strict: JSON has no date type, so ISO date strings must parse.
    # Integers are individually Strict so "100" or 1.5 never coerce silently.
    model_config = ConfigDict(extra="forbid", frozen=True)


class LotIn(_Strict):
    buy_date: date
    units: Units
    unit_cost: Price


class ExitLoadIn(_Strict):
    bps: Annotated[int, Strict(), Field(ge=0, le=500)]
    days: Annotated[int, Strict(), Field(ge=0, le=1100)]


class PositionIn(_Strict):
    id: PositionId
    kind: Literal["STOCK", "EQUITY_MF", "ELSS"]
    venue: Literal["ZERODHA_KITE", "ZERODHA_COIN", "MF_FOLIO", "OTHER_BROKER"]
    price: Price
    exit_load: ExitLoadIn
    lots: Annotated[list[LotIn], Field(min_length=1, max_length=2000)]

    @model_validator(mode="after")
    def _fifo_and_kind(self) -> "PositionIn":
        dates = [l.buy_date for l in self.lots]
        if dates != sorted(dates):
            raise ValueError("lots must be oldest first (FIFO)")
        if self.kind == "STOCK" and self.exit_load.bps:
            raise ValueError("stocks have no exit load")
        if float(self.price) <= 0:
            raise ValueError("price must be positive")
        return self


class RealizedIn(_Strict):
    st_paise: SignedPaise = 0  # net short-term gain booked this FY (negative = net loss)
    lt_paise: SignedPaise = 0


class BroughtForwardIn(_Strict):
    stcl_paise: Paise = 0
    ltcl_paise: Paise = 0


class PanIn(_Strict):
    slot: Annotated[int, Strict(), Field(ge=1, le=MAX_PANS)]
    pan_hash: PanHash | None = None  # required for /plans/full only
    surcharge: Literal["0", "0.10", "0.15"] = "0"
    realized: RealizedIn = RealizedIn()
    other_gains: RealizedIn = RealizedIn()
    brought_forward: BroughtForwardIn = BroughtForwardIn()
    positions: Annotated[list[PositionIn], Field(max_length=MAX_POSITIONS)] = []


class FrictionIn(_Strict):
    equity_round_trip_bps: Annotated[int, Strict(), Field(ge=0, le=200)] = 22
    dp_charge_paise: Annotated[int, Strict(), Field(ge=0, le=10000)] = 1593
    brokerage_per_order_paise: Annotated[int, Strict(), Field(ge=0, le=10000)] = 0


class PlanRequest(_Strict):
    rules_version: RulesVersion
    as_of: date
    execution_date: date
    pans: Annotated[list[PanIn], Field(min_length=1, max_length=MAX_PANS)]
    friction: FrictionIn = FrictionIn()

    @model_validator(mode="after")
    def _limits(self) -> "PlanRequest":
        slots = [p.slot for p in self.pans]
        if len(set(slots)) != len(slots):
            raise ValueError("duplicate PAN slot")
        ids = [pos.id for p in self.pans for pos in p.positions]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate position id")
        if len(ids) > MAX_POSITIONS:
            raise ValueError(f"at most {MAX_POSITIONS} positions")
        if sum(len(pos.lots) for p in self.pans for pos in p.positions) > MAX_LOTS:
            raise ValueError(f"at most {MAX_LOTS} lots")
        return self

    def to_engine(self, rules_mf_redeem: float, rules_mf_stamp: float) -> PlanInput:
        f = self.friction
        return PlanInput(
            rules_version=self.rules_version,
            as_of=self.as_of,
            execution_date=self.execution_date,
            friction=Friction(
                equity_round_trip=f.equity_round_trip_bps / 10_000,
                dp_charge=f.dp_charge_paise / 100,
                brokerage_per_order=f.brokerage_per_order_paise / 100,
                mf_redeem=rules_mf_redeem,
                mf_rebuy_stamp=rules_mf_stamp,
            ),
            pans=tuple(
                PanInput(
                    slot=p.slot,
                    surcharge=float(p.surcharge),
                    realized_st=(p.realized.st_paise + p.other_gains.st_paise) / 100,
                    realized_lt=(p.realized.lt_paise + p.other_gains.lt_paise) / 100,
                    bf_stcl=p.brought_forward.stcl_paise / 100,
                    bf_ltcl=p.brought_forward.ltcl_paise / 100,
                    positions=tuple(
                        Position(
                            id=pos.id,
                            kind=Kind(pos.kind),
                            venue=Venue(pos.venue),
                            price=float(pos.price),
                            exit_load_rate=pos.exit_load.bps / 10_000,
                            exit_load_days=pos.exit_load.days,
                            lots=tuple(Lot(l.buy_date, float(l.units), float(l.unit_cost)) for l in pos.lots),
                        )
                        for pos in p.positions
                    ),
                )
                for p in self.pans
            ),
        )


class RedeemRequest(_Strict):
    code: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{12,64}$")]


class ClaimRequest(_Strict):
    handoff: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]


class VerifyPaymentRequest(_Strict):
    razorpay_order_id: Annotated[str, StringConstraints(pattern=r"^order_[A-Za-z0-9]{6,40}$")]
    razorpay_payment_id: Annotated[str, StringConstraints(pattern=r"^pay_[A-Za-z0-9]{6,40}$")]
    razorpay_signature: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
