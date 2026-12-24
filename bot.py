"""Telegram-бот «Угадай число». Один процесс, локальный постоянный DATA_DIR, aiogram 3."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import contest_catalog as catalog

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

log = logging.getLogger("ugadai")
MSK = ZoneInfo("Europe/Moscow")
GROUPS = ("group", "supergroup")
HOLD_MINUTES = 10
PAY_FIELDS = ("sbp_phone", "sbp_name", "sbp_comment")
PAGE = 5
VAR_PAGE = 12
ADMIN_IDS: frozenset[int] = frozenset()
BOT_USERNAME = ""
dp = Dispatcher(events_isolation=SimpleEventIsolation())


def now():
    return datetime.now(MSK)


def local(iso):
    t = datetime.fromisoformat(iso)
    return t.astimezone(MSK) if t.tzinfo else t.replace(tzinfo=MSK)


def new_id():
    return secrets.token_hex(10)


def admins_from_env():
    items = re.split(r"[,;\s]+", os.getenv("ADMIN_IDS", "").strip())
    if not all(re.fullmatch(r"[1-9][0-9]{0,15}", x) for x in items):
        raise RuntimeError("Укажи в ADMIN_IDS числовые Telegram ID администраторов через запятую.")
    return frozenset(map(int, items))


def empty_state():
    return {
        "ugadai_format": 2,
        "title": "",
        "subtitle": "",
        "variants": [],
        "sbp_phone": "",
        "sbp_name": "",
        "sbp_comment": "",
        "seen_files": [],
        "group_id": None,
        "status_message_id": None,
        "status_is_photo": False,
        "selections": {},
        "uploads": {},
        "menu_admins": [],
        "last_notice": "",
        "admin_notice": "",
    }


def migrate(old):
    """В старом формате нажатие ОК нигде не сохранялось. Не освобождаем такие номера."""
    if not isinstance(old, dict) or not isinstance(old.get("variants"), list):
        raise ValueError("Неверный формат state.json. Исходник сохранён.")
    if old.get("ugadai_format", 1) not in (1, 2):
        raise ValueError("Неизвестная версия state.json.")
    st = {**empty_state(), **old, "ugadai_format": 2}
    for v in st["variants"]:
        v.setdefault("pay", {k: st[k] for k in PAY_FIELDS})
        v.setdefault("prizes", "")
        # Группа старых броней с одним временем — один заказ. Объединяем только
        # одинаковые сохранённые фото одного покупателя в рамках одного варианта.
        for section in ("reserved", "sold"):
            keys = {}
            for n, row in v[section].items():
                row["user_id"] = int(row["user_id"])
                row.setdefault("username", str(row["user_id"]))
                if section == "sold":
                    key = row["user_id"], row.get("check_file_id") or n
                    row["legacy"] = True
                    row.setdefault("check_kind", "photo")
                else:
                    key = row["user_id"], row["until"], row.get("check_file_id")
                row.setdefault("order_id", keys.setdefault(key, new_id()))
        busy = set(v["reserved"]) | set(v["sold"])
        if set(v["reserved"]) & set(v["sold"]):
            raise ValueError("Номер одновременно в брони и в продажах. Проверь state.json.")
        v["free"] = sorted({int(n) for n in v["free"] if str(int(n)) not in busy})
    # Перенос старых пробных записей сам по себе не повод делать рассылку.
    if phase(st) != "collect":
        st["last_notice"] = st["admin_notice"] = phase(st)
    return st


def expire(st, t):
    changed = False
    for v in st["variants"]:
        freed = []
        for n, row in list(v["reserved"].items()):
            if not row.get("check_received") and local(row["until"]) <= t:
                freed.append(int(n))
                del v["reserved"][n]
        if freed:
            v["free"] = sorted(set(v["free"]).union(freed))
            changed = True
    for key in ("uploads", "selections"):
        for k, entry in list(st[key].items()):
            if local(entry["until"]) <= t:
                del st[key][k]
                changed = True
    return changed


def atomic_write(path, raw):
    fd, tmp = tempfile.mkstemp(prefix=".ugadai-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Store:
    """Изменение данных под одним замком. Ни одного запроса к Telegram внутри."""

    def __init__(self, folder):
        self.path = Path(folder) / "state.json"
        self.lock = threading.Lock()
        self.changed = asyncio.Event()
        self.opened = False
        self.next_expiry = None

    def transaction(self, action):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            first = not self.opened
            if first and not self.path.exists():
                old = None
                st = empty_state()
            else:
                raw = self.path.read_bytes()
                old = json.loads(raw)
                if not isinstance(old, dict):
                    raise ValueError("Неверный формат state.json")
                if old.get("ugadai_format") != 2:
                    backup = self.path.with_name("state.before-v2.json")
                    if not backup.exists():
                        atomic_write(backup, raw)
                    st = migrate(old)
                else:
                    st = old
            before = json.dumps(st, ensure_ascii=False) if action else None
            dirty = st is not old
            dirty |= expire(st, now())
            if action:
                result = action(st)
                dirty |= before != json.dumps(st, ensure_ascii=False)
            else:
                result = st
            if dirty:
                if phase(st) == "collect":
                    st["last_notice"] = st["admin_notice"] = ""
                    st["sold_out_sent"] = False
                atomic_write(self.path, json.dumps(st, ensure_ascii=False, indent=2).encode())
            self.next_expiry = min((
                local(row["until"]) for v in st["variants"] for row in v["reserved"].values()
                if not row.get("check_received")
            ), default=None)
            self.opened = True
            return result, dirty

    async def run(self, action=None):
        result, dirty = await asyncio.to_thread(self.transaction, action)
        if dirty:
            self.changed.set()
        return result


store = Store(os.getenv("DATA_DIR") or "data")


def phase(st):
    if not st["variants"]:
        return "collect"
    waiting = False
    for v in st["variants"]:
        if v["free"] or any(not r.get("check_received") for r in v["reserved"].values()):
            return "collect"
        if len(v["sold"]) + len(v["reserved"]) != v["to_n"] - v["from_n"] + 1:
            return "collect"
        waiting |= bool(v["reserved"]) or any(not r.get("verified_at") for r in v["sold"].values())
    return "review" if waiting else "ready"


@dataclass
class Order:
    vi: int
    variant: dict
    numbers: list
    first: dict
    section: str

    @property
    def id(self):
        return self.first["order_id"]

    @property
    def owner(self):
        return self.first["user_id"]

    @property
    def amount(self):
        if self.first.get("free_gift"):
            return 0
        return len(self.numbers) * self.variant["price"]

    @property
    def status(self):
        if self.first.get("free_gift"):
            return "gift"
        if self.first.get("verified_at"):
            return "verified"
        if self.section == "sold" or self.first.get("check_received"):
            return "pending"
        return "open"

    @property
    def label(self):
        return f"«{self.variant['name']}» · № {nums(self.numbers)} · {self.amount} ₽"


def orders(st, uid=None, status=None, vi=None):
    result = []
    for i, v in enumerate(st["variants"]):
        if vi is not None and i != vi:
            continue
        for section in ("reserved", "sold"):
            batches = {}
            for n, r in v[section].items():
                if uid is not None and r["user_id"] != uid:
                    continue
                oid = r["order_id"]
                if oid not in batches:
                    batches[oid] = Order(i, v, [], r, section)
                batches[oid].numbers.append(int(n))
            for order in batches.values():
                if status is None or order.status == status:
                    order.numbers.sort()
                    result.append(order)
    return result


def nums(seq):
    return ", ".join(map(str, seq))


def compact(seq):
    """Списки подряд идущих свободных номеров без потери границ."""
    ranges = []
    start = last = None
    for n in seq:
        if start is None or n != last + 1:
            if start is not None:
                ranges.append(str(start) if start == last else f"{start}–{last}")
            start = n
        last = n
    if start is not None:
        ranges.append(str(start) if start == last else f"{start}–{last}")
    return ", ".join(ranges) or "нет"


def clip(s, limit):
    return s if len(s) <= limit else s[: limit - 1] + "…"


def chunks(text, limit=3600):
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    if text:
        yield text


async def say(message, text, kb=None):
    parts = list(chunks(text))
    for i, part in enumerate(parts):
        await message.answer(part, reply_markup=kb if i == len(parts) - 1 else None)


def inline(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def button(label, key):
    return InlineKeyboardButton(text=clip(label, 58), callback_data=key)


def link(label, payload):
    return InlineKeyboardButton(text=label, url=f"https://t.me/{BOT_USERNAME}?start={payload}")


def variant_kb(st, page=0, group=False):
    variants = st["variants"]
    if len(variants) < 2 or not any(v["free"] for v in variants):
        return None
    start = page * VAR_PAGE
    rows = [
        [button(v["name"], f"var_{i}_{st.get('contest_id') or 'initial'}")]
        for i, v in enumerate(variants[start : start + VAR_PAGE], start) if v["free"]
    ]
    if len(variants) > VAR_PAGE:
        if group:
            rows.append([link("Все варианты в личке", "show")])
        else:
            nav = []
            if page:
                nav.append(button("← Назад", f"page_{page - 1}"))
            if start + VAR_PAGE < len(variants):
                nav.append(button("Дальше →", f"page_{page + 1}"))
            if nav:
                rows.append(nav)
    return inline(rows)


def stage_text(st):
    status = phase(st)
    if status == "ready":
        if all(row.get("free_gift") for v in st["variants"] for row in v["sold"].values()):
            return "СТОП. Все номера выданы. Ждите розыгрыша в прямом эфире!"
        return "СТОП. Все чеки проверены. Номера подтверждены. Ждите розыгрыша в прямом эфире!"
    if status == "review":
        return "СТОП. Все номера закреплены. Ожидайте проверки чеков администратором."
    if not any(v["free"] for v in st["variants"]):
        return "Свободных номеров пока нет. Ждём чеки по оставшимся броням."
    hint = " Если номер есть в двух вариантах, сначала нажмите нужную кнопку." if len(st["variants"]) > 1 else ""
    return f"Напишите свободный номер в чат.{hint} Чек — только в личку боту по кнопке под бронью."


def availability(v):
    if v["free"]:
        return f"Свободные — {compact(v['free'])}"
    if any(not row.get("check_received") for row in v["reserved"].values()):
        return "Свободных нет. Ждём чеки по броням."
    return "Все номера закреплены."


def status_text(st, limit=None, for_admin=False):
    if not st["variants"]:
        if st.get("finished"):
            return "🏁 Розыгрыш завершён. Спасибо за участие!"
        return "Конкурс ещё не запущен."
    header = f"{st['title']}\n{st['subtitle']}".strip()
    if len(st["variants"]) == 2:
        header += "\nДва варианта участия"
    lines = [header]
    for i, v in enumerate(st["variants"], 1):
        prize = f" · {v['prizes']}" if v.get("prizes") else ""
        lines.append(
            f"{i}. {v['name']}\nНомера {v['from_n']}–{v['to_n']} · {v['price']} ₽ · "
            f"бронь {v['minutes']} мин{prize}\n{availability(v)}"
        )
    footer = stage_text(st)
    if for_admin and phase(st) == "collect":
        footer = (f"Броней без чека — {len(orders(st, status='open'))}. "
                  f"Чеков на проверку — {len(orders(st, status='pending'))}.")
    if for_admin:
        if phase(st) == "ready":
            footer += "\nОткрой «Список» для эфира. После публикации видео нажми «🏁 Завершить»."
        gifts = len(orders(st, status="gift"))
        if gifts:
            footer += f"\n🎁 Призовых билетов — {gifts}. Имена — в разделе «Список»."
    text = "\n\n".join(lines + [footer])
    if limit and len(text) > limit:
        # При длинном описании убираем его раньше списка номеров.
        short = [st["title"]] + [
            f"{v['name']} · {v['price']} ₽\n{availability(v)}" for v in st["variants"]
        ]
        text = "\n\n".join(short + [footer])
        if len(text) > limit:
            count = sum(len(v["free"]) for v in st["variants"])
            details = f"Свободно номеров — {count}. Полный список\nhttps://t.me/{BOT_USERNAME}?start=show"
            text = "\n\n".join((st["title"], details, footer))
    return text


def private(m):
    return (
        isinstance(m, Message)
        and m.chat.type == "private"
        and m.from_user
        and m.chat.id == m.from_user.id
        and not m.sender_chat
    )


def admin(m):
    return bool(private(m) and m.from_user.id in ADMIN_IDS)


def own_callback(q):
    return (
        isinstance(q.message, Message)
        and q.message.chat.type == "private"
        and q.message.chat.id == q.from_user.id
    )


def admin_callback(q):
    return own_callback(q) and q.from_user.id in ADMIN_IDS


def is_linked(m, st):
    return m.chat.type in GROUPS and m.chat.id == st.get("group_id")


GIFT_BUTTON = "🎁 Выдать билет"
DELETE_BUTTON = "🗑 Удалить конкурс"
FINISH_BUTTON = "🏁 Завершить"
ARCHIVE_BUTTON = "📁 Архив"
ADMIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Новый конкурс"), KeyboardButton(text=ARCHIVE_BUTTON)],
        [KeyboardButton(text="Статус"), KeyboardButton(text="Список")],
        [KeyboardButton(text="Чеки"), KeyboardButton(text=GIFT_BUTTON)],
        [KeyboardButton(text=FINISH_BUTTON), KeyboardButton(text=DELETE_BUTTON)],
    ],
    resize_keyboard=True,
)
REMOVE = ReplyKeyboardRemove()


async def optional(call, desc):
    """Оповещения и правка старых кнопок не должны откатывать сохранённые операции."""
    try:
        return await call
    except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
        log.warning("%s (%s)", desc, type(exc).__name__)
        return None


async def answer(q, text=None, alert=False):
    await optional(q.answer(text=text, show_alert=alert), "Не удалось ответить на нажатие")


async def remove_buttons(q):
    await optional(q.message.edit_reply_markup(reply_markup=None), "Не удалось убрать кнопки")


async def deny(m):
    if private(m):
        await m.answer("Эта команда доступна только администратору. Выберите /start.", reply_markup=REMOVE)
    elif m.from_user and m.from_user.id in ADMIN_IDS:
        await m.answer("Откройте личный чат с ботом для этой команды.")


def commands(pairs):
    return [BotCommand(command=key, description=title) for key, title in pairs]


PUBLIC = [("start", "Открыть конкурс"), ("status", "Свободные номера")]
PERSONAL = PUBLIC + [("my", "Мои номера и чеки")]
CONTROL = PUBLIC + [
    ("gift", "Выдать призовой билет"),
    ("newcontest", "Настроить конкурс"),
    ("list", "Список участников"),
    ("checks", "Чеки на проверку"),
    ("history", "Проверенные чеки"),
    ("finishcontest", "Завершить после эфира"),
    ("archive", "Архив конкурсов"),
    ("deletecontest", "Удалить конкурс или вариант"),
    ("cancel", "Выйти из настройки"),
]


async def configure_menus(bot):
    # Явно заменяем старое общее меню, включая отдельные русские настройки.
    for scope, pairs in [
        (BotCommandScopeDefault(), PUBLIC),
        (BotCommandScopeAllGroupChats(), PUBLIC),
        (BotCommandScopeAllPrivateChats(), PERSONAL),
    ]:
        for language in ("", "ru"):
            await bot.set_my_commands(commands(pairs), scope=scope, language_code=language)
    prior = set((await store.run())["menu_admins"])
    tracked = prior | ADMIN_IDS
    if tracked != prior:
        await store.run(lambda st: st.update(menu_admins=sorted(tracked)))
    keep = set(ADMIN_IDS)
    for uid in sorted(tracked):
        scope = BotCommandScopeChat(chat_id=uid)
        try:
            for language in ("", "ru"):
                if uid in ADMIN_IDS:
                    await bot.set_my_commands(commands(CONTROL), scope=scope, language_code=language)
                else:
                    await bot.delete_my_commands(scope=scope, language_code=language)
        except (TelegramForbiddenError, TelegramBadRequest):
            log.warning("Не удалось настроить личное меню. Откройте /start у бота.")
            keep.add(uid)
    if keep != tracked:
        await store.run(lambda st: st.update(menu_admins=sorted(keep)))


def selection_key(chat, uid):
    return f"{chat}/{uid}"


def select_variant(st, chat, uid, vi):
    if 0 <= vi < len(st["variants"]):
        st["selections"][selection_key(chat, uid)] = {
            "vi": vi,
            "single_use": True,
            "until": (now() + timedelta(minutes=HOLD_MINUTES)).isoformat(),
        }
        return True
    return False


def guidance(v, group=False):
    intro = f"Вариант «{v['name']}» · {v['price']} ₽ за номер.\nСвободные — {compact(v['free'])}."
    if not v["free"]:
        return intro + "\nДругие варианты — /status."
    if group:
        return intro + "\nОтветьте на это сообщение номером или откройте личный чат кнопкой ниже."
    return intro + "\nНапишите нужные номера одним сообщением через пробел или запятую."


def pay_text(order):
    d = order.first
    pay = order.variant["pay"]
    deadline = local(d["until"]).strftime("%d.%m в %H:%M:%S")
    return (
        f"Бронь — {order.label}\nОплатите и отправьте чек до {deadline} МСК.\n\n"
        f"СБП — {pay['sbp_phone']}\nПолучатель — {pay['sbp_name']}\n"
        f"Комментарий — {pay['sbp_comment']}\n\n"
        "Пришлите сюда фото чека или PDF. Один чек на эту бронь."
    )


def order_text(o):
    if o.status == "gift":
        return o.label + " — призовой билет. Оплата не нужна."
    if o.status == "open":
        return pay_text(o)
    return o.label + (
        " — оплата подтверждена."
        if o.status == "verified"
        else " — номера закреплены, чек на проверке. Повторно платить не нужно."
    )


async def show_orders(m, st, vi=None):
    mine = orders(st, m.from_user.id, vi=vi)
    if mine:
        await say(m, "\n\n".join(order_text(o) for o in mine))
    else:
        await m.answer("У вас пока нет номеров. Выберите вариант через /status.")


async def show_status(m, st, page=0):
    if private(m):
        if admin(m):
            return await say(m, status_text(st, for_admin=True), ADMIN_KB)
        await say(m, status_text(st), variant_kb(st, page))
    elif is_linked(m, st):
        await m.answer(status_text(st, 3900), reply_markup=variant_kb(st, group=True))


@dp.message(F.text, CommandStart())
async def start(message: Message, state: FSMContext):
    m = message
    args = m.text.split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""
    if not private(m):
        # Никогда не отвечаем реквизитами в группе, даже при /start pay_0.
        await show_status(m, await store.run())
        return
    await state.clear()
    if admin(m):
        await m.answer(
            "Панель администратора. Для привязки отправь /setgroup в группе от личного профиля.\n"
            "Для победителя бесплатного розыгрыша нажми «🎁 Выдать билет».",
            reply_markup=ADMIN_KB,
        )
        return
    if payload == "orders":
        return await show_orders(m, await store.run())
    if payload.startswith("receipt_"):
        oid = payload.removeprefix("receipt_")
        mine = orders(await store.run(), m.from_user.id)
        order = next((o for o in mine if o.id == oid), None)
        if not order:
            return await m.answer(
                "Активной брони по этой ссылке у вас нет. Проверьте /my. "
                "Если уже оплатили, не платите повторно, свяжитесь с администратором."
            )
        return await say(m, order_text(order), REMOVE)
    await m.answer("Мои номера и состояние чеков — /my. Свободные номера — /status.", reply_markup=REMOVE)
    if payload.startswith("pay_"):
        match = re.fullmatch(r"pay_([0-9]{1,8})", payload)
        vi = int(match[1]) if match else -1

        def choose(st):
            # Legacy links contain only an array index, which can now point to another price.
            if st.get("indices_changed"):
                return None
            return st if select_variant(st, m.chat.id, m.from_user.id, vi) else None

        st = await store.run(choose)
        if st is None:
            await m.answer("Вариант не найден. Выберите его заново через /status.")
            return
        if orders(st, m.from_user.id, vi=vi):
            await show_orders(m, st, vi)
        await say(m, guidance(st["variants"][vi]))
        return

    def reset(st):
        st["selections"].pop(selection_key(m.chat.id, m.from_user.id), None)
        return st

    await show_status(m, await store.run(reset))


@dp.message(F.text, Command("status"))
@dp.message(F.text == "Статус")
async def status(message: Message):
    await show_status(message, await store.run())


@dp.message(F.text, Command("my"))
async def my(message: Message):
    if admin(message):
        return await people(message)
    if private(message):
        await show_orders(message, await store.run())
    elif is_linked(message, await store.run()):
        await message.answer("Свои номера можно посмотреть по команде /my в личном чате.")


@dp.callback_query(F.data.startswith("page_"))
async def page_variants(query: CallbackQuery):
    match = re.fullmatch(r"page_([0-9]{1,6})", query.data)
    st = await store.run()
    if admin_callback(query) or not own_callback(query) or not match or int(match[1]) * VAR_PAGE >= len(st["variants"]):
        await answer(query, "Откройте /status заново.")
        return
    await answer(query)
    await optional(
        query.message.edit_reply_markup(reply_markup=variant_kb(st, int(match[1]))),
        "Страница вариантов не обновилась",
    )


@dp.callback_query(F.data.startswith("var_"))
async def variant(query: CallbackQuery):
    if query.from_user.id in ADMIN_IDS:
        return await answer(query, "Управление конкурсом — в личном чате с ботом.", True)
    m = query.message
    match = re.fullmatch(r"var_([0-9]{1,8})_(initial|[a-f0-9]{20})", query.data)
    if not isinstance(m, Message) or not match:
        await answer(query, "Откройте /status заново.", True)
        return
    vi = int(match[1])

    def choose(st):
        if match[2] != (st.get("contest_id") or "initial"):
            return None
        if not (own_callback(query) or is_linked(m, st)):
            return None
        if not 0 <= vi < len(st["variants"]) or not st["variants"][vi]["free"]:
            return None
        if select_variant(st, m.chat.id, query.from_user.id, vi):
            return st["variants"][vi]
        return None

    v = await store.run(choose)
    if v is None:
        await answer(query, "Эта кнопка устарела. Откройте /status.", True)
        return
    if m.chat.type in GROUPS:
        return await answer(query, f"«{v['name']}». Теперь напишите номер в группу.", True)
    await answer(query, "Вариант выбран")
    await say(m, guidance(v))


def parse_numbers(text):
    text = re.sub(r"^беру\s*", "", text.strip(), flags=re.IGNORECASE)
    if not re.fullmatch(r"№?\s*[0-9]{1,9}(?:[\s,;]+№?\s*[0-9]{1,9})*", text):
        return []
    return list(dict.fromkeys(map(int, re.findall(r"[0-9]+", text))))


def reserve(st, m, numbers):
    uid = m.from_user.id
    if uid in ADMIN_IDS:
        return None, ""
    if not private(m) and not is_linked(m, st):
        return None, ""
    if not st["variants"]:
        return None, "Конкурс ещё не запущен." if private(m) else ""
    if len(numbers) > 100:
        return None, "Укажите не более 100 номеров за один раз."
    if st["selections"].get(selection_key(m.chat.id, uid), {}).get("vi") == -1:
        st["selections"].pop(selection_key(m.chat.id, uid), None)
        return None, "Выбранный вариант закрыт. Проверьте /status и выберите заново."
    possible = [
        i for i, v in enumerate(st["variants"]) if all(v["from_n"] <= n <= v["to_n"] for n in numbers)
    ]
    if not possible:
        return None, "Номера должны относиться к одному варианту. Проверьте /status."
    # Не угадываем вариант по наличию: № 17 из другого варианта может стоить иначе.
    choice = st["selections"].get(selection_key(m.chat.id, uid))
    if choice and choice.get("single_use"):
        vi = choice["vi"]
        if vi not in possible:
            st["selections"].pop(selection_key(m.chat.id, uid), None)
            return None, "Номер вне выбранного диапазона. Выбор сброшен. Проверьте /status и повторите."
    elif len(possible) == 1:
        vi = possible[0]
    else:
        if not any(st["variants"][i]["free"] for i in possible):
            return None, "В этих вариантах нет свободных номеров."
        return None, "Номер есть в нескольких вариантах. Выберите вариант кнопкой и повторите номер."
    v = st["variants"][vi]
    if not v["pay"].get("sbp_phone") or not v["pay"].get("sbp_name"):
        return None, "Реквизиты пока не настроены. Обратитесь к администратору."
    free = set(v["free"])
    taken = [n for n in numbers if n not in free]
    chosen = sorted(n for n in numbers if n in free)
    if not chosen:
        st["selections"].pop(selection_key(m.chat.id, uid), None)
        return None, (
            f"В «{v['name']}» уже заняты номера {nums(taken)}. "
            "Свободные — /status. Свои брони смотрите в личке через /my."
        )
    data = {
        "user_id": uid,
        "username": " ".join(m.from_user.full_name.split()) or str(uid),
        "order_id": new_id(),
        "until": (now() + timedelta(minutes=v["minutes"])).isoformat(),
        "check_received": False,
    }
    st["selections"].pop(selection_key(m.chat.id, uid), None)
    for n in chosen:
        v["reserved"][str(n)] = data.copy()
    v["free"] = sorted(free.difference(chosen))
    return Order(vi, v, chosen, data, "reserved"), ("Уже заняты — " + nums(taken) if taken else "")


@dp.message(F.text, Command("list"))
@dp.message(F.text == "Список")
async def people(message: Message):
    if not admin(message):
        return await deny(message)
    await show_people(message, await store.run())


async def show_people(message, st):
    lines = [f"Участники по вариантам · {st['title']}"]
    for i, v in enumerate(st["variants"]):
        lines.append(f"\n{i + 1}. {v['name']}")
        for o in orders(st, vi=i):
            if o.status == "gift":
                lines.append(f"№ {nums(o.numbers)} · {o.first['username']} · 🎁 призовой билет")
                continue
            until = local(o.first["until"]).strftime("%d.%m %H:%M") if o.status == "open" else ""
            tag = {"open": f"бронь до {until} МСК", "pending": "чек на проверке", "verified": "подтверждено"}[
                o.status
            ]
            lines.append(f"№ {nums(o.numbers)} · {o.first['username']} (ID {o.owner}) · {tag}")
    await say(message, "\n".join(lines) if st["variants"] else "Конкурс ещё не запущен.")


async def book(m):
    numbers = parse_numbers(m.text)
    if not numbers:
        if private(m):
            await m.answer(
                "Свободные номера — /status. Напишите номер, например 3 или 1 4. Ваши номера — /my."
            )
        return
    result, note = await store.run(lambda st: reserve(st, m, numbers))
    if result is None:
        if note:
            st = await store.run()
            await m.answer(note, reply_markup=variant_kb(st, group=not private(m)))
        return
    if private(m):
        await say(m, (note + "\n\n" if note else "") + pay_text(result))
    else:
        kb = inline([[link("Оплатить и отправить чек", f"receipt_{result.id}")]])
        deadline = local(result.first["until"]).strftime("%H:%M:%S")
        text = (
            f"«{result.variant['name']}» · № {nums(result.numbers)} в брони "
            f"до {deadline} МСК ({result.variant['minutes']} мин). Чек — только в личку боту по кнопке."
        )
        await m.reply(text + ("\n" + note if note else ""), reply_markup=kb, allow_sending_without_reply=True)


# Чек закрепляет бронь вплоть до решения администратора.
def attach(st, order, file):
    if file["unique"] in st["seen_files"]:
        return None, "Этот файл уже получен. Состояние номеров — /my."
    for n in order.numbers:
        order.variant["reserved"][str(n)].update(
            check_received=True,
            check_file_id=file["id"],
            check_kind=file["kind"],
            check_unique_id=file["unique"],
            check_at=now().isoformat(),
        )
    st["seen_files"].append(file["unique"])
    st["uploads"].pop(str(order.owner), None)
    return order, ""


def receive(st, uid, file):
    if file["unique"] in st["seen_files"]:
        return None, "Этот файл уже принят. Состояние номеров — /my."
    mine = orders(st, uid, "open")
    if not mine:
        return None, (
            "Нет брони, ожидающей чек. Проверьте /my. Если уже перевели деньги, "
            "не платите повторно и свяжитесь с администратором."
        )
    if len(mine) == 1:
        return attach(st, mine[0], file)
    # Фиксируем состав предложенных заказов, чтобы старой кнопкой нельзя было
    # прикрепить файл к новому владельцу или повторной брони того же номера.
    entry = {
        "key": new_id(),
        "file": file,
        "ids": [o.id for o in mine],
        "until": max(o.first["until"] for o in mine),
    }
    st["uploads"][str(uid)] = entry
    return mine, entry["key"]


def bind_upload(st, uid, key, oid):
    entry = st["uploads"].get(str(uid))
    if not entry or entry["key"] != key or oid not in entry["ids"]:
        return None, "Этот выбор устарел. Проверьте /my."
    for o in orders(st, uid, "open"):
        if o.id == oid:
            return attach(st, o, entry["file"])
    return None, "Бронь истекла. Если уже оплатили, свяжитесь с администратором."


def upload_kb(items, key, page=0):
    start = page * VAR_PAGE
    rows = [
        [button(f"{o.amount} ₽ · № {nums(o.numbers)} · {o.variant['name']}", f"bind:{key}:{o.id}")]
        for o in items[start : start + VAR_PAGE]
    ]
    nav = []
    if page:
        nav.append(button("←", f"files:{key}:{page - 1}"))
    if start + VAR_PAGE < len(items):
        nav.append(button("→", f"files:{key}:{page + 1}"))
    return inline(rows + ([nav] if nav else []))


async def receipt_saved(m, order):
    await say(
        m,
        f"Чек получен. {order.label}\nНомера закреплены за вами до проверки. "
        "Повторно платить не нужно. Состояние — /my.",
    )


async def check_file(m):
    if admin(m):
        return await m.answer("Для проверки открой раздел «Чеки».", reply_markup=ADMIN_KB)
    if not private(m):
        if is_linked(m, await store.run()):
            await m.reply("Файл из группы не принят. Если это чек, удалите его и пришлите боту в личку.",
                          reply_markup=inline([[link("Мои брони и чеки", "orders")]]))
        return
    if m.photo:
        media, kind = m.photo[-1], "photo"
    elif m.document and m.document.mime_type == "application/pdf":
        media, kind = m.document, "document"
    else:
        await m.answer("Нужно фото чека или PDF. Другие файлы не принимаются.")
        return
    file = {"id": media.file_id, "unique": media.file_unique_id, "kind": kind}
    result, note = await store.run(lambda st: receive(st, m.from_user.id, file))
    if isinstance(result, list):
        await m.answer(
            "У вас несколько броней. За какую из них этот чек? "
            "Сначала нажмите нужную кнопку, затем отправляйте следующий чек.",
            reply_markup=upload_kb(result, note),
        )
    elif result is None:
        await m.answer(note)
    else:
        await receipt_saved(m, result)


@dp.callback_query(F.data.startswith("files:"))
async def file_page(query: CallbackQuery):
    match = re.fullmatch(r"files:([a-f0-9]{20}):([0-9]{1,6})", query.data)
    if not match or not own_callback(query):
        return await answer(query, "Эта кнопка недоступна.")
    st = await store.run()
    entry = st["uploads"].get(str(query.from_user.id))
    if not entry or entry["key"] != match[1]:
        return await answer(query, "Выбор устарел. Проверьте /my.")
    items = [o for o in orders(st, query.from_user.id, "open") if o.id in entry["ids"]]
    if int(match[2]) * VAR_PAGE >= len(items):
        return await answer(query, "Бронь изменилась. Проверьте /my.")
    await answer(query)
    await optional(
        query.message.edit_reply_markup(reply_markup=upload_kb(items, match[1], int(match[2]))),
        "Не удалось обновить список броней",
    )


@dp.callback_query(F.data.startswith("bind:"))
async def choose_order(query: CallbackQuery):
    match = re.fullmatch(r"bind:([a-f0-9]{20}):([a-f0-9]{20})", query.data)
    if not match or not own_callback(query):
        return await answer(query, "Эта кнопка недоступна.")
    order, note = await store.run(lambda st: bind_upload(st, query.from_user.id, *match.groups()))
    if order is None:
        return await answer(query, note, True)
    await answer(query, "Чек принят на проверку")
    await receipt_saved(query.message, order)
    await remove_buttons(query)


def decision_kb(o):
    return inline([[button("✅ ОК", f"ok:{o.id}"), button("❌ Отклонить", f"reject:{o.id}")]])


def snapshot(items):
    keys = sorted(o.id for o in items)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:24]


def ready_for_batch(st, items):
    return bool(items) and phase(st) == "review"


async def show_receipt(m, o, verified):
    r = o.first
    stamp = r.get("check_at") or r.get("paid_at") or ""
    info = f"{o.label}\n{o.first['username']} · ID {o.owner}"
    if stamp:
        info += f"\nЧек от {local(stamp):%d.%m.%Y %H:%M} МСК"
    if verified:
        info += f"\n✅ Проверено {local(r['verified_at']):%d.%m %H:%M} МСК"
    elif r.get("legacy"):
        info += "\nСтарая запись. Прежняя отметка о проверке не сохранялась."
    kb = None if verified else decision_kb(o)
    if r.get("check_file_id"):
        method = m.bot.send_document if r.get("check_kind") == "document" else m.bot.send_photo
        try:
            await method(
                m.chat.id, r["check_file_id"], caption=clip(info, 950), reply_markup=kb, protect_content=True
            )
            return
        except TelegramBadRequest:
            log.warning("Telegram не вернул ранее сохранённый файл чека.")
    await say(m, info + "\nВложение недоступно. Сверь перевод вручную.", kb)


async def show_checks(m, verified=False, page=0):
    st = await store.run()
    items = orders(st, status="verified" if verified else "pending")
    if not items:
        text = "Проверенных чеков пока нет." if verified else "Чеков на проверку нет. Архив — /history."
        return await m.answer(text)
    start = page * PAGE
    if start >= len(items):
        page = start = 0
    end = min(start + PAGE, len(items))
    skip = "history" if verified else "checks"
    rows = []
    nav = []
    if page:
        nav.append(button("← Назад", f"{skip}:{page - 1}"))
    if end < len(items):
        nav.append(button("Дальше →", f"{skip}:{page + 1}"))
    if nav:
        rows.append(nav)
    title = "Проверенные чеки" if verified else "Чеки на проверку"
    await m.answer(f"{title} · {start + 1}–{end} из {len(items)}")
    for order in items[start:end]:
        await show_receipt(m, order, verified)
    if not verified:
        if ready_for_batch(st, items):
            rows.append([button(f"✅ Все чеки ОК ({len(items)})", "all:" + snapshot(items))])
        rows.append([button("Обновить список", "checks:0")])
    if rows:
        footer = (
            "Можно ответить на карточку чека словом «ОК». После отдельных решений обнови список. "
            "Общее подтверждение учитывает все страницы."
            if not verified
            else "Листай архив кнопками ниже."
        )
        await m.answer(footer, reply_markup=inline(rows))


@dp.message(F.text, Command("checks", "history"))
@dp.message(F.text == "Чеки")
async def checks(message: Message):
    if not admin(message):
        return await deny(message)
    await show_checks(message, message.text.startswith("/history"))


@dp.callback_query(F.data.regexp(r"^(history|checks):"))
async def checks_page(query: CallbackQuery):
    if not admin_callback(query):
        return await answer(query, "Только для администратора в личном чате.", True)
    match = re.fullmatch(r"(history|checks):([0-9]{1,6})", query.data)
    if not match:
        return await answer(query, "Откройте /checks заново.")
    await answer(query)
    await show_checks(query.message, match[1] == "history", int(match[2]))


def decide(st, action, ref, admin_id):
    pending = orders(st, status="pending")
    if action == "approveall":
        if not ready_for_batch(st, pending) or snapshot(pending) != ref:
            return []
        chosen = pending
    else:
        chosen = [o for o in pending if o.id == ref]
        if len(chosen) != 1:
            return []
    stamp = now().isoformat()
    for o in chosen:
        v = o.variant
        for n in o.numbers:
            row = v[o.section].pop(str(n))
            if action == "reject":
                v["free"].append(n)
            else:
                row.update(verified_by=admin_id, verified_at=stamp)
                row.setdefault("paid_at", stamp)
                v["sold"][str(n)] = row
        if action == "reject":
            v["free"].sort()
            st.setdefault("rejected", []).append(
                {
                    "order_id": o.id,
                    "numbers": o.numbers,
                    "variant": o.vi,
                    "user_id": o.owner,
                    "at": stamp,
                    "by": admin_id,
                    "check_unique_id": o.first.get("check_unique_id"),
                }
            )
    return chosen


async def notify_buyers(bot, done, reject):
    by_user = defaultdict(list)
    for o in done:
        by_user[o.owner].append(o.label)
    text = (
        "Чек отклонён, номера освобождены. Если вы оплатили, не платите повторно. "
        "Обратитесь к администратору."
        if reject
        else "✅ Оплата подтверждена. Ваши номера"
    )
    for i, (uid, labels) in enumerate(by_user.items()):
        if i:
            await asyncio.sleep(0.06)
        for piece in chunks(text + "\n" + "\n".join(labels)):
            await optional(bot.send_message(uid, piece), "Решение сохранено, уведомление не доставлено")


async def confirm_batch(m, items):
    amount = sum(o.amount for o in items)
    count = sum(len(o.numbers) for o in items)
    old = sum(bool(o.first.get("legacy")) for o in items)
    warning = f" Включено старых записей — {old}." if old else ""
    ref = snapshot(items)
    await m.answer(
        f"На всех страницах осталось чеков — {len(items)}, номеров — {count}. "
        f"Ожидаемая сумма — {amount} ₽.{warning}\n"
        "Сверь поступления по счёту. Подтвердить все эти чеки?",
        reply_markup=inline(
            [[button("Да, всё проверено", "approveall:" + ref)], [button("Отмена", "back:" + ref)]]
        ),
    )


@dp.message(F.text.lower().in_({"все чеки ок", "все чеки окей", "все чеки ok", "все чеки okay"}))
async def written_all(message: Message):
    if not admin(message):
        return await deny(message)
    st = await store.run()
    items = orders(st, status="pending")
    if not ready_for_batch(st, items):
        return await message.answer("Общая проверка доступна, когда собраны все чеки. Открой /checks.")
    await confirm_batch(message, items)


@dp.message(F.text.lower().in_({"ок", "окей", "ok", "okay"}), F.reply_to_message)
async def written_ok(message: Message):
    """Только ответ на отправленную этим ботом карточку в личке администратора."""
    if not admin(message):
        return await deny(message)
    card = message.reply_to_message
    if (
        card.chat.id != message.chat.id
        or not card.from_user
        or card.from_user.id != message.bot.id
        or not card.reply_markup
    ):
        return await message.answer("Ответь «ОК» на сам чек из раздела «Чеки».")
    ids = [
        btn.callback_data[3:]
        for row in card.reply_markup.inline_keyboard
        for btn in row
        if re.fullmatch(r"ok:[a-f0-9]{20}", btn.callback_data or "")
    ]
    if len(ids) != 1:
        return await message.answer("Открой «Чеки» и ответь на нужный чек.")
    done = await store.run(lambda st: decide(st, "ok", ids[0], message.from_user.id))
    if not done:
        return await message.answer("Чек уже обработан. Обнови список.")
    await message.answer(f"✅ Подтверждено · {done[0].label}")
    await optional(
        message.bot.edit_message_reply_markup(
            chat_id=message.chat.id, message_id=card.message_id, reply_markup=None
        ),
        "Не удалось убрать кнопки",
    )
    await notify_buyers(message.bot, done, False)


@dp.callback_query(F.data.regexp(r"^(ok:|reject:|all:|approveall:|back:|ok_|rej_)"))
async def review(query: CallbackQuery):
    if not admin_callback(query):
        return await answer(query, "Только для администратора в личном чате.", True)
    m = query.message
    match = re.fullmatch(r"(ok|reject|all|approveall|back):([a-f0-9]{20,24})", query.data)
    if not match:
        return await answer(query, "Старая кнопка. Откройте «Чеки» заново.", True)
    action, ref = match.groups()
    if action == "back":
        await answer(query, "Без изменений")
        await remove_buttons(query)
        return
    if action == "all":
        st = await store.run()
        items = orders(st, status="pending")
        if not ready_for_batch(st, items) or snapshot(items) != ref:
            return await answer(query, "Список изменился. Откройте «Чеки» заново.", True)
        await answer(query)
        await confirm_batch(m, items)
        return
    done = await store.run(lambda st: decide(st, action, ref, query.from_user.id))
    if not done:
        return await answer(query, "Уже обработано или список изменился. Обновите «Чеки».", True)
    rejected = action == "reject"
    result = "❌ Отклонено, номера освобождены" if rejected else f"✅ Подтверждено чеков — {len(done)}"
    await answer(query, result)
    original = m.caption or m.text or ""
    if m.photo or m.document:
        edit = m.edit_caption(caption=clip(original, 890) + "\n" + result, reply_markup=None)
    else:
        edit = m.edit_text(clip(original, 3500) + "\n" + result, reply_markup=None)
    await optional(edit, "Не удалось изменить карточку чека")
    await notify_buyers(query.bot, done, rejected)


# Мастер настройки виден только в собственном личном чате администратора.
class Setup(StatesGroup):
    entering = State()


QUESTIONS = {
    "title": "Название конкурса?",
    "subtitle": "Подзаголовок? Если не нужен, напиши «нет».",
    "sbp_phone": "Телефон для перевода по СБП?",
    "sbp_name": "Имя получателя?",
    "sbp_comment": "Комментарий к переводу? Можно написать «нет».",
    "name": "Название варианта для кнопки?",
    "from_n": "С какого номера начинается диапазон?",
    "to_n": "До какого номера включительно?",
    "price": "Цена одного номера в рублях?",
    "minutes": "Сколько минут даётся на оплату и чек? Для обычной брони напиши 10.",
    "prizes": "Текст про призы или «нет»?",
    "more": "Добавить ещё вариант? Напиши «да» или «нет».",
}
LIMITS = {
    "title": 140,
    "subtitle": 450,
    "sbp_phone": 40,
    "sbp_name": 100,
    "sbp_comment": 180,
    "name": 48,
    "prizes": 350,
}
NUMERIC = {"from_n", "to_n", "price", "minutes"}


@dp.message(F.text, Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    if not admin(message):
        return await deny(message)
    if await state.get_state() == ContestMenu.choosing.state:
        await state.clear()
        return await message.answer("Действие отменено.", reply_markup=ADMIN_KB)
    giving = await state.get_state() == Gift.entering.state
    await state.clear()
    text = "Выдача отменена." if giving else "Настройка закрыта. Брони и чеки не менялись."
    await message.answer(text, reply_markup=ADMIN_KB)


@dp.message(F.text, Command("newcontest"))
@dp.message(F.text == "Новый конкурс")
async def setup(message: Message, state: FSMContext):
    if not admin(message):
        return await deny(message)
    await state.clear()
    st = await store.run()
    await state.set_data({"step": "title", "variants": [], "base": st.get("contest_id"),
                          "existing": bool(st["variants"])})
    await state.set_state(Setup.entering)
    await message.answer(
        "Перед сохранением я покажу настройки. Отмена — /cancel.\n" + QUESTIONS["title"],
        reply_markup=REMOVE,
    )


def can_replace(st):
    return not any(v["reserved"] or v["sold"] for v in st["variants"]) or phase(st) == "ready"


def start_contest(st, d):
    # Проверяем ещё раз под замком: при настройке могли появиться новые брони.
    if d["base"] != st.get("contest_id") or not can_replace(st):
        return 0
    if st["variants"]:
        st.setdefault("past_contests", []).append({
            "title": st["title"], "subtitle": st["subtitle"], "variants": st["variants"],
            "contest_id": st.get("contest_id"), "closed_at": now().isoformat(),
            "rejected": st.get("rejected", []),
        })
    st.update(variants=[], selections={}, uploads={}, rejected=[],
              last_notice="", admin_notice="")
    return add_variants(st, d)


def add_variants(st, d):
    catalog.tag_variants(st)
    st["finished"] = False
    st["contest_id"] = new_id()
    # Старые варианты сохраняют прежние реквизиты даже при изменении новых.
    st.update({k: d[k] for k in ("title", "subtitle", *PAY_FIELDS)})
    for item in d["variants"]:
        st["variants"].append(
            {
                **item,
                "pay": {k: d[k] for k in PAY_FIELDS},
                "free": list(range(item["from_n"], item["to_n"] + 1)),
                "reserved": {},
                "sold": {},
            }
        )
    catalog.tag_variants(st)
    st["sold_out_sent"] = False
    return len(st["variants"])


class ContestMenu(StatesGroup):
    choosing = State()


CATALOG_SECTIONS = {"active": "Текущие", "archive": "Архив", "bin": "Корзина", "finish": "Завершение"}
CATALOG_STALE = "Данные изменились. Ничего не удалено. Проверь список заново через /deletecontest."


def contest_preview(st, area, indices):
    entry = catalog.entry_for(st, area, indices)
    lines = [f"{CATALOG_SECTIONS[area]} · «{entry['title']}»"]
    if entry.get("subtitle"):
        lines.append(entry["subtitle"])
    for v in entry["variants"]:
        busy = sorted(map(int, set(v["reserved"]) | set(v["sold"])))
        lines.append(f"«{v['name']}» · {v['price']} ₽ · № {v['from_n']}–{v['to_n']}\n"
                     f"Занято {len(busy)} · {clip(compact(busy), 250)}")
    counts = defaultdict(int)
    for order in orders(entry):
        counts[order.status] += len(order.numbers)
    lines.append(f"Номеров в брони — {counts['open']}, на проверке — {counts['pending']}, "
                 f"оплачено — {counts['verified']}, призовых — {counts['gift']}.")
    if area == "finish":
        label = None
        if phase(entry) != "ready":
            lines.append("Пока нельзя завершить конкурс. Проверь свободные номера, брони и чеки.")
        else:
            label = "🏁 Да, эфир проведён"
            lines.append("Розыгрыш уже состоялся? Убрать конкурс из закрепа и сохранить участников и чеки в архиве?")
    elif area == "bin":
        removed = st["removed_contests"][indices[0]]
        if catalog.restore_active(st, removed):
            label = "Вернуть в текущие"
            lines.append("Вернуть в закреп? Истёкшие брони без чека освободятся.")
        else:
            label = "Вернуть в архив"
            lines.append("Вернуть в архив без публикации в группе?")
    else:
        label = "Да, удалить"
        if area == "active":
            if counts["pending"] or counts["open"]:
                lines.append("⚠️ Есть незавершённые заявки. После удаления приём чеков по ним прекратится.")
            if counts["verified"] or counts["gift"]:
                lines.append("Участники этих вариантов исчезнут из текущего списка.")
            lines.append("Убрать выбранное из закрепа и перенести в корзину?")
        else:
            label = "🗑 Удалить из архива"
            lines.append("Можно посмотреть участников и чеки или перенести эту запись в корзину.")
    return "\n\n".join(lines), label, catalog.digest(entry)


async def contest_menu(m, state, uid, st, area="active", page=0, indices=None, receipt_page=None):
    token, actions = new_id(), []
    data = {"admin": uid, "revision": catalog.revision(st), "area": area, "page": page,
            "token": token, "actions": actions}

    def option(label, *action):
        # No names or database indices come from callback_data.
        actions.append(action)
        return button(label, f"contest:{token}:{len(actions) - 1}")

    rows = []
    if indices is None:
        items = catalog.choices(st, area)
        page = min(page, max(0, (len(items) - 1) // PAGE))
        data["page"] = page
        start = page * PAGE
        title = CATALOG_SECTIONS[area]
        text = f"{title} · выбери запись. Следующий шаг — подтверждение." if items else f"{title} · список пуст."
        rows.extend([option(label, "preview", ids)] for label, ids in items[start:start + PAGE])
        nav = []
        if page:
            nav.append(option("← Назад", "page", area, page - 1))
        if start + PAGE < len(items):
            nav.append(option("Дальше →", "page", area, page + 1))
        if nav:
            rows.append(nav)
        if area != "finish":
            rows.append([option(label, "page", name, 0) for name, label in CATALOG_SECTIONS.items()
                         if name not in (area, "finish")])
    else:
        text, label, signature = contest_preview(st, area, indices)
        data.update(indices=indices, snapshot=signature)
        if area == "archive":
            items = orders(catalog.entry_for(st, area, indices), status="verified")
            if receipt_page is not None:
                start = receipt_page * PAGE
                for order in items[start:start + PAGE]:
                    await show_receipt(m, order, True)
                text = f"Архив · проверенные чеки {start + 1}–{min(start + PAGE, len(items))} из {len(items)}."
                nav = []
                if start:
                    nav.append(option("← Ранее", "receipts", receipt_page - 1))
                if start + PAGE < len(items):
                    nav.append(option("Ещё →", "receipts", receipt_page + 1))
                if nav:
                    rows.append(nav)
                rows.append([option("К конкурсу", "preview", indices)])
                label = None
            else:
                rows.append([option("Участники", "people")])
                if items:
                    rows.append([option(f"Проверенные чеки ({len(items)})", "receipts", 0)])
        if label:
            rows.append([option(label, "commit")])
        rows.append([option("← К списку", "page", area, page)])
    rows.append([option("Отмена", "cancel")])
    await state.set_data(data)
    await state.set_state(ContestMenu.choosing)
    await say(m, text, inline(rows))


@dp.message(F.text, Command("deletecontest", "finishcontest", "archive"))
@dp.message(F.text.in_({DELETE_BUTTON, FINISH_BUTTON, ARCHIVE_BUTTON}))
async def delete_contest(message: Message, state: FSMContext):
    if not admin(message):
        return await deny(message)
    if await state.get_state() in (Setup.entering.state, Gift.entering.state):
        return await message.answer("Сначала заверши текущее действие или отмени его через /cancel.")
    command = message.text.split("@", 1)[0].split()[0]
    area = "active"
    if message.text == ARCHIVE_BUTTON or command == "/archive":
        area = "archive"
    elif message.text == FINISH_BUTTON or command == "/finishcontest":
        area = "finish"
    await contest_menu(message, state, message.from_user.id, await store.run(), area)


@dp.callback_query(F.data.startswith("contest:"))
async def contest_click(query: CallbackQuery, state: FSMContext):
    if not admin_callback(query):
        return await answer(query, "Только для администратора в личном чате.", True)
    d = await state.get_data()
    uid, m = query.from_user.id, query.message
    match = re.fullmatch(r"contest:([a-f0-9]{20}):([0-9]{1,2})", query.data)
    if (not match or await state.get_state() != ContestMenu.choosing.state or d.get("admin") != uid
            or d.get("token") != match[1] or int(match[2]) >= len(d["actions"])):
        return await answer(query, "Эта кнопка устарела. Открой /deletecontest.", True)
    action, *args = d["actions"][int(match[2])]
    await answer(query)
    if action == "commit":
        async with publish_lock:
            def apply(st):
                result = catalog.commit(st, d, uid, now().isoformat(), phase)
                if result and d["area"] == "bin":
                    expire(st, now())
                return result
            result = await store.run(apply)
        await state.clear()
        await remove_buttons(query)
        return await m.answer(result or CATALOG_STALE, reply_markup=ADMIN_KB)
    if action == "people":
        st = await store.run()
        if tuple(d["revision"]) != catalog.revision(st):
            return await m.answer(CATALOG_STALE)
        return await show_people(m, catalog.entry_for(st, d["area"], d["indices"]))
    await remove_buttons(query)
    if action == "cancel":
        await state.clear()
        return await m.answer("Действие отменено.", reply_markup=ADMIN_KB)
    st = await store.run()
    if action == "page":
        return await contest_menu(m, state, uid, st, *args)
    if tuple(d["revision"]) != catalog.revision(st):
        await state.clear()
        return await m.answer(CATALOG_STALE, reply_markup=ADMIN_KB)
    if action == "receipts":
        return await contest_menu(m, state, uid, st, d["area"], d["page"], d["indices"], args[0])
    await contest_menu(m, state, uid, st, d["area"], d["page"], args[0])


class Gift(StatesGroup):
    entering = State()


def gift_name(text):
    name = " ".join(text.split())
    if not name or len(name) > 100 or name.startswith("/") or name.isdecimal():
        raise ValueError("Впиши имя или @ник победителя, до 100 символов.")
    return name


def parse_gifts(text):
    rows = []
    for line in re.split(r"[\n,;]+", text.strip()):
        if not line.strip():
            continue
        match = re.fullmatch(r"№?\s*([0-9]{1,9})\s+(.+)", line.strip())
        if not match:
            raise ValueError("Укажи номер и имя на каждой строке. Например, «7 Анна».")
        rows.append((int(match[1]), gift_name(match[2])))
    if not 1 <= len(rows) <= 100:
        raise ValueError("За раз можно выдать от 1 до 100 билетов.")
    return rows


def gift_plan(st, rows, vi=None):
    """Диапазон определяет вариант даже тогда, когда один из вариантов уже занят."""
    plan, seen = [], set()
    for number, name in rows:
        possible = [i for i, v in enumerate(st["variants"])
                    if (vi is None or i == vi) and v["from_n"] <= number <= v["to_n"]]
        if not possible:
            raise ValueError(f"№ {number} вне диапазона. Проверь свободные номера.")
        if len(possible) != 1:
            raise ValueError(f"№ {number} есть в нескольких вариантах. Выбери вариант через /gift.")
        i = possible[0]
        v = st["variants"][i]
        if (i, number) in seen:
            raise ValueError(f"№ {number} повторяется в списке.")
        seen.add((i, number))
        if number not in v["free"] or str(number) in v["reserved"] or str(number) in v["sold"]:
            raise ValueError(f"№ {number} уже занят. Выбери другой номер.")
        plan.append((i, number, name))
    return plan


def issue_gifts(st, draft, admin_id):
    # Повторная проверка всего списка и выдача выполняются под одним замком Store.
    if admin_id not in ADMIN_IDS or st.get("contest_id") != draft["base"]:
        return False, "Конкурс или права изменились."
    try:
        plan = gift_plan(st, draft["rows"], draft.get("vi"))
    except ValueError as exc:
        return False, str(exc)
    stamp = now().isoformat()
    for vi, number, name in plan:
        v = st["variants"][vi]
        v["free"].remove(number)
        v["sold"][str(number)] = {
            "user_id": 0, "username": name, "order_id": new_id(), "free_gift": True,
            "verified_at": stamp, "verified_by": admin_id, "check_kind": "gift",
        }
    return True, gift_details(st, plan)


def gift_details(st, plan):
    return "\n".join(f"«{st['variants'][i]['name']}» · № {n} · {name}" for i, n, name in plan)


async def gift_prompt(m, state, st, d, step, page=0):
    # Каждый экран получает свой ключ. Старые кнопки не подтверждают новую выдачу.
    token = new_id()
    d = dict(d, key=token, step=step)
    prefix = f"gift:{token}:"
    rows = []
    title = f"🎁 {st['title']}"
    if d.get("vi") is not None:
        v = st["variants"][d["vi"]]
        title += f" · «{v['name']}»"
    if step in ("variant", "number"):
        if step == "variant":
            choices = [(f"{i + 1}. {v['name']} · {v['price']} ₽", i)
                       for i, v in enumerate(st["variants"]) if v["free"]]
            width, size = 1, VAR_PAGE
            prompt = "В какой вариант выдать билет?"
        else:
            choices = [(str(n), n) for n in v["free"]]
            width, size = (3 if v["to_n"] >= 10000 else 5), 15
            prompt = f"Победитель — {d['name']}\nВыбери свободный номер или напиши его сообщением."
        if not choices:
            await state.clear()
            return await m.answer("Свободных номеров нет. Проверь /status.", reply_markup=ADMIN_KB)
        page = min(page, (len(choices) - 1) // size)
        start = page * size
        buttons = [button(label, prefix + str(value)) for label, value in choices[start:start + size]]
        rows = [buttons[k:k + width] for k in range(0, len(buttons), width)]
        nav = []
        if page:
            nav.append(button("← Назад", prefix + f"p{page - 1}"))
        if start + size < len(choices):
            nav.append(button("Дальше →", prefix + f"p{page + 1}"))
        if nav:
            rows.append(nav)
    elif step == "name":
        prompt = ("Напиши имя или @ник победителя бесплатного розыгрыша.\n"
                  "Для нескольких билетов можно прислать список по одному на строке, например\n"
                  "1 Анна\n2 Олег")
    else:
        plan = gift_plan(st, d["rows"], d.get("vi"))
        prompt = f"{gift_details(st, plan)}\n\nВыдать бесплатно? Оплата и чек не нужны."
        rows.append([button("✅ Выдать билет" if len(plan) == 1 else f"✅ Выдать билеты ({len(plan)})", prefix + "ok")])
    rows.append([button("Отмена", prefix + "cancel")])
    await state.set_data(d)
    await state.set_state(Gift.entering)
    await say(m, f"{title}\n\n{prompt}", inline(rows))


@dp.message(F.text, Command("gift"))
@dp.message(F.text == GIFT_BUTTON)
async def gift(message: Message, state: FSMContext):
    if not admin(message):
        return await deny(message)
    if await state.get_state() == Setup.entering.state:
        return await message.answer("Сначала заверши настройку конкурса или выйди через /cancel.")
    await state.clear()
    st = await store.run()
    if not st["variants"]:
        return await message.answer("Сначала создай конкурс кнопкой «Новый конкурс».", reply_markup=ADMIN_KB)
    if not any(v["free"] for v in st["variants"]):
        return await message.answer("Свободных номеров нет. Проверь /status.", reply_markup=ADMIN_KB)
    d = {"base": st.get("contest_id")}
    args = message.text.split(maxsplit=1)
    if message.text.startswith("/") and len(args) > 1:
        try:
            d["rows"] = parse_gifts(args[1])
            return await gift_prompt(message, state, st, d, "confirm")
        except ValueError as exc:
            return await message.answer(str(exc), reply_markup=ADMIN_KB)
    if len(st["variants"]) == 1:
        d["vi"] = 0
        return await gift_prompt(message, state, st, d, "name")
    await gift_prompt(message, state, st, d, "variant")


async def gift_input(m, state, st, d, text):
    try:
        if d["step"] == "name":
            if not re.match(r"^№?\s*[0-9]+\s+", text) and "\n" not in text:
                d["name"] = gift_name(text)
                return await gift_prompt(m, state, st, d, "number")
            d["rows"] = parse_gifts(text)
        elif d["step"] == "number":
            match = re.fullmatch(r"№?\s*([0-9]{1,9})", text)
            if not match:
                raise ValueError("Нажми свободный номер или пришли его цифрами.")
            d["rows"] = [(int(match[1]), d["name"])]
        else:
            return await m.answer("Нажми кнопку в последнем сообщении или отмени через /cancel.")
        await gift_prompt(m, state, st, d, "confirm")
    except ValueError as exc:
        await m.answer(str(exc))
        if d["step"] == "number":
            await gift_prompt(m, state, st, d, "number")


@dp.message(StateFilter(Gift.entering))
async def gift_text(message: Message, state: FSMContext):
    if not admin(message):
        return await deny(message)
    d = await state.get_data()
    st = await store.run()
    if st.get("contest_id") != d["base"]:
        await state.clear()
        return await message.answer("Конкурс изменился. Открой /gift заново.", reply_markup=ADMIN_KB)
    await gift_input(message, state, st, d, (message.text or "").strip())


@dp.callback_query(F.data.startswith("gift:"))
async def gift_click(query: CallbackQuery, state: FSMContext):
    if not admin_callback(query):
        return await answer(query, "Только для администратора в личном чате.", True)
    match = re.fullmatch(r"gift:([a-f0-9]{20}):(ok|cancel|p?[0-9]{1,9})", query.data)
    d = await state.get_data()
    if not match or await state.get_state() != Gift.entering.state or d.get("key") != match[1]:
        return await answer(query, "Кнопка устарела. Проверь «Список» или открой /gift.", True)
    action, m = match[2], query.message
    await answer(query)
    if action == "cancel":
        await state.clear()
        await remove_buttons(query)
        return await m.answer("Выдача отменена.", reply_markup=ADMIN_KB)
    st = await store.run()
    if st.get("contest_id") != d["base"]:
        await state.clear()
        await remove_buttons(query)
        return await m.answer("Конкурс изменился. Открой /gift заново.", reply_markup=ADMIN_KB)
    step = d["step"]
    if step == "confirm" and action == "ok":
        issued, details = await store.run(lambda s: issue_gifts(s, d, query.from_user.id))
        await state.clear()
        await remove_buttons(query)
        if not issued:
            return await m.answer(f"Билеты не выданы. {details} Открой /gift.", reply_markup=ADMIN_KB)
        return await say(m, f"✅ Закреплено без оплаты\n{details}\n\nПроверить — «Список».", ADMIN_KB)
    if step in ("variant", "number") and action.startswith("p"):
        await remove_buttons(query)
        return await gift_prompt(m, state, st, d, step, int(action[1:]))
    if step == "variant" and action.isdigit():
        vi = int(action)
        if vi < len(st["variants"]) and st["variants"][vi]["free"]:
            d["vi"] = vi
            await remove_buttons(query)
            return await gift_prompt(m, state, st, d, "name")
        await remove_buttons(query)
        return await gift_prompt(m, state, st, d, "variant")
    if step == "number" and action.isdigit():
        await remove_buttons(query)
        return await gift_input(m, state, st, d, action)
    await m.answer("Выбери действие в последнем сообщении или выйди через /cancel.")


@dp.message(StateFilter(Setup.entering))
async def configure(message: Message, state: FSMContext):
    if not admin(message):
        await state.clear()
        return await deny(message)
    d = await state.get_data()
    step = d["step"]
    s = (message.text or "").strip()
    if not s or s.startswith("/"):
        return await message.answer("Жду текстовый ответ. Отменить настройку — /cancel.")
    if step == "more" and s.lower() not in ("да", "нет"):
        return await message.answer("Напиши «да» или «нет».")
    if step == "confirm":
        if s.lower() == "нет":
            return await cancel(message, state)
        overwrite = d["existing"] and s.lower() == "заменить"
        if not overwrite and s.lower() != "да":
            return await message.answer("Напиши «да» для сохранения или «нет» для отмены.")

        def save(st):
            if d["base"] != st.get("contest_id"):
                return 0
            return add_variants(st, d) if d["existing"] and not overwrite else start_contest(st, d)

        total = await store.run(save)
        await state.clear()
        if not total:
            return await message.answer(
                "Конкурс изменился или в нём остались участники. Настройки не изменены.", reply_markup=ADMIN_KB
            )
        await message.answer(
            f"Настройки сохранены. Вариантов в конкурсе — {total}. Открыть список — /status.",
            reply_markup=ADMIN_KB,
        )
        return
    if step == "more":
        if s.lower() == "да":
            await state.update_data(step="name")
            return await message.answer(QUESTIONS["name"])
        summary = [
            d["title"],
            d["subtitle"],
            f"СБП — {d['sbp_phone']} · {d['sbp_name']}",
            f"Комментарий — {d['sbp_comment']}",
        ]
        for v in d["variants"]:
            summary.append(
                f"«{v['name']}» · {v['from_n']}–{v['to_n']} · {v['price']} ₽ · "
                f"{v['minutes']} мин · {v['prizes'] or 'без описания призов'}"
            )
        if d["existing"]:
            summary.append("Добавить варианты к текущему конкурсу и обновить заголовок? Да / нет.")
            if can_replace(await store.run()):
                summary.append("Чтобы отправить текущий конкурс в архив и начать новый, напиши «заменить».")
        else:
            summary.append("Запустить конкурс? Да / нет.")
        await state.update_data(step="confirm")
        return await say(message, "\n".join(summary))
    if step in NUMERIC:
        if not re.fullmatch(r"[0-9]{1,9}", s):
            return await message.answer("Введи целое неотрицательное число, до 9 цифр.")
        value = int(s)
        if step in ("minutes", "price") and not value:
            return await message.answer("Значение должно быть больше нуля.")
        if step == "minutes" and value > 525600:
            return await message.answer("Укажи срок не больше года в минутах.")
        if step == "to_n" and not (d["from_n"] <= value < d["from_n"] + 10000):
            return await message.answer("Конец диапазона должен быть не меньше начала. До 10 000 номеров.")
    else:
        if step == "name" and any(v["name"].casefold() == s.casefold() for v in d["variants"]):
            return await message.answer("Выбери другое название для кнопки.")
        if len(s) > LIMITS[step]:
            return await message.answer(f"Сократи ответ до {LIMITS[step]} символов.")
        if step == "sbp_phone" and not re.fullmatch(r"\+?[0-9]{10,15}", re.sub(r"[()\s-]", "", s)):
            return await message.answer("Введи телефон для СБП с кодом страны.")
        value = "" if step in ("prizes", "subtitle") and s.lower() == "нет" else s
    d[step] = value
    if step == "prizes":
        fields = ("name", "from_n", "to_n", "price", "minutes", "prizes")
        d["variants"] = d["variants"] + [{k: d[k] for k in fields}]
    steps = list(QUESTIONS)
    d["step"] = steps[steps.index(step) + 1]
    await state.set_data(d)
    await message.answer(QUESTIONS[d["step"]])


# Привязка и публикация статуса отделены от замка данных.
publish_lock = asyncio.Lock()


def group_admin(m):
    return m.chat.type in GROUPS and not m.sender_chat and m.from_user and m.from_user.id in ADMIN_IDS


def set_post(st, chat, mid, photo):
    st.update(group_id=chat, status_message_id=mid, status_is_photo=photo)


async def pin_status(bot, chat, mid, old_id=None):
    """Сначала закрепляем новую версию. Другие закрепы группы не трогаем."""
    pinned = await optional(
        bot.pin_chat_message(chat_id=chat, message_id=mid, disable_notification=True),
        "Не удалось закрепить статус",
    )
    if not pinned:
        return "Не удалось закрепить сообщение. Проверь право бота «Закрепление сообщений» и повтори /setgroup."
    if old_id and old_id != mid:
        await optional(
            bot.unpin_chat_message(chat_id=chat, message_id=old_id),
            "Не удалось открепить прошлый статус",
        )
    return "Список свободных номеров закреплён. Он обновляется автоматически."


@dp.message(F.text, Command("setgroup"))
async def set_group(message: Message):
    if admin(message):
        return await message.answer("Отправь /setgroup в нужной группе от личного профиля.")
    if message.chat.type in GROUPS and message.sender_chat:
        return await message.answer(
            "Команда отправлена от имени чата. Для привязки отправь /setgroup от личного профиля администратора бота."
        )
    if not group_admin(message):
        return await deny(message)
    async with publish_lock:
        st = await store.run()
        chat = message.chat.id
        mid = st["status_message_id"] if is_linked(message, st) else None
        if mid:
            try:
                await message.bot.pin_chat_message(chat_id=chat, message_id=mid, disable_notification=True)
            except TelegramBadRequest as exc:
                if "message to pin not found" not in exc.message.lower() and "message not found" not in exc.message.lower():
                    return await message.answer("Проверь право бота закреплять сообщения и повтори /setgroup.")
            else:
                store.changed.set()
                return await message.answer("Группа уже подключена. Закреп обновляется автоматически.")
        sent = await message.answer(status_text(st, 3900), reply_markup=variant_kb(st, group=True))
        await store.run(lambda s: set_post(s, chat, sent.message_id, False))
        result = await pin_status(message.bot, chat, sent.message_id)
    await message.answer(result)


@dp.message(F.photo, Command("cover"))
async def cover(message: Message):
    if not group_admin(message):
        return await deny(message)
    async with publish_lock:
        st = await store.run()
        if not is_linked(message, st):
            return await message.answer("Сначала привяжи эту группу через /setgroup.")
        sent = await message.bot.send_photo(
            message.chat.id,
            message.photo[-1].file_id,
            caption=status_text(st, 980),
            reply_markup=variant_kb(st, group=True),
        )
        result = await pin_status(message.bot, message.chat.id, sent.message_id, st["status_message_id"])
        await store.run(lambda s: set_post(s, message.chat.id, sent.message_id, True))
    await message.answer(result)


@dp.message(F.photo | F.document)
async def media(message: Message):
    if group_admin(message) and message.photo:
        if is_linked(message, await store.run()):
            await message.answer("Для обложки пришли фото с подписью /cover. Чеки — только в личку.")
        return
    await check_file(message)


@dp.message(F.new_chat_members)
async def greet(message: Message):
    st = await store.run()
    if not is_linked(message, st) or not st["variants"]:
        return
    if any(not u.is_bot for u in message.new_chat_members):
        await message.answer(
            "Свободные номера — в закрепе. Напишите номер в группу. "
            "Для оплаты и отправки чека нажмите кнопку под ответом бота."
        )


@dp.message(F.text)
async def text_handler(message: Message):
    if message.sender_chat or not message.from_user or message.from_user.is_bot:
        return
    if admin(message):
        return await message.answer("Выбери действие в панели администратора.", reply_markup=ADMIN_KB)
    if message.text.startswith("/"):
        if private(message):
            await message.answer("Команда не найдена. Откройте меню через /start.")
        return
    await book(message)


@dp.message()
async def unsupported(message: Message):
    if admin(message):
        return await message.answer("Выбери действие в панели администратора.", reply_markup=ADMIN_KB)
    if private(message):
        await message.answer("Откройте /status, пришлите номер текстом, а чек — фото или PDF.")


@dp.callback_query()
async def stale(query: CallbackQuery):
    await answer(query, "Кнопка устарела. Откройте /start.", True)


@dp.error()
async def errors(event: ErrorEvent):
    exc = event.exception
    log.error(
        "Ошибка обработки %s, обновление %s",
        type(exc).__name__,
        event.update.update_id,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    q = event.update.callback_query
    m = event.update.message
    hint = "Не удалось завершить действие. Проверьте /my перед повтором. Не платите повторно."
    if q and (q.data or "").startswith("contest:") and admin_callback(q):
        hint = "Не удалось завершить действие. Проверь статус и архив перед повтором."
    if q:
        await answer(q, hint, True)
    elif m and private(m):
        await optional(m.answer(hint), "Не удалось сообщить об ошибке")
    elif m and m.chat.type in GROUPS and m.from_user and m.from_user.id in ADMIN_IDS:
        await optional(m.answer("Действие не выполнено. Проверь права бота и журнал."), "Ошибка в группе")
    return True


async def publish(bot, previous=None):
    """Обновляем самую свежую версию поста и не задерживаем ответы покупателям."""
    async with publish_lock:
        st = await store.run()
        chat, mid, photo = st["group_id"], st["status_message_id"], st["status_is_photo"]
        text = status_text(st, 980 if photo else 3900)
        kb = variant_kb(st, group=True)
        current = (chat, mid, photo, text, kb)
        error = None
        if chat and mid and current != previous:
            params = dict(chat_id=chat, message_id=mid, reply_markup=kb)
            try:
                if photo:
                    await bot.edit_message_caption(caption=text, **params)
                else:
                    await bot.edit_message_text(text=text, **params)
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message.lower():
                    error = exc
            except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
                error = exc
        # Во время правки поста мог прийти ещё один чек или решение.
        st = await store.run()
        stage = phase(st)
        if stage in ("review", "ready"):
            notice = f"«{st['title']}»\n{stage_text(st)}"

            def remember(data, key):
                if phase(data) == stage and data["group_id"] == chat:
                    data[key] = stage
                    data["sold_out_sent"] = stage == "ready"

            if chat and st["last_notice"] != stage:
                try:
                    await bot.send_message(chat, notice)
                except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
                    error = exc
                else:
                    await store.run(lambda s: remember(s, "last_notice"))
            if st.get("admin_notice") != stage and phase(await store.run()) == stage:
                extra = (
                    "\nОткрой «Чеки» или /checks. Сверь переводы перед подтверждением."
                    if stage == "review"
                    else "\nОткрой «Список» для эфира. После публикации видео нажми «🏁 Завершить»."
                )
                for uid in ADMIN_IDS:
                    await optional(
                        bot.send_message(uid, notice + extra), "Не удалось уведомить администратора"
                    )
                await store.run(lambda s: remember(s, "admin_notice"))
        if error:
            raise error
        return current


async def status_worker(bot):
    last = None
    store.changed.set()
    while True:
        try:
            try:
                expiry = store.next_expiry
                delay = max(0.05, min(15, (expiry - now()).total_seconds())) if expiry else 15
                await asyncio.wait_for(store.changed.wait(), timeout=delay)
            except asyncio.TimeoutError:
                await store.run()  # истёкшие брони, даже если никто не пишет
                if not store.changed.is_set():
                    continue
            await asyncio.sleep(0.6)
            store.changed.clear()
            last = await publish(bot, last)
        except Exception as exc:
            log.warning(
                "Ошибка обновления статуса (%s). Следующая попытка автоматически.", type(exc).__name__
            )
            delay = exc.retry_after + 1 if isinstance(exc, TelegramRetryAfter) else 30
            await asyncio.sleep(delay)
            store.changed.set()


async def menu_worker(bot):
    while True:
        try:
            await configure_menus(bot)
            return
        except Exception as exc:
            log.warning("Не удалось обновить меню (%s). Повторяю.", type(exc).__name__)
            await asyncio.sleep(exc.retry_after + 1 if isinstance(exc, TelegramRetryAfter) else 30)


async def main():
    global ADMIN_IDS, BOT_USERNAME
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ADMIN_IDS = admins_from_env()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("В настройках сервера не задан BOT_TOKEN.")
    await store.run()
    bot = Bot(token=token)
    try:
        while True:
            try:
                me = await bot.me()
                break
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as exc:
                log.warning("Telegram временно недоступен (%s)", type(exc).__name__)
                await asyncio.sleep(getattr(exc, "retry_after", 4) + 1)
        BOT_USERNAME = me.username
        if not BOT_USERNAME:
            raise RuntimeError("У бота нет имени пользователя Telegram.")
        log.info("Запущен @%s", BOT_USERNAME)
        tasks = [asyncio.create_task(status_worker(bot)), asyncio.create_task(menu_worker(bot))]
        try:
            await dp.start_polling(
                bot, close_bot_session=False, allowed_updates=dp.resolve_used_update_types()
            )
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
