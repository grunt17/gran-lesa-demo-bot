"""Client menu and consultation flow."""
import re
from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
    Message, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)

from .config import PHOTO, PROJECTS, SITE, Settings
from .db import STATUS, Booking, Store
from .schedule import clock, label

WELCOME = (
    "Добро пожаловать в строительную компанию «Грань Леса»!\n\n"
    "Проектируем и строим дома, в которых хочется жить.\n\n"
    "Вы можете записаться на консультацию, ознакомиться с нашими проектами "
    "или посетить официальный сайт.\n\n"
    "Демонстрационная версия. Записи являются тестовыми."
)
TOPICS = (
    "Строительство дома", "Индивидуальное проектирование", "Стоимость строительства",
    "Выбор готового проекта", "Другой вопрос",
)
TEST_PHONE = "Тестовый номер"
MENU = ("🏠 Главное меню", "menu")
MINE = ("📋 Моя запись", "mine")
CANCEL = ("❌ Отменить", "abort")
router = Router(name="client")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


class Consultation(StatesGroup):
    day = State()
    hour = State()
    name = State()
    phone = State()
    phone_text = State()
    topic = State()
    question = State()
    confirm = State()


async def acknowledge(
    query: CallbackQuery, text: str | None = None, *, show_alert: bool = False,
) -> None:
    """A delayed webhook can still handle an action whose Telegram popup expired."""
    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramBadRequest as error:
        detail = error.message.casefold()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise


def keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=name, url=action)
            if action.startswith(("https://", "tg://"))
            else InlineKeyboardButton(text=name, callback_data=action)
            for name, action in row
        ]
        for row in rows
    ])


def grid(items: list[tuple[str, str]], width: int = 3) -> list[list[tuple[str, str]]]:
    return [items[index:index + width] for index in range(0, len(items), width)]


def menu() -> InlineKeyboardMarkup:
    return keyboard(
        [("📅 Записаться на консультацию", "book")],
        [("🏡 Наши проекты", "projects")],
        [("🌐 Официальный сайт", SITE)],
    )


def booking_buttons(reference: str) -> InlineKeyboardMarkup:
    return keyboard([MINE], [("❌ Отменить запись", f"cancel:{reference}")], [MENU])


def card(data: dict | Booking) -> str:
    fields = ("name", "phone", "day", "hour", "topic")
    values = data if isinstance(data, dict) else {key: getattr(data, key) for key in fields}
    name, phone, day, hour, topic = (values[key] for key in fields)
    return (
        f"📋 Ваша заявка\n\nИмя: {name}\nТелефон: {phone}\nДата: {label(day)}"
        f"\nВремя: {hour} (МСК)\nТема: {topic}"
    )


async def welcome(message: Message) -> None:
    if PHOTO.is_file():
        try:
            await message.answer_photo(FSInputFile(PHOTO), caption=WELCOME, reply_markup=menu())
            return
        except TelegramBadRequest:
            pass
    await message.answer(WELCOME, reply_markup=menu())


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, state: FSMContext) -> None:
    data = await state.get_data()
    if command.args == "website":
        await state.update_data(source="website")
    elif not data.get("source"):
        await state.update_data(source="telegram")
    await welcome(message)


async def reset_flow(state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    await state.set_data({"source": data.get("source", "telegram")})


@router.callback_query(F.data.in_({"menu", "abort"}))
async def back(query: CallbackQuery, state: FSMContext) -> None:
    await acknowledge(query)
    await reset_flow(state)
    await welcome(query.message)


@router.callback_query(F.data == "projects")
async def projects(query: CallbackQuery) -> None:
    await acknowledge(query)
    await query.message.answer(
        "Ознакомьтесь с нашими проектами современных загородных домов. "
        "Найдите архитектурное решение, которое подойдет именно вам.",
        reply_markup=keyboard([("🏡 Смотреть проекты", PROJECTS)], [MENU]),
    )


async def show_dates(message: Message, state: FSMContext, store: Store, settings: Settings) -> None:
    free = await store.schedule(clock(settings.timezone))
    await state.set_state(Consultation.day)
    buttons = grid([(label(day), f"day:{day}") for day, hours in free.items() if hours], 2)
    if not buttons:
        await message.answer("На ближайшие 14 дней свободных окон нет.", reply_markup=keyboard([MENU]))
        return
    await message.answer("Выберите дату консультации. Время московское.", reply_markup=keyboard(*buttons, [CANCEL]))


@router.callback_query(F.data == "book")
async def begin(query: CallbackQuery, state: FSMContext, store: Store, settings: Settings) -> None:
    await acknowledge(query)
    existing = await store.active(query.from_user.id, clock(settings.timezone))
    if existing:
        await query.message.answer(card(existing), reply_markup=booking_buttons(existing.reference))
        return
    await reset_flow(state)
    await state.update_data(reference=uuid4().hex)
    await show_dates(query.message, state, store, settings)


@router.callback_query(F.data == "dates", StateFilter(Consultation.hour, Consultation.confirm))
async def dates(query: CallbackQuery, state: FSMContext, store: Store, settings: Settings) -> None:
    await acknowledge(query)
    await show_dates(query.message, state, store, settings)


@router.callback_query(F.data.regexp(r"^day:\d{4}-\d{2}-\d{2}$"), Consultation.day)
async def select_day(query: CallbackQuery, state: FSMContext, store: Store, settings: Settings) -> None:
    day = query.data[4:]
    hours = (await store.schedule(clock(settings.timezone))).get(day, [])
    if not hours:
        await acknowledge(query, "Эта дата уже недоступна.", show_alert=True)
        return
    await acknowledge(query)
    await state.update_data(day=day)
    await state.set_state(Consultation.hour)
    await query.message.answer(
        f"Выберите время на {label(day)} (МСК).",
        reply_markup=keyboard(*grid([(hour, f"hour:{day}:{hour}") for hour in hours]), [("← К датам", "dates"), CANCEL]),
    )


@router.callback_query(F.data.regexp(r"^hour:\d{4}-\d{2}-\d{2}:\d{2}:\d{2}$"), Consultation.hour)
async def select_hour(query: CallbackQuery, state: FSMContext, store: Store, settings: Settings) -> None:
    _, day, hour = query.data.split(":", 2)
    data = await state.get_data()
    hours = (await store.schedule(clock(settings.timezone))).get(day, [])
    if data.get("day") != day or hour not in hours:
        await acknowledge(query, "Это время уже недоступно.", show_alert=True)
        return
    await acknowledge(query)
    await state.update_data(hour=hour)
    await state.set_state(Consultation.name)
    await query.message.answer("Как к вам обращаться? Можно указать вымышленное имя.", reply_markup=keyboard([CANCEL]))


@router.message(Consultation.name, F.text)
async def name(message: Message, state: FSMContext) -> None:
    value = " ".join(message.text.split())
    if not 2 <= len(value) <= 80:
        await message.answer("Введите имя длиной от 2 до 80 символов.")
        return
    await state.update_data(name=value)
    await state.set_state(Consultation.phone)
    await message.answer(
        "Укажите телефон. Для демонстрации выберите тестовый номер.",
        reply_markup=keyboard(
            [("🧪 Тестовый номер", "phone:test")],
            [("⌨️ Ввести вручную", "phone:manual"), ("📱 Поделиться контактом", "phone:contact")],
            [CANCEL],
        ),
    )


async def show_topics(message: Message, state: FSMContext) -> None:
    await state.set_state(Consultation.topic)
    await message.answer(
        "Выберите тему консультации.",
        reply_markup=keyboard(*[[(name, f"topic:{index}")] for index, name in enumerate(TOPICS)], [CANCEL]),
    )


@router.callback_query(F.data.in_({"phone:test", "phone:manual", "phone:contact"}), Consultation.phone)
async def phone_option(query: CallbackQuery, state: FSMContext) -> None:
    await acknowledge(query)
    action = query.data.split(":")[1]
    if action == "test":
        await state.update_data(phone=TEST_PHONE)
        await show_topics(query.message, state)
        return
    await state.set_state(Consultation.phone_text)
    if action == "manual":
        await query.message.answer("Введите номер от 7 до 15 цифр, например +7 000 000-00-00.", reply_markup=keyboard([CANCEL]))
    else:
        await query.message.answer(
            "Контакт увидит администратор демонстрации. Можно выбрать тестовый номер.",
            reply_markup=ReplyKeyboardMarkup(keyboard=[
                [KeyboardButton(text="Поделиться моим контактом", request_contact=True)],
                [KeyboardButton(text=TEST_PHONE)],
            ], resize_keyboard=True, one_time_keyboard=True),
        )


@router.message(StateFilter(Consultation.phone, Consultation.phone_text), F.text | F.contact)
async def phone_value(message: Message, state: FSMContext) -> None:
    if message.contact:
        if message.contact.user_id != message.from_user.id:
            await message.answer("Поделитесь своим контактом или используйте тестовый номер.")
            return
        value = message.contact.phone_number
    else:
        value = message.text.strip()
    if value.casefold() == TEST_PHONE.casefold():
        value = TEST_PHONE
    else:
        value = re.sub(r"[\s()-]", "", value)
        if not re.fullmatch(r"\+?[0-9]{7,15}", value):
            await message.answer("Введите от 7 до 15 цифр или напишите «Тестовый номер».")
            return
    await state.update_data(phone=value)
    await message.answer("Номер добавлен.", reply_markup=ReplyKeyboardRemove())
    await show_topics(message, state)


async def show_confirmation(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.set_state(Consultation.confirm)
    await message.answer(
        card(data),
        reply_markup=keyboard([("✅ Подтвердить запись", f"save:{data['reference']}")],
                              [("✏️ Изменить данные", "edit"), CANCEL]),
    )


@router.callback_query(F.data.regexp(r"^topic:[0-4]$"), Consultation.topic)
async def topic(query: CallbackQuery, state: FSMContext) -> None:
    await acknowledge(query)
    selection = int(query.data[-1])
    if selection == len(TOPICS) - 1:
        await state.set_state(Consultation.question)
        await query.message.answer("Опишите свой вопрос в одном сообщении.", reply_markup=keyboard([CANCEL]))
        return
    await state.update_data(topic=TOPICS[selection])
    await show_confirmation(query.message, state)


@router.message(Consultation.question, F.text)
async def own_question(message: Message, state: FSMContext) -> None:
    question = message.text.strip()
    if not 1 <= len(question) <= 400:
        await message.answer("Введите вопрос длиной до 400 символов.")
        return
    await state.update_data(topic=question)
    await show_confirmation(message, state)


@router.callback_query(F.data == "edit", Consultation.confirm)
async def edit(query: CallbackQuery) -> None:
    await acknowledge(query)
    await query.message.answer(
        "Как начать изменение?",
        reply_markup=keyboard([("Дата и время", "dates")], [("Имя, телефон и тема", "edit:name")], [CANCEL]),
    )


@router.callback_query(F.data == "edit:name", Consultation.confirm)
async def edit_name(query: CallbackQuery, state: FSMContext) -> None:
    await acknowledge(query)
    await state.set_state(Consultation.name)
    await query.message.answer("Введите имя.", reply_markup=keyboard([CANCEL]))


@router.callback_query(F.data.regexp(r"^save:[a-f0-9]{32}$"), Consultation.confirm)
async def save(query: CallbackQuery, state: FSMContext, store: Store, settings: Settings) -> None:
    data = await state.get_data()
    if query.data[5:] != data.get("reference"):
        await acknowledge(query, "Откройте актуальную карточку заявки.", show_alert=True)
        return
    await acknowledge(query)
    data.update(client=query.from_user.id, username=query.from_user.username or "")
    booking = await store.create(data, clock(settings.timezone))
    if not booking:
        existing = await store.active(query.from_user.id, clock(settings.timezone))
        if existing:
            await reset_flow(state)
            await query.message.answer(card(existing), reply_markup=booking_buttons(existing.reference))
            return
        await query.message.answer("Это время уже недоступно. Выберите другое.")
        await show_dates(query.message, state, store, settings)
        return
    await query.message.answer(
        "✅ Вы успешно записались на консультацию!\n\n"
        f"Дата: {label(booking.day)}\nВремя: {booking.hour} (МСК)\n\n"
        "Ваша демонстрационная заявка передана менеджеру.\n\n"
        "Спасибо, что выбрали «Грань Леса»!",
        reply_markup=booking_buttons(booking.reference),
    )
    await reset_flow(state)


async def show_mine(message: Message, user_id: int, store: Store, settings: Settings) -> None:
    booking = await store.active(user_id, clock(settings.timezone))
    if not booking:
        await message.answer("У вас нет действующей записи.", reply_markup=menu())
        return
    await message.answer(
        f"{card(booking)}\n\nСтатус: {STATUS[booking.status]}",
        reply_markup=booking_buttons(booking.reference),
    )


@router.message(Command("my"))
async def my_command(message: Message, store: Store, settings: Settings) -> None:
    await show_mine(message, message.from_user.id, store, settings)


@router.callback_query(F.data == "mine")
async def mine(query: CallbackQuery, store: Store, settings: Settings) -> None:
    await acknowledge(query)
    await show_mine(query.message, query.from_user.id, store, settings)


@router.callback_query(F.data.regexp(r"^cancel:[a-f0-9]{32}$"))
async def cancel(query: CallbackQuery, store: Store) -> None:
    await acknowledge(query)
    reference = query.data.split(":")[1]
    booking = await store.lookup(reference)
    if not booking or booking.client != query.from_user.id or booking.status not in {"new", "confirmed"}:
        await query.message.answer("Действующая запись не найдена.", reply_markup=menu())
        return
    await query.message.answer(
        f"Отменить запись на {label(booking.day)} в {booking.hour}?",
        reply_markup=keyboard([("Да, отменить запись", f"cancel-ok:{reference}")], [MINE]),
    )


@router.callback_query(F.data.regexp(r"^cancel-ok:[a-f0-9]{32}$"))
async def cancel_confirm(query: CallbackQuery, store: Store) -> None:
    await acknowledge(query)
    booking = await store.change(query.data.split(":")[1], "cancelled", query.from_user.id)
    await query.message.answer(
        "Запись отменена. Время снова свободно." if booking else "Действующая запись не найдена.",
        reply_markup=menu(),
    )
