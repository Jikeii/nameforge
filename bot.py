"""UsernameDrop: бот и сервер игры в одном процессе.

Что делает:
  * кнопка «Играть» и /start открывают Mini App;
  * оплата в Telegram Stars: счёт в чате (/donate) и счёт поверх игры (openInvoice);
  * платёж проверяется здесь, кристаллы начисляются на сервере, клиент их только забирает;
  * мировой рейтинг по престижу.

Запуск: start_bot.ps1 (он же спросит токен). Вручную:
    $env:BOT_TOKEN = "..."; $env:WEBAPP_URL = "https://jikeii.github.io/nameforge/"; python bot.py

Чтобы игра на GitHub Pages достучалась до сервера, нужен публичный https-адрес:
  * PUBLIC_URL=https://твой-домен            если свой сервер или туннель уже есть;
  * иначе, если в PATH есть cloudflared, быстрый туннель поднимается сам, а адрес
    передаётся в игру параметром ?api= через кнопку меню бота.
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from aiohttp import web

TOKEN = os.environ["BOT_TOKEN"]
URL = os.environ["WEBAPP_URL"].rstrip("/") + "/"  # адрес игры, https
PORT = int(os.environ.get("PORT", "8080"))
ORIGIN = "{0.scheme}://{0.netloc}".format(urlparse(URL))
DB_PATH = Path(os.environ.get("DB_PATH") or Path(__file__).with_name("usernamedrop.db"))
MAX_PRESTIGE = 500  # 5 лучших имён по 100 очков

# id пакета: (звёзд, кристаллов, название). Клиент присылает только id, цену и награду решает сервер.
PACKS = {
    "test": (1, 1, "Тестовый донат"),
    "g50": (50, 50, "50 кристаллов"),
    "g100": (100, 130, "130 кристаллов"),
    "g250": (250, 340, "340 кристаллов"),
    "g500": (500, 750, "750 кристаллов"),
}

dp = Dispatcher()
WEBAPP = URL  # к нему добавится ?api=..., когда появится публичный адрес сервера


# ---------------------------------------------------------------- база
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                prestige INTEGER NOT NULL DEFAULT 0,
                bought INTEGER NOT NULL DEFAULT 0,
                updated INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS payments(
                charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, pack TEXT NOT NULL,
                stars INTEGER NOT NULL, gems INTEGER NOT NULL, ts INTEGER NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0);
            """
        )


def display_name(u: dict) -> str:
    name = (u.get("username") or u.get("first_name") or "Игрок").strip()
    return name[:24] or "Игрок"


def touch_user(u: dict, prestige: int | None = None) -> sqlite3.Row:
    """Создаёт или обновляет игрока. Престиж только растёт: это лучшие имена за всё время."""
    p = 0 if prestige is None else max(0, min(MAX_PRESTIGE, int(prestige)))
    with db() as con:
        con.execute(
            """INSERT INTO users(id, name, prestige, updated) VALUES(?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                 prestige=MAX(users.prestige, excluded.prestige), updated=excluded.updated""",
            (u["id"], display_name(u), p, int(time.time())),
        )
        return con.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()


def top_list(me_id: int | None, limit: int = 30) -> list[dict]:
    with db() as con:
        rows = con.execute(
            "SELECT id, name, prestige FROM users WHERE prestige>0 ORDER BY prestige DESC, updated ASC LIMIT ?", (limit,)
        ).fetchall()
    return [{"n": r["name"], "p": r["prestige"], "me": r["id"] == me_id} for r in rows]


def rank_of(prestige: int, uid: int) -> int:
    with db() as con:
        return 1 + con.execute(
            "SELECT COUNT(*) FROM users WHERE prestige>? OR (prestige=? AND id<?)", (prestige, prestige, uid)
        ).fetchone()[0]


# ---------------------------------------------------------------- подпись initData
def verify_init(init_data: str, max_age: int = 86400) -> dict | None:
    """Проверяет подпись Telegram и возвращает пользователя. Без неё никому нельзя верить."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        got = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(pairs["auth_date"]) > max_age:
            return None
        user = json.loads(pairs["user"])
        return user if isinstance(user.get("id"), int) else None
    except (KeyError, ValueError, TypeError):
        return None


# ---------------------------------------------------------------- HTTP API
@web.middleware
async def cors(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            resp = e
    resp.headers["Access-Control-Allow-Origin"] = ORIGIN
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Vary"] = "Origin"
    return resp


def jr(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status)


async def auth(request: web.Request) -> tuple[dict, dict]:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text='{"error":"bad json"}', content_type="application/json")
    user = verify_init(str(body.get("initData", "")))
    if not user:
        raise web.HTTPUnauthorized(text='{"error":"bad signature"}', content_type="application/json")
    return user, body


def make_app(bot) -> web.Application:
    app = web.Application(middlewares=[cors], client_max_size=16 * 1024)

    async def health(_):
        return jr({"ok": True})

    async def sync(request: web.Request):
        user, body = await auth(request)
        p = body.get("p")
        row = touch_user(user, p if isinstance(p, (int, float)) else None)
        return jr({"bought": row["bought"], "rank": rank_of(row["prestige"], row["id"]), "top": top_list(row["id"])})

    async def top(_):
        return jr({"top": top_list(None)})

    async def invoice(request: web.Request):
        user, body = await auth(request)
        pack = body.get("pack")
        if pack not in PACKS:
            return jr({"error": "unknown pack"}, 400)
        stars, gems, title = PACKS[pack]
        link = await bot.create_invoice_link(
            title=title,
            description=f"{gems} кристаллов в UsernameDrop" if pack != "test" else "Одна звезда на развитие UsernameDrop",
            payload=f"{pack}:{user['id']}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=title, amount=stars)],
        )
        return jr({"link": link})

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/top", top)
    app.router.add_post("/api/sync", sync)
    app.router.add_post("/api/invoice", invoice)
    app.router.add_route("OPTIONS", "/api/{tail:.*}", health)
    return app


# ---------------------------------------------------------------- бот
def parse_payload(payload: str) -> tuple[str, int] | None:
    m = re.fullmatch(r"(\w+):(\d+)", payload or "")
    return (m.group(1), int(m.group(2))) if m and m.group(1) in PACKS else None


async def send_pack_invoice(msg: Message, pack: str) -> None:
    stars, gems, title = PACKS[pack]
    await msg.answer_invoice(
        title=title,
        description="Одна звезда на развитие UsernameDrop. Спасибо, что тестируешь оплату." if pack == "test"
        else f"{gems} кристаллов в UsernameDrop",
        payload=f"{pack}:{msg.from_user.id}",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=stars)],
        provider_token="",
    )


@dp.message(CommandStart())
async def start(msg: Message, command: CommandObject):
    if command.args == "donate1":
        return await send_pack_invoice(msg, "test")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Открыть игру", web_app=WebAppInfo(url=WEBAPP))]]
    )
    await msg.answer(
        "<b>UsernameDrop</b>: выбивай юзернеймы от Обычных до Мифических, продавай и копи.",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(Command("donate"))
async def donate(msg: Message):
    await send_pack_invoice(msg, "test")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    parsed = parse_payload(q.invoice_payload)
    ok = bool(parsed) and parsed[1] == q.from_user.id and q.total_amount == PACKS[parsed[0]][0] and q.currency == "XTR"
    await q.answer(ok=ok, error_message="Счёт недействителен, открой магазин заново")


@dp.message(F.successful_payment)
async def paid(msg: Message):
    p = msg.successful_payment
    parsed = parse_payload(p.invoice_payload)
    if not parsed or parsed[1] != msg.from_user.id:
        return
    pack = parsed[0]
    stars, gems, _ = PACKS[pack]
    touch_user(msg.from_user.model_dump())
    with db() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO payments(charge_id,user_id,pack,stars,gems,ts) VALUES(?,?,?,?,?,?)",
            (p.telegram_payment_charge_id, msg.from_user.id, pack, p.total_amount, gems, int(time.time())),
        )
        if cur.rowcount:  # повтор того же платежа ничего не начисляет
            con.execute("UPDATE users SET bought=bought+? WHERE id=?", (gems, msg.from_user.id))
    await msg.answer(f"Спасибо! Оплачено {stars} зв., начислено кристаллов: {gems}. Откроешь игру, и они будут на балансе.")


@dp.message(Command("refund"))
async def refund(msg: Message, bot: Bot):
    with db() as con:
        r = con.execute(
            "SELECT * FROM payments WHERE user_id=? AND refunded=0 ORDER BY ts DESC LIMIT 1", (msg.from_user.id,)
        ).fetchone()
    if not r:
        return await msg.answer("Нечего возвращать: платежей от тебя не найдено.")
    try:
        await bot.refund_star_payment(user_id=msg.from_user.id, telegram_payment_charge_id=r["charge_id"])
    except Exception as e:  # noqa: BLE001
        return await msg.answer(f"Не получилось вернуть: {e}")
    with db() as con:
        con.execute("UPDATE payments SET refunded=1 WHERE charge_id=?", (r["charge_id"],))
        con.execute("UPDATE users SET bought=MAX(0,bought-?) WHERE id=?", (r["gems"], msg.from_user.id))
    await msg.answer("Звёзды возвращены, кристаллы за этот платёж снимутся при следующем заходе в игру.")


# ---------------------------------------------------------------- туннель и запуск
async def start_tunnel() -> tuple[str, asyncio.subprocess.Process | None]:
    exe = shutil.which("cloudflared")
    if not exe:
        print("cloudflared не найден: сервер доступен только на этом компьютере. См. README, раздел про туннель.")
        return "", None
    proc = await asyncio.create_subprocess_exec(
        exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def pump():
        async for raw in proc.stdout:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", raw.decode(errors="ignore"))
            if m and not found.done():
                found.set_result(m.group(0))

    asyncio.create_task(pump())
    try:
        return await asyncio.wait_for(found, 40), proc
    except asyncio.TimeoutError:
        print("Туннель не поднялся за 40 секунд.")
        proc.terminate()
        return "", None


async def main():
    global WEBAPP
    init_db()
    bot = Bot(TOKEN)
    runner = web.AppRunner(make_app(bot))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()

    public = os.environ.get("PUBLIC_URL", "").rstrip("/")
    tunnel = None
    if not public:
        public, tunnel = await start_tunnel()
    WEBAPP = f"{URL}?api={public}" if public else URL
    print("Сервер:", public or f"http://127.0.0.1:{PORT} (только локально)")

    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Играть", web_app=WebAppInfo(url=WEBAPP)))
    try:
        await dp.start_polling(bot)
    finally:
        if tunnel:
            tunnel.terminate()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
