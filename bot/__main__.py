"""Application entry points for local polling and the Render HTTPS webhook."""
import asyncio
import hmac
import logging
import os
import time
from contextlib import suppress

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery, Message, Update
from pydantic import ValidationError

from . import admin, client
from .config import Settings
from .db import Store
from .fsm import DatabaseFSM

LOG = logging.getLogger(__name__)
FEED = web.AppKey("feed", object)
STORE = web.AppKey("store", Store)
BOT = web.AppKey("bot", Bot)
SECRET = web.AppKey("secret", str)


def make_dispatcher(store: Store, settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher(storage=DatabaseFSM(store), store=store, settings=settings)
    dispatcher.include_routers(admin.router, client.router)
    fallback = Router(name="fallback")

    @fallback.callback_query(F.message.chat.type == "private")
    async def expired(query: CallbackQuery) -> None:
        await client.acknowledge(query, "Эта кнопка устарела. Откройте /start или /admin.", show_alert=True)

    @fallback.message(F.chat.type == "private")
    async def unknown(message: Message) -> None:
        await message.answer(
            "Продолжите с помощью кнопок или откройте /start.",
            reply_markup=client.keyboard([client.MENU]),
        )

    dispatcher.include_router(fallback)
    return dispatcher


async def configure(bot: Bot, store: Store, settings: Settings) -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="my", description="Моя запись"),
    ])
    await bot.set_my_description(
        "Демонстрационный бот строительной компании «Грань Леса». "
        "Выберите свободное время консультации и оформите тестовую заявку."
    )
    await bot.set_my_short_description("Грань Леса · Демонстрационная запись на консультацию")
    await bot.set_my_name("Грань Леса | Консультация")
    admin_id = await admin.owner(store, settings)
    if admin_id:
        await commands_for_admin(bot, admin_id)


async def commands_for_admin(bot: Bot, admin_id: int) -> None:
    from aiogram.exceptions import TelegramBadRequest

    with suppress(TelegramBadRequest):
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="my", description="Моя запись"),
            BotCommand(command="admin", description="Панель администратора"),
        ], scope=BotCommandScopeChat(chat_id=admin_id))


async def notice_worker(bot: Bot, store: Store, settings: Settings) -> None:
    while True:
        try:
            await admin.deliver_notices(bot, store, settings)
        except Exception as exc:
            LOG.warning("Notification loop will retry (%s)", type(exc).__name__)
        await asyncio.sleep(2)


async def register_webhook(bot: Bot, dispatcher: Dispatcher, settings: Settings) -> None:
    """Keep the HTTP service available while waiting out transient Telegram failures."""
    while True:
        try:
            await bot.set_webhook(
                settings.webhook_url, secret_token=settings.webhook_secret,
                allowed_updates=dispatcher.resolve_used_update_types(), max_connections=1,
            )
        except TelegramRetryAfter as error:
            LOG.warning("Telegram webhook registration rate-limited for %d s", error.retry_after)
            await asyncio.sleep(max(1, error.retry_after))
        except TelegramNetworkError:
            LOG.warning("Telegram webhook registration will retry in 5 s")
            await asyncio.sleep(5)
        else:
            LOG.info("Webhook registered")
            return


async def handle_webhook(request: web.Request) -> web.Response:
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode()
    if not hmac.compare_digest(supplied, request.app[SECRET].encode()):
        raise web.HTTPUnauthorized()
    bot = request.app[BOT]
    try:
        update = Update.model_validate(await request.json(), context={"bot": bot})
    except (ValueError, ValidationError, TypeError):
        raise web.HTTPBadRequest() from None
    try:
        await request.app[FEED](update)
    except Exception as exc:
        LOG.warning("Webhook update %d will retry (%s)", update.update_id, type(exc).__name__)
        raise web.HTTPServiceUnavailable() from None
    return web.json_response({"ok": True})


async def health(request: web.Request) -> web.Response:
    from sqlalchemy import text

    try:
        async with asyncio.timeout(4), request.app[STORE].engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception:
        raise web.HTTPServiceUnavailable() from None
    return web.json_response({"status": "ok"})


def create_app(bot: Bot, dispatcher: Dispatcher, store: Store, settings: Settings) -> web.Application:
    app = web.Application(client_max_size=1024 * 1024)
    app[BOT] = bot
    app[STORE] = store
    app[SECRET] = settings.webhook_secret
    serial = asyncio.Lock()

    async def feed(update: Update) -> None:
        async with serial:
            if await store.seen(update.update_id):
                return
            await dispatcher.feed_update(bot, update)
            await store.mark_seen(update.update_id, int(time.time()))

    app[FEED] = feed
    app.router.add_get("/health", health)
    app.router.add_post("/telegram", handle_webhook)
    return app


async def run() -> None:
    settings = Settings.from_env()
    bot = Bot(settings.token)
    store = Store(settings.database)
    runner = None
    worker = None
    try:
        await store.open()
        dispatcher = make_dispatcher(store, settings)
        if os.getenv("BOT_CONFIGURE_PROFILE") == "1":
            await configure(bot, store, settings)
        if settings.mode == "polling":
            if (await bot.get_webhook_info()).url:
                raise ValueError("The token already has a webhook. Stop cloud service before polling.")
            worker = asyncio.create_task(notice_worker(bot, store, settings))
            await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)
            return
        runner = web.AppRunner(create_app(bot, dispatcher, store, settings), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", settings.port).start()
        worker = asyncio.create_task(notice_worker(bot, store, settings))
        await register_webhook(bot, dispatcher, settings)
        await asyncio.Event().wait()
    finally:
        if worker:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        if runner:
            await runner.cleanup()
        await store.engine.dispose()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as error:
        LOG.error("Bot startup stopped (%s). Check environment and connectivity.", type(error).__name__)
        raise SystemExit(1) from None
