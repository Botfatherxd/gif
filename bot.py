import asyncio
import logging
import os
import random
import re
import secrets
import time

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, Message)

try:  # локально можно использовать .env, на bothost он не нужен
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Токен берётся ТОЛЬКО из переменной окружения (на bothost.ru: панель → переменные → BOT_TOKEN)
TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or "").strip()
if not TOKEN:
    raise SystemExit("Не задана переменная окружения BOT_TOKEN (добавьте её в панели bothost.ru)")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "aqrip").lstrip("@").lower()
ADMINS: set = set()  # id админа подхватывается автоматически, когда @aqrip пишет боту
RNG = random.SystemRandom()
DB: aiosqlite.Connection = None
KV: dict = {}

_orig_answer = CallbackQuery.answer


async def _safe_answer(self, *a, **kw):
    try:
        return await _orig_answer(self, *a, **kw)
    except TelegramBadRequest:
        return None


CallbackQuery.answer = _safe_answer

# ───────────────────────── Тексты экранов (редактируются в админке) ─────────────────────────
SCREENS = {
    "menu": ("Главное меню",
             "🎁 <b>Бесплатные Telegram подарки</b>\n\nВыполняй задания, приглашай друзей, "
             "играй и зарабатывай ⭐ звёзды!"),
    "tasks": ("Задания", "📋 <b>Задания</b>\n\nВыполняй и получай звёзды ⭐\nВыбери задание:"),
    "profile": ("Профиль",
                "👤 <b>Профиль</b>\n\n🆔 ID: <code>{id}</code>\n💰 Баланс: <b>{balance} ⭐</b>\n"
                "✅ Выполнено заданий: {done}\n👥 Друзей приглашено: {refs}\n"
                "🎁 Доход с рефералов: {ref_earned} ⭐\n\n"
                "🔗 Твоя ссылка (получай {percent}% от заработка друзей):\n<code>{link}</code>"),
    "withdraw": ("Выводы",
                 "💸 <b>Вывод звёзд</b>\n\nВаш баланс: <b>{balance} ⭐</b>\n"
                 "Минимальная сумма: {min} ⭐"),
    "support": ("Поддержка", "🆘 <b>Поддержка</b>\n\nВозник вопрос? Напишите нам."),
    "game": ("Игра: Приключение",
             "🎲 <b>Лудо-приключение</b>\n\nПройди 4 этапа: сражайся, обходи врагов или ищи снаряжение. "
             "У тебя 2 ❤️, каждое решение — риск. Забрать выигрыш можно в любой момент!\n"
             "Базовый шанс атаки: {chance}%\n\n💰 Баланс: {balance} ⭐\nВыбери ставку:"),
    "cases": ("Кейсы", "📦 <b>Кейсы</b>\n\nОткрывай кейсы и забирай призы!\n💰 Баланс: {balance} ⭐"),
    "checks": ("Чеки", "🧾 <b>Чеки</b>\n\nСоздай чек, чтобы отправить звёзды другу, или активируй чужой.\n"
                       "Минимальная сумма чека: {min} ⭐\n💰 Баланс: {balance} ⭐"),
    "giveaways": ("Розыгрыши", "🎉 <b>Розыгрыши</b>\n\nВыбери розыгрыш, чтобы принять участие:"),
}

BUTTONS = {
    "tasks": "📋 Задания", "profile": "👤 Профиль", "withdraw": "💸 Выводы",
    "support": "🆘 Поддержка", "game": "🎲 Приключение", "giveaways": "🎉 Розыгрыши",
    "cases": "📦 Кейсы", "checks": "🧾 Чеки",
    "back": "⬅️ Назад", "adm": "⚙️", "dyn": "•",
}

SETTINGS = {
    "ref_percent": ("Реф. процент от друга, %", "25"),
    "min_withdraw": ("Минимум для вывода, ⭐", "15"),
    "game_chance": ("Базовый шанс атаки в приключении, %", "50"),
    "check_min": ("Мин. сумма чека пользователя, ⭐", "3"),
    "game_min": ("Мин. ставка, ⭐", "0.5"),
    "game_bets": ("Кнопки ставок (через запятую)", "0.5,1,2,5"),
    "welcome_bonus": ("Бонус за старт, ⭐", "0"),
    "reward_min": ("Мин. награда за задание, ⭐", "0.2"),
    "reward_max": ("Макс. награда за задание, ⭐", "3"),
    "support_url": ("Ссылка поддержки (https://t.me/...) «-» убрать", ""),
}


def S(k):
    return KV.get(k) or SETTINGS[k][1]


def T(key, **kw):
    t = KV.get(f"text:{key}") or SCREENS[key][1]
    for k, v in kw.items():
        t = t.replace("{" + k + "}", str(v))
    return t


def fmt(c):
    return f"{c / 100:.2f}".rstrip("0").rstrip(".")


def parse(s):
    return int(round(float(str(s).replace(",", ".").strip()) * 100))


def plain(s):
    return re.sub(r"<[^>]+>", "", s or "").strip()


# ───────────────────────── База данных ─────────────────────────
SCHEMA = """
create table if not exists users(id integer primary key, username text, balance integer default 0,
  ref_by integer, ref_earned integer default 0, tasks_done integer default 0, joined integer);
create table if not exists kv(k text primary key, v text);
create table if not exists tasks(id integer primary key autoincrement, title text, descr text,
  reward integer, kind text, chat text, url text, active integer default 1);
create table if not exists task_done(user_id integer, task_id integer, primary key(user_id, task_id));
create table if not exists giveaways(id integer primary key autoincrement, title text, prize integer,
  winners integer, end_ts integer, chats text, min_tasks integer default 0, min_refs integer default 0,
  status text default 'active');
create table if not exists gw_members(gw_id integer, user_id integer, primary key(gw_id, user_id));
create table if not exists withdrawals(id integer primary key autoincrement, user_id integer,
  amount integer, status text default 'pending', ts integer, note text);
create table if not exists cases(id integer primary key autoincrement, title text, price integer, active integer default 1);
create table if not exists case_items(id integer primary key autoincrement, case_id integer, title text,
  kind text, value integer default 0, weight real);
create table if not exists checks(code text primary key, creator integer default 0, kind text, amount integer,
  max_act integer, used integer default 0, password text, photo text, title text, active integer default 1);
create table if not exists check_use(code text, user_id integer, primary key(code, user_id));
create table if not exists adv(user_id integer primary key, bet integer, stage integer default 0,
  hp integer, mult integer default 0, bonus integer default 0);
"""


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


async def set_kv(k, v):
    KV[k] = v
    await run("insert into kv(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, v))


async def del_kv(k):
    KV.pop(k, None)
    await run("delete from kv where k=?", (k,))


# ───────────────────────── Кнопки ─────────────────────────
def B(name, cb=None, url=None, label=None):
    """Кнопка. По умолчанию синяя (style=primary). Название/эмодзи/цвет меняются в админке."""
    kw = {"text": label or KV.get(f"btn:{name}") or BUTTONS.get(name, name)}
    if cb:
        kw["callback_data"] = cb
    if url:
        kw["url"] = url
    st = KV.get(f"bstyle:{name}", "primary")
    if st in ("primary", "success", "danger"):
        kw["style"] = st
    em = KV.get(f"bemoji:{name}")
    if em:
        kw["icon_custom_emoji_id"] = em
    return InlineKeyboardButton(**kw)


def KB(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def K(rows):
    """Быстрая клавиатура из [(текст, callback | https-ссылка)]."""
    return KB([[B("adm", url=cb, label=t) if cb.startswith("http") else B("adm", cb, label=t)
                for t, cb in row] for row in rows])


def menu_kb():
    return KB([[B("tasks", "tasks")],
               [B("profile", "profile"), B("withdraw", "withdraw")],
               [B("game", "game"), B("cases", "cases")],
               [B("giveaways", "gw"), B("support", "support")]])


async def show(ev, key, text, kb):
    """Показывает экран с картинкой (если задана админом)."""
    photo = KV.get(f"photo:{key}")
    if isinstance(ev, CallbackQuery):
        msg = ev.message
        try:
            if not photo and not msg.photo:
                await msg.edit_text(text, reply_markup=kb)
                return
            if photo and msg.photo:
                await msg.edit_media(InputMediaPhoto(media=photo, caption=text,
                                                     parse_mode=ParseMode.HTML), reply_markup=kb)
                return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
        try:
            await msg.delete()
        except Exception:
            pass
    else:
        msg = ev
    if photo:
        await msg.answer_photo(photo, caption=text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


def msgof(ev):
    return ev.message if isinstance(ev, CallbackQuery) else ev


async def warn(ev, text):
    if isinstance(ev, CallbackQuery):
        await ev.answer(text, show_alert=True)
    else:
        await ev.answer(text)


# ───────────────────────── Логика ─────────────────────────
def parse_chat(s):
    s = s.strip()
    if "|" in s:
        a, b = s.split("|", 1)
        return a.strip(), b.strip()
    if s.startswith("@"):
        return s, "https://t.me/" + s[1:]
    return s, None


async def is_member(bot, chat, uid):
    try:
        cid = int(chat) if chat.lstrip("-").isdigit() else chat
        m = await bot.get_chat_member(cid, uid)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def credit(bot, uid, amount, task=False, commission=False):
    await run("update users set balance=balance+?, tasks_done=tasks_done+? where id=?",
              (amount, 1 if task else 0, uid))
    if not commission:
        return
    u = await fetchone("select ref_by from users where id=?", (uid,))
    if u and u["ref_by"]:
        com = int(amount * float(S("ref_percent")) / 100)
        if com > 0:
            await run("update users set balance=balance+?, ref_earned=ref_earned+? where id=?",
                      (com, com, u["ref_by"]))
            try:
                await bot.send_message(u["ref_by"], f"👥 Реферальный бонус: <b>+{fmt(com)} ⭐</b>")
            except Exception:
                pass


async def balance_of(uid):
    r = await fetchone("select balance from users where id=?", (uid,))
    return r["balance"] if r else 0


async def finish_gw(bot, gid):
    g = await fetchone("select * from giveaways where id=? and status='active'", (gid,))
    if not g:
        return 0
    await run("update giveaways set status='done' where id=?", (gid,))
    mem = [r["user_id"] for r in await fetchall("select user_id from gw_members where gw_id=?", (gid,))]
    winners = RNG.sample(mem, min(len(mem), g["winners"]))
    for w in winners:
        await credit(bot, w, g["prize"])
        try:
            await bot.send_message(w, f"🎉 Вы победили в розыгрыше «{g['title']}»: <b>+{fmt(g['prize'])} ⭐</b>")
        except Exception:
            pass
    for a in ADMINS:
        try:
            await bot.send_message(a, f"✅ Розыгрыш «{g['title']}» завершён. "
                                      f"Участников: {len(mem)}, победителей: {len(winners)}.")
        except Exception:
            pass
    return len(winners)


async def gw_loop(bot):
    while True:
        try:
            for g in await fetchall("select id from giveaways where status='active' and end_ts<=?",
                                    (int(time.time()),)):
                await finish_gw(bot, g["id"])
        except Exception:
            logging.exception("gw_loop")
        await asyncio.sleep(30)


class St(StatesGroup):
    text = State()
    photo = State()
    btn = State()
    task = State()
    taskedit = State()
    gw = State()
    setting = State()
    bc = State()
    wd = State()
    bet = State()
    case = State()
    chk = State()
    chkuser = State()
    chkpwd = State()
    chkact = State()


class IsAdmin(Filter):
    async def __call__(self, ev) -> bool:
        u = ev.from_user
        if u and u.username and u.username.lower() == ADMIN_USERNAME:
            if u.id not in ADMINS:
                ADMINS.add(u.id)
                await set_kv("admin_id", str(u.id))
            return True
        return False


usr = Router()
adm = Router()
adm.message.filter(IsAdmin())
adm.callback_query.filter(IsAdmin())

# ═════════════════════════ ПОЛЬЗОВАТЕЛЬ ═════════════════════════


@usr.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    if not await fetchone("select id from users where id=?", (uid,)):
        ref = None
        if command.args and command.args.startswith("ref_"):
            try:
                ref = int(command.args[4:])
            except ValueError:
                ref = None
            if ref == uid or not await fetchone("select id from users where id=?", (ref,)):
                ref = None
        await run("insert into users(id,username,ref_by,joined) values(?,?,?,?)",
                  (uid, m.from_user.username, ref, int(time.time())))
        bonus = parse(S("welcome_bonus"))
        if bonus:
            await credit(m.bot, uid, bonus)
        if ref:
            try:
                await m.bot.send_message(ref, "👥 По вашей ссылке зарегистрировался новый друг!")
            except Exception:
                pass
    else:
        await run("update users set username=? where id=?", (m.from_user.username, uid))
    await show(m, "menu", T("menu"), menu_kb())
    if command.args and command.args.startswith("chk_"):
        await show_check(m, command.args[4:])


@usr.callback_query(F.data == "home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await show(c, "menu", T("menu"), menu_kb())


# ── Задания ──
@usr.callback_query(F.data == "tasks")
async def cb_tasks(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from tasks where active=1 and id not in "
                          "(select task_id from task_done where user_id=?)", (c.from_user.id,))
    kb = [[B("dyn", f"task:{t['id']}", label=f"{plain(t['title'])} • +{fmt(t['reward'])} ⭐")] for t in rows]
    kb.append([B("back", "home")])
    text = T("tasks") if rows else T("tasks") + "\n\n✅ Все задания выполнены, загляни позже!"
    await show(c, "tasks", text, KB(kb))


@usr.callback_query(F.data.startswith("task:"))
async def cb_task(c: CallbackQuery):
    await c.answer()
    t = await fetchone("select * from tasks where id=? and active=1", (int(c.data[5:]),))
    if not t:
        return await cb_tasks(c)
    text = f"📌 <b>{t['title']}</b>\n\n{t['descr'] or ''}\n\n🎁 Награда: <b>{fmt(t['reward'])} ⭐</b>"
    rows = []
    url = t["url"] or (parse_chat(t["chat"])[1] if t["chat"] else None)
    if url:
        rows.append([B("dyn", url=url, label="🔗 Перейти")])
    rows.append([B("dyn", f"chk:{t['id']}", label="✅ Проверить")])
    rows.append([B("back", "tasks")])
    await show(c, "task_view", text, KB(rows))


@usr.callback_query(F.data.startswith("chk:"))
async def cb_check(c: CallbackQuery):
    t = await fetchone("select * from tasks where id=? and active=1", (int(c.data[4:]),))
    if not t:
        return await c.answer("Задание недоступно", show_alert=True)
    if t["kind"] == "sub" and not await is_member(c.bot, parse_chat(t["chat"])[0], c.from_user.id):
        return await c.answer("❌ Вы ещё не подписались", show_alert=True)
    cur = await run("insert or ignore into task_done(user_id,task_id) values(?,?)", (c.from_user.id, t["id"]))
    if cur.rowcount == 0:
        return await c.answer("Уже выполнено", show_alert=True)
    await credit(c.bot, c.from_user.id, t["reward"], task=True, commission=True)
    await c.answer(f"✅ +{fmt(t['reward'])} ⭐ зачислено!", show_alert=True)
    await cb_tasks(c)


# ── Профиль ──
@usr.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery):
    await c.answer()
    uid = c.from_user.id
    u = await fetchone("select * from users where id=?", (uid,))
    refs = (await fetchone("select count(*) n from users where ref_by=?", (uid,)))["n"]
    me = await c.bot.me()
    link = f"https://t.me/{me.username}?start=ref_{uid}"
    text = T("profile", id=uid, balance=fmt(u["balance"]), done=u["tasks_done"], refs=refs,
             ref_earned=fmt(u["ref_earned"]), percent=S("ref_percent"), link=link)
    share = f"https://t.me/share/url?url={link}&text=Забирай бесплатные звёзды 🎁"
    await show(c, "profile", text, KB([[B("dyn", url=share, label="📤 Пригласить друзей")],
                                       [B("checks", "checks")], [B("back", "home")]]))


# ── Выводы ──
@usr.callback_query(F.data == "withdraw")
async def cb_withdraw(c: CallbackQuery):
    await c.answer()
    text = T("withdraw", balance=fmt(await balance_of(c.from_user.id)), min=fmt(parse(S("min_withdraw"))))
    await show(c, "withdraw", text, KB([[B("dyn", "wd:new", label="💸 Вывести")], [B("back", "home")]]))


@usr.callback_query(F.data == "wd:new")
async def cb_wd_new(c: CallbackQuery, state: FSMContext):
    bal, mn = await balance_of(c.from_user.id), parse(S("min_withdraw"))
    if bal < mn:
        return await c.answer(f"Минимум для вывода — {fmt(mn)} ⭐. У вас {fmt(bal)} ⭐", show_alert=True)
    await c.answer()
    await state.set_state(St.wd)
    await c.message.answer(f"Введите сумму вывода (от {fmt(mn)} до {fmt(bal)} ⭐):",
                           reply_markup=KB([[B("dyn", "home", label="❌ Отмена")]]))


@usr.message(St.wd)
async def msg_wd(m: Message, state: FSMContext):
    try:
        amt = parse(m.text)
    except Exception:
        return await m.answer("Введите число, например 15")
    mn = parse(S("min_withdraw"))
    if amt < mn:
        return await m.answer(f"Минимум {fmt(mn)} ⭐")
    cur = await run("update users set balance=balance-? where id=? and balance>=?", (amt, m.from_user.id, amt))
    if cur.rowcount == 0:
        return await m.answer("Недостаточно средств")
    await state.clear()
    cur = await run("insert into withdrawals(user_id,amount,ts) values(?,?,?)", (m.from_user.id, amt, int(time.time())))
    wid = cur.lastrowid
    name = f"@{m.from_user.username}" if m.from_user.username else m.from_user.full_name
    for a in ADMINS:
        try:
            await m.bot.send_message(
                a, f"💸 <b>Заявка #{wid}</b>\n<a href=\"tg://user?id={m.from_user.id}\">{name}</a> "
                   f"(<code>{m.from_user.id}</code>)\nСумма: <b>{fmt(amt)} ⭐</b>",
                reply_markup=K([[("✅ Выплачено", f"a:wd:ok:{wid}"), ("❌ Отклонить", f"a:wd:no:{wid}")]]))
        except Exception:
            pass
    await m.answer(f"✅ Заявка #{wid} на {fmt(amt)} ⭐ создана. Ожидайте выплату.", reply_markup=menu_kb())


# ── Поддержка ──
@usr.callback_query(F.data == "support")
async def cb_support(c: CallbackQuery):
    await c.answer()
    rows = []
    if S("support_url"):
        rows.append([B("dyn", url=S("support_url"), label="✉️ Написать в поддержку")])
    rows.append([B("back", "home")])
    await show(c, "support", T("support"), KB(rows))


# ── Игра: Лудо-приключение (интерактивное) ──
BUSY: set = set()
START_HP = 2
# (название, прирост множителя при победе в бою, поправка к шансу атаки %, описание)
STAGES = [
    ("🐺 Голодный волк", 50, 10, "Тропа ведёт в тёмный лес. Из кустов выпрыгивает голодный волк!"),
    ("🕷 Гигантский паук", 70, 0, "В пещере ты наткнулся на паутину и огромного паука."),
    ("🧌 Лесной тролль", 90, -5, "Мост перегородил тролль и требует пропуск."),
    ("🐉 Дракон", 150, -15, "Логово дракона! Он сторожит сундук с сокровищами."),
]
SNEAK_P, SNEAK_GAIN = 80, 30           # шанс и прирост при «обойти»
SEARCH_P, SEARCH_BONUS, MAX_BONUS = 70, 10, 30  # шанс «искать» и бонус к атаке


def atk_p(stage, bonus):
    return int(max(5, min(90, float(S("game_chance")) + STAGES[stage][2] + bonus)))


def adv_text(a, note=""):
    st = a["stage"]
    name, _, _, ev = STAGES[st]
    hearts = "❤️" * a["hp"] + "🖤" * (START_HP - a["hp"])
    prize = int(a["bet"] * a["mult"] / 100)
    return (f"🗺 <b>Приключение</b> • этап {st + 1}/{len(STAGES)}\n"
            f"{hearts}   🎯 Бонус к атаке: +{a['bonus']}%\n"
            f"💰 Ставка: {fmt(a['bet'])} ⭐ • 📈 x{a['mult'] / 100:.2f} → <b>{fmt(prize)} ⭐</b>\n\n"
            f"{note}{ev}\n\n<b>{name}</b> — что делаешь?")


def adv_kb(a):
    prize = int(a["bet"] * a["mult"] / 100)
    rows = [[B("dyn", "adv:atk", label=f"⚔️ Атаковать ({atk_p(a['stage'], a['bonus'])}%)"),
             B("dyn", "adv:sneak", label=f"🛡 Обойти ({SNEAK_P}%)")],
            [B("dyn", "adv:search", label=f"🔍 Искать снаряжение ({SEARCH_P}%)")]]
    if a["mult"] > 0:
        rows.append([B("dyn", "adv:cash", label=f"💰 Забрать {fmt(prize)} ⭐")])
    return KB(rows)


async def safe_edit(msg, text, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb)
    except Exception:
        pass


async def adv_end(c, bet, prize, note=""):
    bal = await balance_of(c.from_user.id)
    if prize > 0:
        text = (f"{note}🏆 <b>Ты забрал добычу: +{fmt(prize)} ⭐</b>\n(ставка была {fmt(bet)} ⭐)\n"
                f"💰 Баланс: {fmt(bal)} ⭐")
    else:
        text = f"{note}💀 <b>Приключение окончено.</b> Ставка {fmt(bet)} ⭐ потеряна.\n💰 Баланс: {fmt(bal)} ⭐"
    kb = KB([[B("dyn", f"bet:{bet}", label=f"🔁 Заново ({fmt(bet)} ⭐)")], [B("game", "game")], [B("back", "home")]])
    await show(c, "adv_end", text, kb)


@usr.callback_query(F.data == "game")
async def cb_game(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    a = await fetchone("select * from adv where user_id=?", (c.from_user.id,))
    if a:
        return await show(c, "adv", adv_text(a, "▶️ Ты продолжаешь путь!\n\n"), adv_kb(a))
    bal = await balance_of(c.from_user.id)
    text = T("game", chance=S("game_chance"), balance=fmt(bal), min=S("game_min"))
    bets = []
    for x in S("game_bets").split(","):
        try:
            bets.append(parse(x))
        except Exception:
            pass
    rows = [[B("dyn", f"bet:{b}", label=f"{fmt(b)} ⭐") for b in bets[i:i + 4]] for i in range(0, len(bets), 4)]
    rows.append([B("dyn", "bet:c", label="✍️ Своя ставка")])
    rows.append([B("back", "home")])
    await show(c, "game", text, KB(rows))


async def adv_start(ev, bet):
    uid = ev.from_user.id
    if await fetchone("select 1 from adv where user_id=?", (uid,)):
        a = await fetchone("select * from adv where user_id=?", (uid,))
        if isinstance(ev, CallbackQuery):
            await ev.answer()
        return await show(ev, "adv", adv_text(a, "▶️ Ты уже в пути!\n\n"), adv_kb(a))
    if bet < parse(S("game_min")):
        return await warn(ev, f"Минимальная ставка — {S('game_min')} ⭐")
    cur = await run("update users set balance=balance-? where id=? and balance>=?", (bet, uid, bet))
    if cur.rowcount == 0:
        return await warn(ev, "Недостаточно средств на балансе")
    await run("insert into adv(user_id,bet,stage,hp,mult,bonus) values(?,?,0,?,0,0)", (uid, bet, START_HP))
    if isinstance(ev, CallbackQuery):
        await ev.answer()
    a = await fetchone("select * from adv where user_id=?", (uid,))
    await show(ev, "adv", adv_text(a, "🧭 Ты отправляешься в приключение!\n\n"), adv_kb(a))


@usr.callback_query(F.data.startswith("bet:"))
async def cb_bet(c: CallbackQuery, state: FSMContext):
    v = c.data[4:]
    if v == "c":
        await c.answer()
        await state.set_state(St.bet)
        return await c.message.answer("Введите сумму ставки (⭐):",
                                      reply_markup=KB([[B("dyn", "game", label="❌ Отмена")]]))
    await adv_start(c, int(v))


@usr.message(St.bet)
async def msg_bet(m: Message, state: FSMContext):
    try:
        bet = parse(m.text)
    except Exception:
        return await m.answer("Введите число, например 1.5")
    await state.clear()
    await adv_start(m, bet)


@usr.callback_query(F.data.startswith("adv:"))
async def cb_adv(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if uid in BUSY:
        return await c.answer("Подожди секунду…")
    BUSY.add(uid)
    try:
        a = await fetchone("select * from adv where user_id=?", (uid,))
        if not a:
            await c.answer("Приключение уже закончено", show_alert=True)
            return await cb_game(c, state)
        act = c.data[4:]
        bet, stage, hp, mult, bonus = a["bet"], a["stage"], a["hp"], a["mult"], a["bonus"]
        if act == "cash":
            if mult <= 0:
                return await c.answer("Пока нечего забирать — сначала победи или обойди врага", show_alert=True)
            await c.answer()
            prize = int(bet * mult / 100)
            await run("delete from adv where user_id=?", (uid,))
            await credit(c.bot, uid, prize)
            return await adv_end(c, bet, prize)
        if act not in ("atk", "sneak", "search"):
            return await c.answer()
        await c.answer()
        await safe_edit(c.message, adv_text(a) + "\n\n🎲 <i>Бросаю кубик…</i>")
        await asyncio.sleep(1)
        gain = STAGES[stage][1]
        if act == "atk":
            ok = RNG.random() * 100 < atk_p(stage, bonus)
            if ok:
                mult += gain
                note = f"⚔️ Победа! Множитель +{gain / 100:.2f}\n\n"
            else:
                hp -= 1
                note = "💥 Враг ранил тебя! −1 ❤️\n\n"
        elif act == "sneak":
            ok = RNG.random() * 100 < SNEAK_P
            if ok:
                mult += SNEAK_GAIN
                note = f"🛡 Удалось пробраться! Множитель +{SNEAK_GAIN / 100:.2f}\n\n"
            else:
                hp -= 1
                note = "👣 Тебя заметили! −1 ❤️\n\n"
        else:
            ok = RNG.random() * 100 < SEARCH_P
            if ok:
                bonus = min(MAX_BONUS, bonus + SEARCH_BONUS)
                note = f"🔍 Нашёл снаряжение! Бонус к атаке +{SEARCH_BONUS}%\n\n"
            else:
                hp -= 1
                note = "🕸 Засада в темноте! −1 ❤️\n\n"
        if hp <= 0:
            await run("delete from adv where user_id=?", (uid,))
            return await adv_end(c, bet, 0, note)
        stage += 1
        if stage >= len(STAGES):
            prize = int(bet * mult / 100)
            await run("delete from adv where user_id=?", (uid,))
            if prize > 0:
                await credit(c.bot, uid, prize)
            return await adv_end(c, bet, prize, note + "🏁 Ты прошёл все этапы!\n\n")
        await run("update adv set stage=?, hp=?, mult=?, bonus=? where user_id=?", (stage, hp, mult, bonus, uid))
        a2 = await fetchone("select * from adv where user_id=?", (uid,))
        await safe_edit(c.message, adv_text(a2, note), adv_kb(a2))
    finally:
        BUSY.discard(uid)


# ── Розыгрыши (пользователь) ──
def gw_text(g, n):
    lines = [f"🎉 <b>{g['title']}</b>", f"🏆 Приз: <b>{fmt(g['prize'])} ⭐</b> × {g['winners']} победителей",
             "⏰ До: " + time.strftime("%d.%m %H:%M", time.gmtime(g["end_ts"] + 3 * 3600)) + " МСК",
             "", "<b>Условия:</b>"]
    for ch in filter(None, (g["chats"] or "").split("\n")):
        lines.append(f"• Подписка: {parse_chat(ch)[0]}")
    if g["min_tasks"]:
        lines.append(f"• Выполнить заданий: {g['min_tasks']}+")
    if g["min_refs"]:
        lines.append(f"• Пригласить друзей: {g['min_refs']}+")
    lines.append(f"\n👥 Участников: {n}")
    return "\n".join(lines)


@usr.callback_query(F.data == "gw")
async def cb_gw(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from giveaways where status='active' order by end_ts")
    kb = [[B("dyn", f"gw:{g['id']}", label=f"{plain(g['title'])} • {fmt(g['prize'])} ⭐")] for g in rows]
    kb.append([B("back", "home")])
    text = T("giveaways") + ("" if rows else "\n\nСейчас активных розыгрышей нет.")
    await show(c, "giveaways", text, KB(kb))


@usr.callback_query(F.data.startswith("gw:"))
async def cb_gw_view(c: CallbackQuery):
    await c.answer()
    g = await fetchone("select * from giveaways where id=? and status='active'", (int(c.data[3:]),))
    if not g:
        return await cb_gw(c)
    n = (await fetchone("select count(*) n from gw_members where gw_id=?", (g["id"],)))["n"]
    rows = []
    for i, ch in enumerate(filter(None, (g["chats"] or "").split("\n")), 1):
        u = parse_chat(ch)[1]
        if u:
            rows.append([B("dyn", url=u, label=f"📢 Канал {i}")])
    rows.append([B("dyn", f"gwj:{g['id']}", label="🎟 Участвовать")])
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
    await c.answer("✅ Вы участвуете!" if cur.rowcount else "Вы уже участвуете", show_alert=True)


# ═════════════════════════ АДМИНКА ═════════════════════════
BACK = [("⬅️ В админку", "a:menu")]


async def edit(c, text, kb=None):
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await c.message.answer(text, reply_markup=kb)


def admin_kb():
    return K([[("📝 Тексты и картинки", "a:texts")], [("🔘 Кнопки (название/эмодзи/цвет)", "a:btns")],
              [("📋 Задания", "a:tasks"), ("🎉 Розыгрыши", "a:gws")],
              [("⚙️ Настройки (игра, рефка, вывод)", "a:set")],
              [("📦 Кейсы", "a:cases"), ("🧾 Чеки", "a:chks")],
              [("💸 Заявки на вывод", "a:wds"), ("📊 Статистика", "a:stats")],
              [("📣 Рассылка", "a:bc")]])


@adm.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_kb())


@adm.callback_query(F.data == "a:menu")
async def a_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await edit(c, "⚙️ <b>Админ-панель</b>", admin_kb())


# ── Тексты и картинки ──
@adm.callback_query(F.data == "a:texts")
async def a_texts(c: CallbackQuery):
    await c.answer()
    rows = [[(v[0], f"a:t:{k}")] for k, v in SCREENS.items()]
    await edit(c, "Выберите экран:", K(rows + [BACK]))


@adm.callback_query(F.data.startswith("a:t:"))
async def a_text_card(c: CallbackQuery):
    await c.answer()
    k = c.data[4:]
    has = "есть" if KV.get(f"photo:{k}") else "нет"
    await edit(c, f"<b>{SCREENS[k][0]}</b>\nКартинка: {has}",
               K([[("✏️ Изменить текст", f"a:te:{k}"), ("🖼 Картинка", f"a:tp:{k}")],
                  [("🗑 Убрать картинку", f"a:tpd:{k}"), ("♻️ Сбросить текст", f"a:tr:{k}")],
                  [("👁 Предпросмотр", f"a:tv:{k}")], [("⬅️ Назад", "a:texts")]]))


@adm.callback_query(F.data.startswith("a:te:"))
async def a_te(c: CallbackQuery, state: FSMContext):
    await c.answer()
    k = c.data[5:]
    await state.set_state(St.text)
    await state.update_data(key=k)
    cur = KV.get(f"text:{k}") or SCREENS[k][1]
    await c.message.answer(
        "Отправьте новый текст. Форматирование (жирный, курсив, цитаты, спойлер, ссылки) и "
        "<b>премиум-эмодзи</b> просто делайте прямо в Telegram — всё сохранится. "
        "Можно отправить фото с подписью — обновится и картинка.\n\n"
        "Переменные: {id} {balance} {done} {refs} {ref_earned} {percent} {link} {chance} {mult} "
        "{min} {bet} {prize}\n\nТекущий текст:\n" + cur.replace("<", "&lt;").replace(">", "&gt;"),
        reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.text)
async def a_te_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    if m.photo:
        await set_kv(f"photo:{k}", m.photo[-1].file_id)
    if m.html_text:
        await set_kv(f"text:{k}", m.html_text)
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("👁 Предпросмотр", f"a:tv:{k}")], BACK]))


@adm.callback_query(F.data.startswith("a:tp:"))
async def a_tp(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.photo)
    await state.update_data(key=c.data[5:])
    await c.message.answer("Отправьте картинку для этого экрана:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.photo, F.photo)
async def a_tp_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    await set_kv(f"photo:{k}", m.photo[-1].file_id)
    await state.clear()
    await m.answer("✅ Картинка сохранена", reply_markup=K([[("👁 Предпросмотр", f"a:tv:{k}")], BACK]))


@adm.callback_query(F.data.startswith("a:tpd:"))
async def a_tpd(c: CallbackQuery):
    await del_kv(f"photo:{c.data[6:]}")
    await c.answer("Картинка удалена")


@adm.callback_query(F.data.startswith("a:tr:"))
async def a_tr(c: CallbackQuery):
    await del_kv(f"text:{c.data[5:]}")
    await c.answer("Текст сброшен")


@adm.callback_query(F.data.startswith("a:tv:"))
async def a_tv(c: CallbackQuery):
    await c.answer()
    k = c.data[5:]
    await show(c.message, k, T(k), KB([[B("back", "home")]]))


# ── Кнопки ──
@adm.callback_query(F.data == "a:btns")
async def a_btns(c: CallbackQuery):
    await c.answer()
    rows = [[(KV.get(f"btn:{k}") or v, f"a:b:{k}")] for k, v in BUTTONS.items() if k not in ("adm",)]
    rows.append([("🔵 Все синие", "a:ball:primary"), ("🟢 Все зелёные", "a:ball:success")])
    rows.append([("🔴 Все красные", "a:ball:danger"), ("⚪️ Все обычные", "a:ball:default")])
    await edit(c, "Выберите кнопку (цвета и иконки работают в последних версиях Telegram):", K(rows + [BACK]))


@adm.callback_query(F.data.startswith("a:ball:"))
async def a_ball(c: CallbackQuery):
    for k in BUTTONS:
        await set_kv(f"bstyle:{k}", c.data[7:])
    await c.answer("Готово")


@adm.callback_query(F.data.startswith("a:b:"))
async def a_btn_card(c: CallbackQuery):
    await c.answer()
    k = c.data[4:]
    await edit(c, f"<b>Кнопка:</b> {KV.get('btn:' + k) or BUTTONS[k]}\n"
                  f"Цвет: {KV.get('bstyle:' + k, 'primary')}\n"
                  f"Эмодзи ID: {KV.get('bemoji:' + k) or '—'}",
               K([[("✏️ Название", f"a:be:{k}:label"), ("⭐️ Премиум-эмодзи", f"a:be:{k}:emoji")],
                  [("🎨 Сменить цвет", f"a:bc:{k}"), ("♻️ Сбросить", f"a:br:{k}")],
                  [("⬅️ Назад", "a:btns")]]))


@adm.callback_query(F.data.startswith("a:bc:"))
async def a_bc(c: CallbackQuery):
    k = c.data[5:]
    order = ["primary", "success", "danger", "default"]
    cur = KV.get(f"bstyle:{k}", "primary")
    await set_kv(f"bstyle:{k}", order[(order.index(cur) + 1) % 4])
    await c.answer("Цвет изменён")
    await a_btn_card(c)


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
    hint = ("Отправьте новое название кнопки." if field == "label" else
            "Отправьте сообщение с ОДНИМ премиум-эмодзи (или его ID). «-» чтобы убрать.")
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


# ── Задания ──
@adm.callback_query(F.data == "a:tasks")
async def a_tasks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{'🟢' if t['active'] else '⚪️'} #{t['id']} {plain(t['title'])} • {fmt(t['reward'])}⭐", f"a:task:{t['id']}")]
            for t in await fetchall("select * from tasks")]
    await edit(c, "📋 <b>Задания</b>", K(rows + [[("➕ Добавить задание", "a:tnew")], BACK]))


@adm.callback_query(F.data.startswith("a:task:"))
async def a_task_card(c: CallbackQuery):
    await c.answer()
    i = int(c.data[7:])
    t = await fetchone("select * from tasks where id=?", (i,))
    if not t:
        return
    await edit(c, f"<b>#{i} {t['title']}</b>\n{t['descr'] or ''}\n\nНаграда: {fmt(t['reward'])} ⭐\n"
                  f"Тип: {'подписка (проверка)' if t['kind'] == 'sub' else 'ссылка'}\n"
                  f"Канал: {t['chat'] or '—'}\nСсылка: {t['url'] or '—'}\nАктивно: {bool(t['active'])}",
               K([[("✏️ Название", f"a:tf:{i}:title"), ("✏️ Описание", f"a:tf:{i}:descr")],
                  [("💰 Награда", f"a:tf:{i}:reward"), ("📢 Канал", f"a:tf:{i}:chat")],
                  [("🔗 Ссылка", f"a:tf:{i}:url"), ("⏯ Вкл/выкл", f"a:tt:{i}")],
                  [("🗑 Удалить", f"a:td:{i}"), ("⬅️ Назад", "a:tasks")]]))


@adm.callback_query(F.data.startswith("a:tt:"))
async def a_tt(c: CallbackQuery):
    await run("update tasks set active=1-active where id=?", (int(c.data[5:]),))
    await c.answer("Готово")
    await a_task_card(c.model_copy(update={"data": "a:task:" + c.data[5:]}))


@adm.callback_query(F.data.startswith("a:td:"))
async def a_td(c: CallbackQuery, state: FSMContext):
    i = int(c.data[5:])
    await run("delete from tasks where id=?", (i,))
    await run("delete from task_done where task_id=?", (i,))
    await a_tasks(c, state)


@adm.callback_query(F.data.startswith("a:tf:"))
async def a_tf(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, i, f = c.data.split(":")
    await state.set_state(St.taskedit)
    await state.update_data(id=int(i), field=f)
    extra = " (от %s до %s ⭐)" % (S("reward_min"), S("reward_max")) if f == "reward" else ""
    await c.message.answer(f"Введите новое значение для «{f}»{extra}. Для текста можно форматирование и премиум-эмодзи. «-» очистить.",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.taskedit)
async def a_tf_save(m: Message, state: FSMContext):
    d = await state.get_data()
    f = d["field"]
    if f == "reward":
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer("Нужно число")
        if not parse(S("reward_min")) <= v <= parse(S("reward_max")):
            return await m.answer(f"Награда должна быть от {S('reward_min')} до {S('reward_max')} ⭐")
    else:
        v = m.html_text if f in ("title", "descr") else m.text
        if v.strip() == "-":
            v = None
    await run(f"update tasks set {f}=? where id=?", (v, d["id"]))
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("⬅️ К заданию", f"a:task:{d['id']}")], BACK]))


@adm.callback_query(F.data == "a:tnew")
async def a_tnew(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.task)
    await state.update_data(step="title")
    await c.message.answer("Название задания (можно с форматированием/премиум-эмодзи):",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:tk:"))
async def a_tk(c: CallbackQuery, state: FSMContext):
    await c.answer()
    kind = c.data[5:]
    await state.update_data(kind=kind, step="chat" if kind == "sub" else "url")
    await c.message.answer("Канал для подписки: <code>@channel</code> или <code>-100123...|https://t.me/+invite</code>\n"
                           "(бот должен быть админом канала)" if kind == "sub" else "Ссылка для задания:")


@adm.message(St.task)
async def a_task_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step = d["step"]
    if step == "title":
        await state.update_data(title=m.html_text, step="descr")
        await m.answer("Описание («-» без описания):")
    elif step == "descr":
        await state.update_data(descr=None if m.text == "-" else m.html_text, step="reward")
        await m.answer(f"Награда в ⭐ (от {S('reward_min')} до {S('reward_max')}):")
    elif step == "reward":
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer("Нужно число")
        if not parse(S("reward_min")) <= v <= parse(S("reward_max")):
            return await m.answer(f"Награда должна быть от {S('reward_min')} до {S('reward_max')} ⭐")
        await state.update_data(reward=v, step="kind")
        await m.answer("Тип задания:", reply_markup=K([[("📢 Подписка (с проверкой)", "a:tk:sub")],
                                                       [("🔗 Переход по ссылке", "a:tk:link")]]))
    elif step in ("chat", "url"):
        d = await state.get_data()
        chat = m.text.strip() if step == "chat" else None
        url = m.text.strip() if step == "url" else None
        await run("insert into tasks(title,descr,reward,kind,chat,url) values(?,?,?,?,?,?)",
                  (d["title"], d["descr"], d["reward"], d["kind"], chat, url))
        await state.clear()
        await m.answer("✅ Задание добавлено", reply_markup=K([[("📋 К заданиям", "a:tasks")], BACK]))


# ── Розыгрыши ──
@adm.callback_query(F.data == "a:gws")
async def a_gws(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"#{g['id']} {plain(g['title'])} • {fmt(g['prize'])}⭐", f"a:gw:{g['id']}")]
            for g in await fetchall("select * from giveaways where status='active'")]
    await edit(c, "🎉 <b>Активные розыгрыши</b>", K(rows + [[("➕ Создать", "a:gwnew")], BACK]))


@adm.callback_query(F.data.startswith("a:gw:"))
async def a_gw_card(c: CallbackQuery):
    await c.answer()
    g = await fetchone("select * from giveaways where id=?", (int(c.data[5:]),))
    n = (await fetchone("select count(*) n from gw_members where gw_id=?", (g["id"],)))["n"]
    await edit(c, gw_text(g, n), K([[("🏁 Завершить сейчас", f"a:gwf:{g['id']}"), ("🗑 Удалить", f"a:gwd:{g['id']}")],
                                    [("⬅️ Назад", "a:gws")]]))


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
    ("title", "Название розыгрыша:"),
    ("prize", "Приз каждому победителю, ⭐:"),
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
            vals[key] = m.html_text
        elif key == "prize":
            vals[key] = parse(m.text)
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
    await run("insert into giveaways(title,prize,winners,end_ts,chats,min_tasks,min_refs) values(?,?,?,?,?,?,?)",
              (vals["title"], vals["prize"], vals["winners"], vals["end_ts"], vals["chats"],
               vals["min_tasks"], vals["min_refs"]))
    await state.clear()
    await m.answer("✅ Розыгрыш создан и виден пользователям", reply_markup=K([[("🎉 К розыгрышам", "a:gws")], BACK]))


# ── Настройки ──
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
    await c.message.answer(f"{SETTINGS[k][0]}\nТекущее: {S(k) or '—'}\nВведите новое значение:",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.setting)
async def a_sv_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    v = m.text.strip()
    if v == "-":
        await del_kv(k)
    else:
        if k != "support_url":
            try:
                for x in (v.split(",") if k == "game_bets" else [v]):
                    float(x.replace(",", "."))
            except Exception:
                return await m.answer("Нужно число")
            v = v.replace(" ", "")
            v = v if k == "game_bets" else v.replace(",", ".")
        await set_kv(k, v)
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=K([[("⚙️ К настройкам", "a:set")], BACK]))


# ── Выводы / статистика / рассылка ──
@adm.callback_query(F.data == "a:wds")
async def a_wds(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from withdrawals where status='pending' order by id limit 10")
    if not rows:
        return await edit(c, "Нет ожидающих заявок", K([BACK]))
    for w in rows:
        await c.message.answer(f"💸 Заявка #{w['id']} • <a href=\"tg://user?id={w['user_id']}\">{w['user_id']}</a> • "
                               f"<b>{fmt(w['amount'])} ⭐</b> {w['note'] or ''}",
                               reply_markup=K([[("✅ Выплачено", f"a:wd:ok:{w['id']}"), ("❌ Отклонить", f"a:wd:no:{w['id']}")]]))


@adm.callback_query(F.data.startswith("a:wd:"))
async def a_wd(c: CallbackQuery):
    _, _, act, wid = c.data.split(":")
    w = await fetchone("select * from withdrawals where id=? and status='pending'", (int(wid),))
    if not w:
        return await c.answer("Уже обработана", show_alert=True)
    if act == "ok":
        await run("update withdrawals set status='paid' where id=?", (w["id"],))
        msg = (f"✅ Ваш подарок «{w['note']}» выдан!" if w["note"] else
               f"✅ Ваша заявка #{w['id']} на {fmt(w['amount'])} ⭐ выплачена!")
    else:
        await run("update withdrawals set status='rejected' where id=?", (w["id"],))
        if w["note"]:
            msg = f"❌ Заявка на подарок «{w['note']}» отклонена."
        else:
            await run("update users set balance=balance+? where id=?", (w["amount"], w["user_id"]))
            msg = f"❌ Заявка #{w['id']} отклонена, {fmt(w['amount'])} ⭐ возвращены на баланс."
    try:
        await c.bot.send_message(w["user_id"], msg)
    except Exception:
        pass
    await c.answer("Готово")
    await c.message.edit_text(c.message.html_text + ("\n\n✅ Выплачено" if act == "ok" else "\n\n❌ Отклонено"))


@adm.callback_query(F.data == "a:stats")
async def a_stats(c: CallbackQuery):
    await c.answer()
    u = await fetchone("select count(*) n, coalesce(sum(balance),0) b, coalesce(sum(tasks_done),0) t from users")
    p = await fetchone("select count(*) n, coalesce(sum(amount),0) s from withdrawals where status='pending'")
    d = await fetchone("select coalesce(sum(amount),0) s from withdrawals where status='paid'")
    await edit(c, f"📊 <b>Статистика</b>\n\n👥 Пользователей: {u['n']}\n💰 Сумма балансов: {fmt(u['b'])} ⭐\n"
                  f"✅ Выполнено заданий: {u['t']}\n⏳ Заявок в ожидании: {p['n']} ({fmt(p['s'])} ⭐)\n"
                  f"💸 Выплачено всего: {fmt(d['s'])} ⭐", K([BACK]))


@adm.callback_query(F.data == "a:bc")
async def a_bc_start(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.bc)
    await c.message.answer("Отправьте сообщение для рассылки (любой формат: текст, фото, премиум-эмодзи…):",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.message(St.bc)
async def a_bc_send(m: Message, state: FSMContext):
    await state.clear()
    ok = fail = 0
    for u in await fetchall("select id from users"):
        try:
            await m.copy_to(u["id"])
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"📣 Готово: доставлено {ok}, ошибок {fail}", reply_markup=K([BACK]))


# ═════════════════════════ ЗАПУСК ═════════════════════════
# ═════════════════════════ КЕЙСЫ ═════════════════════════
async def gift_request(bot, user, amount, note):
    """Подарок (мишка и т.п.) — заявка сразу уходит админу. Баланс не списывается."""
    cur = await run("insert into withdrawals(user_id,amount,ts,note) values(?,?,?,?)",
                    (user.id, amount, int(time.time()), note))
    wid = cur.lastrowid
    name = f"@{user.username}" if user.username else user.full_name
    for a in ADMINS:
        try:
            await bot.send_message(
                a, f"🎁 <b>Заявка на подарок #{wid}</b>\n<a href=\"tg://user?id={user.id}\">{name}</a> "
                   f"(<code>{user.id}</code>)\n{note}\nСтоимость: <b>{fmt(amount)} ⭐</b>",
                reply_markup=K([[("✅ Выдано", f"a:wd:ok:{wid}"), ("❌ Отклонить", f"a:wd:no:{wid}")]]))
        except Exception:
            pass
    return wid


def pct(w, tot):
    return f"{w / tot * 100:.2f}".rstrip("0").rstrip(".")


def item_value_text(i):
    return {"stars": f"{fmt(i['value'])} ⭐", "gift": f"подарок ≈ {fmt(i['value'])} ⭐"}.get(i["kind"], "пусто")


@usr.callback_query(F.data == "cases")
async def cb_cases(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from cases where active=1 order by price")
    kb = [[B("dyn", f"case:{r['id']}", label=f"{plain(r['title'])} • {fmt(r['price'])} ⭐")] for r in rows]
    kb.append([B("back", "home")])
    await show(c, "cases", T("cases", balance=fmt(await balance_of(c.from_user.id))), KB(kb))


@usr.callback_query(F.data.startswith("case:"))
async def cb_case(c: CallbackQuery):
    await c.answer()
    cs = await fetchone("select * from cases where id=? and active=1", (int(c.data[5:]),))
    if not cs:
        return await cb_cases(c)
    items = await fetchall("select * from case_items where case_id=? order by weight desc", (cs["id"],))
    tot = sum(i["weight"] for i in items) or 1
    lines = [f"• {i['title']} — {pct(i['weight'], tot)}%" for i in items]
    text = f"📦 <b>{cs['title']}</b>\nЦена: <b>{fmt(cs['price'])} ⭐</b>\n\n<b>Что может выпасть:</b>\n" + "\n".join(lines)
    kb = KB([[B("dyn", f"copen:{cs['id']}", label=f"🔓 Открыть за {fmt(cs['price'])} ⭐")], [B("back", "cases")]])
    await show(c, "case_view", text, kb)


@usr.callback_query(F.data.startswith("copen:"))
async def cb_copen(c: CallbackQuery):
    uid = c.from_user.id
    if uid in BUSY:
        return await c.answer("Подожди секунду…")
    cs = await fetchone("select * from cases where id=? and active=1", (int(c.data[6:]),))
    items = await fetchall("select * from case_items where case_id=?", (cs["id"],)) if cs else []
    if not cs or not items:
        return await c.answer("Кейс недоступен", show_alert=True)
    BUSY.add(uid)
    try:
        cur = await run("update users set balance=balance-? where id=? and balance>=?", (cs["price"], uid, cs["price"]))
        if cur.rowcount == 0:
            return await c.answer(f"Нужно {fmt(cs['price'])} ⭐ на балансе", show_alert=True)
        await c.answer()
        prize = RNG.choices(items, weights=[i["weight"] for i in items])[0]
        msg = c.message
        for d in (0.6, 0.6, 0.7, 0.8, 1.0, 1.2):
            a, b, c3 = RNG.choices(items, k=3)
            await safe_edit(msg, f"🎰 <b>Открываем {plain(cs['title'])}…</b>\n\n"
                                 f"▫️ {plain(a['title'])}\n▶️ <b>{plain(b['title'])}</b> ◀️\n▫️ {plain(c3['title'])}")
            await asyncio.sleep(d)
        await safe_edit(msg, f"🎰 <b>Открываем {plain(cs['title'])}…</b>\n\n▫️ ❔\n▶️ <b>{plain(prize['title'])}</b> ◀️\n▫️ ❔")
        await asyncio.sleep(1)
        if prize["kind"] == "stars":
            await credit(c.bot, uid, prize["value"])
            res = f"🎉 <b>Выигрыш: {prize['title']}</b>\n+{fmt(prize['value'])} ⭐ уже на балансе!"
        elif prize["kind"] == "gift":
            await gift_request(c.bot, c.from_user, prize["value"], f"{plain(prize['title'])} (кейс «{plain(cs['title'])}»)")
            res = f"🎉 <b>Выигрыш: {prize['title']}</b>\nЗаявка на выдачу уже отправлена администратору!"
        else:
            res = f"💨 <b>{prize['title']}</b>\nНа этот раз не повезло…"
        bal = await balance_of(uid)
        kb = KB([[B("dyn", f"copen:{cs['id']}", label=f"🔁 Ещё раз ({fmt(cs['price'])} ⭐)")],
                 [B("dyn", "cases", label="📦 Все кейсы")], [B("back", "home")]])
        await safe_edit(msg, f"{res}\n\n💰 Баланс: {fmt(bal)} ⭐", kb)
    finally:
        BUSY.discard(uid)


# ═════════════════════════ ЧЕКИ ═════════════════════════
async def check_link(bot, code):
    return f"https://t.me/{(await bot.me()).username}?start=chk_{code}"


def check_value(ch):
    return f"{fmt(ch['amount'])} ⭐" if ch["kind"] == "stars" else f"🧸 Мишка (≈ {fmt(ch['amount'])} ⭐)"


def check_valid(ch):
    return bool(ch and ch["active"] and ch["used"] < ch["max_act"])


async def show_check(msg, code):
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        return await msg.answer("❌ Чек недействителен или уже закончился", reply_markup=menu_kb())
    text = (f"{ch['title']}\n\n" if ch["title"] else "") + \
           f"🧾 <b>Чек:</b> {check_value(ch)}\nОсталось активаций: {ch['max_act'] - ch['used']}" + \
           ("\n🔒 Нужен пароль" if ch["password"] else "")
    kb = KB([[B("dyn", f"ckact:{code}", label="✅ Активировать")], [B("back", "home")]])
    if ch["photo"]:
        await msg.answer_photo(ch["photo"], caption=text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


async def do_activate(bot, user, code):
    await run("insert or ignore into users(id,username,joined) values(?,?,?)", (user.id, user.username, int(time.time())))
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        return "❌ Чек недействителен или уже закончился"
    cur = await run("insert or ignore into check_use(code,user_id) values(?,?)", (code, user.id))
    if cur.rowcount == 0:
        return "ℹ️ Вы уже активировали этот чек"
    cur = await run("update checks set used=used+1 where code=? and active=1 and used<max_act", (code,))
    if cur.rowcount == 0:
        await run("delete from check_use where code=? and user_id=?", (code, user.id))
        return "❌ Чек закончился"
    if ch["kind"] == "stars":
        await credit(bot, user.id, ch["amount"])
        out = f"✅ Чек активирован: <b>+{fmt(ch['amount'])} ⭐</b> на баланс!"
    else:
        await gift_request(bot, user, ch["amount"], f"🧸 Мишка (чек {code})")
        out = "✅ Чек активирован! Заявка на мишку отправлена администратору."
    if ch["creator"]:
        try:
            await bot.send_message(ch["creator"], f"🧾 Ваш чек активировали (+{fmt(ch['amount'])} ⭐ получателю).")
        except Exception:
            pass
    return out


def cancel_checks():
    return KB([[B("dyn", "checks", label="❌ Отмена")]])


@usr.callback_query(F.data == "checks")
async def cb_checks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    text = T("checks", min=S("check_min"), balance=fmt(await balance_of(c.from_user.id)))
    kb = KB([[B("dyn", "ck:new", label="➕ Создать чек")],
             [B("dyn", "ck:my", label="📜 Мои чеки"), B("dyn", "ck:act", label="🎟 Активировать")],
             [B("back", "profile")]])
    await show(c, "checks", text, kb)


@usr.callback_query(F.data == "ck:new")
async def ck_new(c: CallbackQuery, state: FSMContext):
    bal, mn = await balance_of(c.from_user.id), parse(S("check_min"))
    if bal < mn:
        return await c.answer(f"Для чека нужно минимум {fmt(mn)} ⭐. У вас {fmt(bal)} ⭐", show_alert=True)
    await c.answer()
    await state.set_state(St.chkuser)
    await state.update_data(step="total")
    await c.message.answer(f"Введите общую сумму чека (от {fmt(mn)} до {fmt(bal)} ⭐):", reply_markup=cancel_checks())


@usr.message(St.chkuser)
async def ck_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, uid = d["step"], m.from_user.id
    if step == "total":
        try:
            v = parse(m.text)
        except Exception:
            return await m.answer("Введите число")
        bal, mn = await balance_of(uid), parse(S("check_min"))
        if v < mn or v > bal:
            return await m.answer(f"Сумма должна быть от {fmt(mn)} до {fmt(bal)} ⭐")
        await state.update_data(total=v, step="acts")
        await m.answer(f"Сколько активаций (1–{max(1, min(1000, v // 10))})? Сумма делится поровну.")
    elif step == "acts":
        try:
            n = int(m.text)
        except Exception:
            return await m.answer("Введите целое число")
        mx = max(1, min(1000, d["total"] // 10))
        if not 1 <= n <= mx:
            return await m.answer(f"От 1 до {mx}")
        await state.update_data(acts=n, step="pwd")
        await m.answer(f"По {fmt(d['total'] // n)} ⭐ за активацию.\nПароль для чека? Отправьте пароль или «-» без пароля.")
    elif step == "pwd":
        pwd = None if m.text.strip() == "-" else m.text.strip()
        n = d["acts"]
        each = d["total"] // n
        cur = await run("update users set balance=balance-? where id=? and balance>=?", (each * n, uid, each * n))
        if cur.rowcount == 0:
            await state.clear()
            return await m.answer("Недостаточно средств")
        code = secrets.token_urlsafe(6)
        await run("insert into checks(code,creator,kind,amount,max_act,password) values(?,?,?,?,?,?)",
                  (code, uid, "stars", each, n, pwd))
        await state.clear()
        link = await check_link(m.bot, code)
        await m.answer(f"✅ Чек создан: {n} × {fmt(each)} ⭐" + (f"\n🔒 Пароль: <code>{pwd}</code>" if pwd else "") +
                       f"\n\n<code>{link}</code>",
                       reply_markup=KB([[B("dyn", url=f"https://t.me/share/url?url={link}&text=Держи чек на звёзды 🎁",
                                           label="📤 Отправить")], [B("back", "checks")]]))


@usr.callback_query(F.data == "ck:my")
async def ck_my(c: CallbackQuery):
    await c.answer()
    rows = await fetchall("select * from checks where creator=? and active=1 order by rowid desc limit 20", (c.from_user.id,))
    kb = [[B("dyn", f"ckm:{r['code']}", label=f"{fmt(r['amount'])} ⭐ • {r['used']}/{r['max_act']}")] for r in rows]
    kb.append([B("back", "checks")])
    await show(c, "checks_my", "📜 <b>Мои чеки</b>" if rows else "У вас нет активных чеков", KB(kb))


@usr.callback_query(F.data.startswith("ckm:"))
async def ck_card(c: CallbackQuery):
    await c.answer()
    ch = await fetchone("select * from checks where code=? and creator=? and active=1", (c.data[4:], c.from_user.id))
    if not ch:
        return await ck_my(c)
    link = await check_link(c.bot, ch["code"])
    left = (ch["max_act"] - ch["used"]) * ch["amount"]
    text = (f"🧾 {fmt(ch['amount'])} ⭐ × {ch['max_act']}\nАктивировано: {ch['used']}\n"
            f"Пароль: {ch['password'] or 'нет'}\nНе использовано: {fmt(left)} ⭐\n\n<code>{link}</code>")
    await show(c, "checks_card", text, KB([[B("dyn", f"ckd:{ch['code']}", label="🗑 Удалить и вернуть остаток")],
                                          [B("back", "ck:my")]]))


@usr.callback_query(F.data.startswith("ckd:"))
async def ck_del(c: CallbackQuery):
    code = c.data[4:]
    cur = await run("update checks set active=0 where code=? and creator=? and active=1", (code, c.from_user.id))
    if cur.rowcount == 0:
        return await c.answer("Чек уже удалён", show_alert=True)
    ch = await fetchone("select * from checks where code=?", (code,))
    back = (ch["max_act"] - ch["used"]) * ch["amount"]
    if back > 0:
        await credit(c.bot, c.from_user.id, back)
    await c.answer(f"Возвращено {fmt(back)} ⭐", show_alert=True)
    await ck_my(c)


@usr.callback_query(F.data == "ck:act")
async def ck_act(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.chkact)
    await c.message.answer("Отправьте код или ссылку чека:", reply_markup=cancel_checks())


@usr.message(St.chkact)
async def ck_act_msg(m: Message, state: FSMContext):
    await state.clear()
    await show_check(m, (m.text or "").strip().split("chk_")[-1])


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
        return await c.message.answer("🔒 Введите пароль чека:", reply_markup=cancel_checks())
    await c.message.answer(await do_activate(c.bot, c.from_user, code), reply_markup=menu_kb())


@usr.message(St.chkpwd)
async def ck_pwd(m: Message, state: FSMContext):
    code = (await state.get_data())["code"]
    ch = await fetchone("select * from checks where code=?", (code,))
    if not check_valid(ch):
        await state.clear()
        return await m.answer("❌ Чек недействителен или закончился", reply_markup=menu_kb())
    if (m.text or "").strip() != ch["password"]:
        return await m.answer("❌ Неверный пароль, попробуйте ещё раз")
    await state.clear()
    await m.answer(await do_activate(m.bot, m.from_user, code), reply_markup=menu_kb())


# ═════════════════════════ АДМИНКА: КЕЙСЫ ═════════════════════════
async def case_view(cid):
    cs = await fetchone("select * from cases where id=?", (cid,))
    items = await fetchall("select * from case_items where case_id=? order by weight desc", (cid,))
    tot = sum(i["weight"] for i in items) or 1
    ev = sum(i["value"] * i["weight"] for i in items) / tot
    lines = [f"• {i['title']} — {pct(i['weight'], tot)}% ({item_value_text(i)})" for i in items] or ["— предметов нет —"]
    warn_ = "" if abs(tot - 100) < 0.01 else f"\n⚠️ Сумма шансов {tot:g}% — шансы нормализуются до 100%"
    text = (f"<b>#{cid} {cs['title']}</b> {'🟢' if cs['active'] else '⚪️'}\nЦена: {fmt(cs['price'])} ⭐\n"
            f"Средний выигрыш: {fmt(int(ev))} ⭐ ({ev / max(cs['price'], 1) * 100:.0f}% от цены){warn_}\n\n" + "\n".join(lines))
    kb = K([[("✏️ Название", f"a:cf:{cid}:title"), ("💰 Цена", f"a:cf:{cid}:price")],
            [("➕ Предмет", f"a:ci:{cid}"), ("🗑 Предметы", f"a:cil:{cid}")],
            [("⏯ Вкл/выкл", f"a:cact:{cid}"), ("🗑 Удалить кейс", f"a:cdel:{cid}")],
            [("⬅️ Назад", "a:cases")]])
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
    await c.message.answer("Название кейса:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:cf:"))
async def a_cf(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, _, cid, f = c.data.split(":")
    await state.set_state(St.case)
    await state.update_data(step="edit_" + f, cid=int(cid))
    await c.message.answer("Введите новое значение:", reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:ci:"))
async def a_ci(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(St.case)
    await state.update_data(step="i_title", cid=int(c.data[5:]))
    await c.message.answer("Название предмета (можно с премиум-эмодзи), например «⭐ 3 звезды» или «🧸 Мишка»:",
                           reply_markup=K([[("❌ Отмена", "a:menu")]]))


@adm.callback_query(F.data.startswith("a:cik:"))
async def a_cik(c: CallbackQuery, state: FSMContext):
    await c.answer()
    kind = c.data[6:]
    if kind == "nothing":
        await state.update_data(kind=kind, value=0, step="i_weight")
        return await c.message.answer("Шанс выпадения, % (например 3):")
    await state.update_data(kind=kind, step="i_value")
    await c.message.answer("Сколько ⭐ на баланс?" if kind == "stars" else "Стоимость подарка в ⭐ (для заявки), например 15:")


@adm.callback_query(F.data.startswith("a:cil:"))
async def a_cil(c: CallbackQuery):
    await c.answer()
    cid = int(c.data[6:])
    rows = [[(f"🗑 {plain(i['title'])}", f"a:cid:{i['id']}")] for i in await fetchall("select * from case_items where case_id=?", (cid,))]
    await edit(c, "Нажмите на предмет, чтобы удалить:", K(rows + [[("⬅️ Назад", f"a:case:{cid}")]]))


@adm.callback_query(F.data.startswith("a:cid:"))
async def a_cid(c: CallbackQuery):
    it = await fetchone("select case_id from case_items where id=?", (int(c.data[6:]),))
    await run("delete from case_items where id=?", (int(c.data[6:]),))
    await c.answer("Удалено")
    if it:
        await a_cil(c.model_copy(update={"data": f"a:cil:{it['case_id']}"}))


@adm.callback_query(F.data.startswith("a:cact:"))
async def a_cact(c: CallbackQuery):
    await run("update cases set active=1-active where id=?", (int(c.data[7:]),))
    await c.answer("Готово")
    await a_case(c.model_copy(update={"data": f"a:case:{c.data[7:]}"}))


@adm.callback_query(F.data.startswith("a:cdel:"))
async def a_cdel(c: CallbackQuery, state: FSMContext):
    cid = int(c.data[7:])
    await run("delete from cases where id=?", (cid,))
    await run("delete from case_items where case_id=?", (cid,))
    await a_cases(c, state)


@adm.message(St.case)
async def a_case_flow(m: Message, state: FSMContext):
    d = await state.get_data()
    step, cid = d["step"], d.get("cid")
    if step == "new_title":
        await state.update_data(title=m.html_text, step="new_price")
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
        await run("update cases set title=? where id=?", (m.html_text, cid))
    elif step == "i_title":
        await state.update_data(title=m.html_text, step="i_kind")
        return await m.answer("Тип приза:", reply_markup=K([[("⭐ Звёзды на баланс", "a:cik:stars")],
                                                            [("🧸 Подарок (заявка админу)", "a:cik:gift")],
                                                            [("💨 Ничего", "a:cik:nothing")]]))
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
        await run("insert into case_items(case_id,title,kind,value,weight) values(?,?,?,?,?)",
                  (cid, d["title"], d["kind"], d["value"], w))
    else:
        return
    await state.clear()
    text, kb = await case_view(cid)
    await m.answer("✅ Сохранено\n\n" + text, reply_markup=kb)


# ═════════════════════════ АДМИНКА: ЧЕКИ ═════════════════════════
@adm.callback_query(F.data == "a:chks")
async def a_chks(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    rows = [[(f"{'⭐' if x['kind'] == 'stars' else '🧸'} {fmt(x['amount'])} • {x['used']}/{x['max_act']} • {x['code'][:6]}",
              f"a:chk:{x['code']}")]
            for x in await fetchall("select * from checks where creator=0 and active=1 order by rowid desc limit 20")]
    await edit(c, "🧾 <b>Чеки (созданные админом)</b>", K(rows + [[("➕ Создать чек", "a:cknew")], BACK]))


@adm.callback_query(F.data.startswith("a:chk:"))
async def a_chk(c: CallbackQuery):
    await c.answer()
    ch = await fetchone("select * from checks where code=?", (c.data[6:],))
    if not ch:
        return
    link = await check_link(c.bot, ch["code"])
    await edit(c, f"🧾 {check_value(ch)} × {ch['max_act']} (активировано {ch['used']})\nПароль: {ch['password'] or 'нет'}\n"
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
    await c.message.answer("Сколько ⭐ за активацию (например 1):" if kind == "stars" else
                           "Стоимость мишки в ⭐ для заявки (например 15):", reply_markup=K([[("❌ Отмена", "a:menu")]]))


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
        await m.answer("Подпись/текст на чеке (можно форматирование и премиум-эмодзи) или «-»:")
    elif step == "title":
        title = None if (m.text or "").strip() == "-" else m.html_text
        code = secrets.token_urlsafe(6)
        await run("insert into checks(code,creator,kind,amount,max_act,password,photo,title) values(?,?,?,?,?,?,?,?)",
                  (code, 0, d["kind"], d["amount"], d["acts"], d["pwd"], d["photo"], title))
        await state.clear()
        link = await check_link(m.bot, code)
        await m.answer(f"✅ Чек создан\n\n<code>{link}</code>", reply_markup=K([[("🧾 К чекам", "a:chks")], BACK]))


async def seed_cases():
    if (await fetchone("select count(*) n from cases"))["n"]:
        return
    data = [
        ("📦 Кейс за 5 ⭐", 500, [("⭐ 3 звезды", "stars", 300, 80), ("🧸 Мишка", "gift", 1500, 15),
                                  ("💨 Ничего", "nothing", 0, 3), ("💎 100 звёзд", "stars", 10000, 2)]),
        ("🎁 Мини-кейс", 100, [("⭐ 0.5 звезды", "stars", 50, 60), ("⭐ 1 звезда", "stars", 100, 30),
                               ("⭐ 2 звезды", "stars", 200, 9), ("💎 10 звёзд", "stars", 1000, 1)]),
        ("🔥 Рисковый кейс", 1000, [("💨 Ничего", "nothing", 0, 70), ("⭐ 5 звёзд", "stars", 500, 20),
                                    ("⭐ 20 звёзд", "stars", 2000, 8), ("💎 200 звёзд", "stars", 20000, 2)]),
        ("🥇 Золотой кейс", 2500, [("⭐ 10 звёзд", "stars", 1000, 55), ("⭐ 20 звёзд", "stars", 2000, 30),
                                   ("⭐ 35 звёзд", "stars", 3500, 10), ("🧸 Мишка", "gift", 1500, 4),
                                   ("👑 250 звёзд", "stars", 25000, 1)]),
    ]
    for title, price, items in data:
        cid = (await run("insert into cases(title,price) values(?,?)", (title, price))).lastrowid
        for t, k, v, w in items:
            await run("insert into case_items(case_id,title,kind,value,weight) values(?,?,?,?,?)", (cid, t, k, v, w))


async def main():
    global DB
    logging.basicConfig(level=logging.INFO)
    DB = await aiosqlite.connect("bot.db")
    DB.row_factory = aiosqlite.Row
    await DB.executescript(SCHEMA)
    try:
        await DB.execute("alter table withdrawals add column note text")
        await DB.commit()
    except Exception:
        pass
    await seed_cases()
    for r in await fetchall("select k,v from kv"):
        KV[r["k"]] = r["v"]
    if KV.get("admin_id"):
        ADMINS.add(int(KV["admin_id"]))
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(adm)
    dp.include_router(usr)
    asyncio.create_task(gw_loop(bot))
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
