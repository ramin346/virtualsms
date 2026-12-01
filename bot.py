import asyncio
import logging
import os
import re
import secrets
import tempfile
import time
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice
from cryptography.fernet import Fernet, InvalidToken

import store as db
from provider import ProviderError, Rejected, SMSPool

router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
OWNER = int(os.getenv("OWNER_ID", "0"))
TZ = ZoneInfo(os.getenv("APP_TZ", "Asia/Tehran"))
QUOTES = {}
SELECTION = {}
CATALOG = {}
OPERATIONS = asyncio.Lock()
LOGGER = logging.getLogger(__name__)


def uid(event):
    return event.from_user.id


def admin(user):
    return user == OWNER or bool(db.one("SELECT 1 FROM admins WHERE uid=?", (user,)))


def provider(http):
    return SMSPool(http, db.setting("sms_key", os.getenv("SMSPOOL_API_KEY", "")))


def button(text, data, style=None):
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def keyboard(*layout):
    return InlineKeyboardMarkup(inline_keyboard=list(layout))


def dated(timestamp):
    return datetime.fromtimestamp(timestamp, TZ).strftime("%Y-%m-%d %H:%M")


async def catalog(http, kind):
    cached = CATALOG.get(kind)
    if cached and time.monotonic() - cached[0] < 300:
        return cached[1]
    result = await provider(http).request(f"/{kind}/retrieve_all", get=True)
    if not isinstance(result, list):
        raise ProviderError()
    items = sorted((int(row["ID"]), str(row["name"])) for row in result)
    items.sort(key=lambda item: item[1].casefold())
    CATALOG[kind] = (time.monotonic(), items)
    return items


def price_for_stars(price):
    rate = Decimal(db.setting("stars_rate", ""))
    margin = Decimal(db.setting("margin", "20"))
    return max(1, int((price * rate * (100 + margin) / 100).to_integral_value(rounding=ROUND_CEILING)))


async def menu(message):
    layout = [
        [button("خرید شماره", "catalog", "primary"), button("کیف پول", "wallet")],
        [button("سفارش‌ها", "orders:0"), button("تراکنش‌ها", "ledger:0")],
    ]
    if admin(uid(message)):
        layout.append([button("مدیریت", "admin")])
    await message.answer("شماره مجازی", reply_markup=keyboard(*layout))


router.message.register(menu, Command("start", "menu"))


async def show_catalog(message, http, user, page=0, edit=False):
    mode, search, service = SELECTION.get(user, ("service", "", None))
    try:
        values = await catalog(http, mode)
    except ProviderError:
        await message.answer("دریافت فهرست ممکن نشد. دوباره تلاش کن.")
        return
    matches = [(key, name) for key, name in values if search.casefold() in name.casefold()]
    start = page * 8
    rows = [[button(name[:55], f"sel:{mode}:{key}")] for key, name in matches[start:start + 8]]
    nav = []
    if page:
        nav.append(button("قبلی", f"page:{page - 1}"))
    if start + 8 < len(matches):
        nav.append(button("بعدی", f"page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([button("پاک کردن جست‌وجو", "searchreset"), button("انتخاب سرویس", "catalog")])
    label = "سرویس" if mode == "service" else "کشور"
    text = f"انتخاب {label} · برای جست‌وجو نام انگلیسی را بفرست."
    if search:
        text += f"\nجست‌وجو: {search}"
    if not matches:
        text += "\nنتیجه‌ای پیدا نشد."
    if edit:
        await message.edit_text(text, reply_markup=keyboard(*rows))
    else:
        await message.answer(text, reply_markup=keyboard(*rows))


@router.callback_query(F.data.in_({"catalog", "searchreset"}) | F.data.startswith("page:"))
async def list_callback(query, http):
    await query.answer()
    user = uid(query)
    if query.data == "catalog":
        SELECTION[user] = ("service", "", None)
    if query.data == "searchreset":
        mode, _, service = SELECTION.get(user, ("service", "", None))
        SELECTION[user] = (mode, "", service)
    page = int(query.data.split(":")[1]) if query.data.startswith("page:") else 0
    await show_catalog(query.message, http, user, page, edit=query.data.startswith("page:"))


@router.callback_query(F.data.startswith("sel:"))
async def select(query, http):
    await query.answer()
    _, kind, key = query.data.split(":")
    key = int(key)
    user = uid(query)
    if kind == "service":
        SELECTION[user] = ("country", "", key)
        await show_catalog(query.message, http, user)
        return
    _, _, service = SELECTION.get(user, ("service", "", None))
    if service is None:
        await query.message.answer("ابتدا سرویس را انتخاب کن.")
        return
    if db.setting("paused") == "1":
        await query.message.answer("فروش موقتاً متوقف است.")
        return
    try:
        price, count = await provider(http).quote(service, key)
        amount = price_for_stars(price)
        name = dict(await catalog(http, "service"))[service]
        country = dict(await catalog(http, "country"))[key]
    except Rejected:
        await query.message.answer("این ترکیب در حال حاضر موجود نیست.")
        return
    except (ProviderError, ArithmeticError, KeyError):
        await query.message.answer("قیمت موقتاً در دسترس نیست.")
        return
    order = secrets.token_hex(16)
    now = time.time()
    for expired in [key for key, value in QUOTES.items() if now > value[0]]:
        QUOTES.pop(expired, None)
    QUOTES[order] = (now + 90, user, service, key, f"{name} · {country}", price, amount)
    await query.message.answer(
        f"{name} · {country}\nموجودی: {count}\nقیمت: {amount} ⭐\nاعتبار قیمت: ۹۰ ثانیه",
        reply_markup=keyboard([button("تأیید خرید", f"buy:{order}", "success"),
                               button("لغو", "dismiss", "danger")]),
    )


@router.callback_query(F.data == "dismiss")
async def dismiss(query):
    await query.answer()
    await query.message.delete()


async def fulfill(http, order, table="orders"):
    started = order["created"] if table == "orders" else order["paid"]
    if time.time() - started >= 23 * 3600:
        state = "review" if table == "orders" else "payment_review"
        db.write(f"UPDATE {table} SET state=? WHERE id=?", (state, order["id"]))
        return
    try:
        code, phone = await provider(http).buy(order)
    except Rejected:
        if table == "orders":
            db.refund(order["id"], "failed", {"reserved"})
        else:
            db.write("UPDATE web_orders SET state='payment_review' WHERE id=?", (order["id"],))
        return
    except (ProviderError, KeyError):
        return
    db.write(f"UPDATE {table} SET state='pending',provider_id=?,phone=? WHERE id=?",
             (code, phone, order["id"]))


@router.callback_query(F.data.startswith("buy:"))
async def buy(query, http):
    await query.answer()
    order = query.data.split(":")[1]
    quote = QUOTES.get(order)
    if not quote or quote[1] != uid(query) or quote[0] < time.time():
        await query.message.answer("مهلت قیمت تمام شده است. دوباره سرویس و کشور را انتخاب کن.")
        return
    async with OPERATIONS:
        if not db.reserve(order, *quote[1:]):
            await query.message.answer("موجودی کیف پول، سقف خرید یا وضعیت فروش اجازهٔ ثبت سفارش نمی‌دهد.")
            return
        QUOTES.pop(order, None)
        await fulfill(http, db.one("SELECT * FROM orders WHERE id=?", (order,)))
        row = db.one("SELECT * FROM orders WHERE id=?", (order,))
    await query.message.answer(order_text(row),
                               reply_markup=keyboard([button("وضعیت سفارش", f"check:{order}")]))
    if row["state"] != "reserved":
        db.write("UPDATE orders SET notified=1 WHERE id=? AND state=?", (order, row["state"]))


STATES = {
    "pending": "در انتظار پیامک", "reserved": "در حال ثبت", "done": "تکمیل‌شده",
    "failed": "ثبت نشد؛ مبلغ برگشت", "refunded": "مبلغ برگشت", "expired": "منقضی",
    "review": "در انتظار بررسی مدیر",
}


def order_text(row):
    lines = [row["label"], f"وضعیت: {STATES.get(row['state'], row['state'])}"]
    if row["phone"]:
        lines.append("شماره: +" + row["phone"].lstrip("+"))
    if row["sms"]:
        lines.append("پیامک: " + row["sms"][:2000])
    return "\n".join(lines)


async def check_status(http, order, table="orders"):
    result = await provider(http).request("/sms/check", orderid=order["provider_id"])
    if not isinstance(result, dict):
        return
    status = str(result.get("status"))
    ident = order["id"]
    if status == "3":
        sms = str(result.get("full_sms") or result.get("sms") or "")
        if sms:
            notification = ",notified=0" if table == "orders" else ""
            db.write(f"UPDATE {table} SET state='done',sms=?{notification} WHERE id=?", (sms, ident))
    elif status in {"2", "5", "6"}:
        if table == "orders":
            if status == "6":
                db.refund(ident, "refunded", {"pending", "expired"})
            else:
                db.write("UPDATE orders SET state='expired',notified=0 WHERE id=? AND state='pending'", (ident,))
        else:
            db.write("UPDATE web_orders SET state='payment_review' WHERE id=?", (ident,))


@router.callback_query(F.data.regexp(r"^(check|cancel):[a-f0-9]{32}$"))
async def check(query, http):
    await query.answer()
    action, ident = query.data.split(":")
    user = uid(query)
    async with OPERATIONS:
        row = db.one("SELECT * FROM orders WHERE id=?", (ident,))
        if not row or (row["uid"] != user and not admin(user)):
            return
        try:
            if action == "cancel" and row["state"] in {"pending", "expired"}:
                result = await provider(http).request("/sms/cancel", orderid=row["provider_id"])
                if result.get("action") == "refunded":
                    db.refund(ident, "refunded", {"pending", "expired"})
                    with db.connection() as conn:
                        db.audit(conn, user, f"refund {ident}")
                else:
                    await check_status(http, row)
            elif row["state"] in {"pending", "expired"}:
                await check_status(http, row)
        except ProviderError:
            await query.message.answer("بررسی موقتاً ممکن نیست. بعداً دوباره تلاش کن.")
            return
        row = db.one("SELECT * FROM orders WHERE id=?", (ident,))
    if row["uid"] != user:
        await query.message.answer(f"{row['id']} · {STATES.get(row['state'], row['state'])}")
        return
    layout = []
    if row["state"] in {"pending", "expired"}:
        layout = [[button("بررسی", f"check:{ident}"), button("لغو و درخواست بازپرداخت", f"cancel:{ident}", "danger")]]
    await query.message.answer(order_text(row), reply_markup=keyboard(*layout) if layout else None)


@router.callback_query(F.data == "wallet")
async def wallet(query):
    await query.answer()
    with db.connection() as conn:
        amount = db.balance(conn, uid(query))
    await query.message.answer(f"موجودی کیف پول: {amount} ⭐",
                               reply_markup=keyboard(
                                   [button(f"{n} ⭐", f"top:{n}", "success") for n in (25, 50, 100, 250)],
                                   [button("تراکنش‌ها", "ledger:0")]))


@router.callback_query(F.data.in_({"top:25", "top:50", "top:100", "top:250"}))
async def invoice(query):
    await query.answer()
    amount = int(query.data.split(":")[1])
    token = secrets.token_hex(16)
    db.write("INSERT INTO invoices VALUES(?,?,?)", (token, uid(query), amount))
    await query.message.answer_invoice(
        title="شارژ کیف پول", description=f"افزایش موجودی به میزان {amount} استارز",
        payload=token, currency="XTR", prices=[LabeledPrice(label="شارژ", amount=amount)],
        provider_token="",
    )


def valid_invoice(user, data):
    return data.currency == "XTR" and db.one(
        "SELECT 1 FROM invoices WHERE id=? AND uid=? AND amount=?",
        (data.invoice_payload, user, data.total_amount),
    )


@router.pre_checkout_query()
async def checkout(query):
    if valid_invoice(uid(query), query):
        await query.answer(ok=True)
    else:
        await query.answer(ok=False, error_message="صورتحساب معتبر نیست. صورتحساب جدید بگیر.")


@router.message(F.successful_payment)
async def paid(message):
    payment = message.successful_payment
    async with OPERATIONS:
        inserted = 0
        if valid_invoice(uid(message), payment):
            inserted = db.write(
                "INSERT OR IGNORE INTO ledger(ref,uid,amount) VALUES(?,?,?)",
                ("stars:" + payment.telegram_payment_charge_id, uid(message), payment.total_amount),
            )
    if inserted:
        await message.answer(f"{payment.total_amount} ⭐ به کیف پول اضافه شد.")


@router.callback_query(F.data.regexp(r"^(orders|ledger|adminorders|audit|weborders):\d{1,5}$"))
async def history(query):
    await query.answer()
    kind, page = query.data.split(":")
    page = int(page)
    user = uid(query)
    if kind in {"adminorders", "audit", "weborders"} and not admin(user):
        return
    source = {"orders": "orders", "ledger": "ledger", "adminorders": "orders",
              "audit": "audit", "weborders": "web_orders"}[kind]
    private = kind in {"orders", "ledger"}
    args = (user, page * 8) if private else (page * 8,)
    records = db.rows(f"SELECT * FROM {source} " + ("WHERE uid=? " if private else "")
                      + "ORDER BY created DESC,rowid DESC LIMIT 9 OFFSET ?", args)
    lines = []
    buttons = []
    for row in records[:8]:
        stamp = dated(row["created"])
        if kind == "ledger":
            lines.append(f"{stamp} · {row['amount']:+} ⭐ · {row['ref'].split(':')[0]}")
        elif kind == "audit":
            lines.append(f"{stamp} · {row['uid']} · {row['event']}")
        elif kind == "weborders":
            lines.append(f"{stamp} · {row['id']} · {row['state']} · {row['amount']} · {row['reference'] or '—'}")
        else:
            lines.append(f"{stamp} · {row['label']} · {STATES.get(row['state'], row['state'])}"
                         + (f"\n{row['id']} · کاربر {row['uid']}" if not private else ""))
            buttons.append([button(f"سفارش {len(lines)}", f"check:{row['id']}")])
    nav = []
    if page:
        nav.append(button("قبلی", f"{kind}:{page - 1}"))
    if len(records) > 8:
        nav.append(button("بعدی", f"{kind}:{page + 1}"))
    if nav:
        buttons.append(nav)
    await query.message.answer("\n\n".join(lines) or "موردی ثبت نشده است.",
                               reply_markup=keyboard(*buttons) if buttons else None)


@router.callback_query(F.data == "admin")
async def admin_panel(query, http):
    await query.answer()
    user = uid(query)
    if not admin(user):
        return
    try:
        result = await provider(http).request("/request/balance")
        provider_balance = str(result.get("balance", "نامشخص"))
    except ProviderError:
        provider_balance = "اتصال برقرار نشد"
    layout = [
        [button("سفارش‌های ربات", "adminorders:0"), button("سفارش‌های وب", "weborders:0")],
        [button("سوابق مدیریت", "audit:0"), button("تنظیمات", "settings")],
    ]
    if user == OWNER:
        layout += [[button("دانلود بکاپ", "backup", "primary"), button("بازیابی بکاپ", "restore")],
                   [button("به‌روزرسانی", "update", "success"), button("وضعیت آپدیت", "update_status")]]
    await query.message.answer(f"موجودی SMSPool: {provider_balance}\nشناسهٔ تو: {user}",
                               reply_markup=keyboard(*layout))


@router.callback_query(F.data == "settings")
async def settings(query):
    await query.answer()
    if not admin(uid(query)):
        return
    text = (
        "/set margin 20 — درصد سود\n/set stars_rate 100 — تعداد استارز به ازای دلار\n"
        "/set limit 10 — سقف روزانهٔ سفارش هر کاربر\n/set paused 1 — توقف فروش (۰ برای بازگشایی)\n"
        "/cardapprove ORDER_ID — تأیید واریز بانکی پس از تطبیق\n"
        "/refund ORDER_ID — درخواست لغو و بازپرداخت سفارش تلگرام"
    )
    if uid(query) == OWNER:
        text += (
            "\n/admins — فهرست ادمین‌ها\n/adminadd USER_ID\n/admindel USER_ID\n"
            "/set sms_key KEY — کلید SMSPool\n/set now_key KEY — کلید NOWPayments\n"
            "/set now_secret SECRET — کلید IPN\n/set card 16_DIGITS NAME — کارت و صاحب حساب\n"
            "/set toman_rate 100000 — نرخ تومان به ازای دلار\n"
            "/reviewrefund ORDER_ID — برگشت اعتبار سفارش بلاتکلیف پس از بررسی پنل SMSPool"
        )
    await query.message.answer(text)


@router.message(Command("set"))
async def change_setting(message, command, http):
    user = uid(message)
    if not admin(user):
        return
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("نام تنظیم و مقدار را وارد کن.")
        return
    key, value = parts
    private = {"sms_key", "now_key", "now_secret", "card", "toman_rate"}
    if key in private and user != OWNER:
        return
    if key in {"sms_key", "now_key", "now_secret", "card"}:
        try:
            await message.delete()
        except TelegramAPIError:
            pass
    if key in {"sms_key", "now_key", "now_secret"}:
        if not re.fullmatch(r"[!-~]{12,256}", value):
            await message.answer("قالب کلید معتبر نیست.")
            return
        if key == "sms_key":
            if db.one("SELECT 1 FROM orders WHERE state IN ('reserved','pending','review') OR (state='expired' AND created>unixepoch()-86400)") or db.one(
                "SELECT 1 FROM web_orders WHERE state IN ('paid','pending')"
            ):
                await message.answer("ابتدا سفارش‌های باز را در حساب فعلی بررسی کن.")
                return
            try:
                status = await SMSPool(http, value).request("/request/balance")
                if "balance" not in status:
                    raise ProviderError()
            except ProviderError:
                await message.answer("کلید با SMSPool تأیید نشد.")
                return
        if key == "now_key":
            try:
                async with http.get("https://api.nowpayments.io/v1/merchant/coins",
                                    headers={"x-api-key": value}) as response:
                    if response.status != 200:
                        raise ProviderError()
            except (ProviderError, TimeoutError, OSError):
                await message.answer("کلید NOWPayments تأیید نشد.")
                return
    elif key == "card":
        if not re.fullmatch(r"[0-9]{16} .{2,80}", value):
            await message.answer("شمارهٔ ۱۶ رقمی و نام صاحب کارت را وارد کن.")
            return
    elif key in {"margin", "stars_rate", "toman_rate", "limit", "paused"}:
        bounds = {"margin": (0, 1000), "stars_rate": (1, 10000), "toman_rate": (1, 100000000),
                  "limit": (1, 1000), "paused": (0, 1)}
        low, high = bounds[key]
        if not re.fullmatch(r"[0-9]{1,9}", value) or not low <= int(value) <= high:
            await message.answer(f"عدد بین {low} و {high} وارد کن.")
            return
    else:
        await message.answer("تنظیم شناخته نشد.")
        return
    async with OPERATIONS:
        if key in {"now_key", "now_secret"} and db.one(
            "SELECT 1 FROM web_orders WHERE method='crypto' AND state IN ('creating','crypto') "
            "AND created>unixepoch()-172800"
        ):
            await message.answer("تا تعیین تکلیف فاکتورهای رمزارزی باز، کلید فعلی را نگه دار.")
            return
        with db.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
            db.audit(conn, user, f"setting {key}")
    await message.answer("تنظیم ذخیره شد.")


@router.message(Command("admins", "adminadd", "admindel"))
async def admins(message, command):
    if uid(message) != OWNER:
        return
    if command.command == "admins":
        entries = [str(row["uid"]) for row in db.rows("SELECT uid FROM admins ORDER BY uid LIMIT 100")]
        await message.answer("\n".join(entries) or "ادمین دیگری ثبت نشده است.")
        return
    value = command.args or ""
    if not re.fullmatch(r"[1-9][0-9]{0,15}", value) or int(value) == OWNER:
        await message.answer("شناسهٔ عددی یک کاربر دیگر را وارد کن.")
        return
    sql = "INSERT OR IGNORE INTO admins VALUES(?)" if command.command == "adminadd" else "DELETE FROM admins WHERE uid=?"
    with db.connection() as conn:
        conn.execute(sql, (int(value),))
        db.audit(conn, OWNER, f"{command.command} {value}")
    await message.answer("فهرست ادمین‌ها به‌روز شد.")


@router.message(Command("cardapprove"))
async def card_approval(message, command):
    from shop import approve_card

    user = uid(message)
    if not admin(user):
        return
    ident = command.args or ""
    if not re.fullmatch(r"[a-f0-9]{48}", ident):
        await message.answer("شناسهٔ سفارش وب را وارد کن.")
        return
    async with OPERATIONS:
        changed = approve_card(ident, user)
    await message.answer("واریز ثبت شد." if changed else "سفارش در انتظار تأیید واریز پیدا نشد.")


@router.message(Command("refund"))
async def admin_refund(message, command):
    if not admin(uid(message)):
        return
    ident = command.args or ""
    if not re.fullmatch(r"[a-f0-9]{32}", ident):
        await message.answer("شناسهٔ سفارش را وارد کن.")
        return
    await message.answer("درخواست لغو را تأیید کن.",
                         reply_markup=keyboard([button("لغو سفارش و درخواست بازپرداخت", f"cancel:{ident}", "danger")]))


@router.message(Command("reviewrefund"))
async def review_refund(message, command):
    ident = command.args or ""
    if uid(message) != OWNER or not re.fullmatch(r"[a-f0-9]{32}", ident):
        return
    await message.answer(
        "فقط پس از بررسی پنل SMSPool و اطمینان از اینکه شماره صادر نشده یا مبلغ برگشته، تأیید کن.",
        reply_markup=keyboard([button("برگشت اعتبار", f"rr:{ident}", "danger")]),
    )


@router.callback_query(F.data.regexp(r"^rr:[a-f0-9]{32}$"))
async def confirm_review_refund(query):
    await query.answer()
    if uid(query) != OWNER:
        return
    ident = query.data.split(":")[1]
    async with OPERATIONS:
        changed = db.refund(ident, "refunded", {"review"})
        if changed:
            with db.connection() as conn:
                db.audit(conn, OWNER, f"manual refund {ident}")
    await query.message.answer("اعتبار برگشت." if changed else "سفارش بلاتکلیف پیدا نشد.")


@router.callback_query(F.data.in_({"backup", "restore", "update", "update_confirm", "update_status"}))
async def maintenance(query):
    await query.answer()
    if uid(query) != OWNER:
        return
    action = query.data
    if action == "update":
        await query.message.answer("آخرین نسخهٔ منتشرشده روی VPS نصب شود؟",
                                   reply_markup=keyboard([button("نصب نسخه", "update_confirm", "danger")]))
        return
    if action == "update_confirm":
        try:
            (db.DATA / "update.request").touch(exist_ok=False)
        except FileExistsError:
            pass
        await query.message.answer("درخواست ثبت شد. نتیجه را از «وضعیت آپدیت» ببین.")
        return
    if action == "update_status":
        path = db.DATA / "update.status"
        await query.message.answer(path.read_text()[:1000] if path.exists() else "هنوز نتیجه‌ای ثبت نشده است.")
        return
    key = os.getenv("BACKUP_KEY")
    if not key:
        await query.message.answer("ابتدا BACKUP_KEY را در تنظیمات VPS وارد کن.")
        return
    if action == "restore":
        await query.message.answer("فایل .vsbackup را بفرست، سپس جایگزینی اطلاعات فعلی را تأیید کن.")
        return
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "backup.db"
        db.backup(path)
        payload = Fernet(key.encode()).encrypt(path.read_bytes())
    if len(payload) > 19_000_000:
        await query.message.answer("بکاپ از سقف بازیابی تلگرام بزرگ‌تر است. از روش سرور در README استفاده کن.")
        return
    await query.message.answer_document(BufferedInputFile(payload, filename=f"virtualsms-{int(time.time())}.vsbackup"))


RESTORE = {}


@router.message(F.document)
async def upload_backup(message):
    document = message.document
    if uid(message) != OWNER or not (document.file_name or "").endswith(".vsbackup"):
        return
    if not document.file_size or document.file_size > 19_000_000:
        await message.answer("اندازهٔ فایل قابل قبول نیست.")
        return
    nonce = secrets.token_hex(8)
    RESTORE.clear()
    RESTORE[nonce] = (document.file_id, time.monotonic() + 300)
    await message.answer("بازیابی، سفارش‌ها و موجودی‌های فعلی سرور را با نسخهٔ داخل فایل جایگزین می‌کند.",
                         reply_markup=keyboard([button("تأیید جایگزینی", f"restore:{nonce}", "danger"),
                                                button("لغو", "dismiss")]))


@router.callback_query(F.data.startswith("restore:"))
async def restore_backup(query, bot):
    await query.answer()
    if uid(query) != OWNER:
        return
    item = RESTORE.pop(query.data.split(":")[1], None)
    if not item or item[1] < time.monotonic() or not os.getenv("BACKUP_KEY"):
        await query.message.answer("فایل منقضی شده یا کلید بازیابی تنظیم نیست.")
        return
    try:
        stream = await bot.download(item[0])
        payload = Fernet(os.environ["BACKUP_KEY"].encode()).decrypt(stream.read())
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "restore.db"
            path.write_bytes(payload)
            async with OPERATIONS:
                previous = db.DATA / f"before-restore-{time.time_ns()}.db"
                db.backup(previous)
                db.restore(path)
                QUOTES.clear()
                CATALOG.clear()
                SELECTION.clear()
                with db.connection() as conn:
                    db.audit(conn, OWNER, "restore database")
    except (InvalidToken, ValueError, OSError, TelegramAPIError, db.sqlite3.Error):
        await query.message.answer("بازیابی تأیید نشد. فایل و کلید بکاپ را بررسی کن.")
        return
    await query.message.answer("بازیابی انجام شد. نسخهٔ پیش از بازیابی روی VPS ذخیره شد.")


@router.message(Command("paysupport"))
async def support(message):
    contact = os.getenv("SUPPORT_USERNAME", "")
    if contact:
        await message.answer(f"پشتیبانی پرداخت: {contact}\nشناسهٔ سفارش و شرح مشکل را بفرست.")
    else:
        await message.answer("شناسهٔ سفارش و شرح مشکل را برای مالک ربات بفرست.")


@router.message(F.text & ~F.text.startswith("/"))
async def search(message, http):
    user = uid(message)
    if user in SELECTION:
        mode, _, service = SELECTION[user]
        SELECTION[user] = (mode, message.text[:80], service)
        await show_catalog(message, http, user)


async def worker(bot, http):
    while True:
        try:
            for table, state in (("orders", "reserved"), ("web_orders", "paid")):
                for row in db.rows(f"SELECT id FROM {table} WHERE state=? ORDER BY created LIMIT 8", (state,)):
                    async with OPERATIONS:
                        order = db.one(f"SELECT * FROM {table} WHERE id=? AND state=?", (row["id"], state))
                        if order:
                            await fulfill(http, order, table)
            for table in ("orders", "web_orders"):
                pending = db.rows(f"SELECT id FROM {table} WHERE state='pending' ORDER BY random() LIMIT 12")
                for row in pending:
                    async with OPERATIONS:
                        order = db.one(f"SELECT * FROM {table} WHERE id=? AND state='pending'", (row["id"],))
                        if not order:
                            continue
                        try:
                            await check_status(http, order, table)
                        except ProviderError:
                            continue
            for row in db.rows("SELECT * FROM orders WHERE notified=0 AND state NOT IN ('reserved') LIMIT 20"):
                try:
                    await bot.send_message(row["uid"], order_text(row),
                                           reply_markup=keyboard([button("وضعیت سفارش", f"check:{row['id']}")]))
                except TelegramAPIError:
                    pass
                db.write("UPDATE orders SET notified=1 WHERE id=? AND state=?", (row["id"], row["state"]))
        except Exception as error:
            LOGGER.error("Order worker error: %s", type(error).__name__)
        await asyncio.sleep(15)


async def main():
    from shop import make_app

    if OWNER <= 0:
        raise SystemExit("Set OWNER_ID")
    os.umask(0o077)
    db.init()
    if os.getenv("BACKUP_KEY"):
        Fernet(os.environ["BACKUP_KEY"].encode())
    logging.basicConfig(level=logging.WARNING)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    async with Bot(os.environ["BOT_TOKEN"]) as bot, ClientSession(timeout=ClientTimeout(total=10)) as http:
        await bot.get_me()
        if (await bot.get_webhook_info()).url:
            raise SystemExit("Telegram webhook must be removed before running long polling")
        runner = web.AppRunner(make_app(http), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, os.getenv("LISTEN_HOST", "127.0.0.1"), int(os.getenv("LISTEN_PORT", "8080"))).start()
        task = asyncio.create_task(worker(bot, http))
        try:
            await dispatcher.start_polling(bot, http=http, close_bot_session=False, handle_as_tasks=True, tasks_concurrency_limit=64)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await runner.cleanup()
