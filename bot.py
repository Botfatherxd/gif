"""Гифтовая — @GiftovayaBot. Бот бесплатных Telegram-подарков (aiogram 3 + SQLite)."""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import random
import re
import secrets
import shutil
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote

import aiosqlite
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ChatMemberUpdated, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
                           InputMediaAnimation, InputMediaPhoto, InputMediaVideo, Message, WebAppInfo)
from aiogram.utils.text_decorations import html_decoration

try:  # локально можно держать .env, на bothost он не нужен
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Токен берётся ТОЛЬКО из переменной окружения BOT_TOKEN (на bothost.ru — в панели)
TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or "").strip()
if not TOKEN:
    raise SystemExit("Не задана переменная окружения BOT_TOKEN (добавьте её в панели bothost.ru)")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "aqrip").lstrip("@").lower()
DEFAULT_CHANNEL = os.getenv("MAIN_CHANNEL", "@Giftavaya")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _pick_db_path():
    """Одна-единственная база: DB_PATH из переменной, иначе самая свежая из существующих, иначе новая."""
    p = os.getenv("DB_PATH")
    if p:
        return p
    cands = [os.path.join(d, "bot.db") for d in ("/data", "/app/data", "/persistent")] + [
        os.path.join(BASE_DIR, "data", "bot.db"), os.path.join(os.getcwd(), "bot.db"), os.path.join(BASE_DIR, "bot.db")]
    have = [x for x in dict.fromkeys(cands) if os.path.exists(x)]
    if have:
        if len(have) > 1:
            logging.warning("Найдено несколько баз: %s. Используется самая свежая: %s", have, max(have, key=os.path.getmtime))
        return max(have, key=os.path.getmtime)
    for d in ("/data", "/app/data", "/persistent"):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, "bot.db")
    return os.path.join(BASE_DIR, "data", "bot.db")


DB_PATH = _pick_db_path()
BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")

RNG = random.SystemRandom()
DB: aiosqlite.Connection = None
KV: dict = {}
ADMINS: set = set()        # id админа (@aqrip) подхватывается автоматически
MODS_IDS: set = set()      # id модераторов
MOD_NAMES: set = set()     # username модераторов (если id ещё неизвестен)
BANNED: set = set()
BOT = None
BOT_USERNAME = "GiftovayaBot"
BUSY: set = set()

_orig_answer = CallbackQuery.answer


async def _safe_answer(self, *a, **kw):
    try:
        return await _orig_answer(self, *a, **kw)
    except TelegramBadRequest:
        return None


CallbackQuery.answer = _safe_answer


# ═════════════════════════ утилиты ═════════════════════════
def esc(s):
    return html.escape(str(s), quote=False)


def plain(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def fmt(c):
    return f"{c / 100:.2f}".rstrip("0").rstrip(".")


def parse(s):
    return int(round(float(str(s).replace(",", ".").strip()) * 100))


def clean_html(m):
    """Текст сообщения админа → безопасный HTML. Форматирование отбрасывается
    (оно настраивается отдельно в «Стиле»), сохраняются только премиум-эмодзи."""
    txt = m.text if m.text is not None else (m.caption or "")
    ents = m.entities if m.text is not None else m.caption_entities
    ents = [e for e in (ents or []) if e.type == "custom_emoji"]
    return html_decoration.unparse(txt, ents)


# ═════════════════════════ База данных ═════════════════════════
SCHEMA = """
create table if not exists users(id integer primary key, username text, balance integer default 0,
  ref_by integer, ref_earned integer default 0, tasks_done integer default 0, joined integer,
  ref_paid integer default 0, is_premium integer default 0, banned integer default 0,
  verified integer default 0, sub_ok integer default 1, unsub_pen integer default 0,
  last_sub_check integer default 0, pending text, frozen integer default 0, daily_ts integer default 0,
  streak integer default 0);
create table if not exists kv(k text primary key, v text);
create table if not exists tasks(id integer primary key autoincrement, title text, descr text,
  reward integer, kind text, chat text, url text, active integer default 1,
  hold_h real default 0, penalty integer default 0, ad_id integer default 0);
create table if not exists task_done(user_id integer, task_id integer, done_ts integer default 0,
  status text default 'ok', primary key(user_id, task_id));
create table if not exists task_skip(user_id integer, task_id integer, primary key(user_id, task_id));
create table if not exists submissions(id integer primary key autoincrement, task_id integer, user_id integer,
  media_type text, file_id text, status text default 'pending', reason text, ts integer);
create table if not exists giveaways(id integer primary key autoincrement, title text, prize integer,
  winners integer, end_ts integer, chats text, min_tasks integer default 0, min_refs integer default 0,
  status text default 'active');
create table if not exists gw_members(gw_id integer, user_id integer, primary key(gw_id, user_id));
create table if not exists withdrawals(id integer primary key autoincrement, user_id integer, amount integer,
  status text default 'pending', ts integer, note text, reason text, bonus_pct integer default 0, method text, details text);
create table if not exists cases(id integer primary key autoincrement, title text, price integer, active integer default 1);
create table if not exists case_items(id integer primary key autoincrement, case_id integer, title text,
  kind text, value integer default 0, weight real, item_key text);
create table if not exists checks(code text primary key, creator integer default 0, kind text, amount integer,
  max_act integer, used integer default 0, password text, photo text, title text, active integer default 1);
create table if not exists check_use(code text, user_id integer, primary key(code, user_id));
create table if not exists adv(user_id integer primary key, bet integer, stage integer default 0,
  hp integer, mult integer default 0, bonus integer default 0, extra text);
create table if not exists ledger(id integer primary key autoincrement, ts integer, user_id integer, src text, amount integer);
create table if not exists logs(id integer primary key autoincrement, ts integer, user_id integer, event text, details text);
create table if not exists mods(id integer primary key autoincrement, user_id integer, username text, added integer);
create table if not exists items(key text primary key, emoji text, name text, value integer, rarity text default 'rb',
  eid text default '', active integer default 1);
create table if not exists inventory(id integer primary key autoincrement, user_id integer, item_key text, ts integer,
  status text default 'own');
create table if not exists promos(code text primary key, amount integer, max_act integer, used integer default 0,
  active integer default 1, creator integer default 0, ts integer);
create table if not exists promo_use(code text, user_id integer, primary key(code, user_id));
create table if not exists ad_orders(id integer primary key autoincrement, user_id integer, chat text, ctitle text,
  qty integer, price integer, cost integer, title text, descr text, status text default 'pending', link text, task_id integer,
  done_count integer default 0, created integer, started integer, expires_ts integer, reason text);
create table if not exists ad_seen(task_id integer, user_id integer, member integer, primary key(task_id, user_id));
create table if not exists ad_joins(order_id integer, user_id integer, primary key(order_id, user_id));
create table if not exists reviews(id integer primary key autoincrement, user_id integer, wd_id integer, stars integer, ts integer);
"""

# столбцы, которых может не быть в базе от старых версий
COLUMNS = {
    "users": {"ref_paid": "integer default 0", "is_premium": "integer default 0", "banned": "integer default 0",
              "verified": "integer default 0", "sub_ok": "integer default 1", "unsub_pen": "integer default 0",
              "last_sub_check": "integer default 0", "pending": "text"},
    "tasks": {"hold_h": "real default 0", "penalty": "integer default 0"},
    "task_done": {"done_ts": "integer default 0", "status": "text default 'ok'"},
    "withdrawals": {"note": "text", "reason": "text", "bonus_pct": "integer default 0"},
    "adv": {"extra": "text"},
}
COLUMNS["users"].update({"ref_reward": "integer default 0", "nofreeze": "integer default 0", "agreed": "integer default 0", "frozen": "integer default 0", "daily_ts": "integer default 0", "streak": "integer default 0"})
COLUMNS["tasks"]["ad_id"] = "integer default 0"
COLUMNS["case_items"] = {"item_key": "text"}
COLUMNS["giveaways"] = {"prize_text": "text"}
COLUMNS["withdrawals"].update({"method": "text", "details": "text"})


async def fetchall(sql, args=()):
    async with DB.execute(sql, args) as c:
        return await c.fetchall()


async def fetchone(sql, args=()):
    async with DB.execute(sql, args) as c:
        return await c.fetchone()


async def run(sql, args=()):
    cur = await DB.execute(sql, args)
    await DB.commit()
    return cur


async def migrate():
    await DB.executescript(SCHEMA)
    for table, cols in COLUMNS.items():
        have = {r["name"] for r in await fetchall(f"pragma table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                await DB.execute(f"alter table {table} add column {col} {decl}")
    await DB.commit()


async def set_kv(k, v):
    KV[k] = v
    await run("insert into kv(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, v))


async def del_kv(k):
    KV.pop(k, None)
    await run("delete from kv where k=?", (k,))


# ═════════════════════════ Настройки ═════════════════════════
# ключ: (название, значение по умолчанию, тип: num | int | bool | text)
SETTINGS = {
    "sub_required": ("Обязательная подписка на канал (1/0)", "1", "bool"),
    "main_channel": ("Главный канал (@username)", DEFAULT_CHANNEL, "text"),
    "main_penalty": ("Штраф за отписку от канала, ⭐", "1", "num"),
    "captcha": ("Капча при входе (1/0)", "1", "bool"),
    "ref_need_tasks": ("Реферал засчитывается после N заданий друга", "3", "int"),
    "ref_lvl_steps": ("Друзей для уровней 1–10 (через запятую)", "0,3,7,12,20,30,45,65,90,120", "text"),
    "ref_tri_every": ("Бонус за каждых N друзей", "3", "int"),
    "ref_tri_min": ("Бонус за N друзей: на 1-м уровне, ⭐", "0.35", "num"),
    "ref_tri_max": ("Бонус за N друзей: на макс. уровне, ⭐", "2", "num"),
    "ref_unsub_mult": ("Штраф при отписке друга: множитель награды (и другу, и рефереру)", "2", "num"),
    "welcome_bonus": ("Бонус за старт, ⭐", "0", "num"),
    "min_withdraw": ("Минимум для вывода, ⭐", "15", "num"),
    "protect_phrase": ("Фраза в описании профиля для бонуса", "Под защитой @GiftovayaBot", "text"),
    "protect_bonus": ("Бонус к выплате за фразу, %", "10", "num"),
    "reward_min": ("Мин. награда за задание, ⭐", "0.2", "num"),
    "reward_max": ("Макс. награда за задание, ⭐", "3", "num"),
    "check_min": ("Мин. сумма чека пользователя, ⭐", "3", "num"),
    "promo_mod_max": ("Макс. сумма промокода от модератора (всего), ⭐", "10", "num"),
    "wd_need_refs": ("Друзей для вывода (баланс замораживается)", "3", "int"),
    "ad_price": ("Своё задание: цена за подписчика, ⭐", "0.45", "num"),
    "ad_min_qty": ("Своё задание: мин. подписчиков", "10", "int"),
    "ad_user_reward": ("Своё задание: награда пользователю, ⭐", "0.25", "num"),
    "ad_hold_h": ("Своё задание: часов держать подписку", "24", "num"),
    "ad_penalty": ("Своё задание: штраф за отписку, ⭐", "0.25", "num"),
    "ad_days": ("Своё задание: срок заказа, дней", "14", "int"),
    "coop_url": ("Ссылка «Сотрудничество в ЛС» («-» = ваш профиль)", "", "text"),
    "daily_base": ("Ежедневный бонус: базовый, ⭐", "0.1", "num"),
    "daily_step": ("Ежедневный бонус: прибавка за день серии, ⭐", "0.05", "num"),
    "daily_max": ("Ежедневный бонус: максимум, ⭐", "0.5", "num"),
    "top_prizes": ("Топ недели: призы по местам через запятую, ⭐", "30,15,5", "text"),
    "reward_chat": ("Чат с наградами за активность (@username)", "@pornlolunie", "text"),
    "chat_reward_every": ("Награда в чате: раз в N сообщений", "20", "int"),
    "chat_reward_amount": ("Награда в чате, ⭐", "0.25", "num"),
    "freeze_on": ("Заморозка баланса при выводе (1/0)", "1", "bool"),
    "nft_min": ("Минимум для вывода NFT, ⭐", "700", "num"),
    "gift_prices": ("Подарки для вывода звёздами: ключ:цена через запятую", "heart:15,bear:15,rose:25,cake:50,rocket:50,champagne:50,trophy:100,ring:100", "text"),
    "feed_on": ("Лента выплат в чат (1/0)", "1", "bool"),
    "feed_pins": ("Лента выплат: сколько сообщений держать закреплёнными", "5", "int"),
    "rate_gram": ("Курс: сколько gram за 1 ⭐ (для ленты)", "1", "num"),
    "rate_rub": ("Курс: сколько рублей за 1 ⭐ (для ленты)", "1", "num"),
    "after_task_on": ("Автореклама после задания (1/0)", "1", "bool"),
    "after_task_every": ("Автореклама: после каждого N-го задания", "1", "int"),
    "after_task_btn_text": ("Автореклама: текст кнопки («-» убрать)", "📢 Наш канал", "text"),
    "after_task_btn_url": ("Автореклама: ссылка кнопки", "https://t.me/Giftavaya", "text"),
    "sponsor_text": ("Спонсор: текст кнопки в меню", "", "text"),
    "sponsor_url": ("Спонсор: ссылка кнопки", "", "text"),
    "backup_hours": ("Бэкап базы админу каждые N часов (0 — выкл)", "6", "num"),
    "support_url": ("Ссылка поддержки (https://t.me/...) «-» убрать", "", "text"),
    "case_item_fmt": ("Формат строки приза в кейсе", "• {title} — {chance}%", "text"),
    "log_live": ("Присылать ВСЕ логи в чат (1/0)", "0", "bool"),
    "log_big": ("Крупный выигрыш для лога, ⭐", "20", "num"),
    "abuse_refs_hour": ("Тревога: рефералов в час от одного человека", "8", "int"),
}


def S(k):
    return KV.get(k) or SETTINGS[k][1]


def SN(k):
    """Настройка-сумма в сотых долях звезды."""
    return parse(S(k))


def main_channel():
    return S("main_channel")


# ═════════════════════════ Тексты экранов ═════════════════════════
# Формат: 1-я строка — заголовок, дальше основной блок, после строки --- — подпись.
# Оформление (жирный / курсив / цитата) задаётся отдельно в админке («🎨 Стиль»).
SCREENS = {
    "menu": ("Главное меню",
             "🎁 Гифтовая — бесплатные подарки Telegram\n"
             "Выполняй задания, приглашай друзей, открывай кейсы и отправляйся в новогоднее приключение.\n\n"
             "💰 Баланс: {balance} ⭐\n---\nВыбери раздел ниже 👇"),
    "task_view": ("Задание",
                  "Задание: {title}\nОписание: {descr}\n\n🎁 Награда: {reward} ⭐{hold}\n---\n{hint}"),
    "task_shot": ("Задание: просьба прислать скриншот",
                  "📸 Ручная проверка\nОтправьте видео / фото, где видно выполненное условие.\n"
                  "Модератор проверит вашу заявку в течение 1 - 2 часов."),
    "task_sent": ("Задание: скриншот отправлен",
                  "✅ Заявка отправлена\nМодератор проверит её в течение 1 - 2 часов.\n---\nМы сообщим о результате в этом чате."),
    "task_done": ("Задание: выполнено", "✅ Задание выполнено\n+{reward} ⭐ уже на балансе{hold}\n---\nСледующее задание уже ждёт тебя 👇"),
    "task_none": ("Задания: список пуст",
                  "🎉 Заданий пока нет\nТы выполнил или пропустил все доступные задания.\n---\nЗагляни позже — мы регулярно добавляем новые!"),
    "profile": ("Профиль",
                "💎 Профиль\n👤 ID: {id}\n💬 Баланс: {balance} ⭐\n✅ Выполнено заданий: {done}\n"
                "👥 Друзей: {refs} (с Premium: {refs_prem})\n⭐️ Доход с рефералов: {ref_earned} ⭐\n"
                "⚡ Уровень рефера: {lvl} из {lvl_max}\n\n"
                "💎 Твоя ссылка:\n{link}\n\n"
                "💰 Сейчас за друга: {cur_reward} ⭐️ (с Premium: {cur_prem} ⭐️) и {cur_pct}% от его заработка. "
                "Бонус за каждых {tri_every} друзей: {tri_cur} ⭐️\n"
                "📈 С каждым уровнем доход растёт: за друга от {lo_reward} до {hi_reward} ⭐️ (с Premium: от {lo_prem} до {hi_prem} ⭐️), "
                "доля с заработка друга от {lo_pct}% до {hi_pct}%, бонус за каждых {tri_every} друзей от {lo_tri} до {hi_tri} ⭐️\n"
                "🎯 До следующего уровня: {next_left} друз.\n\n"
                "Друг засчитывается, когда выполнит хотя бы {need_tasks} задания. "
                "При отписке друга штраф получают и он, и ты — ×{mult} от награды."),
    "withdraw": ("Выводы",
                 "💸 Вывод звёзд\n💰 Баланс: {balance} ⭐\n📉 Минимум: {min} ⭐\n👥 Друзей для вывода: {need} (приглашено: {have})\n\n"
                 "🛡 Хочешь +{bonus}% к выплате? Добавь в описание профиля фразу:\n{protect}\n---\n"
                 "Бонус проверяется автоматически при создании заявки."),
    "wd_method": ("Вывод: способ", "💸 Как выводим?\nВыбери способ вывода.\n---\nДля GRAM-TON и рублей понадобится указать адрес кошелька или номер карты."),
    "frozen": ("Заморозка баланса",
               "🧊 Баланс заморожен\nДля вывода нужно пригласить друзей: {need} (приглашено: {have}, осталось: {left}).\n"
               "Пока условие не выполнено, звёзды нельзя тратить — ни на кейсы, ни на приключение, ни на чеки.\n\n"
               "🔗 Твоя ссылка:\n{link}\n---\nКак только друзья пройдут проверку, баланс разморозится автоматически."),
    "daily": ("Ежедневный бонус", "🎁 Ежедневный бонус\n{note}\n🔥 Серия: {streak} дн.\n💰 Баланс: {balance} ⭐\n---\nЗаходи каждый день — награда растёт!"),
    "top": ("Топ приглашений", "🏆 Топ приглашений недели\n{rows}\n\n👤 Ты пригласил: {me}\n⏳ До итогов: {left}\n🎁 Призы по местам: {prizes} ⭐\n---\nПриглашай друзей и попадай в топ!"),
    "ad_info": ("Своё задание: условия",
                "➕ Своё задание — реклама вашего канала\nПриведём живых подписчиков в ваш канал. Вы платите только за результат.\n\n"
                "💰 Условия\n• Цена: {price} ⭐ за 1 подписчика (ПДП)\n• Минимальный заказ: {min_qty} подписчиков ({min_cost} ⭐)\n"
                "• Оплата: звёздами с баланса в боте или по договорённости в личных сообщениях\n\n"
                "⚙️ Как это работает\n"
                "1️⃣ Добавьте бота в администраторы вашего канала (хватит права «Приглашение пользователей»)\n"
                "2️⃣ Нажмите «Оплатить балансом» и укажите канал, количество подписчиков, название и описание задания\n"
                "3️⃣ Модератор проверяет канал и заявку — до 1–2 часов. Если заявку отклонят, звёзды вернутся полностью\n"
                "4️⃣ После одобрения бот сам создаёт отдельную пригласительную ссылку для вашего заказа и ставит её в условие задания "
                "вместо нашего канала — так мы точно считаем тех, кто перешёл именно к вам\n"
                "5️⃣ Пользователь переходит по ссылке, подписывается, жмёт «Проверить» и получает {reward} ⭐, а вам засчитывается подписчик. "
                "Тем, кто уже подписан на канал, задание не показывается\n"
                "6️⃣ Подписчики обязаны оставаться в канале {hold} ч. — иначе бот штрафует их\n"
                "7️⃣ Когда набрано нужное количество (или прошло {days} дн.), задание автоматически снимается, ссылка отзывается, "
                "а остаток звёзд за невыполненные подписки возвращается вам на баланс\n\n"
                "📊 Прогресс и статусы — в разделе «Мои заказы»\n---\n"
                "Нужен крупный заказ, закреп или спецпроект? Нажмите «Сотрудничество в ЛС» и напишите нам."),
    "promo": ("Промокод", "🎟 Промокод\nОтправь промокод одним сообщением и получи звёзды на баланс!\n---\nПромокоды мы публикуем в нашем канале."),
    "support": ("Поддержка", "🆘 Поддержка\nВозник вопрос или проблема? Напиши нам — поможем!\n---\nОбычно отвечаем в течение нескольких часов."),
    "upgrade": ("Апгрейд", "🚀 Апгрейд\nУлучши предмет на более дорогой. Чем дороже цель — тем ниже шанс. Можно добавить звёзды, чтобы поднять шанс.\n---\nВыбери свой предмет 👇"),
    "upgrade_target": ("Апгрейд: выбор цели", "🎯 Цель апгрейда\nУлучшаем: {src}\nВыбери, на что менять — шанс указан рядом с предметом.\n---\nПредмет сгорает при неудаче."),
    "upgrade_confirm": ("Апгрейд: подтверждение", "🚀 {src} → {dst}\n🎯 Шанс успеха: {chance}%\n💰 Доплата: {add} ⭐ (баланс {balance} ⭐)\n---\nДобавь звёзды, чтобы поднять шанс, и жми «Улучшить»."),
    "upgrade_win": ("Апгрейд: успех", "🎉 Успех!\n{src} превратился в {dst}\nШанс был {chance}%\n---\nПредмет уже в инвентаре — выводи или улучшай дальше."),
    "upgrade_lose": ("Апгрейд: неудача", "💥 Не вышло…\n{src} сгорел (шанс был {chance}%)\n---\nПопробуй ещё раз с другим предметом."),
    "cases": ("Кейсы", "📦 Кейсы\nОткрывай кейсы и забирай призы!\n\n💰 Баланс: {balance} ⭐\n---\nВыбери кейс 👇"),
    "case_view": ("Кейс: карточка", "📦 {title}\n💎 Цена: {price} ⭐\n\n{descr}🎯 Что может выпасть:\n{items}"),
    "case_open": ("Кейс: анимация (заголовок)", "🎰 Открываем {title}…"),
    "case_win_stars": ("Кейс: выигрыш звёзд", "🎉 Выигрыш: {prize}\n+{value} ⭐ уже на балансе!\n\n💰 Баланс: {balance} ⭐"),
    "case_win_gift": ("Кейс: выигрыш подарка", "🎉 Выигрыш: {prize}\nЗаявка на выдачу отправлена администратору!\n\n💰 Баланс: {balance} ⭐"),
    "case_none": ("Кейс: пусто", "💨 {prize}\nНа этот раз не повезло…\n\n💰 Баланс: {balance} ⭐"),
    "checks": ("Чеки",
               "🧾 Чеки\nСоздай чек, чтобы отправить звёзды другу, или активируй чужой.\n\n"
               "📉 Минимальная сумма чека: {min} ⭐\n💰 Баланс: {balance} ⭐"),
    "giveaways": ("Розыгрыши", "🎉 Розыгрыши\nВыбери розыгрыш и участвуй!"),
    "gw_view": ("Розыгрыш: карточка",
                "🎉 {title}\n🏆 Приз: {prize} × {winners} победителей\n⏰ До: {end} МСК\n\n"
                "📋 Условия:\n{conditions}\n\n👥 Участников: {n}"),
    "gate": ("Обязательная подписка",
             "📢 Обязательная подписка\nЧтобы пользоваться ботом, подпишись на наш канал {channel}.\n---\n"
             "Проверка идёт автоматически — подпишись и подожди пару секунд ⏱"),
    "captcha": ("Капча", "🤖 Быстрая проверка\nРеши пример: {expr} = ?\n---\nНажми на правильный ответ"),
    "after_task": ("Автореклама после задания", "📣 Не пропусти!\nЗагляни в наш канал — розыгрыши, промокоды и новые задания каждый день.\n---\n@Giftavaya"),
    "terms": ("Пользовательское соглашение", "{link}\nЗабыл указать, людям с казино в нике не производятся выплаты.\n---\nНажимая «Принять», вы соглашаетесь с условиями соглашения."),
    "paused": ("Пауза бота", "🛠 Технический перерыв\nБот временно на паузе. Скоро вернёмся!"),
    "review": ("Отзыв после выплаты", "⭐ Оцените выплату\nВаша заявка выполнена! Как всё прошло?\n---\nНажмите на звезду — чем дальше, тем выше оценка."),
    "review_done": ("Отзыв: спасибо", "💛 Спасибо за оценку!\nВаша оценка: {stars}"),
}
# экраны, которые редактируются «на месте» — медиа к ним не подключается
NO_MEDIA = {"adv_stage", "game_win", "game_lose", "case_open", "case_win_stars", "case_win_gift", "case_none",
            "review", "review_done", "captcha", "task_done", "task_sent", "task_shot"}


# ═════════════════════════ Стиль (оформление отдельно от текста) ═════════════════════════
DEFAULT_STYLE = {"title": "b", "body": "b", "footer": "i", "quote": "1"}
SCREEN_STYLE = {"ad_info": {"quote": "2"}}
STYLE_CYCLE = ["b", "i", "bi", "n"]
STYLE_NAMES = {"b": "жирный", "i": "курсив", "bi": "жирный курсив", "n": "обычный"}
QUOTE_NAMES = {"0": "нет", "1": "цитата", "2": "сворачиваемая цитата"}


def stget(key, part):
    v = KV.get(f"st:{key}:{part}")
    if v is None:
        v = KV.get(f"style_{part}") or SCREEN_STYLE.get(key, {}).get(part) or DEFAULT_STYLE[part]
    return v


def wrapst(h, st):
    if not h:
        return h
    return {"b": f"<b>{h}</b>", "i": f"<i>{h}</i>", "bi": f"<b><i>{h}</i></b>"}.get(st, h)


def style_text(key, raw):
    main, _, footer = raw.partition("\n---\n")
    lines = main.strip("\n").split("\n")
    title, body = lines[0], "\n".join(lines[1:]).strip("\n")
    out = [wrapst(title, stget(key, "title"))]
    if body.strip():
        b = wrapst(body, stget(key, "body"))
        q = stget(key, "quote")
        if q == "1":
            b = f"<blockquote>{b}</blockquote>"
        elif q == "2":
            b = f"<blockquote expandable>{b}</blockquote>"
        out.append(b)
    if footer.strip():
        out.append(wrapst(footer.strip(), stget(key, "footer")))
    return "\n\n".join(out)


def render(key, **kw):
    """Текст экрана: шаблон (из админки или по умолчанию) + переменные + оформление."""
    raw = KV.get(f"text:{key}") or SCREENS[key][1]
    for k, v in kw.items():
        raw = raw.replace("{" + k + "}", str(v))
    return style_text(key, raw)


def bold(text):
    return f"<b>{text}</b>"


# ═════════════════════════ Кнопки ═════════════════════════
BUTTONS = {
    "tasks": "📋 Задания", "profile": "👤 Профиль", "withdraw": "💸 Выводы", "support": "🆘 Поддержка",
    "up": "🚀 Апгрейд", "giveaways": "🎉 Розыгрыши", "cases": "📦 Кейсы", "checks": "🧾 Чеки",
    "back": "⬅️ Назад", "adm": "⚙️", "dyn": "•",
    "go": "🔗 Ссылка", "accept": "✅ Принять", "promo": "🎟 Промокод", "inv": "🎒 Инвентарь", "miniapp": "📱 Mini App", "daily": "🎁 Бонус", "top": "🏆 Топ",
    "ad_add": "➕ Добавить своё задание", "ad_pay": "💳 Оплатить балансом", "ad_coop": "✉️ Сотрудничество в ЛС",
    "ad_my": "📊 Мои заказы", "ad_confirm": "✅ Подтвердить и оплатить",
    "m_ton": "💎 GRAM-TON", "m_nft": "🖼 NFT", "m_stars": "⭐ Звезды", "m_rub": "🇷🇺 Рубли", "check": "✅ Проверить", "skip": "⏭ Пропустить", "reset_skips": "🔄 Показать пропущенные",
    "share": "📤 Пригласить друзей", "wd_do": "💸 Вывести", "cancel": "❌ Отмена", "write": "✉️ Написать в поддержку",
    
    
    
    "channel": "📢 Канал {n}", "join": "🎟 Участвовать",
    "open_case": "🔓 Открыть за {price} ⭐", "again_case": "🔁 Ещё раз ({price} ⭐)", "all_cases": "📦 Все кейсы",
    "ck_activate": "✅ Активировать", "ck_new": "➕ Создать чек", "ck_my": "📜 Мои чеки", "ck_act": "🎟 Активировать чек",
    "ck_del": "🗑 Удалить и вернуть остаток", "sub_go": "📢 Подписаться", "sub_check": "✅ Проверить подписку",
}
DEFAULT_BSTYLE = {"check": "success", "sub_check": "success", "ck_activate": "success", "join": "success"}


def B(name, cb=None, url=None, label=None, st=None, app=None, **fkw):
    """Кнопка. По умолчанию синяя (style=primary). Название, эмодзи и цвет меняются в админке."""
    if label is None:
        label = KV.get(f"btn:{name}") or BUTTONS.get(name, name)
        for k, v in fkw.items():
            label = label.replace("{" + k + "}", str(v))
    kw = {"text": label}
    if cb:
        kw["callback_data"] = cb
    if url:
        kw["url"] = url
    if app:
        kw["web_app"] = WebAppInfo(url=app)
    style = st or KV.get(f"bstyle:{name}") or DEFAULT_BSTYLE.get(name, "primary")
    if style in ("primary", "success", "danger"):
        kw["style"] = style
    em = KV.get(f"bemoji:{name}")
    if em:
        kw["icon_custom_emoji_id"] = em
    return InlineKeyboardButton(**kw)


def KB(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def K(rows):
    """Быстрая клавиатура для админки: [(текст, callback | https-ссылка[, стиль])]."""
    out = []
    for row in rows:
        r = []
        for it in row:
            t, cb = it[0], it[1]
            st = it[2] if len(it) > 2 else None
            r.append(B("adm", url=cb, label=t, st=st) if cb.startswith("http") else B("adm", cb, label=t, st=st))
        out.append(r)
    return KB(out)


# ═════════════════════════ Медиа (фото / видео / гиф) ═════════════════════════
def get_media(key):
    v = KV.get(f"media:{key}")
    if v and ":" in v:
        t, fid = v.split(":", 1)
        return t, fid
    p = KV.get(f"photo:{key}")
    return ("photo", p) if p else (None, None)


async def set_media(key, mt, fid):
    await del_kv(f"photo:{key}")
    await set_kv(f"media:{key}", f"{mt}:{fid}")


async def del_media(key):
    await del_kv(f"photo:{key}")
    await del_kv(f"media:{key}")


def extract_media(m):
    if m.photo:
        return "photo", m.photo[-1].file_id
    if m.animation:
        return "animation", m.animation.file_id
    if m.video:
        return "video", m.video.file_id
    return None, None


def has_media(msg):
    return bool(msg.photo or msg.video or msg.animation)


def input_media(mt, fid, caption):
    cls = {"photo": InputMediaPhoto, "video": InputMediaVideo, "animation": InputMediaAnimation}[mt]
    return cls(media=fid, caption=caption, parse_mode=ParseMode.HTML)


async def send_media(bot, chat_id, mt, fid, caption=None, kb=None):
    fn = {"photo": bot.send_photo, "video": bot.send_video, "animation": bot.send_animation}[mt]
    return await fn(chat_id, fid, caption=caption, reply_markup=kb)


async def send_screen(bot, chat_id, key, text, kb):
    mt, fid = get_media(key)
    if not mt:
        return await bot.send_message(chat_id, text, reply_markup=kb)
    if len(plain(text)) > 1000:
        await send_media(bot, chat_id, mt, fid)
        return await bot.send_message(chat_id, text, reply_markup=kb)
    return await send_media(bot, chat_id, mt, fid, text, kb)


async def show(ev, key, text, kb):
    """Показывает экран (с медиа, если оно задано админом). Для callback — правит сообщение на месте."""
    mt, fid = get_media(key)
    bot = ev.bot
    if isinstance(ev, CallbackQuery):
        msg = ev.message
        hm = has_media(msg)
        try:
            if not mt and not hm:
                await msg.edit_text(text, reply_markup=kb)
                return
            if mt and hm and len(plain(text)) <= 1000:
                await msg.edit_media(input_media(mt, fid, text), reply_markup=kb)
                return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
        try:
            await msg.delete()
        except Exception:
            pass
        chat_id = msg.chat.id
    else:
        chat_id = ev.chat.id
    await send_screen(bot, chat_id, key, text, kb)


async def safe_edit(msg, text, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb)
    except Exception:
        pass


async def warn(ev, text):
    if isinstance(ev, CallbackQuery):
        await ev.answer(text, show_alert=True)
    else:
        await ev.answer(text)


class Ctx:
    """Лёгкая «обёртка» чата — чтобы вызывать разделы бота без сообщения/кнопки."""

    def __init__(self, bot, chat_id, uid):
        self.bot = bot
        self.chat = SimpleNamespace(id=chat_id)
        self.from_user = SimpleNamespace(id=uid, username=None, full_name="")

    async def answer(self, text, **kw):
        return await self.bot.send_message(self.chat.id, text, **kw)


class St(StatesGroup):
    text = State()
    media = State()
    btn = State()
    task = State()
    taskedit = State()
    gw = State()
    setting = State()
    wd = State()
    bet = State()
    case = State()
    chk = State()
    chkuser = State()
    chkpwd = State()
    chkact = State()
    shot = State()
    reason = State()
    finduser = State()
    adjust = State()
    stages = State()
    mods = State()
    post = State()
    pbtn = State()
    promo = State()
    promonew = State()
    ad = State()


# ═════════════════════════ Роли, логи, баланс ═════════════════════════
usr = Router()
mod = Router()   # админ + модераторы
adm = Router()   # только админ


def is_admin_user(u):
    return bool(u) and (u.id in ADMINS or (u.username or "").lower() == ADMIN_USERNAME)


def is_staff_user(u):
    if not u:
        return False
    return is_admin_user(u) or u.id in MODS_IDS or (u.username or "").lower() in MOD_NAMES


def staff_ids():
    return set(ADMINS) | set(MODS_IDS)


class IsAdmin(Filter):
    async def __call__(self, ev) -> bool:
        return is_admin_user(ev.from_user)


class IsStaff(Filter):
    async def __call__(self, ev) -> bool:
        return is_staff_user(ev.from_user)


mod.message.filter(IsStaff())
mod.callback_query.filter(IsStaff())
adm.message.filter(IsAdmin())
adm.callback_query.filter(IsAdmin())


async def observe(u):
    uname = (u.username or "").lower()
    if uname == ADMIN_USERNAME and u.id not in ADMINS:
        ADMINS.add(u.id)
        await set_kv("admin_id", str(u.id))
    if uname and uname in MOD_NAMES and u.id not in MODS_IDS:
        MODS_IDS.add(u.id)
        MOD_NAMES.discard(uname)
        await run("update mods set user_id=? where lower(username)=?", (u.id, uname))


async def load_mods():
    MODS_IDS.clear()
    MOD_NAMES.clear()
    for r in await fetchall("select * from mods"):
        if r["user_id"]:
            MODS_IDS.add(r["user_id"])
        elif r["username"]:
            MOD_NAMES.add(r["username"].lower())


async def log(event, uid=None, details="", important=False):
    """Пишет событие в БД; важные (или все, если log_live=1) дублирует админу в чат."""
    await run("insert into logs(ts,user_id,event,details) values(?,?,?,?)", (int(time.time()), uid, event, details))
    if BOT and (important or S("log_live") == "1"):
        text = f"📜 <b>{event}</b>" + (f"\n👤 <code>{uid}</code>" if uid else "") + (f"\n{details}" if details else "")
        for a in ADMINS:
            try:
                await BOT.send_message(a, text, disable_notification=not important)
            except Exception:
                pass


async def notify_staff(text, kb=None, media=None, silent=False):
    for a in staff_ids():
        try:
            if media:
                await send_media(BOT, a, media[0], media[1], text, kb)
            else:
                await BOT.send_message(a, text, reply_markup=kb, disable_notification=silent)
        except Exception:
            pass


async def balance_of(uid):
    r = await fetchone("select balance from users where id=?", (uid,))
    return r["balance"] if r else 0


async def ledger(uid, src, amount):
    await run("insert into ledger(ts,user_id,src,amount) values(?,?,?,?)", (int(time.time()), uid, src, amount))


async def debit(uid, amount, src):
    await run("update users set balance=balance-? where id=?", (amount, uid))
    await ledger(uid, src, -amount)


def lvl_steps():
    try:
        st = [int(x) for x in S("ref_lvl_steps").split(",")]
    except Exception:
        st = [0, 3, 7, 12, 20, 30, 45, 65, 90, 120]
    return st if len(st) >= 2 else [0, 3]


def ref_level(n):
    return max(1, sum(1 for x in lvl_steps() if n >= x))


def lvl_params(level):
    """Уровень 1…M: награда за друга 1→2 ⭐ (Premium 1.5→4 ⭐), доля с заработка друга 25%→70%."""
    m = len(lvl_steps())
    k = (min(level, m) - 1) / max(1, m - 1)
    return {"base": int(round((1 + k) * 100)), "prem": int(round((1.5 + 2.5 * k) * 100)), "pct": 25 + 45 * k,
            "tri": int(round((SN("ref_tri_min") + (SN("ref_tri_max") - SN("ref_tri_min")) * k)))}


async def credit(bot, uid, amount, task=False, commission=False, src="misc"):
    await run("update users set balance=balance+?, tasks_done=tasks_done+? where id=?", (amount, 1 if task else 0, uid))
    await ledger(uid, src, amount)
    if task:
        await ref_bonus(bot, uid)
    if not commission:
        return
    u = await fetchone("select ref_by, ref_paid from users where id=?", (uid,))
    if u and u["ref_by"] and u["ref_paid"]:
        com = int(amount * lvl_params(ref_level(await refs_count(u["ref_by"])))["pct"] / 100)
        if com > 0:
            await run("update users set balance=balance+?, ref_earned=ref_earned+? where id=?", (com, com, u["ref_by"]))
            await ledger(u["ref_by"], "ref", com)
            try:
                await bot.send_message(u["ref_by"], bold(f"👥 Реферальный бонус: +{fmt(com)} ⭐"))
            except Exception:
                pass


async def ref_bonus(bot, uid):
    """Друг засчитывается после N выполненных заданий: рефереру — награда по его уровню (с Premium больше)."""
    u = await fetchone("select ref_by, ref_paid, is_premium, tasks_done from users where id=?", (uid,))
    if not u or not u["ref_by"] or u["ref_paid"] or u["tasks_done"] < int(float(S("ref_need_tasks"))):
        return
    cur = await run("update users set ref_paid=1 where id=? and ref_paid=0", (uid,))
    if cur.rowcount == 0:
        return
    ref = u["ref_by"]
    n = await refs_count(ref)                 # уже с этим другом
    old_lvl, new_lvl = ref_level(n - 1), ref_level(n)
    p = lvl_params(old_lvl)
    amt = p["prem"] if u["is_premium"] else p["base"]
    await run("update users set balance=balance+?, ref_earned=ref_earned+? where id=?", (amt, amt, ref))
    await run("update users set ref_reward=? where id=?", (amt, uid))
    await ledger(ref, "ref_bonus", amt)
    tri, every = 0, max(1, int(float(S("ref_tri_every"))))
    if n % every == 0:                         # бонус за каждых N засчитанных друзей, растёт с уровнем
        tri = lvl_params(new_lvl)["tri"]
        await run("update users set balance=balance+?, ref_earned=ref_earned+? where id=?", (tri, tri, ref))
        await ledger(ref, "ref_tri", tri)
    try:
        who = "с Telegram Premium ⭐ " if u["is_premium"] else ""
        text = bold(f"👥 Друг {who}засчитан: +{fmt(amt)} ⭐")
        if tri:
            text += bold(f"\n🎁 Бонус за каждых {every} друзей: +{fmt(tri)} ⭐")
        if new_lvl > old_lvl:
            text += bold(f"\n⚡ Новый уровень рефера: {new_lvl} из {len(lvl_steps())}!")
        await bot.send_message(ref, text)
    except Exception:
        pass


async def risk_summary(uid):
    u = await fetchone("select * from users where id=?", (uid,))
    if not u:
        return ""
    refs = await fetchone("select count(*) n, coalesce(sum(is_premium),0) p from users where ref_by=?", (uid,))
    src = await fetchall("select src, sum(amount) s from ledger where user_id=? group by src", (uid,))
    days = (int(time.time()) - (u["joined"] or int(time.time()))) // 86400
    parts = ", ".join(f"{r['src']}: {fmt(r['s'])}" for r in src) or "—"
    return (f"🔎 <b>Анти-абьюз</b>\nВ боте: {days} дн. • Premium: {'да' if u['is_premium'] else 'нет'} • "
            f"username: {'есть' if u['username'] else 'нет'}\nЗаданий: {u['tasks_done']} • Друзей: {refs['n']} "
            f"(Premium: {refs['p']})\nДоход по источникам (⭐): {parts}")


# ═════════════════════════ Подписка на канал + капча ═════════════════════════
SUBCACHE: dict = {}
AUTO: set = set()
CAP: dict = {}

# 50 заготовок для капчи
CAPTCHA = [
    "9+12", "7+8", "14+5", "6+19", "11+14", "8+8", "13+9", "5+17", "10+15", "4+26", "18+7", "2+29", "16+6", "12+12",
    "9+9", "3+28", "21+4",
    "3-3", "15-6", "20-7", "18-9", "25-8", "14-5", "30-12", "19-4", "27-10", "16-7", "12-3", "40-15", "33-11", "22-9",
    "17-8", "50-25", "9-4",
    "6*2", "4*5", "3*7", "8*3", "5*5", "9*2", "7*4", "6*6", "2*12", "3*9", "5*8", "4*7", "10*3", "8*2", "9*3", "7*5",
]


def cap_solve(expr):
    a, op, b = re.match(r"(\d+)([+\-*])(\d+)", expr).groups()
    a, b = int(a), int(b)
    return a + b if op == "+" else a - b if op == "-" else a * b


async def member_status(bot, chat, uid):
    """True — подписан, False — не подписан, None — не удалось проверить (бот не админ и т.п.)."""
    try:
        cid = int(chat) if str(chat).lstrip("-").isdigit() else chat
        m = await bot.get_chat_member(cid, uid)
        if m.status == "restricted":
            return bool(getattr(m, "is_member", False))
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return None


async def is_member(bot, chat, uid):
    return await member_status(bot, chat, uid) is True


async def check_main_sub(bot, uid, fresh=False):
    if S("sub_required") != "1":
        return True
    now = time.time()
    t = SUBCACHE.get(uid)
    if not fresh and t and t > now - 120:
        return True
    st = await member_status(bot, main_channel(), uid)
    if st is False:
        SUBCACHE.pop(uid, None)
        return False
    SUBCACHE[uid] = now   # True или None (не удалось проверить — не блокируем людей)
    return True


async def apply_unsub_penalty(bot, uid):
    cur = await run("update users set sub_ok=0, unsub_pen=1 where id=? and verified=1 and unsub_pen=0", (uid,))
    if cur.rowcount == 0:
        return
    amt = SN("main_penalty")
    fr = await fetchone("select ref_by, ref_paid, ref_reward from users where id=?", (uid,))
    if fr and fr["ref_by"] and fr["ref_paid"] and fr["ref_reward"]:
        amt = int(fr["ref_reward"] * float(S("ref_unsub_mult")))
        await debit(fr["ref_by"], amt, "penalty")
        try:
            await bot.send_message(fr["ref_by"], bold(f"⚠️ Ваш друг отписался от канала. Штраф: −{fmt(amt)} ⭐"))
        except Exception:
            pass
    if amt > 0:
        await debit(uid, amt, "penalty")
    await log("Отписка от канала", uid, f"штраф {fmt(amt)} ⭐" + (" (и рефереру)" if fr and fr["ref_paid"] and fr["ref_reward"] else ""), important=False)
    try:
        await bot.send_message(uid, bold(f"⚠️ Вы отписались от {esc(main_channel())}.\nШтраф: −{fmt(amt)} ⭐\n"
                                         "Подпишитесь снова, чтобы продолжить пользоваться ботом."))
    except Exception:
        pass


def menu_kb():
    rows = [[B("tasks", "tasks")],
            [B("profile", "profile"), B("withdraw", "withdraw")],
            [B("up", "upgrade"), B("cases", "cases")],
            [B("daily", "daily"), B("top", "top")],
            [B("giveaways", "gw"), B("support", "support")]]
    if MINIAPP_URL:
        rows.insert(1, [B("miniapp", app=MINIAPP_URL)])
    if S("sponsor_text") and S("sponsor_url"):
        rows.append([B("dyn", url=S("sponsor_url"), label=S("sponsor_text"))])
    return KB(rows)


async def send_menu(bot, chat_id, uid):
    await send_screen(bot, chat_id, "menu", render("menu", balance=fmt(await balance_of(uid))), menu_kb())


async def send_gate(bot, chat_id, uid):
    if uid in AUTO:
        return
    ch = main_channel()
    kb = KB([[B("sub_go", url="https://t.me/" + ch.lstrip("@"))], [B("sub_check", "gate:check")]])
    msg = await send_screen(bot, chat_id, "gate", render("gate", channel=esc(ch)), kb)
    AUTO.add(uid)
    asyncio.create_task(auto_sub_check(bot, chat_id, msg.message_id, uid))


async def auto_sub_check(bot, chat_id, mid, uid):
    """Автопроверка подписки: каждые 2 секунды в течение 30 секунд."""
    try:
        for _ in range(15):
            await asyncio.sleep(2)
            if uid not in AUTO:
                return
            if await check_main_sub(bot, uid, fresh=True):
                try:
                    await bot.delete_message(chat_id, mid)
                except Exception:
                    pass
                AUTO.discard(uid)
                await after_gate(bot, chat_id, uid)
                return
        if uid in AUTO:
            await bot.send_message(chat_id, bold("⏱ Автопроверка завершена.\nПодпишитесь на канал и нажмите «Проверить подписку»."))
    except Exception:
        logging.exception("auto_sub_check")
    finally:
        AUTO.discard(uid)


async def send_captcha(bot, chat_id, uid, edit_msg=None, note=""):
    expr = RNG.choice(CAPTCHA)
    ans = cap_solve(expr)
    CAP[uid] = ans
    opts = {ans}
    while len(opts) < 4:
        opts.add(max(0, ans + RNG.choice([-10, -5, -3, -2, -1, 1, 2, 3, 5, 10])))
    opts = list(opts)
    RNG.shuffle(opts)
    kb = KB([[B("dyn", f"cap:{o}", label=str(o)) for o in opts]])
    text = note + render("captcha", expr=expr.replace("*", "×"))
    if edit_msg:
        await safe_edit(edit_msg, text, kb)
    else:
        await bot.send_message(chat_id, text, reply_markup=kb)


async def after_gate(bot, chat_id, uid):
    await run("update users set sub_ok=1, unsub_pen=0 where id=?", (uid,))
    u = await fetchone("select verified from users where id=?", (uid,))
    if S("captcha") == "1" and not (u and u["verified"]):
        await send_captcha(bot, chat_id, uid)
    else:
        await enter(bot, chat_id, uid)


async def mark_verified(bot, uid):
    """Первое успешное прохождение входа: бонус за старт, уведомление рефереру, анти-абьюз."""
    cur = await run("update users set verified=1 where id=? and verified=0", (uid,))
    if cur.rowcount == 0:
        return
    u = await fetchone("select * from users where id=?", (uid,))
    bonus = SN("welcome_bonus")
    if bonus:
        await credit(bot, uid, bonus, src="bonus")
    await log("Новый пользователь", uid, f"@{esc(u['username'] or '—')} • Premium: {'да' if u['is_premium'] else 'нет'} "
                                          f"• реф: {u['ref_by'] or '—'}")
    ref = u["ref_by"]
    if ref:
        try:
            await bot.send_message(ref, bold("👥 По вашей ссылке зарегистрировался новый друг"
                                             + (" с Telegram Premium ⭐" if u["is_premium"] else "") + "!"))
        except Exception:
            pass
        n = (await fetchone("select count(*) n from users where ref_by=? and joined>=?", (ref, int(time.time()) - 3600)))["n"]
        if n >= int(float(S("abuse_refs_hour"))):
            await log("⚠️ Подозрение на накрутку рефералов", ref, f"{n} новых рефералов за час", important=True)


async def enter(bot, chat_id, uid):
    await mark_verified(bot, uid)
    await send_menu(bot, chat_id, uid)
    u = await fetchone("select pending from users where id=?", (uid,))
    if u and u["pending"]:
        await run("update users set pending=null where id=?", (uid,))
        await handle_arg(bot, chat_id, uid, u["pending"])


async def handle_arg(bot, chat_id, uid, arg):
    if arg.startswith("chk_"):
        await show_check(bot, chat_id, arg[4:])
    elif arg.startswith("go_") and arg[3:] in GO:
        await GO[arg[3:]](Ctx(bot, chat_id, uid))


async def register(u, args):
    prem = 1 if getattr(u, "is_premium", None) else 0
    pending = args if args and (args.startswith("chk_") or args.startswith("go_")) else None
    if await fetchone("select id from users where id=?", (u.id,)):
        await run("update users set username=?, is_premium=? where id=?", (u.username, prem, u.id))
        if pending:
            await run("update users set pending=? where id=?", (pending, u.id))
        return
    ref = None
    if args and args.startswith("ref_"):
        try:
            ref = int(args[4:])
        except ValueError:
            ref = None
        if ref == u.id or not await fetchone("select id from users where id=?", (ref,)):
            ref = None
    await run("insert into users(id,username,ref_by,joined,is_premium,pending,sub_ok) values(?,?,?,?,?,?,1)",
              (u.id, u.username, ref, int(time.time()), prem, pending))


TERMS_URL = os.getenv("TERMS_URL", "https://telegra.ph/oferta-baj-dipsik-bot-baj-klaud-bajpaz-12-09")
TERMS_SENT: dict = {}


async def send_terms(bot, chat_id, uid):
    """Пользовательское соглашение: ссылка на оферту, кнопка «Принять», сообщение закрепляется."""
    if time.time() - TERMS_SENT.get(uid, 0) < 20:
        return
    TERMS_SENT[uid] = time.time()
    link = f'<a href="{TERMS_URL}">Пользовательское Соглашение</a>'
    msg = await send_screen(bot, chat_id, "terms", render("terms", link=link), KB([[B("accept", "terms:ok")]]))
    try:
        await bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
    except Exception:
        pass


class GateMW(BaseMiddleware):
    """Бан → пауза → регистрация → обязательная подписка → капча."""

    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if not u or u.is_bot:
            return await handler(event, data)
        bot = event.bot
        is_cb = isinstance(event, CallbackQuery)
        if not is_cb and event.chat.type != "private":
            return await handler(event, data)
        msg = event.message if is_cb else event
        chat_id = msg.chat.id if msg else u.id
        await observe(u)
        args = None
        if not is_cb and event.text and event.text.startswith("/start"):
            parts = event.text.split(maxsplit=1)
            args = parts[1].strip() if len(parts) > 1 else None
        await register(u, args)
        if u.id in BANNED and not is_admin_user(u):
            if is_cb:
                await event.answer("⛔ Доступ ограничен", show_alert=True)
            else:
                await event.answer(bold("⛔ Доступ ограничен"))
            return None
        if is_staff_user(u):
            return await handler(event, data)
        if KV.get("paused") == "1":
            if is_cb:
                await event.answer("🛠 Бот на паузе", show_alert=True)
            else:
                await event.answer(render("paused"))
            return None
        cb = event.data if is_cb else ""
        if cb == "terms:ok":
            return await handler(event, data)
        ag = await fetchone("select agreed from users where id=?", (u.id,))
        if not ag or not ag["agreed"]:
            await send_terms(bot, chat_id, u.id)
            if is_cb:
                await event.answer("Сначала примите соглашение")
            return None
        if cb == "gate:check":
            return await handler(event, data)
        if not await check_main_sub(bot, u.id):
            await apply_unsub_penalty(bot, u.id)
            await send_gate(bot, chat_id, u.id)
            if is_cb:
                await event.answer()
            return None
        row = await fetchone("select verified from users where id=?", (u.id,))
        if not row["verified"]:
            if S("captcha") == "1":
                if cb.startswith("cap:"):
                    return await handler(event, data)
                await send_captcha(bot, chat_id, u.id)
                if is_cb:
                    await event.answer()
                return None
            await mark_verified(bot, u.id)
        return await handler(event, data)


# ═════════════════════════ Пользователь: общее ═════════════════════════
def uid_of(ev):
    return ev.from_user.id


def chat_of(ev):
    return ev.message.chat.id if isinstance(ev, CallbackQuery) else ev.chat.id


def parse_chat(s):
    """'@name' | '-100123|https://t.me/+invite' → (chat, url)."""
    s = s.strip()
    if "|" in s:
        a, b = s.split("|", 1)
        return a.strip(), b.strip()
    if s.startswith("@"):
        return s, "https://t.me/" + s[1:]
    return s, None


@usr.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    await run("update users set pending=null where id=?", (m.from_user.id,))
    await send_menu(m.bot, m.chat.id, m.from_user.id)
    if command.args:
        await handle_arg(m.bot, m.chat.id, m.from_user.id, command.args)


@usr.callback_query(F.data == "home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await show(c, "menu", render("menu", balance=fmt(await balance_of(c.from_user.id))), menu_kb())


@usr.callback_query(F.data == "gate:check")
async def cb_gate_check(c: CallbackQuery):
    uid = c.from_user.id
    if not await check_main_sub(c.bot, uid, fresh=True):
        return await c.answer("❌ Вы ещё не подписаны на канал", show_alert=True)
    await c.answer("✅ Подписка подтверждена!")
    AUTO.discard(uid)
    try:
        await c.message.delete()
    except Exception:
        pass
    await after_gate(c.bot, c.message.chat.id, uid)


@usr.callback_query(F.data.startswith("cap:"))
async def cb_cap(c: CallbackQuery):
    uid = c.from_user.id
    u = await fetchone("select verified from users where id=?", (uid,))
    if u and u["verified"]:
        return await c.answer()
    if CAP.get(uid) is None or str(CAP[uid]) != c.data[4:]:
        await c.answer("❌ Неверно")
        return await send_captcha(c.bot, c.message.chat.id, uid, edit_msg=c.message, note="❌ Неверно, попробуйте ещё раз\n\n")
    CAP.pop(uid, None)
    await c.answer("✅ Верно!")
    try:
        await c.message.delete()
    except Exception:
        pass
    await enter(c.bot, c.message.chat.id, uid)


@usr.callback_query(F.data.startswith("pop:"))
async def cb_pop(c: CallbackQuery):
    await c.answer(KV.get(c.data) or "…", show_alert=True)


# ═════════════════════════ Задания (по одному, новым сообщением) ═════════════════════════
async def next_task(uid):
    return await fetchone(
        "select * from tasks where active=1 "
        "and id not in (select task_id from task_done where user_id=?) "
        "and id not in (select task_id from task_skip where user_id=?) "
        "and id not in (select task_id from submissions where user_id=? and status='pending') "
        "and id not in (select task_id from ad_seen where user_id=? and member=1) order by id limit 1",
        (uid, uid, uid, uid))


def task_text(t):
    hold = ""
    if t["kind"] == "sub" and t["hold_h"]:
        hold = f"\n⏳ Оставайся подписанным {t['hold_h']:g} ч. (иначе штраф {fmt(t['penalty'])} ⭐)"
    hint = {"manual": "Нажми «Проверить» и отправь скриншот.", "sub": "Подпишись на канал и нажми «Проверить».",
            "link": "Перейди по ссылке и нажми «Проверить»."}.get(t["kind"], "")
    return render("task_view", title=t["title"], descr=t["descr"] or "—", reward=fmt(t["reward"]), hold=hold, hint=hint)


async def send_task(bot, chat_id, uid):
    t = await pick_task(bot, uid)
    if not t:
        sk = await fetchone("select count(*) n from task_skip s join tasks t on t.id=s.task_id "
                            "where s.user_id=? and t.active=1 and s.task_id not in "
                            "(select task_id from task_done where user_id=?)", (uid, uid))
        rows = [[B("reset_skips", "tskips:reset")]] if sk["n"] else []
        rows += [[B("ad_add", "ad:menu")], [B("back", "home")]]
        return await send_screen(bot, chat_id, "task_none", render("task_none"), KB(rows))
    url = t["url"] or (parse_chat(t["chat"])[1] if t["chat"] else None)
    first = ([B("go", url=url)] if url else []) + [B("check", f"tchk:{t['id']}")]
    await send_screen(bot, chat_id, "task_view", task_text(t), KB([first, [B("skip", f"tskip:{t['id']}")], [B("ad_add", "ad:menu")]]))


async def sec_tasks(ev):
    await send_task(ev.bot, chat_of(ev), uid_of(ev))


@usr.callback_query(F.data == "tasks")
async def cb_tasks(c: CallbackQuery):
    await c.answer()
    await sec_tasks(c)


@usr.callback_query(F.data == "tskips:reset")
async def cb_tskips(c: CallbackQuery):
    await c.answer()
    await run("delete from task_skip where user_id=?", (c.from_user.id,))
    try:
        await c.message.delete()
    except Exception:
        pass
    await sec_tasks(c)


@usr.callback_query(F.data.startswith("tskip:"))
async def cb_tskip(c: CallbackQuery):
    await c.answer()
    await run("insert or ignore into task_skip(user_id,task_id) values(?,?)", (c.from_user.id, int(c.data[6:])))
    try:
        await c.message.delete()
    except Exception:
        pass
    await sec_tasks(c)


async def complete_task(bot, uid, t):
    holding = t["kind"] == "sub" and (t["hold_h"] or 0) > 0
    cur = await run("insert or ignore into task_done(user_id,task_id,done_ts,status) values(?,?,?,?)",
                    (uid, t["id"], int(time.time()), "holding" if holding else "ok"))
    if cur.rowcount == 0:
        return False
    await credit(bot, uid, t["reward"], task=True, commission=True, src="task")
    await log("Задание выполнено", uid, f"#{t['id']} +{fmt(t['reward'])} ⭐")
    if t["ad_id"]:
        await ad_progress(bot, t["ad_id"])
    await send_after_task(bot, uid)
    return True


@usr.callback_query(F.data.startswith("tchk:"))
async def cb_tchk(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    t = await fetchone("select * from tasks where id=? and active=1", (int(c.data[5:]),))
    if not t:
        return await c.answer("Задание недоступно", show_alert=True)
    if await fetchone("select 1 from task_done where user_id=? and task_id=?", (uid, t["id"])):
        return await c.answer("Уже выполнено", show_alert=True)
    if t["kind"] == "manual":
        if await fetchone("select 1 from submissions where user_id=? and task_id=? and status='pending'", (uid, t["id"])):
            return await c.answer("⏳ Ваша заявка уже на проверке", show_alert=True)
        await c.answer()
        await state.set_state(St.shot)
        await state.update_data(tid=t["id"])
        return await c.message.answer(render("task_shot"), reply_markup=KB([[B("cancel", "home")]]))
    if t["ad_id"]:
        seen = await fetchone("select member from ad_seen where task_id=? and user_id=?", (t["id"], uid))
        if seen and seen["member"]:
            return await c.answer("Вы уже были подписаны на этот канал — задание недоступно", show_alert=True)
    if t["kind"] == "sub" and not await is_member(c.bot, parse_chat(t["chat"])[0], uid):
        return await c.answer("❌ Вы ещё не подписались", show_alert=True)
    if not await complete_task(c.bot, uid, t):
        return await c.answer("Уже выполнено", show_alert=True)
    await c.answer(f"✅ +{fmt(t['reward'])} ⭐")
    hold = f"\n⏳ Не отписывайся {t['hold_h']:g} ч., иначе штраф {fmt(t['penalty'])} ⭐" if t["kind"] == "sub" and t["hold_h"] else ""
    await safe_edit(c.message, render("task_done", reward=fmt(t["reward"]), hold=hold))
    await sec_tasks(c)


@usr.message(St.shot, F.photo | F.video)
async def msg_shot(m: Message, state: FSMContext):
    uid = m.from_user.id
    tid = (await state.get_data())["tid"]
    await state.clear()
    t = await fetchone("select * from tasks where id=? and active=1", (tid,))
    if not t:
        return await m.answer(bold("Задание недоступно"), reply_markup=menu_kb())
    if await fetchone("select 1 from submissions where user_id=? and task_id=? and status='pending'", (uid, tid)):
        return await m.answer(bold("⏳ Ваша заявка уже на проверке"), reply_markup=menu_kb())
    mt, fid = extract_media(m)
    cur = await run("insert into submissions(task_id,user_id,media_type,file_id,ts) values(?,?,?,?,?)",
                    (tid, uid, mt, fid, int(time.time())))
    sid = cur.lastrowid
    name = f"@{m.from_user.username}" if m.from_user.username else m.from_user.full_name
    await log("Заявка на проверку", uid, f"#{sid} • задание #{tid}")
    cap = (f"📸 <b>Заявка #{sid}</b>\nЗадание: {esc(plain(t['title']))} (+{fmt(t['reward'])} ⭐)\n"
           f"👤 <a href=\"tg://user?id={uid}\">{esc(name)}</a> (<code>{uid}</code>)")
    await notify_staff(cap, K([[("✅ Принять", f"a:sb:ok:{sid}", "success"), ("❌ Отклонить", f"a:sb:no:{sid}", "danger")]]),
                       media=(mt, fid))
    await notify_staff(await risk_summary(uid), silent=True)
    await m.answer(render("task_sent"), reply_markup=KB([[B("tasks", "tasks")], [B("back", "home")]]))


@usr.message(St.shot)
async def msg_shot_bad(m: Message):
    await m.answer(bold("Отправьте именно фото или видео, где видно выполненное условие."))


# ═════════════════════════ Профиль ═════════════════════════
async def sec_profile(ev):
    uid = uid_of(ev)
    u = await fetchone("select * from users where id=?", (uid,))
    refs = await fetchone("select count(*) n, coalesce(sum(is_premium),0) p from users where ref_by=? and ref_paid=1", (uid,))
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    steps, lvl = lvl_steps(), ref_level(refs["n"])
    lo, hi, cur = lvl_params(1), lvl_params(len(steps)), lvl_params(lvl)
    nxt = max(0, steps[lvl] - refs["n"]) if lvl < len(steps) else 0
    star = lambda c: f"{c / 100:g}"
    text = render("profile", id=f"<code>{uid}</code>", balance=fmt(u["balance"]), done=u["tasks_done"], refs=refs["n"],
                  refs_prem=refs["p"], ref_earned=fmt(u["ref_earned"]), lvl=str(lvl), lvl_max=len(steps), lo_reward=star(lo["base"]), hi_reward=star(hi["base"]), lo_prem=star(lo["prem"]), hi_prem=star(hi["prem"]), lo_pct=f"{lo['pct']:g}", hi_pct=f"{hi['pct']:g}", lo_tri=star(lo["tri"]), hi_tri=star(hi["tri"]), link=f"<code>{link}</code>",
                  reward_rng=f"{star(lo['base'])} - {star(hi['base'])}", prem_rng=f"{star(lo['prem'])} - {star(hi['prem'])}",
                  pct_rng=f"{lo['pct']:g}%-{hi['pct']:g}%", cur_reward=star(cur["base"]), cur_prem=star(cur["prem"]),
                  cur_pct=f"{cur['pct']:g}", ref_bonus=star(cur["base"]), ref_bonus_premium=star(cur["prem"]), percent=f"{cur['pct']:g}", tri_every=S("ref_tri_every"), tri_rng=f"{star(lo['tri'])} - {star(hi['tri'])}", tri_cur=star(cur["tri"]), next_left=nxt if lvl < len(steps) else "—", need_tasks=S("ref_need_tasks"),
                  mult=f"{float(S('ref_unsub_mult')):g}")
    share = f"https://t.me/share/url?url={quote(link)}&text={quote('Забирай бесплатные звёзды 🎁')}"
    await show(ev, "profile", text, KB([[B("share", url=share)], [B("promo", "promo"), B("checks", "checks")], [B("inv", "inv")], [B("back", "home")]]))


@usr.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery):
    await c.answer()
    await sec_profile(c)


# ═════════════════════════ Выводы ═════════════════════════
async def sec_withdraw(ev):
    text = render("withdraw", balance=fmt(await balance_of(uid_of(ev))), min=S("min_withdraw"),
                  bonus=S("protect_bonus"), protect=f"<code>{esc(S('protect_phrase'))}</code>",
                  need=need_refs(), have=await refs_count(uid_of(ev)))
    await show(ev, "withdraw", text, KB([[B("wd_do", "wd:new")], [B("back", "home")]]))


@usr.callback_query(F.data == "withdraw")
async def cb_withdraw(c: CallbackQuery):
    await c.answer()
    await sec_withdraw(c)


@usr.callback_query(F.data == "wd:new")
async def cb_wd_new(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    bal, mn = await balance_of(uid), SN("min_withdraw")
    if bal < mn:
        return await c.answer(f"Минимум для вывода — {fmt(mn)} ⭐. У вас {fmt(bal)} ⭐", show_alert=True)
    if await lacks_friends(uid):
        await run("update users set frozen=1 where id=?", (uid,))
        await log("Баланс заморожен", uid, f"нужно друзей: {need_refs()}")
        await c.answer("🧊 Баланс заморожен")
        return await frozen_screen(c)
    await run("update users set frozen=0 where id=?", (uid,))
    await c.answer()
    await state.clear()
    kb = KB([[B("m_ton", "wd:m:ton"), B("m_nft", "wd:m:nft")], [B("m_stars", "wd:m:stars"), B("m_rub", "wd:m:rub")], [B("back", "withdraw")]])
    await show(c, "wd_method", render("wd_method"), kb)


async def bio_bonus(bot, uid):
    """+N% к выплате, если в описании профиля есть защитная фраза."""
    try:
        bio = getattr(await bot.get_chat(uid), "bio", None) or ""
    except Exception:
        return 0
    ph = S("protect_phrase").lower().strip()
    return int(float(S("protect_bonus"))) if ph and ph in bio.lower() else 0


async def gift_request(bot, user, amount, note):
    """Подарок (мишка и т.п.) — заявка сразу уходит модераторам. Баланс не списывается."""
    cur = await run("insert into withdrawals(user_id,amount,ts,note) values(?,?,?,?)", (user.id, amount, int(time.time()), note))
    wid = cur.lastrowid
    name = f"@{user.username}" if getattr(user, "username", None) else getattr(user, "full_name", "") or str(user.id)
    await log("Заявка на подарок", user.id, f"#{wid} • {esc(note)}")
    await notify_staff(f"🎁 <b>Заявка на подарок #{wid}</b>\n<a href=\"tg://user?id={user.id}\">{esc(name)}</a> "
                       f"(<code>{user.id}</code>)\n{esc(note)}\nСтоимость: <b>{fmt(amount)} ⭐</b>\n\n{await risk_summary(user.id)}",
                       K([[("✅ Выдано", f"a:wd:ok:{wid}", "success"), ("❌ Отклонить", f"a:wd:no:{wid}", "danger")]]))
    return wid


@usr.message(St.wd)
async def msg_wd(m: Message, state: FSMContext):
    d, uid = await state.get_data(), m.from_user.id
    method, step, txt = d.get("method", "stars"), d.get("step", "amount"), (m.text or "").strip()
    if await lacks_friends(uid):
        await state.clear()
        return await frozen_screen(m)
    if step == "amount":
        try:
            amt = parse(txt)
        except Exception:
            return await m.answer(bold("Введите число, например 15"))
        if amt < SN("min_withdraw"):
            return await m.answer(bold(f"Минимум {S('min_withdraw')} ⭐"))
        if method == "nft" and amt < SN("nft_min"):
            return await m.answer(bold(f"NFT выводится от {S('nft_min')} ⭐"))
        if amt > await balance_of(uid):
            return await m.answer(bold("Недостаточно средств"))
        if METHODS[method][1]:
            await state.update_data(amt=amt, step="details")
            return await m.answer(bold(f"Отправьте {METHODS[method][2]}:"), reply_markup=KB([[B("cancel", "home")]]))
        details = ""
    else:
        if len(txt) < 6:
            return await m.answer(bold("Слишком короткие реквизиты, проверьте и отправьте ещё раз"))
        amt, details = d["amt"], esc(txt[:120])
    await state.clear()
    r = await create_withdrawal(m.bot, m.from_user, amt, method, details)
    if not r["ok"]:
        return await m.answer(bold(r["err"]))
    await m.answer(r["text"], reply_markup=menu_kb())


async def send_review(bot, uid, wid):
    kb = KB([[B("dyn", f"rv:{wid}:{k}", label="⭐") for k in range(1, 6)]])
    try:
        await bot.send_message(uid, render("review"), reply_markup=kb)
    except Exception:
        pass


@usr.callback_query(F.data.startswith("rv:"))
async def cb_review(c: CallbackQuery):
    _, wid, n = c.data.split(":")
    n = int(n)
    if not 1 <= n <= 5:
        return await c.answer()
    if await fetchone("select 1 from reviews where user_id=? and wd_id=?", (c.from_user.id, int(wid))):
        return await c.answer("Вы уже оценили эту выплату", show_alert=True)
    await run("insert into reviews(user_id,wd_id,stars,ts) values(?,?,?,?)", (c.from_user.id, int(wid), n, int(time.time())))
    await log("Отзыв о выплате", c.from_user.id, f"заявка #{wid}: {'⭐' * n}")
    await c.answer("Спасибо за оценку! 💛")
    await safe_edit(c.message, render("review_done", stars="⭐" * n + "☆" * (5 - n)))


# ═════════════════════════ Поддержка ═════════════════════════
async def sec_support(ev):
    rows = []
    if S("support_url"):
        rows.append([B("write", url=S("support_url"))])
    rows.append([B("back", "home")])
    await show(ev, "support", render("support"), KB(rows))


@usr.callback_query(F.data == "support")
async def cb_support(c: CallbackQuery):
    await c.answer()
    await sec_support(c)


# ═════════════════════════ Розыгрыши ═════════════════════════
async def sec_gw(ev):
    rows = await fetchall("select * from giveaways where status='active' order by end_ts")
    kb = [[B("dyn", f"gw:{g['id']}", label=f"{plain(g['title'])} • {plain(gw_prize(g))}")] for g in rows]
    kb.append([B("back", "home")])
    text = render("giveaways") + ("" if rows else "\n\n" + bold("Сейчас активных розыгрышей нет."))
    await show(ev, "giveaways", text, KB(kb))


@usr.callback_query(F.data == "gw")
async def cb_gw(c: CallbackQuery):
    await c.answer()
    await sec_gw(c)


def gw_prize(g):
    """Приз розыгрыша: звёзды или любой текст, который вписал админ."""
    return g["prize_text"] if g["prize_text"] else f"{fmt(g['prize'])} ⭐"


def gw_conditions(g):
    lines = [f"• Подписка: {esc(parse_chat(ch)[0])}" for ch in filter(None, (g["chats"] or "").split("\n"))]
    if g["min_tasks"]:
        lines.append(f"• Выполнить заданий: {g['min_tasks']}+")
    if g["min_refs"]:
        lines.append(f"• Пригласить друзей: {g['min_refs']}+")
    return "\n".join(lines) or "• Без условий"


def gw_text(g, n):
    end = time.strftime("%d.%m %H:%M", time.gmtime(g["end_ts"] + 3 * 3600))
    return render("gw_view", title=g["title"], prize=gw_prize(g), winners=g["winners"], end=end,
                  conditions=gw_conditions(g), n=n)


@usr.callback_query(F.data.startswith("gw:"))
async def cb_gw_view(c: CallbackQuery):
    await c.answer()
    g = await fetchone("select * from giveaways where id=? and status='active'", (int(c.data[3:]),))
    if not g:
        return await sec_gw(c)
    n = (await fetchone("select count(*) n from gw_members where gw_id=?", (g["id"],)))["n"]
    rows = []
    for i, ch in enumerate(filter(None, (g["chats"] or "").split("\n")), 1):
        u = parse_chat(ch)[1]
        if u:
            rows.append([B("channel", url=u, n=i)])
    rows.append([B("join", f"gwj:{g['id']}")])
    rows.append([B("back", "gw")])
    await show(c, "gw_view", gw_text(g, n), KB(rows))


@usr.callback_query(F.data.startswith("gwj:"))
async def cb_gw_join(c: CallbackQuery):
    g = await fetchone("select * from giveaways where id=? and status='active'", (int(c.data[4:]),))
    if not g:
        return await c.answer("Розыгрыш завершён", show_alert=True)
    uid = c.from_user.id
    fails = []
    for ch in filter(None, (g["chats"] or "").split("\n")):
        if not await is_member(c.bot, parse_chat(ch)[0], uid):
            fails.append(f"подписка на {parse_chat(ch)[0]}")
    u = await fetchone("select tasks_done from users where id=?", (uid,))
    if g["min_tasks"] and u["tasks_done"] < g["min_tasks"]:
        fails.append(f"выполнено заданий: {u['tasks_done']}/{g['min_tasks']}")
    refs = (await fetchone("select count(*) n from users where ref_by=?", (uid,)))["n"]
    if g["min_refs"] and refs < g["min_refs"]:
        fails.append(f"приглашено друзей: {refs}/{g['min_refs']}")
    if fails:
        return await c.answer("❌ Не выполнено:\n" + "\n".join(fails), show_alert=True)
    cur = await run("insert or ignore into gw_members(gw_id,user_id) values(?,?)", (g["id"], uid))
    if cur.rowcount:
        await log("Участие в розыгрыше", uid, f"#{g['id']}")
    await c.answer("✅ Вы участвуете!" if cur.rowcount else "Вы уже участвуете", show_alert=True)


async def finish_gw(bot, gid):
    g = await fetchone("select * from giveaways where id=? and status='active'", (gid,))
    if not g:
        return 0
    await run("update giveaways set status='done' where id=?", (gid,))
    mem = [r["user_id"] for r in await fetchall("select user_id from gw_members where gw_id=?", (gid,))]
    winners = RNG.sample(mem, min(len(mem), g["winners"]))
    title = esc(plain(g["title"]))
    for w in winners:
        try:
            if g["prize_text"]:
                await bot.send_message(w, bold(f"🎉 Вы победили в розыгрыше «{title}»!") + f"\n🎁 Приз: {g['prize_text']}\n"
                                       "<i>Администратор свяжется с вами для выдачи.</i>")
            else:
                await credit(bot, w, g["prize"], src="giveaway")
                await bot.send_message(w, bold(f"🎉 Вы победили в розыгрыше «{title}»: +{fmt(g['prize'])} ⭐"))
        except Exception:
            pass
    if g["prize_text"] and winners:
        lines = "\n".join(f"• <a href=\"tg://user?id={w}\">{w}</a>" for w in winners)
        await notify_staff(f"🎁 <b>Итоги розыгрыша «{title}»</b>\nПриз: {g['prize_text']}\nПобедители (выдать вручную):\n{lines}")
    await log("Розыгрыш завершён", None, f"«{title}»: участников {len(mem)}, победителей {len(winners)}", important=True)
    return len(winners)


# ═════════════════════════ Кейсы ═════════════════════════
def pct(w, tot):
    return f"{w / tot * 100:.2f}".rstrip("0").rstrip(".")


def item_value_text(i):
    return {"stars": f"{fmt(i['value'])} ⭐", "gift": f"подарок ≈ {fmt(i['value'])} ⭐", "item": "предмет из каталога"}.get(i["kind"], "пусто")


def item_line(i, tot):
    return S("case_item_fmt").replace("{title}", i["title"]).replace("{chance}", pct(i["weight"], tot)) \
        .replace("{value}", item_value_text(i))


async def sec_cases(ev):
    rows = await fetchall("select * from cases where active=1 order by price")
    kb = [[B("dyn", f"case:{r['id']}", label=f"{plain(r['title'])} • {fmt(r['price'])} ⭐")] for r in rows]
    kb.append([B("back", "home")])
    await show(ev, "cases", render("cases", balance=fmt(await balance_of(uid_of(ev)))), KB(kb))


@usr.callback_query(F.data == "cases")
async def cb_cases(c: CallbackQuery):
    await c.answer()
    await sec_cases(c)


@usr.callback_query(F.data.startswith("case:"))
async def cb_case(c: CallbackQuery):
    await c.answer()
    cs = await fetchone("select * from cases where id=? and active=1", (int(c.data[5:]),))
    if not cs:
        return await sec_cases(c)
    items = await fetchall("select * from case_items where case_id=? order by weight desc", (cs["id"],))
    tot = sum(i["weight"] for i in items) or 1
    descr = KV.get(f"cdesc:{cs['id']}")
    text = render("case_view", title=cs["title"], price=fmt(cs["price"]), descr=(descr + "\n\n") if descr else "",
                  items="\n".join(item_line(i, tot) for i in items))
    kb = KB([[B("open_case", f"copen:{cs['id']}", price=fmt(cs["price"]))], [B("dyn", f"cdemo:{cs['id']}", label="🎬 Demo")], [B("back", "cases")]])
    key = f"case_{cs['id']}" if get_media(f"case_{cs['id']}")[0] else "case_view"
    await show(c, key, text, kb)


@usr.callback_query(F.data.regexp(r"^c(open|demo):\d+$"))
async def cb_copen(c: CallbackQuery):
    uid = c.from_user.id
    if uid in BUSY:
        return await c.answer("Подожди секунду…")
    cs0 = await fetchone("select * from cases where id=? and active=1", (int(c.data.split(":")[1]),))
    items = await fetchall("select * from case_items where case_id=?", (cs0["id"],)) if cs0 else []
    if not cs0 or not items:
        return await c.answer("Кейс недоступен", show_alert=True)
    BUSY.add(uid)
    try:
        flag, pub = KV.get(f"demo:{uid}") == "1", c.data.startswith("cdemo:")
        demo = flag or pub
        r = demo_roll(cs0, items, flag) if demo else await roll_case(c.bot, uid, cs0["id"])
        if not r["ok"]:
            return await c.answer(r["err"], show_alert=True)
        await c.answer()
        cs, ci = r["cs"], r["ci"]
        head = render("case_open", title=plain(cs["title"]))
        msg = c.message
        if has_media(msg):
            try:
                await msg.delete()
            except Exception:
                pass
            msg = await c.bot.send_message(msg.chat.id, head)
        for d in (0.6, 0.6, 0.7, 0.8, 1.0, 1.2):
            a_, b_, c3 = RNG.choices(items, k=3)
            await safe_edit(msg, head + f"\n\n▫️ {esc(plain(a_['title']))}\n▶️ <b>{esc(plain(b_['title']))}</b> ◀️\n▫️ {esc(plain(c3['title']))}")
            await asyncio.sleep(d)
        await safe_edit(msg, head + f"\n\n▫️ ❔\n▶️ <b>{esc(plain(ci['title']))}</b> ◀️\n▫️ ❔")
        await asyncio.sleep(1)
        bal = fmt(await balance_of(uid))
        if demo:
            res = bold(f"🎉 Выигрыш: {esc(plain(ci['title']))}") + "\n\n<i>Demo</i>"
        elif ci["kind"] == "item":
            res = bold(f"🎉 Выигрыш: {esc(plain(ci['title']))}\nПредмет уже в инвентаре — выводи или апгрейди!") + f"\n\n💰 Баланс: {bal} ⭐"
        else:
            key = {"stars": "case_win_stars", "gift": "case_win_gift"}.get(ci["kind"], "case_none")
            res = render(key, prize=ci["title"], value=fmt(ci["value"]), balance=bal)
        rows = [[B("again_case", f"{'cdemo' if pub else 'copen'}:{cs['id']}", price=fmt(cs["price"]), **({"label": "🔁 Ещё раз · Demo"} if pub else {}))],
                [B("all_cases", "cases")], [B("back", "home")]]
        if ci["kind"] == "item" and not demo:
            rows.insert(0, [B("dyn", f"iw:{r['iid']}", label="🎁 Вывести"), B("inv", "inv")])
        if ci["kind"] != "nothing":
            ref = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            rows.insert(1, [B("share", url=f"https://t.me/share/url?url={quote(ref)}&text={quote('Я выиграл в кейсе! Забирай и ты 🎁')}")])
        await safe_edit(msg, res, KB(rows))
    finally:
        BUSY.discard(uid)


# ═════════════════════════ Чеки ═════════════════════════
async def check_link(bot, code):
    return f"https://t.me/{BOT_USERNAME}?start=chk_{code}"


def check_value(ch):
    return f"{fmt(ch['amount'])} ⭐" if ch["kind"] == "stars" else f"🧸 Мишка (≈ {fmt(ch['amount'])} ⭐)"


def check_valid(ch):
    return bool(ch and ch["active"] and ch["used"] < ch["max_act"])


async def show_check(bot, chat_id, code):
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        return await bot.send_message(chat_id, bold("❌ Чек недействителен или уже закончился"), reply_markup=menu_kb())
    text = (f"{ch['title']}\n\n" if ch["title"] else "") + \
           f"🧾 <b>Чек:</b> {check_value(ch)}\n<b>Осталось активаций: {ch['max_act'] - ch['used']}</b>" + \
           ("\n🔒 <b>Нужен пароль</b>" if ch["password"] else "")
    kb = KB([[B("ck_activate", f"ckact:{code}")], [B("back", "home")]])
    if ch["photo"]:
        await bot.send_photo(chat_id, ch["photo"], caption=text, reply_markup=kb)
    else:
        await bot.send_message(chat_id, text, reply_markup=kb)


async def do_activate(bot, user, code):
    await run("insert or ignore into users(id,username,joined) values(?,?,?)", (user.id, user.username, int(time.time())))
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        return bold("❌ Чек недействителен или уже закончился")
    cur = await run("insert or ignore into check_use(code,user_id) values(?,?)", (code, user.id))
    if cur.rowcount == 0:
        return bold("ℹ️ Вы уже активировали этот чек")
    cur = await run("update checks set used=used+1 where code=? and active=1 and used<max_act", (code,))
    if cur.rowcount == 0:
        await run("delete from check_use where code=? and user_id=?", (code, user.id))
        return bold("❌ Чек закончился")
    if ch["kind"] == "stars":
        await credit(bot, user.id, ch["amount"], src="check")
        out = bold(f"✅ Чек активирован: +{fmt(ch['amount'])} ⭐ на баланс!")
    else:
        await gift_request(bot, user, ch["amount"], f"🧸 Мишка (чек {code})")
        out = bold("✅ Чек активирован! Заявка на мишку отправлена модератору.")
    await log("Чек активирован", user.id, f"код {code} • {check_value(ch)} • создатель {ch['creator'] or 'админ'}")
    if ch["creator"]:
        try:
            await bot.send_message(ch["creator"], bold(f"🧾 Ваш чек активировали (+{fmt(ch['amount'])} ⭐ получателю)."))
        except Exception:
            pass
    return out


async def sec_checks(ev):
    text = render("checks", min=S("check_min"), balance=fmt(await balance_of(uid_of(ev))))
    kb = KB([[B("ck_new", "ck:new")], [B("ck_my", "ck:my"), B("ck_act", "ck:act")], [B("back", "profile")]])
    await show(ev, "checks", text, kb)


@usr.callback_query(F.data == "checks")
async def cb_checks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await sec_checks(c)


@usr.callback_query(F.data == "ck:new")
async def ck_new(c: CallbackQuery, state: FSMContext):
    bal, mn = await balance_of(c.from_user.id), SN("check_min")
    if await is_frozen(c.from_user.id):
        return await frozen_alert(c)
    if bal < mn:
        return await c.answer(f"Для чека нужно минимум {fmt(mn)} ⭐. У вас {fmt(bal)} ⭐", show_alert=True)
    await c.answer()
    await state.set_state(St.chkuser)
    await state.update_data(step="total")
    await c.message.answer(bold(f"Введите общую сумму чека (от {fmt(mn)} до {fmt(bal)} ⭐):"), reply_markup=KB([[B("cancel", "checks")]]))


@usr.message(St.chkuser)
async def ck_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, uid = d["step"], m.from_user.id
    if step == "total":
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer(bold("Введите число"))
        bal, mn = await balance_of(uid), SN("check_min")
        if v < mn or v > bal:
            return await m.answer(bold(f"Сумма должна быть от {fmt(mn)} до {fmt(bal)} ⭐"))
        await state.update_data(total=v, step="acts")
        await m.answer(bold(f"Сколько активаций (1–{max(1, min(1000, v // 10))})? Сумма делится поровну."))
    elif step == "acts":
        try:
            n = int(m.text)
        except Exception:
            return await m.answer(bold("Введите целое число"))
        mx = max(1, min(1000, d["total"] // 10))
        if not 1 <= n <= mx:
            return await m.answer(bold(f"От 1 до {mx}"))
        await state.update_data(acts=n, step="pwd")
        await m.answer(bold(f"По {fmt(d['total'] // n)} ⭐ за активацию.") + "\n<i>Пароль для чека? Отправьте пароль или «-» без пароля.</i>")
    elif step == "pwd":
        pwd = None if m.text.strip() == "-" else m.text.strip()
        n = d["acts"]
        each = d["total"] // n
        if await is_frozen(uid):
            await state.clear()
            return await m.answer(bold("🧊 Баланс заморожен: пригласи друзей для вывода"))
        cur = await run("update users set balance=balance-? where id=? and balance>=?", (each * n, uid, each * n))
        if cur.rowcount == 0:
            await state.clear()
            return await m.answer(bold("Недостаточно средств"))
        await ledger(uid, "check_create", -each * n)
        code = secrets.token_urlsafe(6)
        await run("insert into checks(code,creator,kind,amount,max_act,password) values(?,?,?,?,?,?)", (code, uid, "stars", each, n, pwd))
        await state.clear()
        link = await check_link(m.bot, code)
        await log("Чек создан", uid, f"{n} × {fmt(each)} ⭐", important=each * n >= SN("log_big"))
        await m.answer(bold(f"✅ Чек создан: {n} × {fmt(each)} ⭐") + (f"\n🔒 Пароль: <code>{esc(pwd)}</code>" if pwd else "") +
                       f"\n\n<code>{link}</code>",
                       reply_markup=KB([[B("share", url=f"https://t.me/share/url?url={quote(link)}&text={quote('Держи чек на звёзды 🎁')}")],
                                        [B("back", "checks")]]))


@usr.callback_query(F.data == "ck:my")
async def ck_my(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from checks where creator=? and active=1 order by rowid desc limit 20", (c.from_user.id,))
    kb = [[B("dyn", f"ckm:{r['code']}", label=f"{fmt(r['amount'])} ⭐ • {r['used']}/{r['max_act']}")] for r in rows]
    kb.append([B("back", "checks")])
    await show(c, "checks_my", bold("📜 Мои чеки" if rows else "У вас нет активных чеков"), KB(kb))


@usr.callback_query(F.data.startswith("ckm:"))
async def ck_card(c: CallbackQuery):
    await c.answer()
    ch = await fetchone("select * from checks where code=? and creator=? and active=1", (c.data[4:], c.from_user.id))
    if not ch:
        return await ck_my(c)
    link = await check_link(c.bot, ch["code"])
    left = (ch["max_act"] - ch["used"]) * ch["amount"]
    text = bold(f"🧾 {fmt(ch['amount'])} ⭐ × {ch['max_act']}\nАктивировано: {ch['used']}\nПароль: {esc(ch['password'] or 'нет')}\n"
                f"Не использовано: {fmt(left)} ⭐") + f"\n\n<code>{link}</code>"
    await show(c, "checks_card", text, KB([[B("ck_del", f"ckd:{ch['code']}")], [B("back", "ck:my")]]))


@usr.callback_query(F.data.startswith("ckd:"))
async def ck_del(c: CallbackQuery):
    code = c.data[4:]
    cur = await run("update checks set active=0 where code=? and creator=? and active=1", (code, c.from_user.id))
    if cur.rowcount == 0:
        return await c.answer("Чек уже удалён", show_alert=True)
    ch = await fetchone("select * from checks where code=?", (code,))
    back = (ch["max_act"] - ch["used"]) * ch["amount"]
    if back > 0:
        await credit(c.bot, c.from_user.id, back, src="refund")
    await c.answer(f"Возвращено {fmt(back)} ⭐", show_alert=True)
    await ck_my(c)


@usr.callback_query(F.data == "ck:act")
async def ck_act(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.chkact)
    await c.message.answer(bold("Отправьте код или ссылку чека:"), reply_markup=KB([[B("cancel", "checks")]]))


@usr.message(St.chkact)
async def ck_act_msg(m: Message, state: FSMContext):
    await state.clear()
    await show_check(m.bot, m.chat.id, (m.text or "").strip().split("chk_")[-1])


@usr.callback_query(F.data.startswith("ckact:"))
async def ck_activate(c: CallbackQuery, state: FSMContext):
    code = c.data[6:]
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        return await c.answer("❌ Чек недействителен или закончился", show_alert=True)
    await c.answer()
    if ch["password"]:
        await state.set_state(St.chkpwd)
        await state.update_data(code=code)
        return await c.message.answer(bold("🔒 Введите пароль чека:"), reply_markup=KB([[B("cancel", "checks")]]))
    await c.message.answer(await do_activate(c.bot, c.from_user, code), reply_markup=menu_kb())


@usr.message(St.chkpwd)
async def ck_pwd(m: Message, state: FSMContext):
    code = (await state.get_data())["code"]
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        await state.clear()
        return await m.answer(bold("❌ Чек недействителен или закончился"), reply_markup=menu_kb())
    if (m.text or "").strip() != ch["password"]:
        return await m.answer(bold("❌ Неверный пароль, попробуйте ещё раз"))
    await state.clear()
    await m.answer(await do_activate(m.bot, m.from_user, code), reply_markup=menu_kb())


GO = {"tasks": sec_tasks, "profile": sec_profile, "withdraw": sec_withdraw, "support": sec_support, 
      "giveaways": sec_gw, "cases": sec_cases, "checks": sec_checks}


# ═════════════════════════ Панели: админ и модераторы ═════════════════════════
BACK = [("⬅️ В панель", "a:menu")]


async def edit(c, text, kb=None):
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await c.message.answer(text, reply_markup=kb)


def admin_kb():
    paused = KV.get("paused") == "1"
    return K([[("📝 Тексты и медиа", "a:texts"), ("🎨 Стиль", "a:sty:_g")],
              [("🔘 Кнопки", "a:btns")],
              [("📋 Задания", "a:tasks"), ("📸 Проверка", "a:subs")],
              [("🎉 Розыгрыши", "a:gws"), ("📦 Кейсы", "a:cases")],
              [("🧾 Чеки", "a:chks")],
              [("🎟 Промокоды", "a:prm"), ("⚙️ Настройки", "a:set")],
              [("📢 Заказы заданий", "a:ads"), ("💼 Монетизация и рост", "a:money")],
              [("💾 Бэкап базы", "a:bk")],
              [("👤 Пользователь", "a:usr"), ("💰 Выдать баланс", "a:give")],
              [("👮 Модераторы", "a:mods"), ("💸 Заявки на вывод", "a:wds")],
              [("📣 Рассылка", "a:bc"), ("📰 Пост в канал", "a:ch")],
              [("📜 Логи", "a:logs"), ("📊 Статистика", "a:stats")],
              [("▶️ Включить бота" if paused else "⏸ Поставить бота на паузу", "a:pause", "danger" if not paused else "success")]])


def mod_kb():
    return K([[("📸 Проверка заданий", "a:subs")], [("💸 Заявки на вывод", "a:wds")], [("🎟 Промокоды", "a:prm")],
              [("📢 Заказы заданий", "a:ads")], [("👤 Пользователь (бан / разбан)", "a:usr")]])


def panel_for(user):
    return ("⚙️ <b>Админ-панель</b>", admin_kb()) if is_admin_user(user) else ("🛡 <b>Панель модератора</b>", mod_kb())


@adm.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_kb())
    if FRESH_DB:
        await m.answer("⚠️ <b>База данных создана заново.</b>\nЕсли раньше были данные — отправьте сюда файл бэкапа (.db) и подтвердите восстановление.")


@mod.message(Command("mod"))
async def cmd_mod(m: Message, state: FSMContext):
    await state.clear()
    text, kb = panel_for(m.from_user)
    await m.answer(text, reply_markup=kb)


@mod.callback_query(F.data == "a:menu")
async def a_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text, kb = panel_for(c.from_user)
    await edit(c, text, kb)


@adm.callback_query(F.data == "a:pause")
async def a_pause(c: CallbackQuery):
    new = "0" if KV.get("paused") == "1" else "1"
    await set_kv("paused", new)
    await log("Бот на паузе" if new == "1" else "Бот включён", c.from_user.id, "", important=True)
    await c.answer("⏸ Бот на паузе" if new == "1" else "▶️ Бот включён", show_alert=True)
    await edit(c, "⚙️ <b>Админ-панель</b>", admin_kb())


# ── Решения по заявкам (админ + модераторы), с причиной ──
@mod.callback_query(F.data.regexp(r"^a:(wd|sb|ad):(ok|no):\d+$"))
async def a_decide(c: CallbackQuery, state: FSMContext):
    _, what, act, i = c.data.split(":")
    table = {"wd": "withdrawals", "sb": "submissions", "ad": "ad_orders"}[what]
    if not await fetchone(f"select 1 from {table} where id=? and status='pending'", (int(i),)):
        return await c.answer("Уже обработано", show_alert=True)
    await c.answer()
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.set_state(St.reason)
    await state.update_data(what=what, act=act, id=int(i))
    await c.message.answer(("✅ Принять" if act == "ok" else "❌ Отклонить") + f" #{i}\nНапишите причину / комментарий — "
                           "пользователь его увидит. Или «-», чтобы без причины:",
                           reply_markup=K([[("↩️ Отмена (вернуть кнопки)", f"a:rb:{what}:{i}")]]))


@mod.callback_query(F.data.startswith("a:rb:"))
async def a_rb(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    _, _, what, i = c.data.split(":")
    await c.message.answer(f"Заявка #{i}", reply_markup=K([[("✅ Принять", f"a:{what}:ok:{i}", "success"),
                                                            ("❌ Отклонить", f"a:{what}:no:{i}", "danger")]]))


async def finish_decision(bot, what, act, i, reason, by):
    why = f"\n💬 Причина: {reason}" if reason else ""
    note_r = reason or ""
    if what == "wd":
        w = await fetchone("select * from withdrawals where id=? and status='pending'", (i,))
        if not w:
            return "Уже обработано"
        uid = w["user_id"]
        if act == "ok":
            await run("update withdrawals set status='paid', reason=? where id=?", (note_r, i))
            total = w["amount"] + w["amount"] * (w["bonus_pct"] or 0) // 100
            msg = (f"✅ Ваш подарок «{esc(w['note'])}» выдан!" if w["note"] else
                   f"✅ Ваш подарок «{esc(w['details'])}» выдан!" if w["method"] == "stars" and w["details"] else
                   f"✅ Ваша заявка #{i} выплачена: {fmt(total)} ⭐" + (f" (с бонусом +{w['bonus_pct']}%)" if w["bonus_pct"] else "")) + why
        else:
            await run("update withdrawals set status='rejected', reason=? where id=?", (note_r, i))
            if w["note"]:
                msg = f"❌ Заявка на подарок «{esc(w['note'])}» отклонена." + why
            else:
                await run("update users set balance=balance+? where id=?", (w["amount"], uid))
                await ledger(uid, "refund", w["amount"])
                msg = f"❌ Заявка #{i} отклонена, {fmt(w['amount'])} ⭐ возвращены на баланс." + why
        await log("Решение по выводу", uid, f"#{i}: {'принято' if act == 'ok' else 'отклонено'} • решил {by}"
                  + (f" • {esc(plain(reason))}" if reason else ""))
    elif what == "ad":
        o = await fetchone("select * from ad_orders where id=? and status='pending'", (i,))
        if not o:
            return "Уже обработано"
        uid = o["user_id"]
        if act == "ok":
            url, err = await approve_order(bot, o, note_r)
            if err:
                return err
            msg = f"✅ Заказ #{i} одобрен! Задание запущено: нужно {o['qty']} подписчиков." + why
        else:
            await run("update ad_orders set status='rejected', reason=? where id=?", (note_r, i))
            await credit(bot, uid, o["cost"], src="refund")
            msg = f"❌ Заказ #{i} отклонён, {fmt(o['cost'])} ⭐ возвращены на баланс." + why
        await log("Решение по заказу задания", uid, f"#{i}: {'одобрен' if act == 'ok' else 'отклонён'} • решил {by}")
    else:
        s = await fetchone("select * from submissions where id=? and status='pending'", (i,))
        if not s:
            return "Уже обработано"
        uid = s["user_id"]
        t = await fetchone("select * from tasks where id=?", (s["task_id"],))
        title = esc(plain(t["title"])) if t else f"#{s['task_id']}"
        if act == "ok":
            await run("update submissions set status='approved', reason=? where id=?", (note_r, i))
            await run("insert or ignore into task_done(user_id,task_id,done_ts,status) values(?,?,?,'ok')", (uid, s["task_id"], int(time.time())))
            reward = t["reward"] if t else 0
            if reward:
                await credit(bot, uid, reward, task=True, commission=True, src="task")
            msg = f"✅ Задание «{title}» принято: +{fmt(reward)} ⭐" + why
        else:
            await run("update submissions set status='rejected', reason=? where id=?", (note_r, i))
            msg = f"❌ Заявка по заданию «{title}» отклонена. Можно отправить новую." + why
        await log("Решение по заявке", uid, f"#{i}: {'принято' if act == 'ok' else 'отклонено'} • решил {by}"
                  + (f" • {esc(plain(reason))}" if reason else ""))
    try:
        await bot.send_message(uid, bold(msg.split("\n💬")[0]) + (("\n💬 <i>Причина: " + reason + "</i>") if reason else ""))
    except Exception:
        pass
    if what == "wd" and act == "ok":
        await send_review(bot, uid, i)
        await post_payout(bot, w)
    if what == "sb" and act == "ok":
        await send_after_task(bot, uid)
    return "✅ Готово, пользователь уведомлён"


@mod.message(St.reason)
async def a_reason(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    reason = None if (m.text or "").strip() == "-" else clean_html(m)
    by = f"@{m.from_user.username}" if m.from_user.username else m.from_user.id
    await m.answer(await finish_decision(m.bot, d["what"], d["act"], d["id"], reason, by))


@mod.callback_query(F.data == "a:subs")
async def a_subs(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select s.*, t.title, t.reward from submissions s left join tasks t on t.id=s.task_id "
                          "where s.status='pending' order by s.id limit 10")
    if not rows:
        return await edit(c, "Нет заявок на проверке", K([BACK]))
    for r in rows:
        await send_media(c.bot, c.message.chat.id, r["media_type"] or "photo", r["file_id"],
                         f"📸 <b>Заявка #{r['id']}</b> • {esc(plain(r['title'] or '?'))} (+{fmt(r['reward'] or 0)} ⭐) • <code>{r['user_id']}</code>",
                         K([[("✅ Принять", f"a:sb:ok:{r['id']}", "success"), ("❌ Отклонить", f"a:sb:no:{r['id']}", "danger")]]))


@mod.callback_query(F.data == "a:wds")
async def a_wds(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from withdrawals where status='pending' order by id limit 10")
    if not rows:
        return await edit(c, "Нет ожидающих заявок", K([BACK]))
    for w in rows:
        total = w["amount"] + w["amount"] * (w["bonus_pct"] or 0) // 100
        await c.message.answer(f"💸 Заявка #{w['id']} • <a href=\"tg://user?id={w['user_id']}\">{w['user_id']}</a> • "
                               f"<b>{fmt(w['amount'])} ⭐</b> (к выплате {fmt(total)}) {esc(w['note'] or '')} "
                               f"{METHODS.get(w['method'] or '', ('',))[0]} <code>{esc(w['details'] or '')}</code>",
                               reply_markup=K([[("✅ Выплачено", f"a:wd:ok:{w['id']}", "success"), ("❌ Отклонить", f"a:wd:no:{w['id']}", "danger")]]))


# ── Пользователи: поиск, бан, логи ──
def fmt_logs(rows):
    out, total = [], 0
    for r in rows:
        line = (f"{time.strftime('%d.%m %H:%M', time.gmtime(r['ts'] + 3 * 3600))} • <b>{r['event']}</b>"
                + (f" • <code>{r['user_id']}</code>" if r["user_id"] else "") + (f"\n   {r['details']}" if r["details"] else ""))
        if total + len(line) > 3800:
            break
        out.append(line)
        total += len(line)
    return "\n".join(out) or "Логов пока нет"


async def user_card(uid, admin):
    u = await fetchone("select * from users where id=?", (uid,))
    text = (f"👤 <b>{uid}</b> @{esc(u['username'] or '—')}\nБаланс: <b>{fmt(u['balance'])} ⭐</b>\n"
            f"Реферер: {u['ref_by'] or '—'}\nСтатус: {'⛔ ЗАБАНЕН' if u['banned'] else 'активен'}\n\n" + await risk_summary(uid))
    rows = [[("✅ Разбанить" if u["banned"] else "⛔ Забанить", f"a:ub:{uid}", "success" if u["banned"] else "danger")]]
    if admin:
        rows[0].append(("💰 Изменить баланс", f"a:ua:{uid}"))
        rows.append([("🧊 Разморозить баланс" if u["frozen"] else "🧊 Заморозить баланс", f"a:uf:{uid}")])
        rows.append([("🔓 Без заморозки: " + ("вкл" if u["nofreeze"] else "выкл"), f"a:nf:{uid}")])
        rows.append([("🎒 Выдать предмет", f"a:gv:{uid}"), ("🎬 Демо: " + ("вкл" if KV.get(f"demo:{uid}") == "1" else "выкл"), f"a:dm:{uid}")])
    rows += [[("📜 Логи пользователя", f"a:ul:{uid}")], BACK]
    return text, K(rows)


async def find_user(q):
    q = (q or "").strip().lstrip("@")
    if q.isdigit():
        return await fetchone("select id from users where id=?", (int(q),))
    return await fetchone("select id from users where lower(username)=?", (q.lower(),))


@mod.callback_query(F.data == "a:usr")
async def a_usr(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.finduser)
    await state.update_data(next="card")
    await c.message.answer("Отправьте ID или @username пользователя:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@mod.message(St.finduser)
async def a_usr_find(m: Message, state: FSMContext):
    d = await state.get_data()
    u = await find_user(m.text)
    if not u:
        return await m.answer("Не найден (пользователь должен был запускать бота). Попробуйте ещё раз:")
    if d.get("next") == "adjust" and is_admin_user(m.from_user):
        await state.set_state(St.adjust)
        await state.update_data(uid=u["id"])
        return await m.answer(f"Пользователь <code>{u['id']}</code>. Введите сумму ⭐: «5» — выдать, «-5» — списать:",
                              reply_markup=K([[("❌ Отмена", "a:menu")]]))
    await state.clear()
    text, kb = await user_card(u["id"], is_admin_user(m.from_user))
    await m.answer(text, reply_markup=kb)


@mod.callback_query(F.data.startswith("a:ub:"))
async def a_ub(c: CallbackQuery):
    uid = int(c.data[5:])
    u = await fetchone("select banned, username from users where id=?", (uid,))
    if not u or (uid in ADMINS):
        return await c.answer("Нельзя", show_alert=True)
    new = 0 if u["banned"] else 1
    await run("update users set banned=? where id=?", (new, uid))
    (BANNED.add if new else BANNED.discard)(uid)
    await log("Бан" if new else "Разбан", uid, f"решил {c.from_user.id}", important=True)
    await c.answer("Готово")
    text, kb = await user_card(uid, is_admin_user(c.from_user))
    await edit(c, text, kb)


@mod.callback_query(F.data.startswith("a:ul:"))
async def a_ul(c: CallbackQuery):
    await c.answer()
    uid = int(c.data[5:])
    rows = await fetchall("select * from logs where user_id=? order by id desc limit 30", (uid,))
    await c.message.answer(f"📜 <b>Логи {uid}</b>\n\n" + fmt_logs(rows))


@adm.callback_query(F.data == "a:give")
async def a_give(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.finduser)
    await state.update_data(next="adjust")
    await c.message.answer("💰 Выдать баланс. Отправьте ID или @username пользователя:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:ua:"))
async def a_ua(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.adjust)
    await state.update_data(uid=int(c.data[5:]))
    await c.message.answer("Введите сумму ⭐: «5» — выдать, «-5» — списать:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.adjust)
async def a_ua_save(m: Message, state: FSMContext):
    uid = (await state.get_data())["uid"]
    try:
        delta = parse(m.text)
    except Exception:
        return await m.answer("Нужно число")
    delta = max(delta, -max(await balance_of(uid), 0))
    await run("update users set balance=balance+? where id=?", (delta, uid))
    await ledger(uid, "admin", delta)
    await log("Баланс изменён админом", uid, f"{'+' if delta >= 0 else ''}{fmt(delta)} ⭐", important=True)
    await state.clear()
    try:
        if delta > 0:
            await m.bot.send_message(uid, bold(f"🎁 Вам начислено {fmt(delta)} ⭐ администратором!"))
    except Exception:
        pass
    text, kb = await user_card(uid, True)
    await m.answer("✅ Готово\n\n" + text, reply_markup=kb)


@adm.callback_query(F.data == "a:logs")
async def a_logs(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from logs order by id desc limit 30")
    await edit(c, "📜 <b>Последние события (МСК)</b>\n\n" + fmt_logs(rows), K([[("🔄 Обновить", "a:logs")], BACK]))


@adm.callback_query(F.data == "a:stats")
async def a_stats(c: CallbackQuery):
    await c.answer()
    u = await fetchone("select count(*) n, coalesce(sum(balance),0) b, coalesce(sum(tasks_done),0) t, "
                       "coalesce(sum(verified),0) v, coalesce(sum(banned),0) bn, coalesce(sum(is_premium),0) p from users")
    p = await fetchone("select count(*) n, coalesce(sum(amount),0) s from withdrawals where status='pending'")
    d = await fetchone("select coalesce(sum(amount),0) s from withdrawals where status='paid'")
    r = await fetchone("select count(*) n, coalesce(avg(stars),0) a from reviews")
    sp = (await fetchone("select count(*) n from submissions where status='pending'"))["n"]
    await edit(c, f"📊 <b>Статистика</b>\n\n👥 Пользователей: {u['n']} (прошли вход: {u['v']}, Premium: {u['p']}, бан: {u['bn']})\n"
                  f"💰 Сумма балансов: {fmt(u['b'])} ⭐\n✅ Выполнено заданий: {u['t']}\n📸 Заявок на проверке: {sp}\n"
                  f"⏳ Выводов в ожидании: {p['n']} ({fmt(p['s'])} ⭐)\n💸 Выплачено всего: {fmt(d['s'])} ⭐\n"
                  f"⭐ Отзывов: {r['n']}, средняя оценка: {r['a']:.2f}", K([BACK]))


# ── Модераторы ──
@adm.callback_query(F.data == "a:mods")
async def a_mods(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = await fetchall("select * from mods order by id")
    kb = [[(f"🗑 {'@' + r['username'] if r['username'] else r['user_id']}", f"a:mdel:{r['id']}")] for r in rows]
    await edit(c, "👮 <b>Модераторы</b>\nМодератор проверяет скриншоты, заявки на вывод и может банить пользователей.",
               K(kb + [[("➕ Назначить модератора", "a:madd")], BACK]))


@adm.callback_query(F.data == "a:madd")
async def a_madd(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.mods)
    await c.message.answer("Отправьте @username или ID нового модератора:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.mods)
async def a_madd_save(m: Message, state: FSMContext):
    q = (m.text or "").strip().lstrip("@")
    if not q:
        return await m.answer("Отправьте @username или ID")
    uid, uname = None, None
    if q.isdigit():
        uid = int(q)
        r = await fetchone("select username from users where id=?", (uid,))
        uname = r["username"] if r else None
    else:
        uname = q
        r = await fetchone("select id from users where lower(username)=?", (q.lower(),))
        uid = r["id"] if r else None
    await run("insert into mods(user_id,username,added) values(?,?,?)", (uid, uname, int(time.time())))
    await load_mods()
    await log("Назначен модератор", uid, f"@{esc(uname or '—')}", important=True)
    await state.clear()
    if uid:
        try:
            await m.bot.send_message(uid, bold("🛡 Вас назначили модератором!\nОткройте панель командой /mod"))
        except Exception:
            pass
    await m.answer("✅ Модератор назначен" + ("" if uid else " (id определится, когда он напишет боту)"),
                   reply_markup=K([[("👮 К модераторам", "a:mods")], BACK]))


@adm.callback_query(F.data.startswith("a:mdel:"))
async def a_mdel(c: CallbackQuery, state: FSMContext):
    await run("delete from mods where id=?", (int(c.data[7:]),))
    await load_mods()
    await a_mods(c, state)


# ═════════════════════════ Админ: тексты, медиа, стиль ═════════════════════════
@adm.callback_query(F.data == "a:texts")
async def a_texts(c: CallbackQuery):
    await c.answer()
    items = [(v[0], f"a:t:{k}") for k, v in SCREENS.items()]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    await edit(c, "📝 <b>Тексты и медиа</b>\nВыберите экран:", K(rows + [BACK]))


@adm.callback_query(F.data.startswith("a:t:"))
async def a_text_card(c: CallbackQuery):
    await c.answer()
    k = c.data[4:]
    mt, _ = get_media(k)
    rows = [[("✏️ Текст", f"a:te:{k}"), ("🎨 Оформление", f"a:sty:{k}")]]
    if k not in NO_MEDIA:
        rows.append([("🖼 Фото / видео / гиф", f"a:tm:{k}"), ("🗑 Убрать медиа", f"a:tmd:{k}")])
    rows += [[("♻️ Сбросить текст", f"a:tr:{k}"), ("👁 Предпросмотр", f"a:tv:{k}")], [("⬅️ Назад", "a:texts")]]
    await edit(c, f"<b>{SCREENS[k][0]}</b>\nМедиа: {mt or 'нет'}", K(rows))


@adm.callback_query(F.data.startswith("a:te:"))
async def a_te(c: CallbackQuery, state: FSMContext):
    await c.answer()
    k = c.data[5:]
    await state.set_state(St.text)
    await state.update_data(key=k)
    vars_ = ", ".join("{" + v + "}" for v in dict.fromkeys(re.findall(r"\{(\w+)\}", SCREENS[k][1])))
    cur = KV.get(f"text:{k}") or SCREENS[k][1]
    await c.message.answer(
        "Отправьте новый текст <b>обычным сообщением</b>.\n"
        "• Первая строка — заголовок, дальше основной текст.\n"
        "• Строка <code>---</code> отделяет подпись внизу.\n"
        "• Жирный / курсив / цитаты задаются отдельно в «🎨 Оформление» — в тексте их ставить не нужно.\n"
        "• Премиум-эмодзи можно вставлять прямо в текст.\n"
        f"• Переменные: {vars_ or 'нет'}\n\n<b>Сейчас:</b>\n<pre>{esc(cur)}</pre>",
        reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.text)
async def a_te_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    txt = clean_html(m)
    if not txt.strip():
        return await m.answer("Нужен текст")
    await set_kv(f"text:{k}", txt)
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("👁 Предпросмотр", f"a:tv:{k}")], [("⬅️ К экрану", f"a:t:{k}")], BACK]))


@adm.callback_query(F.data.startswith("a:tm:"))
async def a_tm(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.media)
    await state.update_data(key=c.data[5:])
    await c.message.answer("Отправьте фото, видео или GIF для этого экрана:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.media, F.photo | F.video | F.animation)
async def a_tm_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    mt, fid = extract_media(m)
    await set_media(k, mt, fid)
    await state.clear()
    await m.answer(f"✅ Медиа сохранено ({mt})", reply_markup=K([[("👁 Предпросмотр", f"a:tv:{k}")], [("⬅️ К экрану", f"a:t:{k}")], BACK]))


@adm.message(St.media)
async def a_tm_bad(m: Message):
    await m.answer("Нужно фото, видео или GIF.")


@adm.callback_query(F.data.startswith("a:tmd:"))
async def a_tmd(c: CallbackQuery):
    await del_media(c.data[6:])
    await c.answer("Медиа удалено")


@adm.callback_query(F.data.startswith("a:tr:"))
async def a_tr(c: CallbackQuery):
    await del_kv(f"text:{c.data[5:]}")
    await c.answer("Текст сброшен")


@adm.callback_query(F.data.startswith("a:tv:"))
async def a_tv(c: CallbackQuery):
    await c.answer()
    k = c.data[5:]
    await send_screen(c.bot, c.message.chat.id, k, render(k), KB([[B("back", "home")]]))


def style_kb(k):
    def cur(part):
        return KV.get(f"style_{part}") or DEFAULT_STYLE[part] if k == "_g" else stget(k, part)
    nm = lambda part: QUOTE_NAMES[cur(part)] if part == "quote" else STYLE_NAMES[cur(part)]
    rows = [[(f"Заголовок: {nm('title')}", f"a:stc:{k}:title")], [(f"Основной текст: {nm('body')}", f"a:stc:{k}:body")],
            [(f"Подпись: {nm('footer')}", f"a:stc:{k}:footer")], [(f"Цитата вокруг текста: {nm('quote')}", f"a:stc:{k}:quote")]]
    rows.append([("👁 Предпросмотр", f"a:tv:{'menu' if k == '_g' else k}")])
    if k != "_g":
        rows.append([("♻️ Как по умолчанию", f"a:str:{k}")])
    rows.append([("⬅️ Назад", "a:menu" if k == "_g" else f"a:t:{k}")])
    return K(rows)


@adm.callback_query(F.data.startswith("a:sty:"))
async def a_sty(c: CallbackQuery):
    await c.answer()
    k = c.data[6:]
    head = "🎨 <b>Стиль по умолчанию</b> (для всех экранов)" if k == "_g" else f"🎨 <b>Оформление: {SCREENS[k][0]}</b>"
    await edit(c, head + "\nОформление применяется к тексту автоматически, поэтому ничего не ломается.", style_kb(k))


@adm.callback_query(F.data.startswith("a:stc:"))
async def a_stc(c: CallbackQuery):
    _, _, k, part = c.data.split(":")
    cycle = ["0", "1", "2"] if part == "quote" else STYLE_CYCLE
    kvk = f"style_{part}" if k == "_g" else f"st:{k}:{part}"
    cur = (KV.get(kvk) or DEFAULT_STYLE[part]) if k == "_g" else stget(k, part)
    await set_kv(kvk, cycle[(cycle.index(cur) + 1) % len(cycle)] if cur in cycle else cycle[0])
    await c.answer("Готово")
    await a_sty(c.model_copy(update={"data": f"a:sty:{k}"}))


@adm.callback_query(F.data.startswith("a:str:"))
async def a_str(c: CallbackQuery):
    k = c.data[6:]
    for p in DEFAULT_STYLE:
        await del_kv(f"st:{k}:{p}")
    await c.answer("Сброшено")
    await a_sty(c.model_copy(update={"data": f"a:sty:{k}"}))


# ═════════════════════════ Админ: кнопки ═════════════════════════
@adm.callback_query(F.data == "a:btns")
async def a_btns(c: CallbackQuery):
    await c.answer()
    items = [(KV.get(f"btn:{k}") or v, f"a:b:{k}") for k, v in BUTTONS.items() if k not in ("adm", "dyn")]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append([("🔵 Все синие", "a:ball:primary"), ("🟢 Все зелёные", "a:ball:success")])
    rows.append([("🔴 Все красные", "a:ball:danger"), ("⚪️ Все обычные", "a:ball:default")])
    await edit(c, "🔘 <b>Кнопки</b>\nВыберите кнопку: можно менять название, премиум-эмодзи и цвет.", K(rows + [BACK]))


@adm.callback_query(F.data.startswith("a:ball:"))
async def a_ball(c: CallbackQuery):
    for k in BUTTONS:
        await set_kv(f"bstyle:{k}", c.data[7:])
    await c.answer("Готово")


def bstyle_of(k):
    return KV.get(f"bstyle:{k}") or DEFAULT_BSTYLE.get(k, "primary")


@adm.callback_query(F.data.startswith("a:b:"))
async def a_btn_card(c: CallbackQuery):
    await c.answer()
    k = c.data[4:]
    await edit(c, f"<b>Кнопка:</b> {esc(KV.get('btn:' + k) or BUTTONS[k])}\nЦвет: {bstyle_of(k)}\n"
                  f"Эмодзи ID: {KV.get('bemoji:' + k) or '—'}",
               K([[("✏️ Название", f"a:be:{k}:label"), ("⭐️ Премиум-эмодзи", f"a:be:{k}:emoji")],
                  [("🎨 Сменить цвет", f"a:bc:{k}"), ("♻️ Сбросить", f"a:br:{k}")], [("⬅️ Назад", "a:btns")]]))


@adm.callback_query(F.data.startswith("a:bc:"))
async def a_bc(c: CallbackQuery):
    k = c.data[5:]
    order = ["primary", "success", "danger", "default"]
    cur = bstyle_of(k)
    await set_kv(f"bstyle:{k}", order[(order.index(cur) + 1) % 4] if cur in order else "primary")
    await c.answer("Цвет изменён")
    await a_btn_card(c.model_copy(update={"data": f"a:b:{k}"}))


@adm.callback_query(F.data.startswith("a:br:"))
async def a_br(c: CallbackQuery):
    k = c.data[5:]
    for p in ("btn", "bstyle", "bemoji"):
        await del_kv(f"{p}:{k}")
    await c.answer("Сброшено")


@adm.callback_query(F.data.startswith("a:be:"))
async def a_be(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, k, field = c.data.split(":")
    await state.set_state(St.btn)
    await state.update_data(key=k, field=field)
    hint = ("Отправьте новое название. Переменные из текущего названия ({price} {bet} {p} {prize} {n}) сохраняйте."
            if field == "label" else "Отправьте сообщение с ОДНИМ премиум-эмодзи (или его ID). «-» чтобы убрать.")
    await c.message.answer(hint, reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.btn)
async def a_be_save(m: Message, state: FSMContext):
    d = await state.get_data()
    k, field = d["key"], d["field"]
    if field == "label":
        await set_kv(f"btn:{k}", m.text)
    elif (m.text or "").strip() == "-":
        await del_kv(f"bemoji:{k}")
    else:
        eid = next((e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"), None)
        if not eid and (m.text or "").strip().isdigit():
            eid = m.text.strip()
        if not eid:
            return await m.answer("Не нашёл премиум-эмодзи. Отправьте его ещё раз.")
        await set_kv(f"bemoji:{k}", eid)
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("⬅️ К кнопке", f"a:b:{k}")], BACK]))


# ═════════════════════════ Админ: задания ═════════════════════════
KIND_NAMES = {"sub": "📢 подписка", "link": "🔗 ссылка", "manual": "📸 скриншот (ручная проверка)"}


@adm.callback_query(F.data == "a:tasks")
async def a_tasks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{'🟢' if t['active'] else '⚪️'} #{t['id']} {plain(t['title'])[:28]} • {fmt(t['reward'])}⭐ {KIND_NAMES.get(t['kind'], '')[:1]}",
              f"a:task:{t['id']}")] for t in await fetchall("select * from tasks order by id")]
    await edit(c, "📋 <b>Все задания</b>\nНажмите на задание, чтобы настроить или удалить.", K(rows + [[("➕ Добавить задание", "a:tnew")], BACK]))


@adm.callback_query(F.data.startswith("a:task:"))
async def a_task_card(c: CallbackQuery):
    await c.answer()
    i = int(c.data[7:])
    t = await fetchone("select * from tasks where id=?", (i,))
    if not t:
        return
    extra = ""
    if t["kind"] == "sub":
        extra = f"\nУдержание подписки: {t['hold_h']:g} ч.\nШтраф за отписку: {fmt(t['penalty'])} ⭐"
    rows = [[("✏️ Название", f"a:tf:{i}:title"), ("✏️ Описание", f"a:tf:{i}:descr")], [("💰 Награда", f"a:tf:{i}:reward")]]
    if t["kind"] == "sub":
        rows += [[("📢 Канал", f"a:tf:{i}:chat"), ("⏳ Часы подписки", f"a:tf:{i}:hold_h")], [("⚠️ Штраф", f"a:tf:{i}:penalty")]]
    else:
        rows.append([("🔗 Ссылка", f"a:tf:{i}:url")])
    rows += [[("⏯ Вкл/выкл", f"a:tt:{i}"), ("🗑 Удалить", f"a:td:{i}")], [("⬅️ К заданиям", "a:tasks")]]
    await edit(c, f"<b>#{i}</b> {t['title']}\n{t['descr'] or ''}\n\nТип: {KIND_NAMES.get(t['kind'], t['kind'])}\n"
                  f"Награда: {fmt(t['reward'])} ⭐\nКанал: {esc(t['chat'] or '—')}\nСсылка: {esc(t['url'] or '—')}{extra}\n"
                  f"Активно: {'да' if t['active'] else 'нет'}", K(rows))


@adm.callback_query(F.data.startswith("a:tt:"))
async def a_tt(c: CallbackQuery):
    await run("update tasks set active=1-active where id=?", (int(c.data[5:]),))
    await c.answer("Готово")
    await a_task_card(c.model_copy(update={"data": "a:task:" + c.data[5:]}))


@adm.callback_query(F.data.startswith("a:td:"))
async def a_td(c: CallbackQuery, state: FSMContext):
    i = int(c.data[5:])
    for tb in ("tasks", "task_done", "task_skip", "submissions"):
        await run(f"delete from {tb} where " + ("id" if tb == "tasks" else "task_id") + "=?", (i,))
    await log("Задание удалено", c.from_user.id, f"#{i}")
    await a_tasks(c, state)


@adm.callback_query(F.data.startswith("a:tf:"))
async def a_tf(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, i, f = c.data.split(":")
    await state.set_state(St.taskedit)
    await state.update_data(id=int(i), field=f)
    hints = {"reward": f"Награда в ⭐ (от {S('reward_min')} до {S('reward_max')})", "hold_h": "Сколько часов нужно оставаться подписанным (0 — не требовать)",
             "penalty": "Штраф за отписку в ⭐ (0 — без штрафа)", "chat": "Канал: @channel или -100123|https://t.me/+invite",
             "url": "Ссылка («-» убрать)", "title": "Название (премиум-эмодзи можно)", "descr": "Описание (премиум-эмодзи можно)"}
    await c.message.answer(hints[f], reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.taskedit)
async def a_tf_save(m: Message, state: FSMContext):
    d = await state.get_data()
    f = d["field"]
    try:
        if f == "reward":
            v = parse(m.text)
            if not SN("reward_min") <= v <= SN("reward_max"):
                return await m.answer(f"Награда должна быть от {S('reward_min')} до {S('reward_max')} ⭐")
        elif f == "hold_h":
            v = float(m.text.replace(",", "."))
        elif f == "penalty":
            v = parse(m.text)
        elif f in ("title", "descr"):
            v = clean_html(m)
        else:
            v = None if m.text.strip() == "-" else m.text.strip()
    except Exception:
        return await m.answer("Неверный формат, попробуйте ещё раз")
    await run(f"update tasks set {f}=? where id=?", (v, d["id"]))
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("⬅️ К заданию", f"a:task:{d['id']}")], BACK]))


@adm.callback_query(F.data == "a:tnew")
async def a_tnew(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.task)
    await state.update_data(step="title")
    await c.message.answer("Название задания (премиум-эмодзи можно):", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:tk:"))
async def a_tk(c: CallbackQuery, state: FSMContext):
    await c.answer()
    kind = c.data[5:]
    await state.update_data(kind=kind, step={"sub": "chat", "manual": "murl"}.get(kind, "url"))
    await c.message.answer({"sub": "Канал для подписки: <code>@channel</code> или <code>-100123...|https://t.me/+invite</code>\n"
                                   "(бот должен быть админом канала)",
                            "manual": "Ссылка, куда нужно перейти (или «-», если ссылки нет):"}.get(kind, "Ссылка для задания:"))


async def save_task(m, state, d, **over):
    d = {**d, **over}
    await run("insert into tasks(title,descr,reward,kind,chat,url,hold_h,penalty) values(?,?,?,?,?,?,?,?)",
              (d["title"], d["descr"], d["reward"], d["kind"], d.get("chat"), d.get("url"), d.get("hold_h", 0), d.get("penalty", 0)))
    await state.clear()
    await m.answer("✅ Задание добавлено", reply_markup=K([[("📋 К заданиям", "a:tasks")], BACK]))


@adm.message(St.task)
async def a_task_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step = d["step"]
    if step == "title":
        await state.update_data(title=clean_html(m), step="descr")
        await m.answer("Описание («-» без описания):")
    elif step == "descr":
        await state.update_data(descr=None if (m.text or "").strip() == "-" else clean_html(m), step="reward")
        await m.answer(f"Награда в ⭐ (от {S('reward_min')} до {S('reward_max')}):")
    elif step == "reward":
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer("Нужно число")
        if not SN("reward_min") <= v <= SN("reward_max"):
            return await m.answer(f"Награда должна быть от {S('reward_min')} до {S('reward_max')} ⭐")
        await state.update_data(reward=v, step="kind")
        await m.answer("Тип задания:", reply_markup=K([[("📢 Подписка (автопроверка)", "a:tk:sub")], [("🔗 Переход по ссылке", "a:tk:link")],
                                                       [("📸 Скриншот (ручная проверка)", "a:tk:manual")]]))
    elif step == "chat":
        await state.update_data(chat=m.text.strip(), step="hold")
        await m.answer("Сколько часов нужно оставаться подписанным (0 — не требовать):")
    elif step == "hold":
        try:
            h = float(m.text.replace(",", "."))
        except Exception:
            return await m.answer("Нужно число")
        await state.update_data(hold_h=h, step="penalty")
        await m.answer("Штраф за отписку до конца срока, ⭐ (0 — без штрафа):")
    elif step == "penalty":
        try:
            p = parse(m.text)
        except Exception:
            return await m.answer("Нужно число")
        await save_task(m, state, d, penalty=p)
    elif step == "murl":
        await save_task(m, state, d, url=None if m.text.strip() == "-" else m.text.strip())
    elif step == "url":
        await save_task(m, state, d, url=m.text.strip())


# ═════════════════════════ Заморозка баланса при выводе ═════════════════════════
def need_refs():
    return int(float(S("wd_need_refs")))


async def refs_count(uid):
    return (await fetchone("select count(*) n from users where ref_by=? and ref_paid=1", (uid,)))["n"]


async def is_frozen(uid):
    """Баланс заморожен, если человек нажал «Вывести», но ещё не пригласил нужное число друзей."""
    u = await fetchone("select frozen from users where id=?", (uid,))
    if not u or not u["frozen"]:
        return False
    if not await lacks_friends(uid):
        await run("update users set frozen=0 where id=?", (uid,))
        return False
    return True


async def frozen_alert(ev):
    left = max(0, need_refs() - await refs_count(uid_of(ev)))
    await warn(ev, f"🧊 Баланс заморожен: для вывода пригласи ещё {left} друз. Пока условие не выполнено, тратить звёзды нельзя.")


async def frozen_screen(ev):
    uid = uid_of(ev)
    have = await refs_count(uid)
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    share = f"https://t.me/share/url?url={quote(link)}&text={quote('Забирай бесплатные звёзды 🎁')}"
    text = render("frozen", need=need_refs(), have=have, left=max(0, need_refs() - have), link=f"<code>{link}</code>")
    await show(ev, "frozen", text, KB([[B("share", url=share)], [B("back", "home")]]))


@adm.callback_query(F.data.startswith("a:uf:"))
async def a_uf(c: CallbackQuery):
    uid = int(c.data[5:])
    u = await fetchone("select frozen from users where id=?", (uid,))
    await run("update users set frozen=? where id=?", (0 if u["frozen"] else 1, uid))
    await log("Заморозка баланса", uid, "снята админом" if u["frozen"] else "включена админом", important=True)
    await c.answer("Готово")
    text, kb = await user_card(uid, True)
    await edit(c, text, kb)


# ═════════════════════════ Своё задание (реклама канала за ⭐) ═════════════════════════
def coop_url():
    return S("coop_url") or f"https://t.me/{ADMIN_USERNAME}"


@usr.callback_query(F.data == "ad:menu")
async def ad_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    mq = int(float(S("ad_min_qty")))
    text = render("ad_info", price=S("ad_price"), min_qty=mq, min_cost=fmt(mq * SN("ad_price")), reward=S("ad_user_reward"),
                  days=S("ad_days"), hold=S("ad_hold_h"))
    await show(c, "ad_info", text, KB([[B("ad_pay", "ad:pay")], [B("ad_coop", url=coop_url())], [B("ad_my", "ad:my")], [B("back", "home")]]))


@usr.callback_query(F.data == "ad:pay")
async def ad_pay(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if await is_frozen(uid):
        return await frozen_alert(c)
    mq = int(float(S("ad_min_qty")))
    need, bal = mq * SN("ad_price"), await balance_of(uid)
    if bal < need:
        return await c.answer(f"Минимальный заказ стоит {fmt(need)} ⭐, а у вас {fmt(bal)} ⭐. Пополните баланс или напишите по сотрудничеству.", show_alert=True)
    await c.answer()
    await state.set_state(St.ad)
    await state.update_data(step="chat")
    await c.message.answer(bold("📢 Шаг 1/4 — канал") + f"\n<i>Добавьте @{BOT_USERNAME} администратором канала (право «Приглашение пользователей») "
                           "и отправьте @username или ID канала. Вы должны быть админом этого канала.</i>",
                           reply_markup=KB([[B("cancel", "home")]]))


@usr.message(St.ad)
async def ad_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, uid, txt = d["step"], m.from_user.id, (m.text or "").strip()
    if step == "chat":
        try:
            ch = await m.bot.get_chat(int(txt) if txt.lstrip("-").isdigit() else txt)
            me = await m.bot.get_chat_member(ch.id, (await m.bot.me()).id)
            you = await m.bot.get_chat_member(ch.id, uid)
        except Exception:
            return await m.answer(bold("❌ Не удалось найти канал или проверить права.") + f"\n<i>Добавьте @{BOT_USERNAME} админом и отправьте @username ещё раз.</i>")
        if ch.type not in ("channel", "supergroup"):
            return await m.answer(bold("Нужен канал или супергруппа."))
        if not (me.status == "creator" or (me.status == "administrator" and getattr(me, "can_invite_users", False))):
            return await m.answer(bold(f"❌ @{BOT_USERNAME} должен быть админом с правом «Приглашение пользователей»."))
        if you.status not in ("creator", "administrator"):
            return await m.answer(bold("❌ Вы должны быть администратором этого канала."))
        await state.update_data(chat=str(ch.id), ctitle=ch.title or txt, step="qty")
        mq = int(float(S("ad_min_qty")))
        return await m.answer(bold(f"👥 Шаг 2/4 — сколько подписчиков нужно? (от {mq})") + f"\n<i>Цена: {S('ad_price')} ⭐ за подписчика.</i>")
    if step == "qty":
        try:
            qty = int(txt)
        except Exception:
            return await m.answer(bold("Введите целое число"))
        mq = int(float(S("ad_min_qty")))
        cost, bal = qty * SN("ad_price"), await balance_of(uid)
        if qty < mq:
            return await m.answer(bold(f"Минимальный заказ — {mq} подписчиков"))
        if cost > bal:
            return await m.answer(bold(f"Не хватает звёзд: нужно {fmt(cost)} ⭐, доступно {fmt(bal)} ⭐"))
        await state.update_data(qty=qty, step="title")
        return await m.answer(bold("✏️ Шаг 3/4 — название задания") + "\n<i>Коротко, до 60 символов. Например: «Подпишись на канал про игры».</i>")
    if step == "title":
        await state.update_data(title=esc(txt[:60]), step="descr")
        return await m.answer(bold("📝 Шаг 4/4 — описание задания") + "\n<i>Что получит подписчик? Или «-», чтобы оставить стандартное.</i>")
    if step == "descr":
        descr = "Подпишись на канал и нажми «Проверить»." if txt == "-" else esc(txt[:300])
        await state.update_data(descr=descr, step="confirm")
        d = await state.get_data()
        cost = d["qty"] * SN("ad_price")
        return await m.answer(bold("🧾 Проверьте заказ") + f"\nКанал: {esc(d['ctitle'])}\nПодписчиков: {d['qty']}\n"
                              f"Стоимость: {fmt(cost)} ⭐ ({S('ad_price')} ⭐ × {d['qty']})\nЗадание: {d['title']}\nОписание: {descr}\n\n"
                              "<i>Звёзды спишутся сразу. Если модератор отклонит заявку — вернутся полностью.</i>",
                              reply_markup=KB([[B("ad_confirm", "ad:ok")], [B("cancel", "home")]]))


@usr.callback_query(F.data == "ad:ok")
async def ad_ok(c: CallbackQuery, state: FSMContext):
    d, uid = await state.get_data(), c.from_user.id
    if d.get("step") != "confirm":
        return await c.answer("Заявка устарела, начните заново", show_alert=True)
    if await is_frozen(uid):
        return await frozen_alert(c)
    cost = d["qty"] * SN("ad_price")
    cur = await run("update users set balance=balance-? where id=? and balance>=?", (cost, uid, cost))
    if cur.rowcount == 0:
        return await c.answer("Недостаточно средств", show_alert=True)
    await ledger(uid, "ad_order", -cost)
    await state.clear()
    cur = await run("insert into ad_orders(user_id,chat,ctitle,qty,price,cost,title,descr,status,created) values(?,?,?,?,?,?,?,?,'pending',?)",
                    (uid, d["chat"], d["ctitle"], d["qty"], SN("ad_price"), cost, d["title"], d["descr"], int(time.time())))
    oid = cur.lastrowid
    await c.answer("Заявка отправлена")
    await log("Заказ своего задания", uid, f"#{oid} • {d['qty']} подп. • {fmt(cost)} ⭐")
    o = await fetchone("select * from ad_orders where id=?", (oid,))
    await notify_staff(ad_card(o) + "\n\n" + await risk_summary(uid),
                       K([[("✅ Одобрить", f"a:ad:ok:{oid}", "success"), ("❌ Отклонить", f"a:ad:no:{oid}", "danger")]]))
    await safe_edit(c.message, bold(f"✅ Заявка #{oid} отправлена на модерацию") + "\n<i>Модератор проверит её в течение 1–2 часов. "
                    "После одобрения бот сам создаст ссылку и запустит задание — вы получите уведомление.</i>")


def ad_card(o):
    return (f"📢 <b>Заказ задания #{o['id']}</b> • {o['status']}\nКанал: {esc(o['ctitle'])} (<code>{o['chat']}</code>)\n"
            f"Подписчиков: {o['done_count']}/{o['qty']} • {fmt(o['cost'])} ⭐\nЗадание: {o['title']}\nОписание: {o['descr']}\n"
            f"Заказчик: <a href=\"tg://user?id={o['user_id']}\">{o['user_id']}</a>")


@usr.callback_query(F.data == "ad:my")
async def ad_my(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from ad_orders where user_id=? order by id desc limit 10", (c.from_user.id,))
    names = {"pending": "⏳ на модерации", "active": "🟢 идёт", "done": "✅ выполнен", "rejected": "❌ отклонён",
             "expired": "⌛ завершён по сроку", "cancelled": "⏹ остановлен"}
    lines = []
    for o in rows:
        j = (await fetchone("select count(*) n from ad_joins where order_id=?", (o["id"],)))["n"]
        lines.append(f"#{o['id']} • {esc(o['ctitle'])} • {o['done_count']}/{o['qty']} • {names.get(o['status'], o['status'])}"
                     + (f" • по ссылке: {j}" if o["status"] == "active" else ""))
    await show(c, "ad_my", bold("📊 Мои заказы") + "\n" + ("\n".join(lines) if lines else "<i>Пока заказов нет.</i>"),
               KB([[B("back", "ad:menu")]]))


async def ad_progress(bot, ad_id):
    o = await fetchone("select * from ad_orders where id=? and status='active'", (ad_id,))
    if not o:
        return
    done = (await fetchone("select count(*) n from task_done where task_id=?", (o["task_id"],)))["n"]
    await run("update ad_orders set done_count=? where id=?", (done, o["id"]))
    if done >= o["qty"]:
        await finish_order(bot, o, "done")


async def finish_order(bot, o, why):
    """Завершение заказа: ссылка отзывается, задание снимается, остаток звёзд возвращается."""
    status = {"done": "done", "expired": "expired", "cancel": "cancelled"}[why]
    cur = await run("update ad_orders set status=? where id=? and status='active'", (status, o["id"]))
    if cur.rowcount == 0:
        return
    try:
        await bot.revoke_chat_invite_link(int(o["chat"]), o["link"])
    except Exception:
        pass
    await run("update tasks set active=0 where id=?", (o["task_id"],))
    done = (await fetchone("select count(*) n from task_done where task_id=?", (o["task_id"],)))["n"]
    await run("update ad_orders set done_count=? where id=?", (done, o["id"]))
    refund = 0 if why == "done" else max(0, o["qty"] - done) * o["price"]
    if refund:
        await credit(bot, o["user_id"], refund, src="refund")
    await log("Заказ задания завершён", o["user_id"], f"#{o['id']}: {why}, подписчиков {done}/{o['qty']}, возврат {fmt(refund)} ⭐")
    text = {"done": f"✅ Заказ #{o['id']} выполнен: {done} подписчиков. Ссылка отозвана, задание снято.",
            "expired": f"⌛ Заказ #{o['id']} завершён по сроку: набрано {done}/{o['qty']}. Остаток {fmt(refund)} ⭐ возвращён на баланс.",
            "cancel": f"⏹ Заказ #{o['id']} остановлен: набрано {done}/{o['qty']}. Остаток {fmt(refund)} ⭐ возвращён на баланс."}[why]
    try:
        await bot.send_message(o["user_id"], bold(text))
    except Exception:
        pass


@usr.chat_member()
async def on_chat_member(ev: ChatMemberUpdated):
    """Считаем тех, кто вступил именно по ссылке заказа."""
    link = getattr(ev, "invite_link", None)
    if not link or ev.new_chat_member.status != "member":
        return
    o = await fetchone("select id from ad_orders where link=? and status='active'", (link.invite_link,))
    if o:
        await run("insert or ignore into ad_joins(order_id,user_id) values(?,?)", (o["id"], ev.new_chat_member.user.id))


async def approve_order(bot, o, reason):
    """Одобрение: бот создаёт отдельную ссылку и запускает задание с ней вместо основного канала."""
    try:
        url = (await bot.create_chat_invite_link(int(o["chat"]), name=f"Заказ #{o['id']}")).invite_link
    except Exception as e:
        return None, f"❌ Не удалось создать ссылку: {esc(e)}\nПроверьте, что бот админ в канале с правом приглашать. Заявка осталась на рассмотрении."
    now = int(time.time())
    tid = (await run("insert into tasks(title,descr,reward,kind,chat,hold_h,penalty,ad_id) values(?,?,?,?,?,?,?,?)",
                     (o["title"], o["descr"], SN("ad_user_reward"), "sub", f"{o['chat']}|{url}", float(S("ad_hold_h")),
                      SN("ad_penalty"), o["id"]))).lastrowid
    await run("update ad_orders set status='active', link=?, task_id=?, started=?, expires_ts=?, reason=? where id=?",
              (url, tid, now, now + int(float(S("ad_days"))) * 86400, reason or "", o["id"]))
    return url, None


@mod.callback_query(F.data == "a:ads")
async def a_ads(c: CallbackQuery):
    await c.answer()
    pend = await fetchall("select * from ad_orders where status='pending' order by id limit 10")
    act = await fetchall("select * from ad_orders where status='active' order by id desc limit 20")
    for o in pend:
        await c.message.answer(ad_card(o), reply_markup=K([[("✅ Одобрить", f"a:ad:ok:{o['id']}", "success"),
                                                            ("❌ Отклонить", f"a:ad:no:{o['id']}", "danger")]]))
    rows = [[(f"⏹ #{o['id']} {plain(o['title'])[:24]} {o['done_count']}/{o['qty']}", f"a:adx:{o['id']}")] for o in act]
    await edit(c, f"📢 <b>Заказы заданий</b>\nНа модерации: {len(pend)} (карточки выше)\nАктивные — нажмите, чтобы остановить и вернуть остаток:",
               K(rows + [BACK]))


@mod.callback_query(F.data.startswith("a:adx:"))
async def a_adx(c: CallbackQuery):
    o = await fetchone("select * from ad_orders where id=?", (int(c.data[6:]),))
    if not o:
        return await c.answer("Не найден", show_alert=True)
    await finish_order(c.bot, o, "cancel")
    await c.answer("Остановлено, остаток возвращён", show_alert=True)
    await a_ads(c)


# ═════════════════════════ Сохранность данных: бэкапы и восстановление ═════════════════════════
PENDING_RESTORE: dict = {}
FRESH_DB = False


async def make_backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, time.strftime("backup_%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}.db")
    if os.path.exists(path):
        os.remove(path)
    await DB.execute("vacuum into ?", (path,))
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("backup_"))
    for f in files[:-5]:
        try:
            os.remove(os.path.join(BACKUP_DIR, f))
        except Exception:
            pass
    return path


async def send_backup(bot, to=None):
    path = await make_backup()
    n = (await fetchone("select count(*) n from users"))["n"]
    for a in (to or list(ADMINS)):
        try:
            await bot.send_document(a, FSInputFile(path), caption=f"💾 Бэкап базы • пользователей: {n}\n"
                                    "Храните файл. Чтобы восстановить — отправьте его боту (только админ).")
        except Exception:
            pass


async def backup_loop(bot):
    while True:
        try:
            hrs = float(S("backup_hours"))
            if hrs > 0 and ADMINS and time.time() - float(KV.get("last_backup", "0")) >= hrs * 3600:
                await send_backup(bot)
                await set_kv("last_backup", str(time.time()))
        except Exception:
            logging.exception("backup_loop")
        await asyncio.sleep(300)


@adm.callback_query(F.data == "a:bk")
async def a_bk(c: CallbackQuery):
    await c.answer("Готовлю бэкап…")
    await send_backup(c.bot, [c.from_user.id])


@adm.message(Command("backup"))
async def cmd_backup(m: Message):
    await send_backup(m.bot, [m.from_user.id])


@adm.message(F.document)
async def a_doc(m: Message):
    d = m.document
    if not (d.file_name or "").lower().endswith((".db", ".sqlite", ".sqlite3")):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    tmp = os.path.join(BACKUP_DIR, "incoming.db")
    await m.bot.download(d, destination=tmp)
    try:
        cx = sqlite3.connect(tmp)
        names = {r[0] for r in cx.execute("select name from sqlite_master where type='table'")}
        n = cx.execute("select count(*) from users").fetchone()[0]
        cx.close()
        assert {"users", "kv"} <= names
    except Exception:
        return await m.answer("❌ Это не файл базы бота.")
    PENDING_RESTORE[m.from_user.id] = tmp
    await m.answer(f"📥 Файл похож на базу бота (пользователей: {n}).\nВосстановить из него? Текущие данные будут заменены "
                   "(я предварительно сохраню их копию).", reply_markup=K([[("♻️ Да, восстановить", "a:rst:yes", "danger")], [("❌ Нет", "a:menu")]]))


@adm.callback_query(F.data == "a:rst:yes")
async def a_rst(c: CallbackQuery):
    global DB, FRESH_DB
    tmp = PENDING_RESTORE.pop(c.from_user.id, None)
    if not tmp or not os.path.exists(tmp):
        return await c.answer("Файл не найден, отправьте его заново", show_alert=True)
    await c.answer("Восстанавливаю…")
    await make_backup()
    await DB.close()
    for ext in ("-wal", "-shm"):
        try:
            os.remove(DB_PATH + ext)
        except Exception:
            pass
    shutil.copy2(tmp, DB_PATH)
    DB = await aiosqlite.connect(DB_PATH)
    DB.row_factory = aiosqlite.Row
    await migrate()
    await load_state()
    FRESH_DB = False
    await c.message.answer("✅ База восстановлена: тексты, дизайн, кейсы, шансы, пользователи и балансы на месте.", reply_markup=K([BACK]))


async def load_state():
    """Загружает из БД всё, что кэшируется в памяти (настройки, оформление, админ, модераторы, баны, этапы)."""
    KV.clear()
    for r in await fetchall("select k,v from kv"):
        KV[r["k"]] = r["v"]
    if KV.get("admin_id"):
        ADMINS.add(int(KV["admin_id"]))
    env_id = (os.getenv("ADMIN_ID") or "").strip()
    if env_id.isdigit():
        ADMINS.add(int(env_id))
    BANNED.clear()
    for r in await fetchall("select id from users where banned=1"):
        BANNED.add(r["id"])
    await load_mods()
    old = KV.get("text:profile", "")
    if "{percent}" in old or "{ref_bonus" in old:   # старый шаблон профиля из админки — заменяем новым
        await del_kv("text:profile")
    if KV.get("chat_reward_every") == "30":
        await del_kv("chat_reward_every")


# ═════════════════════════ Способы вывода ═════════════════════════
# код: (название, нужны ли реквизиты, что просить)
METHODS = {"ton": ("GRAM-TON", True, "адрес кошелька TON"), "nft": ("NFT", False, ""),
           "stars": ("Звёзды", False, ""), "rub": ("Рубли", True, "номер карты")}


@usr.callback_query(F.data.startswith("wd:m:"))
async def cb_wd_method(c: CallbackQuery, state: FSMContext):
    uid, method = c.from_user.id, c.data[5:]
    if method not in METHODS:
        return await c.answer()
    bal, mn = await balance_of(uid), SN("min_withdraw")
    if bal < mn:
        return await c.answer(f"Минимум для вывода — {fmt(mn)} ⭐. У вас {fmt(bal)} ⭐", show_alert=True)
    if await lacks_friends(uid):
        await c.answer()
        return await frozen_screen(c)
    await c.answer()
    if method == "stars":
        pr = gift_prices()
        btns = [B("dyn", f"wd:g:{k}", label=f"{GIFTS[k][0]} {GIFTS[k][1]} · {p} ⭐") for k, p in pr.items()]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)] + [[B("back", "withdraw")]]
        return await show(c, "wd_gifts", bold("🎁 Какой подарок выводим?") + "\n<i>Цены — как в каталоге Telegram. Звёзды спишутся сразу.</i>", KB(rows))
    await state.set_state(St.wd)
    await state.update_data(method=method, step="amount")
    await c.message.answer(bold(f"Способ: {METHODS[method][0]}\nВведите сумму вывода (от {fmt(mn)} до {fmt(bal)} ⭐):"),
                           reply_markup=KB([[B("cancel", "home")]]))


# ═════════════════════════ Ежедневный бонус (удержание аудитории) ═════════════════════════
async def sec_daily(ev):
    uid, now = uid_of(ev), int(time.time())
    u = await fetchone("select daily_ts, streak from users where id=?", (uid,))
    old, streak, cd = u["daily_ts"] or 0, u["streak"] or 0, 20 * 3600
    note = ""
    if now - old < cd:
        left = cd - (now - old)
        note = f"⏳ Следующий бонус через {left // 3600} ч {left % 3600 // 60} мин"
    else:
        streak = streak + 1 if now - old < 48 * 3600 else 1
        cur = await run("update users set daily_ts=?, streak=? where id=? and coalesce(daily_ts,0)=?", (now, streak, uid, old))
        if cur.rowcount:
            amt = min(SN("daily_base") + SN("daily_step") * (streak - 1), SN("daily_max"))
            await credit(ev.bot, uid, amt, src="daily")
            note = f"🎉 Получено: +{fmt(amt)} ⭐"
    await show(ev, "daily", render("daily", note=note, streak=streak, balance=fmt(await balance_of(uid))), KB([[B("back", "home")]]))


@usr.callback_query(F.data == "daily")
async def cb_daily(c: CallbackQuery):
    await c.answer()
    await sec_daily(c)


# ═════════════════════════ Топ приглашений недели (вирусный рост) ═════════════════════════
def top_prizes():
    out = []
    for x in S("top_prizes").split(","):
        try:
            out.append(parse(x))
        except Exception:
            pass
    return out


async def top_start():
    v = KV.get("top_start")
    if not v:
        await set_kv("top_start", str(int(time.time())))
        return int(time.time())
    return int(v)


async def top_rows(start, limit=10):
    return await fetchall(
        "select u.ref_by r, count(*) n, p.username un from users u left join users p on p.id=u.ref_by "
        "where u.ref_by is not null and u.verified=1 and u.joined>=? group by u.ref_by order by n desc limit ?", (start, limit))


async def sec_top(ev):
    uid, now = uid_of(ev), int(time.time())
    start = await top_start()
    rows, prizes = await top_rows(start), top_prizes()
    medals = ["🥇", "🥈", "🥉"] + ["▫️"] * 7
    lines = [f"{medals[i]} {('@' + r['un']) if r['un'] else 'ID …' + str(r['r'])[-4:]} — {r['n']} друз."
             + (f" • приз {fmt(prizes[i])} ⭐" if i < len(prizes) else "") for i, r in enumerate(rows)]
    me = (await fetchone("select count(*) n from users where ref_by=? and verified=1 and joined>=?", (uid, start)))["n"]
    left = max(0, start + 7 * 86400 - now)
    text = render("top", rows="\n".join(lines) or "Пока никого — стань первым!", me=me,
                  left=f"{left // 86400} д {left % 86400 // 3600} ч", prizes=", ".join(fmt(p) for p in prizes) or "—")
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    share = f"https://t.me/share/url?url={quote(link)}&text={quote('Забирай бесплатные звёзды 🎁')}"
    await show(ev, "top", text, KB([[B("share", url=share)], [B("back", "home")]]))


@usr.callback_query(F.data == "top")
async def cb_top(c: CallbackQuery):
    await c.answer()
    await sec_top(c)


async def top_tick(bot):
    """Раз в неделю выдаёт призы лучшим по приглашениям и начинает новый круг."""
    start, now = await top_start(), int(time.time())
    if now < start + 7 * 86400:
        return
    prizes = top_prizes()
    for i, r in enumerate(await top_rows(start, len(prizes))):
        await credit(bot, r["r"], prizes[i], src="top")
        try:
            await bot.send_message(r["r"], bold(f"🏆 Вы заняли {i + 1}-е место в топе приглашений недели!\nПриз: +{fmt(prizes[i])} ⭐"))
        except Exception:
            pass
    await log("Итоги топа недели", None, f"призов выдано: {min(len(prizes), len(await top_rows(start)))}", important=True)
    await set_kv("top_start", str(now))


# ═════════════════════════ Админ: монетизация и рост ═════════════════════════
@adm.callback_query(F.data == "a:money")
async def a_money(c: CallbackQuery):
    await c.answer()
    now = int(time.time())

    async def new_users(days):
        return (await fetchone("select count(*) n from users where joined>=?", (now - days * 86400,)))["n"]
    rev = await fetchone("select coalesce(sum(done_count*price),0) s, coalesce(sum(done_count),0) d from ad_orders "
                         "where status in ('active','done','expired','cancelled')")
    pend = (await fetchone("select count(*) n from ad_orders where status='pending'"))["n"]
    act = (await fetchone("select count(*) n from ad_orders where status='active'"))["n"]
    tops = await fetchall("select ref_by r, count(*) n from users where ref_by is not null and verified=1 group by ref_by order by n desc limit 5")
    sponsor = "включена" if S("sponsor_text") and S("sponsor_url") else "не настроена"
    await edit(c, "💼 <b>Монетизация и рост</b>\n\n"
                  f"📢 «Своё задание»: заработано {fmt(rev['s'])} ⭐ за {rev['d']} подп. • активных {act} • на модерации {pend}\n"
                  f"🎯 Спонсорская кнопка в меню: {sponsor}\n\n"
                  f"📈 Новые пользователи: 24ч — {await new_users(1)}, 7 дн — {await new_users(7)}, 30 дн — {await new_users(30)}\n"
                  f"🏆 Топ рефоводов: " + (", ".join(f"{r['r']}({r['n']})" for r in tops) or "—") + "\n\n"
                  "<b>Как зарабатывать:</b>\n"
                  "• Продавайте «Своё задание» — 0.45 ⭐ за подписчика (оплата балансом или в ЛС)\n"
                  "• Продавайте спонсорскую кнопку в главном меню (Настройки → «Спонсор»)\n"
                  "• Публикуйте платные рекламные посты в канале («📰 Пост в канал») и рассылки с кнопками\n"
                  "• Ставьте партнёрские каналы в задания на подписку\n\n"
                  "<b>Как растить бота:</b>\n"
                  "• Еженедельный топ приглашений с призами, ежедневный бонус и серии\n"
                  "• Кнопка «Поделиться» после выигрыша, реф. бонус за друзей с Premium\n"
                  "• Регулярные розыгрыши, промокоды в канале и посты с кнопками-разделами",
               K([[("📢 Заказы заданий", "a:ads"), ("⚙️ Настройки", "a:set")], BACK]))


# ═════════════════════════ Промокоды ═════════════════════════
async def activate_promo(bot, user, code):
    code = (code or "").strip().upper()
    p = await fetchone("select * from promos where code=? and active=1", (code,))
    if not p or p["used"] >= p["max_act"]:
        return bold("❌ Промокод недействителен или закончился")
    cur = await run("insert or ignore into promo_use(code,user_id) values(?,?)", (code, user.id))
    if cur.rowcount == 0:
        return bold("ℹ️ Вы уже активировали этот промокод")
    cur = await run("update promos set used=used+1 where code=? and active=1 and used<max_act", (code,))
    if cur.rowcount == 0:
        await run("delete from promo_use where code=? and user_id=?", (code, user.id))
        return bold("❌ Промокод закончился")
    await credit(bot, user.id, p["amount"], src="promo")
    await log("Промокод активирован", user.id, f"{esc(code)} • +{fmt(p['amount'])} ⭐")
    return bold(f"✅ Промокод активирован: +{fmt(p['amount'])} ⭐ на баланс!")


@usr.callback_query(F.data == "promo")
async def cb_promo(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.promo)
    await c.message.answer(render("promo"), reply_markup=KB([[B("cancel", "home")]]))


@usr.message(St.promo)
async def msg_promo(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await activate_promo(m.bot, m.from_user, m.text or ""), reply_markup=menu_kb())


# ── создание промокодов: админ и назначенные модераторы ──
@mod.callback_query(F.data == "a:prm")
async def a_prm(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{p['code']} • {fmt(p['amount'])}⭐ • {p['used']}/{p['max_act']}", f"a:prc:{p['code']}")]
            for p in await fetchall("select * from promos where active=1 order by ts desc limit 20")]
    await edit(c, "🎟 <b>Промокоды</b>", K(rows + [[("➕ Создать промокод", "a:prn")], BACK]))


@mod.callback_query(F.data.startswith("a:prc:"))
async def a_prc(c: CallbackQuery):
    await c.answer()
    p = await fetchone("select * from promos where code=?", (c.data[6:],))
    if not p:
        return
    await edit(c, f"🎟 <code>{esc(p['code'])}</code>\nНаграда: {fmt(p['amount'])} ⭐\nАктиваций: {p['used']}/{p['max_act']}\n"
                  f"Создал: {p['creator'] or 'админ'}", K([[("🗑 Удалить", f"a:prd:{p['code']}")], [("⬅️ Назад", "a:prm")]]))


@mod.callback_query(F.data.startswith("a:prd:"))
async def a_prd(c: CallbackQuery, state: FSMContext):
    await run("update promos set active=0 where code=?", (c.data[6:],))
    await log("Промокод удалён", c.from_user.id, esc(c.data[6:]))
    await a_prm(c, state)


@mod.callback_query(F.data == "a:prn")
async def a_prn(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.promonew)
    await state.update_data(step="code")
    await c.message.answer("Код промокода (3–32 символа: буквы/цифры) или «-» для случайного:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@mod.message(St.promonew)
async def a_prn_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, txt = d["step"], (m.text or "").strip()
    if step == "code":
        code = secrets.token_hex(4).upper() if txt == "-" else txt.upper()
        if not re.fullmatch(r"[A-Z0-9_А-Я]{3,32}", code):
            return await m.answer("Только буквы, цифры и _ (3–32 символа). Попробуйте ещё раз:")
        if await fetchone("select 1 from promos where code=?", (code,)):
            return await m.answer("Такой промокод уже есть. Введите другой:")
        await state.update_data(code=code, step="amount")
        return await m.answer("Сколько ⭐ получит каждый, кто активирует:")
    if step == "amount":
        try:
            await state.update_data(amount=parse(txt), step="acts")
        except Exception:
            return await m.answer("Нужно число")
        return await m.answer("Сколько активаций:")
    try:
        n = int(txt)
        assert n > 0
    except Exception:
        return await m.answer("Нужно целое число > 0")
    total = d["amount"] * n
    if not is_admin_user(m.from_user) and total > SN("promo_mod_max"):
        return await m.answer(f"Лимит модератора на один промокод — {S('promo_mod_max')} ⭐ суммарно (у вас {fmt(total)}). "
                              "Уменьшите количество активаций:")
    await run("insert into promos(code,amount,max_act,creator,ts) values(?,?,?,?,?)",
              (d["code"], d["amount"], n, 0 if is_admin_user(m.from_user) else m.from_user.id, int(time.time())))
    await log("Промокод создан", m.from_user.id, f"{esc(d['code'])} • {n} × {fmt(d['amount'])} ⭐", important=not is_admin_user(m.from_user))
    await state.clear()
    await m.answer(f"✅ Промокод <code>{esc(d['code'])}</code> создан: {n} × {fmt(d['amount'])} ⭐", reply_markup=K([[("🎟 К промокодам", "a:prm")], BACK]))


# ═════════════════════════ Админ: розыгрыши ═════════════════════════
@adm.callback_query(F.data == "a:gws")
async def a_gws(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"#{g['id']} {plain(g['title'])} • {plain(gw_prize(g))}", f"a:gw:{g['id']}")]
            for g in await fetchall("select * from giveaways where status='active'")]
    await edit(c, "🎉 <b>Активные розыгрыши</b>", K(rows + [[("➕ Создать", "a:gwnew")], BACK]))


@adm.callback_query(F.data.startswith("a:gw:"))
async def a_gw_card(c: CallbackQuery):
    await c.answer()
    g = await fetchone("select * from giveaways where id=?", (int(c.data[5:]),))
    n = (await fetchone("select count(*) n from gw_members where gw_id=?", (g["id"],)))["n"]
    await edit(c, gw_text(g, n), K([[("🏁 Завершить сейчас", f"a:gwf:{g['id']}"), ("🗑 Удалить", f"a:gwd:{g['id']}")], [("⬅️ Назад", "a:gws")]]))


@adm.callback_query(F.data.startswith("a:gwf:"))
async def a_gwf(c: CallbackQuery, state: FSMContext):
    n = await finish_gw(c.bot, int(c.data[6:]))
    await c.answer(f"Победителей: {n}", show_alert=True)
    await a_gws(c, state)


@adm.callback_query(F.data.startswith("a:gwd:"))
async def a_gwd(c: CallbackQuery, state: FSMContext):
    i = int(c.data[6:])
    await run("delete from giveaways where id=?", (i,))
    await run("delete from gw_members where gw_id=?", (i,))
    await a_gws(c, state)


GW_STEPS = [
    ("title", "Название розыгрыша (премиум-эмодзи можно):"),
    ("prize", "Приз каждому победителю: число — звёзды на баланс, либо любой текст (например «Telegram Premium на 3 мес.», «NFT»). Премиум-эмодзи можно:"),
    ("winners", "Сколько победителей:"),
    ("hours", "Через сколько часов завершить (можно 0.5):"),
    ("chats", "Обязательные подписки — по одной в строке (<code>@channel</code> или <code>-100..|https://t.me/+inv</code>). «-» — без подписок:"),
    ("min_tasks", "Мин. выполненных заданий для участия (0 — нет):"),
    ("min_refs", "Мин. приглашённых друзей для участия (0 — нет):"),
]


@adm.callback_query(F.data == "a:gwnew")
async def a_gwnew(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.gw)
    await state.update_data(i=0, vals={})
    await c.message.answer(GW_STEPS[0][1], reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.gw)
async def a_gw_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    i, vals = d["i"], d["vals"]
    key = GW_STEPS[i][0]
    try:
        if key == "title":
            vals[key] = clean_html(m)
        elif key == "prize":
            try:
                vals["prize"], vals["prize_text"] = parse(m.text), None
            except Exception:
                vals["prize"], vals["prize_text"] = 0, clean_html(m)
        elif key in ("winners", "min_tasks", "min_refs"):
            vals[key] = int(m.text)
        elif key == "hours":
            vals["end_ts"] = int(time.time() + float(m.text.replace(",", ".")) * 3600)
        elif key == "chats":
            vals[key] = "" if m.text.strip() == "-" else "\n".join(x.strip() for x in m.text.splitlines() if x.strip())
    except Exception:
        return await m.answer("Неверный формат, попробуйте ещё раз")
    i += 1
    if i < len(GW_STEPS):
        await state.update_data(i=i, vals=vals)
        return await m.answer(GW_STEPS[i][1])
    await run("insert into giveaways(title,prize,prize_text,winners,end_ts,chats,min_tasks,min_refs) values(?,?,?,?,?,?,?,?)",
              (vals["title"], vals["prize"], vals.get("prize_text"), vals["winners"], vals["end_ts"], vals["chats"], vals["min_tasks"], vals["min_refs"]))
    await state.clear()
    await m.answer("✅ Розыгрыш создан и виден пользователям", reply_markup=K([[("🎉 К розыгрышам", "a:gws")], BACK]))


# ═════════════════════════ Админ: кейсы ═════════════════════════
async def case_view(cid):
    cs = await fetchone("select * from cases where id=?", (cid,))
    items = await fetchall("select * from case_items where case_id=? order by weight desc", (cid,))
    tot = sum(i["weight"] for i in items) or 1
    ev = sum(i["value"] * i["weight"] for i in items) / tot
    lines = [f"• {i['title']} — {pct(i['weight'], tot)}% ({item_value_text(i)})" for i in items] or ["— призов нет —"]
    warn_ = "" if abs(tot - 100) < 0.01 else f"\n⚠️ Сумма шансов {tot:g}% — шансы нормализуются до 100%"
    text = (f"<b>#{cid} {cs['title']}</b> {'🟢' if cs['active'] else '⚪️'}\nЦена: {fmt(cs['price'])} ⭐\n"
            f"Средний выигрыш: {fmt(int(ev))} ⭐ ({ev / max(cs['price'], 1) * 100:.0f}% от цены){warn_}\n"
            f"Описание: {'есть' if KV.get(f'cdesc:{cid}') else 'нет'} • Медиа: {get_media(f'case_{cid}')[0] or 'нет'}\n\n" + "\n".join(lines))
    kb = K([[("✏️ Название", f"a:cf:{cid}:title"), ("💰 Цена", f"a:cf:{cid}:price")],
            [("📝 Описание", f"a:cf:{cid}:descr"), ("🖼 Фото / видео / гиф", f"a:cf:{cid}:media")],
            [("➕ Приз", f"a:ci:{cid}"), ("🎯 Призы", f"a:cil:{cid}")],
            [("⏯ Вкл/выкл", f"a:cact:{cid}"), ("🗑 Удалить кейс", f"a:cdel:{cid}")], [("⬅️ Назад", "a:cases")]])
    return text, kb


@adm.callback_query(F.data == "a:cases")
async def a_cases(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{'🟢' if x['active'] else '⚪️'} #{x['id']} {plain(x['title'])} • {fmt(x['price'])}⭐", f"a:case:{x['id']}")]
            for x in await fetchall("select * from cases")]
    await edit(c, "📦 <b>Кейсы</b>", K(rows + [[("➕ Новый кейс", "a:cnew")], BACK]))


@adm.callback_query(F.data.startswith("a:case:"))
async def a_case(c: CallbackQuery):
    await c.answer()
    text, kb = await case_view(int(c.data[7:]))
    await edit(c, text, kb)


@adm.callback_query(F.data == "a:cnew")
async def a_cnew(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.case)
    await state.update_data(step="new_title")
    await c.message.answer("Название кейса (премиум-эмодзи можно):", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:cf:"))
async def a_cf(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, cid, f = c.data.split(":")
    await state.set_state(St.case)
    await state.update_data(step="edit_" + f, cid=int(cid))
    hint = {"media": "Отправьте фото, видео или GIF («-» чтобы убрать):", "descr": "Описание кейса («-» чтобы убрать):"}.get(f, "Введите новое значение:")
    await c.message.answer(hint, reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:ci:"))
async def a_ci(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.case)
    await state.update_data(step="i_title", cid=int(c.data[5:]))
    await c.message.answer("Название приза (премиум-эмодзи можно), например «⭐ 3 звезды» или «🧸 Мишка»:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:cik:"))
async def a_cik(c: CallbackQuery, state: FSMContext):
    await c.answer()
    kind = c.data[6:]
    if kind == "item":
        await state.update_data(kind=kind, step="i_item")
        keys = ", ".join(r["key"] for r in await fetchall("select key from items"))
        return await c.message.answer(f"Ключ предмета из каталога: {keys}")
    if kind == "nothing":
        await state.update_data(kind=kind, value=0, step="i_weight")
        return await c.message.answer("Шанс выпадения, % (например 3):")
    await state.update_data(kind=kind, step="i_value")
    await c.message.answer("Сколько ⭐ на баланс?" if kind == "stars" else "Стоимость подарка в ⭐ (для заявки), например 15:")


@adm.callback_query(F.data.startswith("a:cil:"))
async def a_cil(c: CallbackQuery):
    await c.answer()
    cid = int(c.data[6:])
    rows = [[(f"✏️ {plain(i['title'])}", f"a:cit:{i['id']}")] for i in await fetchall("select * from case_items where case_id=?", (cid,))]
    await edit(c, "Выберите приз для редактирования:", K(rows + [[("⬅️ Назад", f"a:case:{cid}")]]))


async def item_view(iid):
    it = await fetchone("select * from case_items where id=?", (iid,))
    kinds = {"stars": "звёзды на баланс", "gift": "подарок (заявка модератору)", "nothing": "пусто"}
    text = f"<b>{it['title']}</b>\nТип: {kinds.get(it['kind'], it['kind'])}\nЗначение: {item_value_text(it)}\nШанс (вес): {it['weight']:g}"
    kb = K([[("✏️ Название", f"a:cie:{iid}:title"), ("🔢 Значение", f"a:cie:{iid}:value")],
            [("🎯 Шанс", f"a:cie:{iid}:weight"), ("🔄 Тип", f"a:cik2:{iid}")],
            [("🗑 Удалить приз", f"a:cid:{iid}")], [("⬅️ К кейсу", f"a:case:{it['case_id']}")]])
    return text, kb


@adm.callback_query(F.data.startswith("a:cit:"))
async def a_cit(c: CallbackQuery):
    await c.answer()
    text, kb = await item_view(int(c.data[6:]))
    await edit(c, text, kb)


@adm.callback_query(F.data.startswith("a:cie:"))
async def a_cie(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, iid, f = c.data.split(":")
    await state.set_state(St.case)
    await state.update_data(step="ie_" + f, iid=int(iid))
    await c.message.answer("Введите новое значение:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:cik2:"))
async def a_cik2(c: CallbackQuery):
    await c.answer()
    iid = c.data[7:]
    await edit(c, "Выберите тип приза:", K([[("⭐ Звёзды", f"a:cikk:{iid}:stars"), ("🧸 Подарок", f"a:cikk:{iid}:gift")],
                                            [("💨 Ничего", f"a:cikk:{iid}:nothing")], [("⬅️ Назад", f"a:cit:{iid}")]]))


@adm.callback_query(F.data.startswith("a:cikk:"))
async def a_cikk(c: CallbackQuery):
    _, _, iid, kind = c.data.split(":")
    await run("update case_items set kind=? where id=?", (kind, int(iid)))
    await c.answer("Готово")
    text, kb = await item_view(int(iid))
    await edit(c, text, kb)


@adm.callback_query(F.data.startswith("a:cid:"))
async def a_cid(c: CallbackQuery):
    iid = int(c.data[6:])
    it = await fetchone("select case_id from case_items where id=?", (iid,))
    await run("delete from case_items where id=?", (iid,))
    await c.answer("Удалено")
    if it:
        await a_cil(c.model_copy(update={"data": f"a:cil:{it['case_id']}"}))


@adm.callback_query(F.data.startswith("a:cact:"))
async def a_cact(c: CallbackQuery):
    await run("update cases set active=1-active where id=?", (int(c.data[7:]),))
    await c.answer("Готово")
    await a_case(c)


@adm.callback_query(F.data.startswith("a:cdel:"))
async def a_cdel(c: CallbackQuery, state: FSMContext):
    cid = int(c.data[7:])
    await run("delete from cases where id=?", (cid,))
    await run("delete from case_items where case_id=?", (cid,))
    await del_kv(f"cdesc:{cid}")
    await del_media(f"case_{cid}")
    await a_cases(c, state)


@adm.message(St.case)
async def a_case_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, cid = d["step"], d.get("cid")
    txt = (m.text or "").strip()
    if step == "new_title":
        await state.update_data(title=clean_html(m), step="new_price")
        return await m.answer("Цена кейса в ⭐:")
    if step in ("new_price", "edit_price"):
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer("Нужно число")
        if step == "new_price":
            cid = (await run("insert into cases(title,price) values(?,?)", (d["title"], v))).lastrowid
        else:
            await run("update cases set price=? where id=?", (v, cid))
    elif step == "edit_title":
        await run("update cases set title=? where id=?", (clean_html(m), cid))
    elif step == "edit_descr":
        if txt == "-":
            await del_kv(f"cdesc:{cid}")
        else:
            await set_kv(f"cdesc:{cid}", clean_html(m))
    elif step == "edit_media":
        mt, fid = extract_media(m)
        if mt:
            await set_media(f"case_{cid}", mt, fid)
        elif txt == "-":
            await del_media(f"case_{cid}")
        else:
            return await m.answer("Отправьте фото / видео / GIF или «-»")
    elif step == "i_title":
        await state.update_data(title=clean_html(m), step="i_kind")
        return await m.answer("Тип приза:", reply_markup=K([[("⭐ Звёзды на баланс", "a:cik:stars")], [("🧸 Подарок (заявка модератору)", "a:cik:gift")],
                                                            [("🧸 Предмет из каталога", "a:cik:item")], [("💨 Ничего", "a:cik:nothing")]]))
    elif step == "i_item":
        it = await fetchone("select * from items where key=?", (txt,))
        if not it:
            return await m.answer("Нет такого ключа, попробуйте ещё раз")
        await state.update_data(item_key=txt, value=it["value"], step="i_weight")
        return await m.answer("Шанс выпадения, % (например 5):")
    elif step == "i_value":
        try:
            await state.update_data(value=parse(m.text), step="i_weight")
        except Exception:
            return await m.answer("Нужно число")
        return await m.answer("Шанс выпадения, % (например 15):")
    elif step == "i_weight":
        try:
            w = float(m.text.replace(",", "."))
        except Exception:
            return await m.answer("Нужно число")
        await run("insert into case_items(case_id,title,kind,value,weight,item_key) values(?,?,?,?,?,?)", (cid, d["title"], d["kind"], d["value"], w, d.get("item_key")))
    elif step.startswith("ie_"):
        f, iid = step[3:], d["iid"]
        try:
            if f == "title":
                await run("update case_items set title=? where id=?", (clean_html(m), iid))
            elif f == "value":
                await run("update case_items set value=? where id=?", (parse(m.text), iid))
            else:
                await run("update case_items set weight=? where id=?", (float(m.text.replace(",", ".")), iid))
        except Exception:
            return await m.answer("Неверный формат")
        await state.clear()
        text, kb = await item_view(iid)
        return await m.answer("✅ Сохранено\n\n" + text, reply_markup=kb)
    else:
        return
    await state.clear()
    text, kb = await case_view(cid)
    await m.answer("✅ Сохранено\n\n" + text, reply_markup=kb)


async def seed_cases():
    if (await fetchone("select count(*) n from cases"))["n"]:
        return
    def mult(p, rows):
        return [("💨 x0" if m == 0 else f"x{m:g}", "nothing" if m == 0 else "stars", int(p * m), w, None) for m, w in rows]
    data = [
        ("📦 Мини", 100, mult(100, [(0, 45), (1, 33), (2, 14), (3, 5), (5, 2.5), (10, .5)])),
        ("🎁 Классик", 500, mult(500, [(0, 48), (1, 30), (2, 14), (3, 5), (5, 2.5)]) + [("🧸 Мишка", "item", 1500, .5, "bear")]),
        ("🥇 Золото", 2500, mult(2500, [(0, 48), (1, 30), (2, 14), (3, 5), (5, 2.8)]) + [("🎲 Рандом NFT", "item", 70000, .2, "rnd")]),
        ("🖤 NFT-кейс", 10000, [("🌹 Роза", "item", 2500, 42, "rose"), ("🧸 Мишка", "item", 1500, 36, "bear"), ("🎂 Торт", "item", 10000, 15, "cake"),
                               ("🎲 Рандом NFT", "item", 70000, 6.6, "rnd"), ("🖤 NFT на чёрном фоне", "item", 300000, .4, "nftblack")]),
    ]
    for title, price, items in data:
        cid = (await run("insert into cases(title,price) values(?,?)", (title, price))).lastrowid
        for t, k, v, w, ik in items:
            await run("insert into case_items(case_id,title,kind,value,weight,item_key) values(?,?,?,?,?,?)", (cid, t, k, v, w, ik))


# ═════════════════════════ Админ: чеки ═════════════════════════
@adm.callback_query(F.data == "a:chks")
async def a_chks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{'⭐' if x['kind'] == 'stars' else '🧸'} {fmt(x['amount'])} • {x['used']}/{x['max_act']} • {x['code'][:6]}", f"a:chk:{x['code']}")]
            for x in await fetchall("select * from checks where creator=0 and active=1 order by rowid desc limit 20")]
    await edit(c, "🧾 <b>Чеки (созданные админом)</b>", K(rows + [[("➕ Создать чек", "a:cknew")], BACK]))


@adm.callback_query(F.data.startswith("a:chk:"))
async def a_chk(c: CallbackQuery):
    await c.answer()
    ch = await fetchone("select * from checks where code=?", (c.data[6:],))
    if not ch:
        return
    link = await check_link(c.bot, ch["code"])
    await edit(c, f"🧾 {check_value(ch)} × {ch['max_act']} (активировано {ch['used']})\nПароль: {esc(ch['password'] or 'нет')}\n"
                  f"Картинка: {'да' if ch['photo'] else 'нет'}\n\n<code>{link}</code>",
               K([[("🗑 Удалить", f"a:ckdel:{ch['code']}")], [("⬅️ Назад", "a:chks")]]))


@adm.callback_query(F.data.startswith("a:ckdel:"))
async def a_ckdel(c: CallbackQuery, state: FSMContext):
    await run("update checks set active=0 where code=?", (c.data[8:],))
    await a_chks(c, state)


@adm.callback_query(F.data == "a:cknew")
async def a_cknew(c: CallbackQuery):
    await c.answer()
    await edit(c, "Тип чека:", K([[("⭐ Звёзды", "a:ckk:stars"), ("🧸 Мишка", "a:ckk:gift")], BACK]))


@adm.callback_query(F.data.startswith("a:ckk:"))
async def a_ckk(c: CallbackQuery, state: FSMContext):
    await c.answer()
    kind = c.data[6:]
    await state.set_state(St.chk)
    await state.update_data(kind=kind, step="amount")
    await c.message.answer("Сколько ⭐ за активацию (например 1):" if kind == "stars" else "Стоимость мишки в ⭐ для заявки (например 15):",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.chk)
async def a_chk_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step = d["step"]
    if step == "amount":
        try:
            await state.update_data(amount=parse(m.text), step="acts")
        except Exception:
            return await m.answer("Нужно число")
        await m.answer("Количество активаций:")
    elif step == "acts":
        try:
            n = int(m.text)
            assert n > 0
        except Exception:
            return await m.answer("Нужно целое число > 0")
        await state.update_data(acts=n, step="pwd")
        await m.answer("Пароль (или «-» без пароля):")
    elif step == "pwd":
        await state.update_data(pwd=None if m.text.strip() == "-" else m.text.strip(), step="photo")
        await m.answer("Отправьте картинку для чека или «-» без картинки:")
    elif step == "photo":
        if m.photo:
            await state.update_data(photo=m.photo[-1].file_id, step="title")
        elif (m.text or "").strip() == "-":
            await state.update_data(photo=None, step="title")
        else:
            return await m.answer("Отправьте фото или «-»")
        await m.answer("Подпись на чеке (премиум-эмодзи можно) или «-»:")
    elif step == "title":
        title = None if (m.text or "").strip() == "-" else clean_html(m)
        code = secrets.token_urlsafe(6)
        await run("insert into checks(code,creator,kind,amount,max_act,password,photo,title) values(?,?,?,?,?,?,?,?)",
                  (code, 0, d["kind"], d["amount"], d["acts"], d["pwd"], d["photo"], title))
        await state.clear()
        link = await check_link(m.bot, code)
        await m.answer(f"✅ Чек создан\n\n<code>{link}</code>", reply_markup=K([[("🧾 К чекам", "a:chks")], BACK]))


# ═════════════════════════ Админ: настройки ═════════════════════════
@adm.callback_query(F.data == "a:set")
async def a_set(c: CallbackQuery):
    await c.answer()
    rows = [[(f"{v[0]}: {S(k) or '—'}", f"a:sv:{k}")] for k, v in SETTINGS.items()]
    await edit(c, "⚙️ <b>Настройки</b> — нажмите, чтобы изменить:", K(rows + [BACK]))


@adm.callback_query(F.data.startswith("a:sv:"))
async def a_sv(c: CallbackQuery, state: FSMContext):
    await c.answer()
    k = c.data[5:]
    await state.set_state(St.setting)
    await state.update_data(key=k)
    await c.message.answer(f"{SETTINGS[k][0]}\nТекущее: {S(k) or '—'}\nВведите новое значение:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


def valid_setting(k, v):
    kind = SETTINGS[k][2]
    if kind == "num":
        float(v.replace(",", "."))
        return v.replace(",", ".")
    if kind == "int":
        return str(int(float(v.replace(",", "."))))
    if kind == "bool":
        assert v in ("0", "1")
        return v
    if k == "gift_prices":
        for pair in v.split(","):
            key, price = pair.split(":")
            assert key.strip() in GIFTS
            float(price)
        return v.replace(" ", "")
    if k in ("game_bets", "top_prizes"):
        for x in v.split(","):
            float(x.replace(",", "."))
        return v.replace(" ", "")
    if k == "main_channel":
        assert v.startswith("@") or v.startswith("-100")
    return v


@adm.message(St.setting)
async def a_sv_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    v = (m.text or "").strip()
    if v == "-":
        await del_kv(k)
    else:
        try:
            await set_kv(k, valid_setting(k, v))
        except Exception:
            return await m.answer("Неверный формат значения, попробуйте ещё раз")
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("⚙️ К настройкам", "a:set")], BACK]))


# ═════════════════════════ Админ: рассылка и посты в канал (с инлайн-кнопками) ═════════════════════════
SECTIONS = [("📋 Задания", "tasks"), ("👤 Профиль", "profile"), ("💸 Выводы", "withdraw"), ("🚀 Апгрейд", "upgrade"),
            ("📦 Кейсы", "cases"), ("🎉 Розыгрыши", "gw"), ("🧾 Чеки", "checks"), ("🆘 Поддержка", "support"), ("🎁 Бонус", "daily"), ("🏆 Топ", "top"), ("🏠 Меню", "home")]
GO_NAME = {"gw": "giveaways"}


def build_markup(btns, channel=False):
    rows = []
    for b in btns:
        kw = {"text": b["t"]}
        if b["s"] in ("primary", "success", "danger"):
            kw["style"] = b["s"]
        if b["k"] == "url":
            kw["url"] = b["v"]
        elif b["k"] == "sect":
            if channel:
                kw["url"] = f"https://t.me/{BOT_USERNAME}" + ("" if b["v"] == "home" else f"?start=go_{GO_NAME.get(b['v'], b['v'])}")
            else:
                kw["callback_data"] = b["v"]
        else:
            kw["callback_data"] = b["v"]
        btn = InlineKeyboardButton(**kw)
        if b.get("n") or not rows:
            rows.append([btn])
        else:
            rows[-1].append(btn)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def post_panel_text(d):
    where = f"📣 всем пользователям" if d["target"] == "users" else f"📰 в канал {esc(main_channel())}"
    lines = [f"{i + 1}. {esc(b['t'])} — {({'url': 'ссылка', 'sect': 'раздел бота', 'pop': 'подсказка'})[b['k']]}, цвет: {b['s']}"
             for i, b in enumerate(d["btns"])]
    return f"<b>Пост {where}</b>\nКнопок: {len(d['btns'])}\n" + "\n".join(lines)


def post_panel_kb():
    return K([[("➕ Добавить кнопку", "p:add"), ("↩️ Убрать последнюю", "p:del")], [("👁 Предпросмотр", "p:prev")],
              [("🚀 Отправить", "p:send", "success")], [("❌ Отмена", "a:menu")]])


async def start_post(c, state, target):
    await c.answer()
    await state.set_state(St.post)
    await state.update_data(target=target, btns=[], src_chat=None, src_mid=None)
    await c.message.answer("Отправьте сообщение для " + ("рассылки" if target == "users" else "канала") +
                           " — текст, фото, видео, GIF, стикер или что угодно. Затем добавите кнопки.",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data == "a:bc")
async def a_bcast(c: CallbackQuery, state: FSMContext):
    await start_post(c, state, "users")


@adm.callback_query(F.data == "a:ch")
async def a_ch(c: CallbackQuery, state: FSMContext):
    await start_post(c, state, "channel")


@adm.message(St.post)
async def a_post_content(m: Message, state: FSMContext):
    await state.update_data(src_chat=m.chat.id, src_mid=m.message_id)
    d = await state.get_data()
    await m.answer(post_panel_text(d), reply_markup=post_panel_kb())


@adm.callback_query(F.data == "p:del")
async def p_del(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if d.get("btns"):
        d["btns"].pop()
        await state.update_data(btns=d["btns"])
    await c.answer()
    await edit(c, post_panel_text(d), post_panel_kb())


@adm.callback_query(F.data == "p:prev")
async def p_prev(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await c.answer()
    try:
        await c.bot.copy_message(c.message.chat.id, d["src_chat"], d["src_mid"], reply_markup=build_markup(d["btns"]))
    except Exception as e:
        await c.message.answer(f"Не удалось показать превью: {esc(e)}")


@adm.callback_query(F.data == "p:add")
async def p_add(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.pbtn)
    await state.update_data(step="text", cur={})
    await c.message.answer("Текст кнопки (например «🎁 Забрать подарок»):", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.pbtn)
async def p_btn_msg(m: Message, state: FSMContext):
    d = await state.get_data()
    step, cur = d["step"], d["cur"]
    if step == "text":
        cur["t"] = (m.text or "").strip()[:64]
        if not cur["t"]:
            return await m.answer("Нужен текст")
        await state.update_data(cur=cur, step="color")
        return await m.answer("Выберите цвет кнопки:", reply_markup=K([[("🔵 Синяя", "p:c:primary", "primary"), ("🟢 Зелёная", "p:c:success", "success")],
                                                                     [("🔴 Красная", "p:c:danger", "danger"), ("⚪️ Обычная", "p:c:default", "default")]]))
    if step == "url":
        u = (m.text or "").strip()
        if not u.startswith(("http://", "https://", "tg://")):
            return await m.answer("Ссылка должна начинаться с https://")
        cur.update(k="url", v=u)
    elif step == "pop":
        pid = "pop:" + secrets.token_hex(4)
        await set_kv(pid, (m.text or "").strip()[:190])
        cur.update(k="pop", v=pid)
    else:
        return
    await state.update_data(cur=cur, step="row")
    await m.answer("Где разместить кнопку?", reply_markup=K([[("➕ В той же строке", "p:r:same"), ("⬇️ С новой строки", "p:r:new")]]))


@adm.callback_query(F.data.startswith("p:c:"))
async def p_color(c: CallbackQuery, state: FSMContext):
    await c.answer()
    d = await state.get_data()
    d["cur"]["s"] = c.data[4:]
    await state.update_data(cur=d["cur"], step="kind")
    await edit(c, "Что будет делать кнопка?", K([[("🔗 Открывать ссылку", "p:k:url")], [("📂 Открывать раздел бота", "p:k:sect")],
                                                  [("💬 Показывать текст-подсказку", "p:k:pop")]]))


@adm.callback_query(F.data.startswith("p:k:"))
async def p_kind(c: CallbackQuery, state: FSMContext):
    await c.answer()
    k = c.data[4:]
    if k == "sect":
        items = [(t, f"p:s:{v}") for t, v in SECTIONS]
        return await edit(c, "Какой раздел открыть?", K([items[i:i + 2] for i in range(0, len(items), 2)]))
    await state.update_data(step=k)
    await edit(c, "Отправьте ссылку (https://...):" if k == "url" else "Отправьте текст подсказки (до 190 символов):", None)


@adm.callback_query(F.data.startswith("p:s:"))
async def p_sect(c: CallbackQuery, state: FSMContext):
    await c.answer()
    d = await state.get_data()
    d["cur"].update(k="sect", v=c.data[4:])
    await state.update_data(cur=d["cur"], step="row")
    await edit(c, "Где разместить кнопку?", K([[("➕ В той же строке", "p:r:same"), ("⬇️ С новой строки", "p:r:new")]]))


@adm.callback_query(F.data.startswith("p:r:"))
async def p_row(c: CallbackQuery, state: FSMContext):
    await c.answer()
    d = await state.get_data()
    cur = d["cur"]
    cur["n"] = c.data[4:] == "new"
    d["btns"].append(cur)
    await state.set_state(St.post)
    await state.update_data(btns=d["btns"], cur={}, step=None)
    await edit(c, post_panel_text(d), post_panel_kb())


@adm.callback_query(F.data == "p:send")
async def p_send(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("src_mid"):
        return await c.answer("Сначала отправьте сообщение", show_alert=True)
    await c.answer("Отправляю…")
    await state.clear()
    kb = build_markup(d["btns"], channel=d["target"] == "channel")
    if d["target"] == "channel":
        try:
            await c.bot.copy_message(main_channel(), d["src_chat"], d["src_mid"], reply_markup=kb)
            await log("Пост в канал", c.from_user.id, esc(main_channel()), important=True)
            return await c.message.answer(f"✅ Опубликовано в {esc(main_channel())}", reply_markup=K([BACK]))
        except Exception as e:
            return await c.message.answer(f"❌ Не удалось опубликовать: {esc(e)}\nБот должен быть админом канала.", reply_markup=K([BACK]))
    ok = fail = 0
    for u in await fetchall("select id from users where banned=0"):
        try:
            await c.bot.copy_message(u["id"], d["src_chat"], d["src_mid"], reply_markup=kb)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await log("Рассылка", c.from_user.id, f"доставлено {ok}, ошибок {fail}", important=True)
    await c.message.answer(f"📣 Готово: доставлено {ok}, ошибок {fail}", reply_markup=K([BACK]))


# ═════════════════════════ Фоновые задачи ═════════════════════════
# ═════════════════════════ Единый слой: предметы, кейсы, апгрейд, вывод ═════════════════════════
# Эти функции вызывают и бот (чат), и Mini App (HTTP API) — логика и база общие.
MINIAPP_URL = os.getenv("MINIAPP_URL", "").rstrip("/")
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
EMOJI_DIR = os.path.join(os.path.dirname(DB_PATH), "emoji")
EMOJI_FMT: dict = {}


async def user_obj(uid):
    u = await fetchone("select username from users where id=?", (uid,))
    return SimpleNamespace(id=uid, username=u["username"] if u else None, full_name="")


def item_json(r):
    eid = r["eid"] or ""
    return {"key": r["key"], "name": r["name"], "emoji": r["emoji"], "value": r["value"] / 100, "rarity": r["rarity"],
            "eid": eid, "efmt": EMOJI_FMT.get(eid, "")}


async def give_item(uid, key):
    return (await run("insert into inventory(user_id,item_key,ts) values(?,?,?)", (uid, key, int(time.time())))).lastrowid


async def inventory_of(uid):
    return await fetchall("select inv.id iid, i.* from inventory inv join items i on i.key=inv.item_key "
                          "where inv.user_id=? and inv.status='own' order by inv.id", (uid,))


def app_link(tab=""):
    return f"{MINIAPP_URL}?tab={tab}" if MINIAPP_URL else ""


async def notify_item(bot, uid, iid, name):
    rows = [[B("dyn", f"iw:{iid}", label="🎁 Вывести")]]
    if MINIAPP_URL:
        rows.append([B("dyn", app=app_link("up"), label="🚀 Апгрейд")])
    try:
        await bot.send_message(uid, bold(f"🔥 Хорош! {esc(name)} уже твой — выводи или апгрейди."), reply_markup=KB(rows))
    except Exception:
        pass


async def case_full(cid):
    cs = await fetchone("select * from cases where id=? and active=1", (cid,))
    if not cs:
        return None, []
    its = await fetchall("select ci.*, i.name iname, i.emoji iemoji, i.eid ieid, i.value ivalue, i.rarity irar, i.key ikey "
                         "from case_items ci left join items i on i.key=ci.item_key where ci.case_id=?", (cid,))
    return cs, its


def prize_json(cs, ci, tot):
    it = None
    if ci["kind"] == "item" and ci["ikey"]:
        it = item_json({"key": ci["ikey"], "name": ci["iname"], "emoji": ci["iemoji"], "value": ci["ivalue"], "rarity": ci["irar"], "eid": ci["ieid"]})
    stars = ci["value"] / 100 if ci["kind"] == "stars" else 0
    return {"id": ci["id"], "kind": ci["kind"], "title": plain(ci["title"]), "stars": stars,
            "mult": round(ci["value"] / cs["price"], 2) if ci["kind"] == "stars" and cs["price"] else 0,
            "item": it, "chance": round(ci["weight"] / tot * 100, 2)}


async def roll_case(bot, uid, cid):
    """Открытие кейса: списание, розыгрыш по шансам из БД, выдача приза. Общая логика бота и Mini App."""
    cs, its = await case_full(cid)
    if not cs or not its:
        return {"ok": False, "err": "Кейс недоступен"}
    if await is_frozen(uid):
        return {"ok": False, "err": "🧊 Баланс заморожен: пригласи друзей для вывода"}
    cur = await run("update users set balance=balance-? where id=? and balance>=?", (cs["price"], uid, cs["price"]))
    if cur.rowcount == 0:
        return {"ok": False, "err": f"Нужно {fmt(cs['price'])} ⭐ на балансе"}
    await ledger(uid, "case_price", -cs["price"])
    ci = dict(RNG.choices(its, weights=[i["weight"] for i in its])[0])
    if ci["kind"] == "gift":
        it = await match_item(ci["title"])
        if it:
            await run("update case_items set kind='item', item_key=?, value=? where id=?", (it["key"], it["value"], ci["id"]))
            ci.update(kind="item", item_key=it["key"], value=it["value"])
    iid = None
    if ci["kind"] == "stars":
        await credit(bot, uid, ci["value"], src="case")
    elif ci["kind"] == "item":
        iid = await give_item(uid, ci["item_key"])
    elif ci["kind"] == "gift":
        await gift_request(bot, await user_obj(uid), ci["value"], f"{plain(ci['title'])} (кейс «{plain(cs['title'])}»)")
    await log("Кейс", uid, f"«{esc(plain(cs['title']))}»: {esc(plain(ci['title']))}",
              important=ci["kind"] in ("gift", "item") and ci["value"] >= SN("log_big") or ci["value"] >= SN("log_big"))
    return {"ok": True, "cs": cs, "ci": ci, "iid": iid, "tot": sum(i["weight"] for i in its)}


async def notify_case(bot, uid, r):
    ci, cs = r["ci"], r["cs"]
    if ci["kind"] == "item":
        return await notify_item(bot, uid, r["iid"], plain(ci["title"]))
    text = {"stars": f"💰 Хорош! {plain(ci['title'])} — +{fmt(ci['value'])} ⭐ уже на балансе.",
            "gift": f"🎁 Хорош! {plain(ci['title'])} — заявка на выдачу отправлена модератору."}.get(ci["kind"])
    if text:
        try:
            await bot.send_message(uid, bold(esc(text)))
        except Exception:
            pass


async def do_upgrade(bot, uid, inv_id, target_key, add, notify=True):
    inv = await fetchone("select inv.id, i.* from inventory inv join items i on i.key=inv.item_key "
                         "where inv.id=? and inv.user_id=? and inv.status='own'", (inv_id, uid))
    tg_item = await fetchone("select * from items where key=? and active=1", (target_key,))
    if not inv or not tg_item or tg_item["value"] <= inv["value"]:
        return {"ok": False, "err": "Нельзя улучшить на этот предмет"}
    add = max(0, min(int(add), tg_item["value"] - inv["value"]))
    if add and await is_frozen(uid):
        return {"ok": False, "err": "🧊 Баланс заморожен"}
    if add:
        cur = await run("update users set balance=balance-? where id=? and balance>=?", (add, uid, add))
        if cur.rowcount == 0:
            return {"ok": False, "err": "Недостаточно звёзд"}
        await ledger(uid, "upgrade", -add)
    cur = await run("update inventory set status='burned' where id=? and status='own'", (inv_id,))
    if cur.rowcount == 0:
        return {"ok": False, "err": "Предмет уже использован"}
    chance = max(1.0, min(90.0, (inv["value"] + add) / tg_item["value"] * 95))
    try:
        win = RNG.random() * 100 < chance
        new_id = await give_item(uid, target_key) if win else None
    except Exception:
        await run("update inventory set status='own' where id=?", (inv_id,))
        if add:
            await run("update users set balance=balance+? where id=?", (add, uid))
        return {"ok": False, "err": "Ошибка — предмет возвращён в инвентарь"}
    await log("Апгрейд", uid, f"{esc(inv['name'])} → {esc(tg_item['name'])}: {'успех' if win else 'неудача'} ({chance:.1f}%)",
              important=win and tg_item["value"] >= SN("log_big"))
    if win and notify:
        await notify_item(bot, uid, new_id, tg_item["name"])
    elif not win and notify:
        try:
            await bot.send_message(uid, bold(f"💥 Апгрейд не удался: {esc(inv['name'])} сгорел. Попробуй ещё раз!"))
        except Exception:
            pass
    return {"ok": True, "win": win, "chance": chance, "item": item_json(tg_item) if win else None, "new_id": new_id}


async def withdraw_item(bot, uid, inv_id):
    if await lacks_friends(uid):
        await run("update users set frozen=1 where id=?", (uid,))
        return {"ok": False, "err": f"🧊 Для вывода нужно пригласить {need_refs()} друзей — баланс заморожен", "frozen": True}
    inv = await fetchone("select inv.id, i.* from inventory inv join items i on i.key=inv.item_key "
                         "where inv.id=? and inv.user_id=? and inv.status='own'", (inv_id, uid))
    cur = await run("update inventory set status='withdrawn' where id=? and user_id=? and status='own'", (inv_id, uid))
    if not inv or cur.rowcount == 0:
        return {"ok": False, "err": "Предмет не найден"}
    await gift_request(bot, await user_obj(uid), inv["value"], f"{inv['name']} (из инвентаря)")
    return {"ok": True}


async def create_withdrawal(bot, user, amt, method, details):
    """Заявка на вывод звёзд (общая для бота и Mini App)."""
    uid = user.id
    cur = await run("update users set balance=balance-? where id=? and balance>=?", (amt, uid, amt))
    if cur.rowcount == 0:
        return {"ok": False, "err": "Недостаточно средств"}
    await run("update users set frozen=0 where id=?", (uid,))
    await ledger(uid, "withdraw", -amt)
    pct = await bio_bonus(bot, uid)
    wid = (await run("insert into withdrawals(user_id,amount,ts,bonus_pct,method,details) values(?,?,?,?,?,?)",
                     (uid, amt, int(time.time()), pct, method, details))).lastrowid
    total, mname = amt + amt * pct // 100, METHODS[method][0]
    name = f"@{user.username}" if getattr(user, "username", None) else str(uid)
    casino = bool(re.search(r"казино|casino|kazino", f"{name} {getattr(user, 'full_name', '')}", re.I))
    await log("Заявка на вывод", uid, f"#{wid} • {fmt(amt)} ⭐ • {mname}" + (f" (+{pct}%)" if pct else ""))
    await notify_staff(f"💸 <b>Заявка #{wid}</b>\n<a href=\"tg://user?id={uid}\">{esc(name)}</a> (<code>{uid}</code>)\n"
                       f"Способ: <b>{mname}</b>" + (f"\n{'Подарок' if method == 'stars' else 'Реквизиты'}: <code>{details}</code>" if details else "") +
                       f"\nСписано: <b>{fmt(amt)} ⭐</b>\nК выплате: <b>{fmt(total)} ⭐</b>"
                       + (f" (🛡 +{pct}% за фразу в описании)" if pct else "")
                       + ("\n⚠️ <b>В нике есть «казино» — по правилам выплата не производится</b>" if casino else "")
                       + f"\n\n{await risk_summary(uid)}",
                       K([[("✅ Выплачено", f"a:wd:ok:{wid}", "success"), ("❌ Отклонить", f"a:wd:no:{wid}", "danger")]]))
    text = (bold(f"✅ Заявка #{wid} на {fmt(amt)} ⭐ создана.") + f"\nСпособ: {mname}\n" +
            (f"🛡 Бонус +{pct}% применён: к выплате {fmt(total)} ⭐\n" if pct else "") +
            "<i>Ожидайте выплату — модератор проверит заявку.</i>")
    return {"ok": True, "wid": wid, "text": text}


async def pick_task(bot, uid):
    for _ in range(20):
        t = await next_task(uid)
        if not t or not t["ad_id"]:
            return t
        st = await member_status(bot, parse_chat(t["chat"])[0], uid)
        await run("insert or ignore into ad_seen(task_id,user_id,member) values(?,?,?)", (t["id"], uid, 1 if st is True else 0))
        if st is not True:
            return t
    return None


# ── бот: инвентарь ──
async def sec_inventory(ev, page=0):
    rows = await inventory_of(uid_of(ev))
    chunk, page, pages = paged(rows, page)
    text = bold(f"🎒 Инвентарь ({len(rows)})") + "\n" + ("\n".join(f"• {r['emoji']} {esc(r['name'])} — {fmt(r['value'])} ⭐" for r in chunk) or "<i>Пусто — выигрывай предметы в кейсах.</i>")
    kb = [[B("dyn", f"iw:{r['iid']}", label=f"🎁 Вывести: {r['name']}")] for r in chunk]
    if pages > 1:
        kb.append(nav_row("invp", page, pages))
    kb.append([B("dyn", "upgrade", label="🚀 Апгрейд")])
    kb.append([B("back", "home")])
    await show(ev, "inventory", text, KB(kb))


@usr.callback_query(F.data.startswith("invp:"))
async def cb_inv_page(c: CallbackQuery):
    await c.answer()
    await sec_inventory(c, int(c.data[5:]))


@usr.callback_query(F.data == "inv")
async def cb_inv(c: CallbackQuery):
    await c.answer()
    await sec_inventory(c)


@usr.callback_query(F.data.startswith("iw:"))
async def cb_iw(c: CallbackQuery):
    r = await withdraw_item(c.bot, c.from_user.id, int(c.data[3:]))
    if not r["ok"]:
        return await c.answer(r["err"], show_alert=True)
    await c.answer("✅ Заявка на вывод отправлена модератору", show_alert=True)
    await sec_inventory(c)


# ── бот: апгрейд предметов прямо в чате ──
def ug_chance(frm, to, add):
    return max(1.0, min(90.0, (frm + add) / to * 95))


async def inv_row(uid, iid):
    return await fetchone("select inv.id iid, i.* from inventory inv join items i on i.key=inv.item_key "
                          "where inv.id=? and inv.user_id=? and inv.status='own'", (iid, uid))


PER_PAGE = 8


def paged(rows, page):
    pages = max(1, (len(rows) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, pages - 1))
    return rows[page * PER_PAGE:(page + 1) * PER_PAGE], page, pages


def nav_row(prefix, page, pages):
    return [B("dyn", f"{prefix}:{max(0, page - 1)}", label="◀️"), B("dyn", f"{prefix}:{page}", label=f"{page + 1}/{pages}"),
            B("dyn", f"{prefix}:{min(pages - 1, page + 1)}", label="▶️")]


async def sec_upgrade(ev, page=0):
    rows = await inventory_of(uid_of(ev))
    chunk, page, pages = paged(rows, page)
    kb = [[B("dyn", f"ug:a:{r['iid']}", label=f"{r['emoji']} {r['name']} · {fmt(r['value'])} ⭐")] for r in chunk]
    if pages > 1:
        kb.append(nav_row("upg", page, pages))
    kb.append([B("back", "home")])
    text = render("upgrade") + (f"\n\n<i>Предметов в инвентаре: {len(rows)}</i>" if rows else "\n\n" + bold("Инвентарь пуст — выигрывай предметы в кейсах."))
    await show(ev, "upgrade", text, KB(kb))


@usr.callback_query(F.data.startswith("upg:"))
async def cb_upg_page(c: CallbackQuery):
    await c.answer()
    await sec_upgrade(c, int(c.data[4:]))


@usr.callback_query(F.data == "upgrade")
async def cb_upgrade(c: CallbackQuery):
    await c.answer()
    await sec_upgrade(c)


@usr.callback_query(F.data.startswith("ug:a:"))
async def ug_pick(c: CallbackQuery):
    await c.answer()
    inv = await inv_row(c.from_user.id, int(c.data[5:]))
    if not inv:
        return await sec_upgrade(c)
    targets = await fetchall("select * from items where active=1 and value>? order by value", (inv["value"],))
    kb = [[B("dyn", f"ug:t:{inv['iid']}:{t['key']}:0",
             label=f"{t['emoji']} {t['name']} · {fmt(t['value'])} ⭐ — {ug_chance(inv['value'], t['value'], 0):.0f}%")] for t in targets]
    kb.append([B("back", "upgrade")])
    text = render("upgrade_target", src=f"{inv['emoji']} {esc(inv['name'])}") if targets else bold("Это самый дорогой предмет — улучшать некуда.")
    await show(c, "upgrade_target", text, KB(kb))


@usr.callback_query(F.data.startswith("ug:t:"))
async def ug_confirm(c: CallbackQuery):
    _, _, iid, key, add = c.data.split(":")
    uid, add = c.from_user.id, int(add)
    inv, t = await inv_row(uid, int(iid)), await fetchone("select * from items where key=? and active=1", (key,))
    if not inv or not t or t["value"] <= inv["value"]:
        return await c.answer("Предмет недоступен", show_alert=True)
    await c.answer()
    bal = await balance_of(uid)
    top = min(bal, t["value"] - inv["value"])
    opts = [a for a in (0, 100, 500, 1000, 2500) if a <= top]
    add = min(add, top)
    kb = [[B("dyn", f"ug:t:{iid}:{key}:{a}", label=("✅ " if a == add else "") + f"+{fmt(a)} ⭐") for a in opts],
          [B("check", f"ug:go:{iid}:{key}:{add}", label="🚀 Улучшить")], [B("back", f"ug:a:{iid}")]]
    text = render("upgrade_confirm", src=f"{inv['emoji']} {esc(inv['name'])}", dst=f"{t['emoji']} {esc(t['name'])}",
                  chance=f"{ug_chance(inv['value'], t['value'], add):.1f}", add=fmt(add), balance=fmt(bal))
    await show(c, "upgrade_confirm", text, KB(kb))


@usr.callback_query(F.data.startswith("ug:go:"))
async def ug_go(c: CallbackQuery):
    _, _, iid, key, add = c.data.split(":")
    uid = c.from_user.id
    if uid in BUSY:
        return await c.answer("Подожди секунду…")
    BUSY.add(uid)
    try:
        inv, t = await inv_row(uid, int(iid)), await fetchone("select * from items where key=?", (key,))
        r = await do_upgrade(c.bot, uid, int(iid), key, int(add), notify=False)
        if not r["ok"]:
            return await c.answer(r["err"], show_alert=True)
        await c.answer()
        for fr in ("🌀 Крутим колесо…\n▰▱▱▱▱", "🌀 Крутим колесо…\n▰▰▱▱▱", "🌀 Крутим колесо…\n▰▰▰▱▱", "🌀 Почти…\n▰▰▰▰▱", "🎯 Результат!\n▰▰▰▰▰"):
            await safe_edit(c.message, bold(fr))
            await asyncio.sleep(0.8)
        src, dst, ch = f"{inv['emoji']} {esc(inv['name'])}", f"{t['emoji']} {esc(t['name'])}", f"{r['chance']:.1f}"
        if r["win"]:
            kb = KB([[B("dyn", f"iw:{r['new_id']}", label="🎁 Вывести"), B("dyn", "upgrade", label="🚀 Ещё апгрейд")], [B("back", "home")]])
            await show(c, "upgrade_win", render("upgrade_win", src=src, dst=dst, chance=ch), kb)
        else:
            await show(c, "upgrade_lose", render("upgrade_lose", src=src, chance=ch), KB([[B("dyn", "upgrade", label="🚀 Ещё раз")], [B("back", "home")]]))
    finally:
        BUSY.discard(uid)


# ── Mini App: HTTP API ──
def verify_init(init_data):
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        h = pairs.pop("hash")
        dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


@web.middleware
async def auth_mw(request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    user = verify_init(request.headers.get("X-Init-Data", ""))
    if not user:
        return web.json_response({"ok": False, "err": "auth"}, status=401)
    uid = user["id"]
    u = await fetchone("select verified from users where id=?", (uid,))
    if not u or not u["verified"]:
        return web.json_response({"ok": False, "err": "start"})
    if uid in BANNED:
        return web.json_response({"ok": False, "err": "Доступ ограничен"})
    if KV.get("paused") == "1" and not is_staff_user(SimpleNamespace(id=uid, username=user.get("username"))):
        return web.json_response({"ok": False, "err": "Бот на паузе"})
    request["uid"], request["tg"] = uid, user
    try:
        return await handler(request)
    except Exception:
        logging.exception("api")
        return web.json_response({"ok": False, "err": "Ошибка сервера"})


async def body(request):
    try:
        return await request.json()
    except Exception:
        return {}


async def api_me(request):
    uid = request["uid"]
    u = await fetchone("select * from users where id=?", (uid,))
    frozen = await is_frozen(uid)
    inv = [{**item_json(r), "id": r["iid"]} for r in await inventory_of(uid)]
    wd = (await fetchone("select coalesce(sum(amount),0) s from withdrawals where user_id=? and status='paid'", (uid,)))["s"]
    return web.json_response({"ok": True, "id": uid, "bot": BOT_USERNAME, "balance": u["balance"] / 100, "frozen": frozen,
                              "refs": await refs_count(uid), "need": need_refs(), "earned": u["ref_earned"] / 100, "wd": wd / 100,
                              "inv": inv, "daily": int(time.time()) - (u["daily_ts"] or 0) >= 20 * 3600, "streak": u["streak"] or 0,
                              "min_wd": SN("min_withdraw") / 100, "methods": {k: [v[0], v[1], v[2]] for k, v in METHODS.items()}})


async def api_cases(request):
    out = []
    for cs in await fetchall("select * from cases where active=1 order by price"):
        _, its = await case_full(cs["id"])
        tot = sum(i["weight"] for i in its) or 1
        out.append({"id": cs["id"], "title": plain(cs["title"]), "price": cs["price"] / 100, "prizes": [prize_json(cs, i, tot) for i in its]})
    items = [item_json(r) for r in await fetchall("select * from items where active=1 order by value")]
    return web.json_response({"ok": True, "cases": out, "items": items})


async def api_case_open(request):
    d = await body(request)
    r = await roll_case(BOT, request["uid"], int(d.get("id", 0)))
    if not r["ok"]:
        return web.json_response(r)
    await notify_case(BOT, request["uid"], r)
    return web.json_response({"ok": True, "prize_id": r["ci"]["id"]})


async def api_upgrade(request):
    d = await body(request)
    return web.json_response(await do_upgrade(BOT, request["uid"], int(d.get("inv_id", 0)), str(d.get("target", "")), int(float(d.get("add", 0)) * 100)))


async def api_inv_withdraw(request):
    d = await body(request)
    return web.json_response(await withdraw_item(BOT, request["uid"], int(d.get("inv_id", 0))))


async def api_withdraw_start(request):
    uid = request["uid"]
    if await balance_of(uid) < SN("min_withdraw"):
        return web.json_response({"ok": False, "err": f"Минимум для вывода — {S('min_withdraw')} ⭐"})
    have = await refs_count(uid)
    if await lacks_friends(uid):
        await run("update users set frozen=1 where id=?", (uid,))
        await log("Баланс заморожен", uid, f"нужно друзей: {need_refs()}")
        return web.json_response({"ok": True, "frozen": True, "have": have, "need": need_refs()})
    await run("update users set frozen=0 where id=?", (uid,))
    return web.json_response({"ok": True, "frozen": False})


async def api_withdraw(request):
    d, uid = await body(request), request["uid"]
    method = d.get("method")
    if method not in METHODS:
        return web.json_response({"ok": False, "err": "Выберите способ"})
    try:
        amt = parse(d.get("amount"))
    except Exception:
        return web.json_response({"ok": False, "err": "Неверная сумма"})
    details = esc(str(d.get("details", ""))[:120]) if METHODS[method][1] else ""
    if method == "nft" and amt < SN("nft_min"):
        return web.json_response({"ok": False, "err": f"NFT выводится от {S('nft_min')} ⭐"})
    if amt < SN("min_withdraw") or await lacks_friends(uid):
        return web.json_response({"ok": False, "err": "Сумма меньше минимума или нет нужных друзей"})
    if METHODS[method][1] and len(details) < 6:
        return web.json_response({"ok": False, "err": "Укажите реквизиты"})
    r = await create_withdrawal(BOT, request["tg"] and await user_obj(uid), amt, method, details)
    if r["ok"]:
        try:
            await BOT.send_message(uid, r["text"])
        except Exception:
            pass
    return web.json_response({"ok": r["ok"], "err": r.get("err", "")})


def task_json(t):
    url = t["url"] or (parse_chat(t["chat"])[1] if t["chat"] else None)
    return {"id": t["id"], "title": plain(t["title"]), "descr": plain(t["descr"] or ""), "reward": t["reward"] / 100, "kind": t["kind"], "url": url}


async def api_task_next(request):
    t = await pick_task(BOT, request["uid"])
    return web.json_response({"ok": True, "task": task_json(t) if t else None})


async def api_task_skip(request):
    d = await body(request)
    await run("insert or ignore into task_skip(user_id,task_id) values(?,?)", (request["uid"], int(d.get("id", 0))))
    return web.json_response({"ok": True})


async def api_task_check(request):
    d, uid = await body(request), request["uid"]
    t = await fetchone("select * from tasks where id=? and active=1", (int(d.get("id", 0)),))
    if not t:
        return web.json_response({"ok": False, "err": "Задание недоступно"})
    if await fetchone("select 1 from task_done where user_id=? and task_id=?", (uid, t["id"])):
        return web.json_response({"ok": False, "err": "Уже выполнено"})
    if t["kind"] == "manual":
        return web.json_response({"ok": False, "manual": True, "err": "Скриншот отправляется в чате с ботом"})
    if t["ad_id"]:
        seen = await fetchone("select member from ad_seen where task_id=? and user_id=?", (t["id"], uid))
        if seen and seen["member"]:
            return web.json_response({"ok": False, "err": "Вы уже были подписаны на этот канал"})
    if t["kind"] == "sub" and not await is_member(BOT, parse_chat(t["chat"])[0], uid):
        return web.json_response({"ok": False, "err": "Вы ещё не подписались"})
    if not await complete_task(BOT, uid, t):
        return web.json_response({"ok": False, "err": "Уже выполнено"})
    return web.json_response({"ok": True, "reward": t["reward"] / 100})


async def api_daily(request):
    uid, now = request["uid"], int(time.time())
    u = await fetchone("select daily_ts, streak from users where id=?", (uid,))
    old, streak = u["daily_ts"] or 0, u["streak"] or 0
    if now - old < 20 * 3600:
        return web.json_response({"ok": False, "err": "Бонус уже получен, загляни позже"})
    streak = streak + 1 if now - old < 48 * 3600 else 1
    cur = await run("update users set daily_ts=?, streak=? where id=? and coalesce(daily_ts,0)=?", (now, streak, uid, old))
    if not cur.rowcount:
        return web.json_response({"ok": False, "err": "Попробуйте ещё раз"})
    amt = min(SN("daily_base") + SN("daily_step") * (streak - 1), SN("daily_max"))
    await credit(BOT, uid, amt, src="daily")
    return web.json_response({"ok": True, "amount": amt / 100, "streak": streak})


async def api_promo(request):
    d = await body(request)
    text = await activate_promo(BOT, await user_obj(request["uid"]), str(d.get("code", "")))
    return web.json_response({"ok": "✅" in text, "err": plain(text), "msg": plain(text)})


async def api_top(request):
    start, prizes = await top_start(), top_prizes()
    rows = await top_rows(start)
    return web.json_response({"ok": True, "left": max(0, start + 7 * 86400 - int(time.time())),
                              "rows": [{"name": ("@" + r["un"]) if r["un"] else "ID …" + str(r["r"])[-4:], "n": r["n"],
                                        "prize": prizes[i] / 100 if i < len(prizes) else 0} for i, r in enumerate(rows)]})


async def emoji_file(eid):
    os.makedirs(EMOJI_DIR, exist_ok=True)
    for ext in ("webm", "tgs", "webp"):
        p = os.path.join(EMOJI_DIR, f"{eid}.{ext}")
        if os.path.exists(p):
            EMOJI_FMT[eid] = ext
            return p, ext
    st = (await BOT.get_custom_emoji_stickers([eid]))[0]
    ext = "webm" if st.is_video else "tgs" if st.is_animated else "webp"
    p = os.path.join(EMOJI_DIR, f"{eid}.{ext}")
    await BOT.download(st.file_id, destination=p)
    EMOJI_FMT[eid] = ext
    return p, ext


async def emoji_handler(request):
    eid = request.match_info["eid"]
    if not eid.isdigit():
        return web.Response(status=404)
    try:
        p, ext = await emoji_file(eid)
    except Exception:
        return web.Response(status=404)
    ct = {"webm": "video/webm", "tgs": "application/x-tgsticker", "webp": "image/webp"}[ext]
    return web.FileResponse(p, headers={"Content-Type": ct, "Cache-Control": "public, max-age=86400"})


async def index_handler(request):
    return web.FileResponse(os.path.join(PUBLIC_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


def make_web_app():
    app = web.Application(middlewares=[auth_mw])
    for path, fn in (("me", api_me), ("cases", api_cases), ("case/open", api_case_open), ("upgrade", api_upgrade),
                     ("inv/withdraw", api_inv_withdraw), ("withdraw/start", api_withdraw_start), ("withdraw", api_withdraw),
                     ("task/next", api_task_next), ("task/check", api_task_check), ("task/skip", api_task_skip),
                     ("daily", api_daily), ("promo", api_promo), ("top", api_top)):
        app.router.add_post("/api/" + path, fn)
    app.router.add_get("/emoji/{eid}", emoji_handler)
    app.router.add_get("/", index_handler)
    if os.path.isdir(PUBLIC_DIR):
        app.router.add_static("/", PUBLIC_DIR, show_index=False)
    return app


async def seed_items():
    if (await fetchone("select count(*) n from items"))["n"]:
        return
    for k, e, n, v, rar, eid in (("bear", "🧸", "Мишка", 1500, "rb", "5397915559037785261"), ("rose", "🌹", "Роза", 2500, "rb", ""),
                                 ("cake", "🎂", "Торт", 10000, "rp", "5370999492914976897"),
                                 ("rnd", "🎲", "Рандом NFT", 70000, "rg", "5240152528263359768"),
                                 ("nftblack", "🖤", "NFT на чёрном фоне", 300000, "rk", "5348510425677856085")):
        await run("insert into items(key,emoji,name,value,rarity,eid) values(?,?,?,?,?,?)", (k, e, n, v, rar, eid))


# ═════════════════════════ Награда за активность в чате ═════════════════════════
CHATBUF: list = []   # (id, username, имя) авторов последних сообщений


def tge(eid, fb):
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'


@usr.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(m: Message):
    """Каждые N сообщений в чате — награда случайному активному участнику (тому, кто прошёл вход в боте)."""
    if not m.from_user or m.from_user.is_bot:
        return
    if (m.chat.username or "").lower() != S("reward_chat").lstrip("@").lower():
        return
    CHATBUF.append((m.from_user.id, m.from_user.username, m.from_user.first_name or ""))
    if len(CHATBUF) < int(float(S("chat_reward_every"))):
        return
    pool = list(CHATBUF)
    CHATBUF.clear()
    ok = set()
    for uid in {p[0] for p in pool}:
        u = await fetchone("select verified, banned from users where id=?", (uid,))
        if u and u["verified"] and not u["banned"]:
            ok.add(uid)
    pool = [p for p in pool if p[0] in ok]
    if not pool:
        return
    uid, uname, fname = RNG.choice(pool)
    amt = SN("chat_reward_amount")
    await credit(m.bot, uid, amt, src="chat")
    nick = f"@{uname}" if uname else f'<a href="tg://user?id={uid}">{esc(fname) or uid}</a>'
    tail = "\n\n@GiftovayaBot // @Giftavaya"
    text = f"{tge('5240152528263359768', '🎉')} Поздравляю, {nick}! Ты забрал +{fmt(amt)} {tge('5240433732657131990', '⭐')} на Баланс в Боте.{tail}"
    await log("Награда в чате", uid, f"+{fmt(amt)} ⭐")
    try:
        await m.answer(text)
    except Exception:   # премиум-эмодзи доступны не всем ботам — отправляем с обычными
        await m.answer(f"🎉 Поздравляю, {nick}! Ты забрал +{fmt(amt)} ⭐ на Баланс в Боте.{tail}")


async def send_after_task(bot, uid):
    """Автореклама: шаблонное сообщение после выполнения задания (текст, медиа и кнопка настраиваются в админке)."""
    if S("after_task_on") != "1":
        return
    n = int(float(S("after_task_every")))
    done = (await fetchone("select tasks_done from users where id=?", (uid,)))["tasks_done"]
    if n > 1 and done % n:
        return
    kb = None
    if S("after_task_btn_text") not in ("", "-") and S("after_task_btn_url"):
        kb = KB([[B("dyn", url=S("after_task_btn_url"), label=S("after_task_btn_text"))]])
    try:
        await send_screen(bot, uid, "after_task", render("after_task"), kb)
    except Exception:
        pass


async def match_item(title):
    t = plain(title).lower()
    for it in await fetchall("select * from items where active=1"):
        if it["name"].lower() in t:
            return it
    return None


def demo_roll(cs, items, best=False):
    """Демо-открытие: бесплатно, ничего не начисляется. best=True — показывается лучший приз (для съёмок)."""
    ci = max(items, key=lambda i: i["value"] if i["kind"] != "nothing" else -1) if best else RNG.choices(items, weights=[i["weight"] for i in items])[0]
    return {"ok": True, "cs": cs, "ci": dict(ci), "iid": None}


@usr.callback_query(F.data == "terms:ok")
async def cb_terms(c: CallbackQuery):
    uid = c.from_user.id
    await run("update users set agreed=1 where id=?", (uid,))
    await c.answer("✅ Принято")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if await check_main_sub(c.bot, uid, fresh=True):
        await after_gate(c.bot, c.message.chat.id, uid)
    else:
        await send_gate(c.bot, c.message.chat.id, uid)


@adm.callback_query(F.data.startswith("a:dm:"))
async def a_dm(c: CallbackQuery):
    uid = int(c.data[5:])
    on = KV.get(f"demo:{uid}") == "1"
    await set_kv(f"demo:{uid}", "0" if on else "1")
    await log("Демо-режим", uid, "выключен" if on else "включён", important=True)
    await c.answer("Готово")
    text, kb = await user_card(uid, True)
    await edit(c, text, kb)


@adm.callback_query(F.data.startswith("a:gv:"))
async def a_gv(c: CallbackQuery):
    await c.answer()
    uid = int(c.data[5:])
    rows = [[(f"{r['emoji']} {r['name']}", f"a:gi:{uid}:{r['key']}")] for r in await fetchall("select * from items where active=1 order by value")]
    await edit(c, f"🎒 Выдать предмет пользователю <code>{uid}</code>:", K(rows + [[("⬅️ Назад", f"a:gb:{uid}")]]))


@adm.callback_query(F.data.startswith("a:gb:"))
async def a_gb(c: CallbackQuery):
    await c.answer()
    text, kb = await user_card(int(c.data[5:]), True)
    await edit(c, text, kb)


@adm.callback_query(F.data.startswith("a:gi:"))
async def a_gi(c: CallbackQuery):
    _, _, uid, key = c.data.split(":")
    uid = int(uid)
    it = await fetchone("select * from items where key=?", (key,))
    if not it:
        return await c.answer("Нет такого предмета", show_alert=True)
    iid = await give_item(uid, key)
    await log("Выдан предмет админом", uid, esc(it["name"]), important=True)
    await notify_item(c.bot, uid, iid, it["name"])
    await c.answer(f"Выдано: {it['name']}", show_alert=True)


# ═════════════════════════ Каталог подарков, исключения из заморозки, лента выплат ═════════════════════════
GIFTS = {"heart": ("❤️", "Сердце"), "bear": ("🧸", "Мишка"), "rose": ("🌹", "Роза"), "cake": ("🎂", "Торт"), "rocket": ("🚀", "Ракета"),
         "champagne": ("🍾", "Шампанское"), "trophy": ("🏆", "Кубок"), "ring": ("💍", "Кольцо")}


def gift_prices():
    out = {}
    for pair in S("gift_prices").split(","):
        try:
            k, p = pair.split(":")
            if k.strip() in GIFTS:
                out[k.strip()] = float(p)
        except Exception:
            pass
    return out


async def lacks_friends(uid):
    """True, если для вывода не хватает приглашённых друзей (с учётом исключений и общего выключателя)."""
    u = await fetchone("select nofreeze from users where id=?", (uid,))
    if (u and u["nofreeze"]) or S("freeze_on") != "1":
        return False
    return await refs_count(uid) < need_refs()


@usr.callback_query(F.data.startswith("wd:g:"))
async def cb_wd_gift(c: CallbackQuery):
    uid, key = c.from_user.id, c.data[5:]
    price = gift_prices().get(key)
    if price is None:
        return await c.answer("Подарок недоступен", show_alert=True)
    amt = int(round(price * 100))
    if await lacks_friends(uid):
        await run("update users set frozen=1 where id=?", (uid,))
        await c.answer("🧊 Баланс заморожен")
        return await frozen_screen(c)
    if amt > await balance_of(uid):
        return await c.answer(f"Нужно {fmt(amt)} ⭐, у вас {fmt(await balance_of(uid))} ⭐", show_alert=True)
    emoji, name = GIFTS[key]
    r = await create_withdrawal(c.bot, c.from_user, amt, "stars", f"{emoji} {name}")
    if not r["ok"]:
        return await c.answer(r["err"], show_alert=True)
    await c.answer()
    await show(c, "wd_sent", r["text"], KB([[B("back", "home")]]))


@adm.callback_query(F.data.startswith("a:nf:"))
async def a_nf(c: CallbackQuery):
    uid = int(c.data[5:])
    u = await fetchone("select nofreeze from users where id=?", (uid,))
    new = 0 if u["nofreeze"] else 1
    await run("update users set nofreeze=?, frozen=0 where id=?", (new, uid))
    await log("Вывод без заморозки", uid, "включён" if new else "выключен", important=True)
    await c.answer("Готово")
    text, kb = await user_card(uid, True)
    await edit(c, text, kb)


def mask_nick(name):
    name = str(name)
    return name[0] + "***" + (name[-3:] if len(name) >= 7 else "")


async def post_payout(bot, w):
    """Выплата → в чат (и закрепить). Формат: «Пользователь: a***bcd Вывел … / Отправлено в: … / @GiftovayaBot», жирным."""
    if S("feed_on") != "1":
        return
    u = await fetchone("select username from users where id=?", (w["user_id"],))
    nick = mask_nick((u["username"] if u and u["username"] else w["user_id"]))
    total = w["amount"] + w["amount"] * (w["bonus_pct"] or 0) // 100
    if w["note"]:
        what = plain(w["note"])
    elif w["method"] == "stars":
        what = plain(w["details"]) if w["details"] else f"{fmt(total)} звезд"
    elif w["method"] == "ton":
        what = f"{fmt(total * float(S('rate_gram')))} gram"
    elif w["method"] == "rub":
        what = f"{fmt(total * float(S('rate_rub')))} рублей"
    else:
        what = "NFT"
    when = time.strftime("%H:%M", time.gmtime(time.time() + 3 * 3600))
    text = f"<b>Пользователь: {esc(nick)} Вывел {esc(what)}\nОтправлено в: {when}\n\n@GiftovayaBot</b>"
    chat = S("reward_chat")
    try:
        msg = await bot.send_message(chat, text)
        await bot.pin_chat_message(chat, msg.message_id, disable_notification=True)
        ids = json.loads(KV.get("feed_pinned_ids") or "[]") + [msg.message_id]
        while len(ids) > int(float(S("feed_pins"))):
            await bot.unpin_chat_message(chat, ids.pop(0))
        await set_kv("feed_pinned_ids", json.dumps(ids))
    except Exception:
        logging.warning("Не удалось опубликовать выплату в чат %s (бот должен быть админом с правом закреплять)", chat)


async def migrate_gift_items():
    """Старые призы-«подарки» (мишка, роза…) превращаем в предметы инвентаря, а не в заявку на вывод."""
    cat = await fetchall("select key,name,value from items")
    for r in await fetchall("select id,title from case_items where kind='gift'"):
        t = plain(r["title"]).lower()
        for it in cat:
            if it["name"].lower() in t:
                await run("update case_items set kind='item', item_key=?, value=? where id=?", (it["key"], it["value"], r["id"]))
                break


async def prefetch_emoji():
    for r in await fetchall("select eid from items where eid!=''"):
        try:
            await emoji_file(r["eid"])
        except Exception:
            logging.warning("не удалось скачать эмодзи %s", r["eid"])


GO.update({"inv": sec_inventory, "upgrade": sec_upgrade})


GO.update({"daily": sec_daily, "top": sec_top})


async def gw_loop(bot):
    while True:
        try:
            for g in await fetchall("select id from giveaways where status='active' and end_ts<=?", (int(time.time()),)):
                await finish_gw(bot, g["id"])
        except Exception:
            logging.exception("gw_loop")
        await asyncio.sleep(30)


async def watch_loop(bot):
    """Штрафы за отписку: от канала по заданиям (с удержанием) и от главного канала."""
    while True:
        try:
            now = int(time.time())
            rows = await fetchall(
                "select td.user_id, td.task_id, td.done_ts, t.chat, t.hold_h, t.penalty, t.title from task_done td "
                "join tasks t on t.id=td.task_id where td.status='holding' and t.kind='sub' limit 200")
            for r in rows:
                member = await member_status(bot, parse_chat(r["chat"])[0], r["user_id"])
                if member is False:
                    await run("update task_done set status='penalized' where user_id=? and task_id=?", (r["user_id"], r["task_id"]))
                    if r["penalty"] > 0:
                        await debit(r["user_id"], r["penalty"], "penalty")
                    await log("Отписка до конца срока", r["user_id"], f"задание #{r['task_id']}: штраф {fmt(r['penalty'])} ⭐")
                    try:
                        await bot.send_message(r["user_id"], bold(f"⚠️ Вы отписались от канала по заданию «{esc(plain(r['title']))}» раньше срока.\n"
                                                                  f"Штраф: −{fmt(r['penalty'])} ⭐"))
                    except Exception:
                        pass
                elif now >= r["done_ts"] + r["hold_h"] * 3600:
                    await run("update task_done set status='ok' where user_id=? and task_id=?", (r["user_id"], r["task_id"]))
            for o in await fetchall("select * from ad_orders where status='active' and expires_ts<=?", (now,)):
                await finish_order(bot, o, "expired")
            await top_tick(bot)
            if S("sub_required") == "1":
                for u in await fetchall("select id from users where verified=1 and sub_ok=1 order by last_sub_check limit 40"):
                    await run("update users set last_sub_check=? where id=?", (now, u["id"]))
                    if u["id"] in staff_ids():
                        continue
                    if await member_status(bot, main_channel(), u["id"]) is False:
                        SUBCACHE.pop(u["id"], None)
                        await apply_unsub_penalty(bot, u["id"])
        except Exception:
            logging.exception("watch_loop")
        await asyncio.sleep(60)


async def main():
    global DB, BOT, BOT_USERNAME, FRESH_DB
    logging.basicConfig(level=logging.INFO)
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    try:   # второй экземпляр бота с той же базой на этом сервере не запустится
        import fcntl
        global LOCK
        LOCK = open(DB_PATH + ".lock", "w")
        fcntl.flock(LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Бот уже запущен другим процессом с этой базой. Остановите старый проект и запустите заново.")
    except ImportError:
        pass
    fresh = not os.path.exists(DB_PATH)
    if fresh:   # перенос базы от прошлых версий (bot.db в рабочей папке или рядом со скриптом)
        for legacy in (os.path.join(os.getcwd(), "bot.db"), os.path.join(BASE_DIR, "bot.db")):
            if os.path.exists(legacy) and os.path.abspath(legacy) != os.path.abspath(DB_PATH):
                shutil.copy2(legacy, DB_PATH)
                fresh = False
                break
    DB = await aiosqlite.connect(DB_PATH)
    DB.row_factory = aiosqlite.Row
    await migrate()
    await load_state()
    await seed_items()
    await migrate_gift_items()
    await seed_cases()
    FRESH_DB = fresh
    logging.info("База данных: %s (новая: %s)", DB_PATH, fresh)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    BOT = bot
    BOT_USERNAME = (await bot.me()).username
    runner = web.AppRunner(make_web_app())   # Mini App + API на том же порту (BotHost задаёт PORT)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "3000"))).start()
    asyncio.create_task(prefetch_emoji())
    if fresh:
        for a in ADMINS:
            try:
                await bot.send_message(a, "⚠️ <b>База данных создана заново.</b>\nЕсли раньше были данные — отправьте сюда файл бэкапа (.db) и подтвердите восстановление.")
            except Exception:
                pass
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(GateMW())
    dp.callback_query.outer_middleware(GateMW())
    dp.include_router(mod)
    dp.include_router(adm)
    dp.include_router(usr)
    asyncio.create_task(gw_loop(bot))
    asyncio.create_task(watch_loop(bot))
    asyncio.create_task(backup_loop(bot))
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
