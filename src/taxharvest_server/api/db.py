"""Database: users, sessions and subscriptions. No portfolio data, ever.

SQLAlchemy Core so the same code runs on SQLite (local dev, tests) and Postgres
(production, e.g. Neon). Tables are created at startup; move to Alembic
migrations before the schema needs to change in production.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Engine

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("google_sub", String(64), nullable=False, unique=True),  # Google's stable account id
    Column("email", String(320), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_login_at", DateTime(timezone=True), nullable=False),
)

sessions = Table(
    "sessions",
    metadata,
    # Only the SHA-256 of the token is stored; a DB leak can't be replayed as a login.
    Column("token_hash", LargeBinary(32), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked", Boolean, nullable=False, default=False),
)

# One-time sign-in handoff: the popup finishes on our origin and records which user
# signed in under a random id the app generated; the app then claims it once.
# No session token is ever stored here, only the user id, for at most 5 minutes.
auth_handoffs = Table(
    "auth_handoffs",
    metadata,
    Column("handoff_hash", LargeBinary(32), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)

subscriptions = Table(
    "subscriptions",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("season", String(16), nullable=False),  # e.g. "FY2026-27"
    Column("status", String(16), nullable=False),  # active | canceled | refunded
    Column("source", String(16), nullable=False),  # code | razorpay
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("user_id", "season", name="one_subscription_per_season"),
)


orders = Table(
    "orders",
    metadata,
    Column("id", String(36), primary_key=True),  # our id; also the Razorpay receipt
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("season", String(16), nullable=False),
    Column("razorpay_order_id", String(64), nullable=False, unique=True),
    Column("razorpay_payment_id", String(64), unique=True),
    Column("base_paise", Integer, nullable=False),
    Column("gst_paise", Integer, nullable=False),
    Column("total_paise", Integer, nullable=False),
    Column("status", String(16), nullable=False),  # created | paid
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("paid_at", DateTime(timezone=True)),
)

# Razorpay retries webhooks; remember event ids so each is applied once.
webhook_events = Table(
    "webhook_events",
    metadata,
    Column("event_id", String(64), primary_key=True),
    Column("received_at", DateTime(timezone=True), nullable=False),
)


def now() -> datetime:
    return datetime.now(UTC)


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=UTC)  # SQLite drops tzinfo


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def make_engine(url: str) -> Engine:
    # Hosted Postgres URLs (Neon, Render) say postgres:// or postgresql://; use psycopg 3.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if url in ("sqlite://", "sqlite:///:memory:"):
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool  # one shared in-memory DB (tests)
    engine = create_engine(url, **kwargs)
    metadata.create_all(engine)
    return engine


@dataclass(frozen=True)
class User:
    id: str
    email: str


@dataclass(frozen=True)
class Order:
    id: str
    user_id: str
    season: str
    razorpay_order_id: str
    total_paise: int
    status: str
    created_at: datetime


def _order(row) -> Order:
    return Order(row.id, row.user_id, row.season, row.razorpay_order_id, row.total_paise, row.status, _aware(row.created_at))


@dataclass(frozen=True)
class Subscription:
    season: str
    status: str
    source: str
    expires_at: datetime

    def active(self, at: datetime | None = None) -> bool:
        return self.status == "active" and _aware(self.expires_at) > (at or now())


class Repo:
    def __init__(self, engine: Engine):
        self.engine = engine

    def upsert_google_user(self, google_sub: str, email: str) -> User:
        t = now()
        with self.engine.begin() as c:
            row = c.execute(select(users.c.id).where(users.c.google_sub == google_sub)).first()
            if row:
                c.execute(update(users).where(users.c.id == row.id).values(email=email, last_login_at=t))
                return User(row.id, email)
            uid = str(uuid.uuid4())
            c.execute(insert(users).values(id=uid, google_sub=google_sub, email=email, created_at=t, last_login_at=t))
            return User(uid, email)

    def create_session(self, user_id: str, days: int) -> tuple[str, datetime]:
        token = secrets.token_urlsafe(32)
        t = now()
        expires = t + timedelta(days=days)
        with self.engine.begin() as c:
            c.execute(insert(sessions).values(token_hash=hash_token(token), user_id=user_id, created_at=t, expires_at=expires, revoked=False))
        return token, expires

    def user_for_token(self, token: str) -> User | None:
        with self.engine.connect() as c:
            row = c.execute(
                select(users.c.id, users.c.email, sessions.c.expires_at, sessions.c.revoked)
                .join(sessions, sessions.c.user_id == users.c.id)
                .where(sessions.c.token_hash == hash_token(token))
            ).first()
        if not row or row.revoked or _aware(row.expires_at) <= now():
            return None
        return User(row.id, row.email)

    def put_handoff(self, handoff: str, user_id: str, ttl_s: int = 300) -> None:
        with self.engine.begin() as c:
            c.execute(delete(auth_handoffs).where(auth_handoffs.c.expires_at < now()))
            c.execute(delete(auth_handoffs).where(auth_handoffs.c.handoff_hash == hash_token(handoff)))
            c.execute(insert(auth_handoffs).values(handoff_hash=hash_token(handoff), user_id=user_id, expires_at=now() + timedelta(seconds=ttl_s)))

    def claim_handoff(self, handoff: str) -> User | None:
        """Returns the user once; the handoff is deleted on first claim."""
        h = hash_token(handoff)
        with self.engine.begin() as c:
            row = c.execute(
                select(auth_handoffs.c.expires_at, users.c.id, users.c.email)
                .join(users, users.c.id == auth_handoffs.c.user_id)
                .where(auth_handoffs.c.handoff_hash == h)
            ).first()
            if not row:
                return None
            c.execute(delete(auth_handoffs).where(auth_handoffs.c.handoff_hash == h))
        if _aware(row.expires_at) <= now():
            return None
        return User(row.id, row.email)

    def revoke_session(self, token: str) -> None:
        with self.engine.begin() as c:
            c.execute(update(sessions).where(sessions.c.token_hash == hash_token(token)).values(revoked=True))

    def subscription(self, user_id: str, season: str) -> Subscription | None:
        with self.engine.connect() as c:
            row = c.execute(
                select(subscriptions).where(subscriptions.c.user_id == user_id, subscriptions.c.season == season)
            ).first()
        return Subscription(row.season, row.status, row.source, row.expires_at) if row else None

    def grant_subscription(self, user_id: str, season: str, source: str, expires_at: datetime) -> Subscription:
        t = now()
        with self.engine.begin() as c:
            row = c.execute(
                select(subscriptions.c.id).where(subscriptions.c.user_id == user_id, subscriptions.c.season == season)
            ).first()
            if row:
                c.execute(update(subscriptions).where(subscriptions.c.id == row.id).values(status="active", source=source, expires_at=expires_at))
            else:
                c.execute(
                    insert(subscriptions).values(
                        id=str(uuid.uuid4()), user_id=user_id, season=season, status="active", source=source, started_at=t, expires_at=expires_at
                    )
                )
        return Subscription(season, "active", source, expires_at)

    # ---- orders ------------------------------------------------------------

    def open_order(self, user_id: str, season: str, total_paise: int, max_age_s: int = 1800) -> Order | None:
        """An unpaid order for the same price made recently (reuse instead of creating another)."""
        with self.engine.connect() as c:
            row = c.execute(
                select(orders)
                .where(orders.c.user_id == user_id, orders.c.season == season, orders.c.status == "created", orders.c.total_paise == total_paise)
                .order_by(orders.c.created_at.desc())
            ).first()
        if row and (now() - _aware(row.created_at)).total_seconds() < max_age_s:
            return _order(row)
        return None

    def add_order(self, order_id: str, user_id: str, season: str, rzp_order_id: str, base: int, gst: int, total: int) -> Order:
        t = now()
        with self.engine.begin() as c:
            c.execute(
                insert(orders).values(
                    id=order_id, user_id=user_id, season=season, razorpay_order_id=rzp_order_id,
                    base_paise=base, gst_paise=gst, total_paise=total, status="created", created_at=t,
                )
            )
        return Order(order_id, user_id, season, rzp_order_id, total, "created", t)

    def get_order(self, order_id: str) -> Order | None:
        with self.engine.connect() as c:
            row = c.execute(select(orders).where(orders.c.id == order_id)).first()
        return _order(row) if row else None

    def order_by_razorpay_id(self, rzp_order_id: str) -> Order | None:
        with self.engine.connect() as c:
            row = c.execute(select(orders).where(orders.c.razorpay_order_id == rzp_order_id)).first()
        return _order(row) if row else None

    def mark_paid(self, rzp_order_id: str, payment_id: str) -> Order | None:
        """Idempotent: marks the order paid once and returns it (None if unknown)."""
        with self.engine.begin() as c:
            row = c.execute(select(orders).where(orders.c.razorpay_order_id == rzp_order_id)).first()
            if not row:
                return None
            if row.status != "paid":
                c.execute(update(orders).where(orders.c.id == row.id).values(status="paid", razorpay_payment_id=payment_id, paid_at=now()))
        o = _order(row)
        return Order(o.id, o.user_id, o.season, o.razorpay_order_id, o.total_paise, "paid", o.created_at)

    def first_time_event(self, event_id: str) -> bool:
        with self.engine.begin() as c:
            if c.execute(select(webhook_events.c.event_id).where(webhook_events.c.event_id == event_id)).first():
                return False
            c.execute(insert(webhook_events).values(event_id=event_id, received_at=now()))
        return True
