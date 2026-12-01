import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from decimal import Decimal, ROUND_CEILING
from urllib.parse import urlparse

from aiohttp import ClientError, web

import store as db
from bot import OPERATIONS, catalog, provider
from provider import ProviderError


HTTP = web.AppKey("http")
BASE = os.getenv("WEB_BASE_URL", "").rstrip("/")
WEB_STATES = {
    "quote": "در انتظار انتخاب روش پرداخت", "card": "در انتظار واریز",
    "card_review": "رسید در انتظار بررسی", "creating": "در حال ایجاد فاکتور",
    "crypto": "در انتظار پرداخت رمزارزی", "paid": "پرداخت دریافت شد",
    "pending": "در انتظار پیامک", "done": "تکمیل‌شده",
    "payment_review": "نیازمند پیگیری با پشتیبانی",
}
ESC = html.escape


def page(title, content):
    return web.Response(
        text=f"""<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{ESC(title)}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f5f8;color:#182133;font:1rem/1.8 system-ui,sans-serif}}
main{{margin:8vh auto;padding:1.75rem;background:white;border-radius:20px;max-width:min(38rem,94vw);box-shadow:0 12px 40px #18213314}}
h1{{line-height:1.4;margin-top:0}}label,select,input{{display:block;width:100%}}
select,input,button,.action{{font:inherit;padding:.45rem .8rem;border:1px solid #bbc6d8;border-radius:8px;margin:.3rem 0 1rem}}
button,.action{{background:#174bb9;color:white;cursor:pointer;text-decoration:none;display:inline-block}}
a{{color:#174bb9}}code{{overflow-wrap:anywhere;user-select:all;display:inline-block}}output{{white-space:pre-wrap}}
</style><main><h1>{ESC(title)}</h1>{content}</main></html>""",
        content_type="text/html",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                 "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"},
    )


def order_url(ident):
    return "/o/" + ident


def require_origin(request):
    if request.headers.get("Origin") != BASE:
        raise web.HTTPForbidden()


async def home(request):
    if db.setting("paused") == "1":
        return page("فروش متوقف است", "<p>بعداً دوباره مراجعه کن.</p>")
    try:
        services = await catalog(request.app[HTTP], "service")
        countries = await catalog(request.app[HTTP], "country")
    except ProviderError:
        return page("فهرست موقتاً در دسترس نیست", "<a href='/'>تلاش دوباره</a>")
    service_options = "".join(f'<option value="{ident}">{ESC(name)}</option>' for ident, name in services)
    country_options = "".join(f'<option value="{ident}">{ESC(name)}</option>' for ident, name in countries)
    return page("خرید شماره مجازی", f"""
<form method="post" action="/quote">
<label>سرویس<select name="service" required>{service_options}</select></label>
<label>کشور<select name="country" required>{country_options}</select></label>
<button>بررسی قیمت و موجودی</button></form>""")


async def quote(request):
    require_origin(request)
    if db.setting("paused") == "1":
        raise web.HTTPServiceUnavailable()
    data = await request.post()
    http = request.app[HTTP]
    try:
        service, country = int(data["service"]), int(data["country"])
        label = dict(await catalog(http, "service"))[service] + " · " + dict(await catalog(http, "country"))[country]
        price, _ = await provider(http).quote(service, country)
        margin = Decimal(db.setting("margin", "20"))
        amount = max(Decimal(".01"), (price * (100 + margin) / 100).quantize(Decimal(".01"), rounding=ROUND_CEILING))
    except (ProviderError, KeyError, ValueError, ArithmeticError):
        return page("قیمت یا موجودی در دسترس نیست", "<a href='/'>انتخاب دوباره</a>")
    ident = secrets.token_hex(24)
    db.write("INSERT INTO web_orders(id,service,country,label,provider_price,amount,method,state) "
             "VALUES(?,?,?,?,?,?,'','quote')", (ident, service, country, label, str(price), str(amount)))
    raise web.HTTPSeeOther(order_url(ident))


def get_order(request):
    row = db.one("SELECT * FROM web_orders WHERE id=?", (request.match_info["ident"],))
    if not row:
        raise web.HTTPNotFound()
    return row


async def show_order(request):
    row = get_order(request)
    ident, state = row["id"], row["state"]
    text = f"<p>{ESC(row['label'])}<br>وضعیت: {ESC(WEB_STATES.get(state, state))}</p>"
    text += "<p>برای پیگیری، آدرس همین صفحه را نگه دار و در اختیار دیگران قرار نده.</p>"
    if row["phone"]:
        text += f"<p>شماره: <code dir='ltr'>+{ESC(row['phone'].lstrip('+'))}</code></p>"
    if row["sms"]:
        text += f"<p>پیامک: <output>{ESC(row['sms'])}</output></p>"
    if state == "quote":
        card, rate = db.setting("card"), db.setting("toman_rate")
        actions = []
        if card and rate:
            toman = int((Decimal(row["amount"]) * Decimal(rate)).to_integral_value(rounding=ROUND_CEILING))
            actions.append(f'<button name="method" value="card">کارت‌به‌کارت · {toman:,} تومان</button>')
        if db.setting("now_key") and db.setting("now_secret"):
            actions.append(f'<button name="method" value="crypto">NOWPayments · {ESC(row["amount"])} USD</button>')
        if time.time() - row["created"] >= 120:
            text += "<p>مهلت قیمت تمام شده است.</p><a href='/'>قیمت جدید</a>"
        else:
            text += f'<form method="post" action="{order_url(ident)}/pay">{" ".join(actions)}</form>' if actions else "<p>درگاهی فعال نیست.</p>"
    if state == "card" and time.time() - row["created"] >= 86400:
        text += "<p>مهلت ثبت رسید تمام شده است. اگر واریز کرده‌ای با پشتیبانی تماس بگیر.</p>"
    elif state == "card":
        number, name = row["payment_target"].split(" ", 1)
        text += (f"<p>مبلغ: {int(row['amount']):,} تومان<br>شمارهٔ کارت: <code dir='ltr'>{ESC(number)}</code>"
                 f"<br>صاحب کارت: {ESC(name)}</p>"
                 f'<form method="post" action="{order_url(ident)}/receipt"><label>شماره پیگیری بانکی'
                 '<input name="reference" inputmode="numeric" pattern="[0-9]{6,30}" required></label>'
                 '<button>ثبت رسید</button></form>')
    if state == "crypto" and row["payment_target"]:
        text += f'<a class="action" rel="noreferrer" href="{ESC(row["payment_target"], quote=True)}">پرداخت در NOWPayments</a>'
    if state in {"card_review", "crypto", "paid", "pending"}:
        text += f"<p><a href='{order_url(ident)}'>به‌روزرسانی وضعیت</a></p>"
    if state == "payment_review":
        contact = ESC(os.getenv("SUPPORT_USERNAME", ""))
        text += f"<p>با پشتیبانی {contact} تماس بگیر و شناسهٔ سفارش را ارائه کن.</p><code>{ident}</code>"
    return page("وضعیت سفارش", text)


async def choose_payment(request):
    require_origin(request)
    row = get_order(request)
    ident = row["id"]
    method = (await request.post()).get("method")
    async with OPERATIONS:
        if db.setting("paused") == "1" or row["state"] != "quote" or time.time() - row["created"] >= 120:
            raise web.HTTPConflict()
        if method == "card":
            card, rate = db.setting("card"), db.setting("toman_rate")
            if not card or not rate:
                raise web.HTTPServiceUnavailable()
            toman = (Decimal(row["amount"]) * Decimal(rate)).to_integral_value(rounding=ROUND_CEILING)
            db.write("UPDATE web_orders SET method='card',state='card',amount=?,payment_target=? "
                     "WHERE id=? AND state='quote'", (str(toman), card, ident))
        elif method == "crypto":
            key = db.setting("now_key")
            if not key or not db.setting("now_secret"):
                raise web.HTTPServiceUnavailable()
            changed = db.write("UPDATE web_orders SET method='crypto',state='creating' WHERE id=? AND state='quote'", (ident,))
            if changed:
                try:
                    async with request.app[HTTP].post(
                        "https://api.nowpayments.io/v1/invoice", headers={"x-api-key": key},
                        json={"price_amount": float(row["amount"]), "price_currency": "usd", "order_id": ident,
                              "ipn_callback_url": BASE + "/ipn", "success_url": BASE + order_url(ident),
                              "cancel_url": BASE + order_url(ident)}, allow_redirects=False,
                    ) as response:
                        response.raise_for_status()
                        target = (await response.json())["invoice_url"]
                        parsed = urlparse(target)
                        if parsed.scheme != "https" or parsed.hostname not in {"nowpayments.io", "www.nowpayments.io"}:
                            raise ValueError()
                    db.write("UPDATE web_orders SET state='crypto',payment_target=? WHERE id=? AND state='creating'", (target, ident))
                except (ValueError, KeyError, OSError, TimeoutError, ClientError):
                    db.write("UPDATE web_orders SET state='payment_review' WHERE id=? AND state='creating'", (ident,))
        else:
            raise web.HTTPBadRequest()
    raise web.HTTPSeeOther(order_url(ident))


async def receipt(request):
    require_origin(request)
    row = get_order(request)
    ref = (await request.post()).get("reference", "")
    if not re.fullmatch(r"[0-9]{6,30}", ref):
        raise web.HTTPBadRequest()
    try:
        db.write("UPDATE web_orders SET reference=?,state='card_review' WHERE id=? AND state='card' AND created>unixepoch()-86400",
                 (ref, row["id"]))
    except db.sqlite3.IntegrityError:
        return page("این شماره پیگیری قبلاً ثبت شده است", f"<a href='{order_url(row['id'])}'>بازگشت</a>")
    raise web.HTTPSeeOther(order_url(row["id"]))


def signature(data, secret):
    normalized = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(secret.encode(), normalized.encode(), hashlib.sha512).hexdigest()


async def ipn(request):
    try:
        data = await request.json()
    except (ValueError, TypeError):
        raise web.HTTPBadRequest() from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    secret = db.setting("now_secret")
    supplied = request.headers.get("x-nowpayments-sig", "")
    if not secret or not re.fullmatch(r"[a-fA-F0-9]{128}", supplied) or not hmac.compare_digest(signature(data, secret), supplied.lower()):
        raise web.HTTPForbidden()
    if data.get("payment_status") != "finished":
        return web.Response(text="OK")
    ident = data.get("order_id")
    row = db.one("SELECT * FROM web_orders WHERE id=? AND method='crypto'", (str(ident),))
    if not row:
        raise web.HTTPNotFound()
    try:
        expected = Decimal(row["amount"])
        amount = Decimal(str(data["price_amount"]))
        if amount != expected or str(data["price_currency"]).lower() != "usd":
            raise ValueError()
    except (ValueError, KeyError, ArithmeticError):
        raise web.HTTPBadRequest() from None
    async with OPERATIONS:
        db.write("UPDATE web_orders SET state='paid',paid=unixepoch() WHERE id=? AND state IN ('creating','crypto','payment_review') AND paid IS NULL", (ident,))
    return web.Response(text="OK")


def approve_card(ident, actor):
    with db.connection() as conn:
        changed = conn.execute("UPDATE web_orders SET state='paid',paid=unixepoch() "
                               "WHERE id=? AND state='card_review'", (ident,)).rowcount
        if changed:
            db.audit(conn, actor, f"card approved {ident}")
        return bool(changed)


def make_app(http):
    app = web.Application(client_max_size=32_768)
    app[HTTP] = http
    app.router.add_get("/healthz", health)
    if BASE:
        parsed = urlparse(BASE)
        if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.params or parsed.query or parsed.fragment:
            raise ValueError("WEB_BASE_URL must be an HTTPS origin")
        prefix = r"/o/{ident:[a-f0-9]{48}}"
        app.router.add_get("/", home)
        app.router.add_post("/quote", quote)
        app.router.add_get(prefix, show_order)
        app.router.add_post(prefix + "/pay", choose_payment)
        app.router.add_post(prefix + "/receipt", receipt)
        app.router.add_post("/ipn", ipn)
    return app


async def health(request):
    db.one("SELECT 1")
    return web.Response(text="ok")
