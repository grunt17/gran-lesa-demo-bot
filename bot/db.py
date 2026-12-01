"""Relational storage for bookings, sessions and outgoing notifications."""
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger, Boolean, Index, Integer, String, UniqueConstraint, and_, delete, func, or_,
    select, text, update,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .schedule import HOURS, days, upcoming

ACTIVE = ("new", "confirmed")
STATUS = {
    "new": "Ожидает подтверждения",
    "confirmed": "Подтверждена менеджером",
    "rejected": "Отклонена менеджером",
    "cancelled": "Отменена клиентом",
    "past": "Время консультации прошло",
}


class Base(DeclarativeBase):
    pass


class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reference: Mapped[str] = mapped_column(String(32), unique=True)
    client: Mapped[int] = mapped_column(BigInteger)
    username: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str] = mapped_column(String(32))
    day: Mapped[str] = mapped_column(String(10))
    hour: Mapped[str] = mapped_column(String(5))
    topic: Mapped[str] = mapped_column(String(400))
    source: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(12))
    __table_args__ = (
        Index(
            "active_slot", "day", "hour", unique=True,
            sqlite_where=text("status IN ('new','confirmed')"),
            postgresql_where=text("status IN ('new','confirmed')"),
        ),
        Index(
            "active_client", "client", unique=True,
            sqlite_where=text("status IN ('new','confirmed')"),
            postgresql_where=text("status IN ('new','confirmed')"),
        ),
    )


class ScheduleOverride(Base):
    __tablename__ = "schedule_overrides"
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    hour: Mapped[str] = mapped_column(String(5), primary_key=True)
    available: Mapped[bool] = mapped_column(Boolean)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(80))


class TelegramUpdate(Base):
    __tablename__ = "telegram_updates"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    timestamp: Mapped[int] = mapped_column(BigInteger)


class Notice(Base):
    __tablename__ = "notices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reference: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(12))
    retries: Mapped[int] = mapped_column(Integer, default=0)
    due: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (UniqueConstraint("reference", "kind"),)


class Dialog(Base):
    __tablename__ = "dialogs"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(80), nullable=True)
    payload: Mapped[str] = mapped_column(String)


async def free_schedule(session, now: datetime) -> dict[str, list[str]]:
    """Apply manager changes and exclude occupied and elapsed slots."""
    period = days(now)
    overrides = (await session.scalars(
        select(ScheduleOverride).where(ScheduleOverride.day.in_(period))
    )).all()
    pairs = (await session.execute(
        select(Booking.day, Booking.hour).where(
            Booking.status.in_(ACTIVE), Booking.day.in_(period)
        )
    )).all()
    occupied = set(pairs)
    result = {day: set(HOURS) for day in period}
    for item in overrides:
        if item.available:
            result[item.day].add(item.hour)
        else:
            result[item.day].discard(item.hour)
    return {
        day: sorted(hour for hour in hours if (day, hour) not in occupied and upcoming(day, hour, now))
        for day, hours in result.items()
    }


class Store:
    def __init__(self, database: str) -> None:
        self.engine = create_async_engine(database, pool_pre_ping=True, hide_parameters=True)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def open(self) -> None:
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def get_setting(self, key: str) -> str | None:
        async with self.sessions() as session:
            setting = await session.get(Setting, key)
            return setting.value if setting else None

    async def claim_admin(self, user_id: int) -> bool:
        from sqlalchemy.exc import IntegrityError

        try:
            async with self.sessions.begin() as session:
                session.add(Setting(key="admin", value=str(user_id)))
        except IntegrityError:
            return False
        return True

    async def schedule(self, now: datetime) -> dict[str, list[str]]:
        async with self.sessions() as session:
            return await free_schedule(session, now)

    async def active(self, client: int, now: datetime) -> Booking | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(Booking).where(
                    Booking.client == client, Booking.status.in_(ACTIVE), ~elapsed(now)
                )
            )

    async def create(self, data: dict[str, Any], now: datetime) -> Booking | None:
        """Save the booking and its manager notification atomically."""
        from sqlalchemy.exc import IntegrityError

        try:
            async with self.sessions.begin() as session:
                old = await session.scalar(
                    select(Booking).where(Booking.reference == data["reference"])
                )
                if old:
                    return old
                hours = (await free_schedule(session, now)).get(data["day"], [])
                if data["hour"] not in hours:
                    return None
                await session.execute(update(Booking).where(
                    Booking.client == data["client"], Booking.status.in_(ACTIVE), elapsed(now)
                ).values(status="past"))
                booking = Booking(**data, status="new")
                session.add_all([booking, Notice(reference=booking.reference, kind="new")])
            return booking
        except IntegrityError:
            return None

    async def lookup(self, reference: str) -> Booking | None:
        async with self.sessions() as session:
            return await session.scalar(select(Booking).where(Booking.reference == reference))

    async def change(
        self, reference: str, target: str, client: int | None = None,
    ) -> Booking | None:
        """Apply a valid status transition and enqueue the corresponding notification."""
        predicates = [
            Booking.reference == reference,
            Booking.status.in_(("new",) if target == "confirmed" else ACTIVE),
        ]
        if client is not None:
            predicates.append(Booking.client == client)
        async with self.sessions.begin() as session:
            booking = await session.scalar(
                update(Booking).where(*predicates).values(status=target).returning(Booking)
            )
            if booking:
                session.add(Notice(reference=reference, kind=target))
        return booking

    async def list_bookings(self, page: int) -> list[Booking]:
        async with self.sessions() as session:
            result = await session.scalars(
                select(Booking).order_by(Booking.id.desc()).offset(page * 8).limit(9)
            )
            return list(result)

    async def modify(self, day: str, hour: str, available: bool, now: datetime) -> bool:
        async with self.sessions.begin() as session:
            if day not in days(now) or not upcoming(day, hour, now):
                return False
            if not available and hour not in (await free_schedule(session, now)).get(day, []):
                return False
            await session.merge(ScheduleOverride(day=day, hour=hour, available=available))
        return True

    async def close_day(self, day: str, now: datetime) -> None:
        """Close the default hours and any hours added by the manager."""
        if day not in days(now):
            return
        async with self.sessions.begin() as session:
            existing = (await session.scalars(
                select(ScheduleOverride.hour).where(ScheduleOverride.day == day)
            )).all()
            for hour in set(existing).union(HOURS):
                await session.merge(ScheduleOverride(day=day, hour=hour, available=False))

    async def restore(self, reset: bool = False) -> None:
        async with self.sessions.begin() as session:
            await session.execute(delete(ScheduleOverride))
            if reset:
                for model in (Notice, Booking, Dialog):
                    await session.execute(delete(model))

    async def stats(self) -> dict[str, int]:
        async with self.sessions() as session:
            return dict((await session.execute(
                select(Booking.status, func.count()).group_by(Booking.status)
            )).all())

    async def seen(self, update_id: int) -> bool:
        async with self.sessions() as session:
            return await session.get(TelegramUpdate, update_id) is not None

    async def mark_seen(self, update_id: int, now: int) -> None:
        async with self.sessions.begin() as session:
            await session.merge(TelegramUpdate(id=update_id, timestamp=now))
            if update_id % 100 == 0:
                await session.execute(delete(TelegramUpdate).where(
                    TelegramUpdate.timestamp < now - 7 * 86400
                ))

    async def pending(self, now: int) -> list[tuple[Notice, Booking]]:
        async with self.sessions() as session:
            result = await session.execute(
                select(Notice, Booking).join(Booking, Notice.reference == Booking.reference)
                .where(Notice.due <= now).order_by(Notice.id).limit(20)
            )
            return [(notice, booking) for notice, booking in result]

    async def finish_notice(self, notice: Notice, due: int | None = None) -> None:
        async with self.sessions.begin() as session:
            if due is None:
                await session.execute(delete(Notice).where(Notice.id == notice.id))
            else:
                await session.execute(
                    update(Notice).where(Notice.id == notice.id)
                    .values(retries=notice.retries + 1, due=due)
                )


def elapsed(now: datetime):
    day, hour = now.date().isoformat(), now.strftime("%H:%M")
    return or_(Booking.day < day, and_(Booking.day == day, Booking.hour <= hour))
