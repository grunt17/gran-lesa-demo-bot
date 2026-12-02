"""Exercise Telegram handlers and persistence with a recording Bot API transport."""
import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, SendMessage, SetWebhook

from bot.__main__ import create_app, make_dispatcher, register_webhook
from bot.admin import deliver_notices
from bot.config import PROJECTS, SITE, Settings
from bot.db import Store
from bot.schedule import clock, days


def fake_token() -> str:
    return "123456789:" + "x" * 35


class Recorder(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls = []
        self.expire_next_callback = False
        self.rate_limit_registration = False

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if self.rate_limit_registration and isinstance(method, SetWebhook):
            self.rate_limit_registration = False
            raise TelegramRetryAfter(method, "Too Many Requests", retry_after=7)
        if self.expire_next_callback and isinstance(method, AnswerCallbackQuery):
            self.expire_next_callback = False
            raise TelegramBadRequest(
                method, "Bad Request: query is too old and response timeout expired or query ID is invalid"
            )
        return True

    async def stream_content(self, *args, **kwargs):
        for chunk in ():
            yield chunk

    def last(self, chat: int) -> SendMessage:
        return next(
            call for call in reversed(self.calls)
            if isinstance(call, SendMessage) and call.chat_id == chat
        )

    def buttons(self, chat: int) -> list:
        return [button for row in self.last(chat).reply_markup.inline_keyboard for button in row]


class RegistrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_respects_webhook_rate_limit(self) -> None:
        settings = Settings(
            fake_token(), 1, "", "webhook", "sqlite+aiosqlite:///:memory:",
            ZoneInfo("Europe/Moscow"), "https://example.test/telegram", "s" * 24, 10000,
        )
        recorder = Recorder()
        recorder.rate_limit_registration = True
        bot = Bot(settings.token, session=recorder)
        dispatcher = SimpleNamespace(resolve_used_update_types=lambda: ["message"])
        with patch("bot.__main__.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await register_webhook(bot, dispatcher, settings)
        sleep.assert_awaited_once_with(7)
        self.assertEqual(len(recorder.calls), 2)


class StoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_atomic_booking_restart_and_reset(self) -> None:
        zone = ZoneInfo("Europe/Moscow")
        now = datetime(2030, 5, 5, 10, 30, tzinfo=zone)
        with tempfile.TemporaryDirectory() as temporary:
            uri = "sqlite+aiosqlite:///" + (Path(temporary) / "test.sqlite3").as_posix()
            store = Store(uri)
            await store.open()
            try:
                free = await store.schedule(now)
                self.assertEqual(len(free), 14)
                today = next(iter(free))
                self.assertEqual(free[today][0], "11:00")
                self.assertTrue(await store.modify(today, "18:30", True, now))
                self.assertTrue(await store.modify(today, "13:00", False, now))
                reservation = dict(
                    reference="a" * 32, client=1, username="", name="Тест",
                    phone="Тестовый номер", day=today, hour="12:00",
                    topic="Проект", source="website",
                )
                first, second = await asyncio.gather(
                    store.create(reservation, now),
                    store.create(dict(reservation, reference="b" * 32, client=2), now),
                )
                self.assertEqual(sum(bool(value) for value in (first, second)), 1)
                booking = first or second
                self.assertIsNone(await store.change(booking.reference, "cancelled", 3))
                self.assertNotIn("12:00", (await store.schedule(now))[today])
                await store.engine.dispose()
                await store.open()
                self.assertIsNotNone(await store.active(booking.client, now))
                self.assertIsNotNone(await store.change(booking.reference, "rejected"))
                self.assertIn("12:00", (await store.schedule(now))[today])
                await store.close_day(today, now)
                self.assertEqual((await store.schedule(now))[today], [])
                await store.restore(reset=True)
                self.assertIn("13:00", (await store.schedule(now))[today])
                self.assertEqual(await store.stats(), {})
            finally:
                await store.engine.dispose()


class FlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_checkout_manager_actions_and_webhook(self) -> None:
        zone = ZoneInfo("Europe/Moscow")
        settings = Settings(
            fake_token(), 1, "", "webhook", "sqlite+aiosqlite:///:memory:", zone,
            "https://example.test/telegram", "s" * 24, 10000,
        )
        store = Store(settings.database)
        await store.open()
        self.addAsyncCleanup(store.engine.dispose)
        recorder = Recorder()
        bot = Bot(settings.token, session=recorder)
        dispatcher = make_dispatcher(store, settings)
        app = create_app(bot, dispatcher, store, settings)
        api = TestClient(TestServer(app))
        await api.start_server()
        self.addAsyncCleanup(api.close)
        sequence = 0

        async def send(user: int, value: str, callback: bool = False) -> dict:
            nonlocal sequence
            sequence += 1
            account = {"id": user, "is_bot": False, "first_name": "Тест"}
            message = {"message_id": sequence, "date": 1, "chat": {"id": user, "type": "private"}}
            payload = {"update_id": sequence}
            if callback:
                payload["callback_query"] = {
                    "id": str(sequence), "from": account, "chat_instance": str(user),
                    "message": message, "data": value,
                }
            else:
                message.update({"text": value, "from": account})
                if value.startswith("/"):
                    message["entities"] = [
                        {"offset": 0, "length": len(value.split()[0]), "type": "bot_command"}
                    ]
                payload["message"] = message
            async with api.post("/telegram", json=payload, headers={
                "X-Telegram-Bot-Api-Secret-Token": settings.webhook_secret
            }) as response:
                self.assertEqual(response.status, 200)
            return payload

        async with api.get("/health") as response:
            self.assertEqual(await response.json(), {"status": "ok"})
        async with api.post("/telegram", json={}) as response:
            self.assertEqual(response.status, 401)
        async with api.post("/telegram", json={}, headers={
            "X-Telegram-Bot-Api-Secret-Token": settings.webhook_secret,
        }) as response:
            self.assertEqual(response.status, 400)

        client = 42
        payload = await send(client, "/start website")
        start_card = recorder.calls[-1]
        self.assertIn(SITE, [row[0].url for row in start_card.reply_markup.inline_keyboard])
        before_duplicate = len(recorder.calls)
        async with api.post("/telegram", json=payload, headers={
            "X-Telegram-Bot-Api-Secret-Token": settings.webhook_secret
        }) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(len(recorder.calls), before_duplicate)
        await send(client, "projects", True)
        self.assertIn(PROJECTS, [button.url for button in recorder.buttons(client)])
        await send(client, "/admin")
        self.assertIn("доступна администратору", recorder.last(client).text)
        await send(client, "book", True)
        day = days(clock(zone))[1]
        await send(client, f"day:{day}", True)
        await send(client, f"hour:{day}:14:00", True)
        await send(client, "Александр")
        recorder.expire_next_callback = True
        await send(client, "phone:test", True)
        await send(client, "topic:4", True)
        await send(client, "Можно посмотреть готовый проект?")
        self.assertIn("Тестовый номер", recorder.last(client).text)
        approval = next(button.callback_data for button in recorder.buttons(client) if button.callback_data.startswith("save:"))
        await send(client, approval, True)
        self.assertIn("успешно записались", recorder.last(client).text)
        booking = await store.active(client, clock(zone))
        self.assertEqual(booking.source, "website")
        await deliver_notices(bot, store, settings)
        self.assertIn("Новая демонстрационная заявка", recorder.last(1).text)
        self.assertIn("Без username", recorder.last(1).text)
        self.assertIn("Источник: Сайт", recorder.last(1).text)
        await send(client, f"admin:yes:{booking.reference}", True)
        self.assertEqual((await store.lookup(booking.reference)).status, "new")
        await send(1, f"admin:yes:{booking.reference}", True)
        await deliver_notices(bot, store, settings)
        self.assertIn("Менеджер подтвердил", recorder.last(client).text)
        await send(client, "/my")
        self.assertIn("Подтверждена менеджером", recorder.last(client).text)
        await send(1, f"admin:no:{booking.reference}", True)
        await deliver_notices(bot, store, settings)
        self.assertIn("Менеджер отклонил", recorder.last(client).text)
        self.assertIn("14:00", (await store.schedule(clock(zone)))[day])
        await send(1, "/admin")
        await send(1, "admin:stats", True)
        self.assertIn("Всего заявок: 1", recorder.last(1).text)
        await send(1, "admin:reset", True)
        confirmation = recorder.buttons(1)[0].callback_data
        self.assertEqual(sum((await store.stats()).values()), 1)
        await send(1, confirmation, True)
        self.assertEqual(await store.stats(), {})
        await send(1, confirmation, True)
        self.assertEqual(await store.stats(), {})
