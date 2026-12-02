"""Private manager panel and durable notification delivery."""
import hmac
import logging
import re
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .client import MENU, acknowledge, card, grid, keyboard
from .config import Settings
from .db import ACTIVE, STATUS, Booking, Store
from .schedule import clock, days, label

router = Router(name="admin")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
PANEL = ("← Панель администратора", "admin:panel")
LOG = logging.getLogger(__name__)


class Manager(StatesGroup):
    add = State()


async def owner(store: Store, settings: Settings) -> int | None:
    configured = settings.admin_id or await store.get_setting("admin")
    return int(configured) if configured else None


def panel():
    return keyboard(
        [("📋 Все заявки", "admin:list:0"), ("📅 Расписание", "admin:schedule")],
        [("➕ Добавить окошко", "admin:add"), ("➖ Удалить окошко", "admin:remove")],
        [("📊 Статистика", "admin:stats")],
        [("🔄 Сброс демонстрационных данных", "admin:reset")], [MENU],
    )


def actions(booking: Booking, admin_id: int):
    buttons = []
    if booking.status == "new":
        buttons.append([("✅ Подтвердить", f"admin:yes:{booking.reference}")])
    if booking.status in ACTIVE:
        buttons.append([("❌ Отклонить", f"admin:no:{booking.reference}")])
    if booking.client != admin_id:
        url = f"https://t.me/{booking.username}" if booking.username else f"tg://user?id={booking.client}"
        buttons.append([("💬 Связаться с клиентом", url)])
    return keyboard(*buttons, [PANEL])


def manager_card(booking: Booking, title: str = "Заявка на консультацию") -> str:
    sender = f"@{booking.username}" if booking.username else "Без username"
    source = "Сайт" if booking.source == "website" else "Telegram"
    details = card(booking).split("\n\n", 1)[1]
    return (
        f"{title}\n\nНомер заявки: #{booking.id:04d}\n{details}\n"
        f"Telegram: {sender}\nИсточник: {source}\nСтатус: {STATUS[booking.status]}"
    )


async def post_card(bot: Bot, admin_id: int, booking: Booking, title: str) -> None:
    try:
        await bot.send_message(admin_id, manager_card(booking, title), reply_markup=actions(booking, admin_id))
    except TelegramBadRequest:
        # Some privacy settings prevent a Telegram ID link in inline buttons.
        buttons = actions(booking, admin_id)
        buttons.inline_keyboard = [
            row for row in buttons.inline_keyboard if not (row[0].url or "").startswith("tg://")
        ]
        await bot.send_message(admin_id, manager_card(booking, title), reply_markup=buttons)


@router.message(Command("setup"))
async def setup(
    message: Message, command: CommandObject, store: Store, settings: Settings,
) -> None:
    if await owner(store, settings):
        await message.answer("Администратор уже назначен.")
        return
    supplied = (command.args or "").encode()
    if not settings.setup_code or not hmac.compare_digest(supplied, settings.setup_code.encode()):
        await message.answer("Доступ к настройке закрыт.")
        return
    if await store.claim_admin(message.from_user.id):
        await message.delete()
        await message.answer("Вы назначены администратором.", reply_markup=panel())


@router.message(Command("admin"))
async def admin(message: Message, store: Store, settings: Settings, state: FSMContext) -> None:
    if message.from_user.id != await owner(store, settings):
        await message.answer("Команда доступна администратору.")
        return
    await state.set_state(None)
    await message.answer("Панель администратора", reply_markup=panel())


async def show_schedule(message: Message, store: Store, settings: Settings) -> None:
    schedule = await store.schedule(clock(settings.timezone))
    lines = [f"{label(day)} — {', '.join(hours) or 'нет свободных окон'}" for day, hours in schedule.items()]
    await message.answer(
        "📅 Свободные окна (МСК)\n\n" + "\n".join(lines),
        reply_markup=keyboard(
            [("Закрыть дату", "admin:close"), ("Восстановить расписание", "admin:restore")],
            [PANEL],
        ),
    )


async def show_list(message: Message, store: Store, page: int) -> None:
    listings = await store.list_bookings(page)
    rows = [
        [(f"#{item.id:04d} · {label(item.day)} {item.hour} · {STATUS[item.status]}",
          f"admin:view:{item.reference}")]
        for item in listings[:8]
    ]
    pages = []
    if page:
        pages.append(("← Назад", f"admin:list:{page - 1}"))
    if len(listings) > 8:
        pages.append(("Вперёд →", f"admin:list:{page + 1}"))
    if pages:
        rows.append(pages)
    await message.answer("📋 Все заявки" if listings else "На этой странице заявок нет.",
                         reply_markup=keyboard(*rows, [PANEL]))


@router.callback_query(F.data.startswith("admin:"))
async def manage(
    query: CallbackQuery, store: Store, settings: Settings, state: FSMContext, bot: Bot,
) -> None:
    admin_id = await owner(store, settings)
    if query.from_user.id != admin_id:
        await acknowledge(query, "Доступ закрыт.", show_alert=True)
        return
    await acknowledge(query)
    _, action, *args = query.data.split(":")
    message = query.message
    now = clock(settings.timezone)
    if action == "panel":
        await state.set_state(None)
        await message.answer("Панель администратора", reply_markup=panel())
    elif action == "list" and len(args) == 1 and args[0].isdigit():
        await show_list(message, store, min(int(args[0]), 10000))
    elif action in {"view", "yes", "no"} and len(args) == 1:
        target = {"yes": "confirmed", "no": "rejected"}.get(action)
        booking = await store.change(args[0], target) if target else await store.lookup(args[0])
        if booking:
            await post_card(bot, admin_id, booking, "Статус обновлён" if target else "Заявка на консультацию")
        else:
            await message.answer("Заявка отсутствует или уже обработана.", reply_markup=keyboard([PANEL]))
    elif action == "schedule":
        await show_schedule(message, store, settings)
    elif action in {"add", "remove", "close"}:
        free = await store.schedule(now)
        choices = [
            (label(day), f"admin:{action}-day:{day}") for day in days(now)
            if action != "remove" or free[day]
        ]
        await message.answer(
            "Выберите дату." if choices else "Свободных окон для удаления нет.",
            reply_markup=keyboard(*grid(choices, 2), [PANEL]),
        )
    elif action in {"add-day", "remove-day", "close-day"} and len(args) == 1 and args[0] in days(now):
        day = args[0]
        if action == "add-day":
            await state.update_data(manager_day=day)
            await state.set_state(Manager.add)
            await message.answer(f"Введите время для {label(day)} в формате ЧЧ:ММ (МСК).",
                                 reply_markup=keyboard([PANEL]))
        elif action == "remove-day":
            free = (await store.schedule(now))[day]
            choices = [(hour, f"admin:drop:{day}:{hour}") for hour in free]
            await message.answer(
                "Выберите свободное окно." if choices else "Свободных окон на эту дату нет.",
                reply_markup=keyboard(*grid(choices), [PANEL]),
            )
        else:
            await message.answer(
                f"Закрыть {label(day)} для новых записей? Существующие заявки сохранятся.",
                reply_markup=keyboard([("Закрыть дату", f"admin:close-ok:{day}")], [PANEL]),
            )
    elif action == "drop" and len(args) == 3:
        hour = ":".join(args[1:])
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", hour):
            return
        removed = await store.modify(args[0], hour, False, now)
        await message.answer("Окно удалено." if removed else "Окно уже недоступно.", reply_markup=panel())
    elif action == "close-ok" and len(args) == 1 and args[0] in days(now):
        await store.close_day(args[0], now)
        await message.answer(f"Дата {label(args[0])} закрыта для новых записей.", reply_markup=panel())
    elif action == "restore":
        await store.restore()
        await message.answer("Стандартное расписание восстановлено. Заявки сохранены.", reply_markup=panel())
    elif action == "stats":
        stats = await store.stats()
        free = await store.schedule(now)
        await message.answer(
            f"📊 Статистика\n\nВсего заявок: {sum(stats.values())}\n"
            f"Новых: {stats.get('new', 0)}\nПодтверждённых: {stats.get('confirmed', 0)}\n"
            f"Отменённых и отклонённых: {stats.get('cancelled', 0) + stats.get('rejected', 0)}\n"
            f"Свободных окон сегодня: {len(free[now.date().isoformat()])}",
            reply_markup=keyboard([PANEL]),
        )
    elif action == "reset":
        from uuid import uuid4

        confirmation = uuid4().hex
        await state.update_data(reset_confirmation=confirmation)
        await message.answer(
            "Удалить все тестовые заявки и восстановить расписание?",
            reply_markup=keyboard([("Да, сбросить данные", f"admin:reset-ok:{confirmation}")], [PANEL]),
        )
    elif action == "reset-ok" and args == [(await state.get_data()).get("reset_confirmation")]:
        await store.restore(reset=True)
        await message.answer("Заявки и статистика очищены. Расписание восстановлено.", reply_markup=panel())


@router.message(Manager.add, F.text)
async def add_time(message: Message, state: FSMContext, store: Store, settings: Settings) -> None:
    if message.from_user.id != await owner(store, settings):
        return
    hour = message.text.strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", hour):
        await message.answer("Введите время в формате ЧЧ:ММ, например 18:30.")
        return
    day = (await state.get_data()).get("manager_day", "")
    if await store.modify(day, hour, True, clock(settings.timezone)):
        await state.set_state(None)
        await message.answer(f"Окно {label(day)} в {hour} добавлено.", reply_markup=panel())
    else:
        await message.answer("Это время уже прошло или выходит за пределы расписания.",
                             reply_markup=keyboard([PANEL]))


async def deliver_notices(bot: Bot, store: Store, settings: Settings) -> None:
    """Retry temporary Telegram delivery failures from durable storage."""
    admin_id = await owner(store, settings)
    now = int(time.time())
    for notice, booking in await store.pending(now):
        try:
            if notice.kind in {"new", "cancelled"}:
                if not admin_id:
                    continue
                title = "🔔 Новая демонстрационная заявка" if notice.kind == "new" else "Клиент отменил заявку"
                await post_card(bot, admin_id, booking, title)
            else:
                status = (
                    "✅ Менеджер подтвердил вашу демонстрационную запись."
                    if notice.kind == "confirmed" else "Менеджер отклонил вашу демонстрационную запись."
                )
                await bot.send_message(
                    booking.client, f"{status}\n{label(booking.day)} в {booking.hour} (МСК).",
                    reply_markup=keyboard([MENU]),
                )
        except TelegramRetryAfter as exc:
            await store.finish_notice(notice, now + exc.retry_after)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            # Keep manager notifications queued in case they have yet to start the bot.
            if notice.kind in {"new", "cancelled"}:
                await store.finish_notice(notice, now + 300)
            else:
                await store.finish_notice(notice)
            LOG.warning("Telegram notice unavailable (%s)", type(exc).__name__)
        except Exception as exc:
            LOG.warning("Telegram notice will retry (%s)", type(exc).__name__)
            await store.finish_notice(notice, now + min(300, 2 ** min(notice.retries + 1, 9)))
        else:
            await store.finish_notice(notice)
