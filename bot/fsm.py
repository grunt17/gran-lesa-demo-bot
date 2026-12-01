"""Aiogram FSM storage backed by the same database as bookings."""
import json
from dataclasses import astuple
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey

from .db import Dialog, Store


class DatabaseFSM(BaseStorage):
    def __init__(self, store: Store) -> None:
        self.store = store

    @staticmethod
    def key(key: StorageKey) -> str:
        return json.dumps(astuple(key), separators=(",", ":"), ensure_ascii=False)

    async def set_state(self, key: StorageKey, state: State | str | None = None) -> None:
        async with self.store.sessions.begin() as session:
            row = await session.get(Dialog, self.key(key))
            name = state.state if isinstance(state, State) else state
            if row:
                row.state = name
            elif name is not None:
                session.add(Dialog(key=self.key(key), state=name, payload="{}"))

    async def get_state(self, key: StorageKey) -> str | None:
        async with self.store.sessions() as session:
            row = await session.get(Dialog, self.key(key))
            return row.state if row else None

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        async with self.store.sessions.begin() as session:
            row = await session.get(Dialog, self.key(key))
            payload = json.dumps(data, ensure_ascii=False)
            if row and not data and not row.state:
                await session.delete(row)
            elif row:
                row.payload = payload
            elif data:
                session.add(Dialog(key=self.key(key), state=None, payload=payload))

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self.store.sessions() as session:
            row = await session.get(Dialog, self.key(key))
            return json.loads(row.payload) if row else {}

    async def close(self) -> None:
        """The application owns the database connection pool."""
