import os
import json
import logging
from html import escape
from urllib.parse import quote

import httpx
from telegram import KeyboardButton, ReplyKeyboardMarkup, WebAppInfo
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters
from storage import (con, init_db, add_customer, add_plan, list_plans, create_order, get_order,
                     get_order_raw, set_receipt, set_order_status, save_service, list_orders)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("pasargad")


def env(name, default=""):
    return os.getenv(name, "").strip() or default


TOKEN = env("BOT_TOKEN")
ADMIN = int(env("ADMIN_ID", "5161088466"))
CARD = env("PAYMENT_CARD")
HOLDER = env("PAYMENT_HOLDER")
WINDOW = int(env("PAYMENT_WINDOW_MINUTES", "30"))
API_KEY = env("TISHTAR_API_KEY")
API = env("TISHTAR_API_BASE", "https://tishtar.site/api/v1").rstrip("/")
DAYS = int(env("DEFAULT_DAYS", "30"))
DEVICES = int(env("DEFAULT_DEVICES", "1"))
WEBAPP_URL = env("WEBAPP_URL")
SUPPORT = env("SUPPORT_USERNAME").lstrip("@")

STATUS = {
    "awaiting_receipt": "در انتظار رسید",
    "receipt_submitted": "در حال بررسی",
    "provisioning": "در حال ساخت",
    "delivered": "تحویل شده",
    "rejected": "رد شده",
    "expired": "منقضی شده",
    "provision_failed": "در حال پیگیری",
}


def plans():
    return sorted(list_plans(), key=lambda p: p["price_toman"])


def label(p):
    return f"\u200f{p['name']} | {p['gb']} گیگ | {p['price_toman']:,} تومان"


def menu():
    return InlineKeyboardMarkup([
        [Btn("🛍 مشاهده بسته‌ها", callback_data="plans")],
        [Btn("📦 سفارش‌های من", callback_data="myorders")],
        [Btn("☎️ پشتیبانی", callback_data="support")],
    ])


def plans_view():
    ps = plans()
    rows = [[Btn(label(p), callback_data=f"buy:{p['id']}")] for p in ps]
    text = "یک بسته انتخاب کن:" if ps else "فعلاً بسته فعالی ثبت نشده است."
    rows.append([Btn("بازگشت", callback_data="home")])
    return text, InlineKeyboardMarkup(rows)


def shop_keyboard():
    ps = plans()
    if not WEBAPP_URL or not ps:
        return None

    data = json.dumps(
        [[p["id"], p["name"], p["gb"], p["price_toman"]] for p in ps],
        ensure_ascii=False,
        separators=(",", ":")
    )
    sep = "&" if "?" in WEBAPP_URL else "?"
    button = KeyboardButton(
        "🛍 فروشگاه",
        web_app=WebAppInfo(f"{WEBAPP_URL}{sep}p={quote(data, safe='')}")
    )
    return ReplyKeyboardMarkup([[button]], resize_keyboard=True, is_persistent=True)


def orders_text(uid):
    rows = list_orders(uid, 10)
    if not rows:
        return "هنوز سفارشی ثبت نکرده‌ای."
    return "سفارش‌های اخیر شما:\n" + "\n".join(
        f"#{o['id']} — {o['plan_name']} — {STATUS.get(o['status'], o['status'])}"
        for o in rows
    )


def support_text():
    return f"پشتیبانی: @{SUPPORT}" if SUPPORT else "راه پشتیبانی تنظیم نشده است."


def make_order(user, plan_id, c):
    if not CARD or not HOLDER:
        return "اطلاعات پرداخت هنوز تنظیم نشده است."

    try:
        add_customer(user.id, user.full_name or "", user.username or "")
        oid = create_order(user.id, plan_id, WINDOW)
    except ValueError:
        return "این بسته دیگر موجود نیست. دوباره /start بزن."

    o = get_order(oid)
    c.user_data["pending_receipt_order"] = oid

    return (
        f"سفارش #{oid}\n"
        f"بسته: {escape(o['plan_name'])} | {o['gb']} گیگ\n"
        f"مبلغ: {o['price_toman']:,} تومان\n\n"
        f"شماره کارت:\n<code>{escape(CARD)}</code>\n"
        f"به نام: {escape(HOLDER)}\n\n"
        f"مهلت پرداخت: {WINDOW} دقیقه\n"
        f"پس از پرداخت، تصویر رسید را ارسال کن."
    )


async def start(u, c):
    x = u.effective_user
    add_customer(x.id, x.full_name or "", x.username or "")

    await u.effective_message.reply_text(
        "سلام! به PASARGAD VPN خوش آمدی.\nاز منوی زیر استفاده کن:",
        reply_markup=menu()
    )

    kb = shop_keyboard()
    if kb:
        await u.effective_message.reply_text(
            "برای باز کردن فروشگاه، دکمه پایین صفحه را بزن 👇",
            reply_markup=kb
        )
    elif x.id == ADMIN:
        await u.effective_message.reply_text(
            "برای نمایش فروشگاه، WEBAPP_URL را تنظیم کن و حداقل یک بسته بساز."
        )


async def cmd_plans(u, c):
    text, kb = plans_view()
    await u.effective_message.reply_text(text, reply_markup=kb)


async def cmd_myvpn(u, c):
    with con() as x:
        rows = x.execute(
            "SELECT o.id, o.plan_name, s.subscription_url "
            "FROM services s JOIN orders o ON o.id = s.order_id "
            "WHERE o.customer_id = ? ORDER BY o.id DESC LIMIT 10",
            (u.effective_user.id,)
        ).fetchall()

    text = "\n\n".join(
        f"#{r['id']} — {r['plan_name']}\n{r['subscription_url']}"
        for r in rows
    )
    await u.effective_message.reply_text(text or "هنوز سرویسی نداری.", reply_markup=menu())


async def cmd_support(u, c):
    await u.effective_message.reply_text(support_text(), reply_markup=menu())


async def user_cb(u, c):
    q = u.callback_query
    await q.answer()
    d = q.data or ""

    if d == "home":
        await q.edit_message_text("منوی اصلی PASARGAD VPN", reply_markup=menu())
    elif d == "plans":
        text, kb = plans_view()
        await q.edit_message_text(text, reply_markup=kb)
    elif d == "myorders":
        await q.edit_message_text(orders_text(q.from_user.id), reply_markup=menu())
    elif d == "support":
        await q.edit_message_text(support_text(), reply_markup=menu())
    elif d.startswith("buy:"):
        await q.edit_message_text(
            make_order(q.from_user, int(d.split(":")[1]), c),
            parse_mode="HTML"
        )


async def web_order(u, c):
    data = u.effective_message.web_app_data.data
    if not data or not data.isdecimal():
        return
    await u.effective_message.reply_text(
        make_order(u.effective_user, int(data), c),
        parse_mode="HTML"
    )


async def receipt(u, c):
    user = u.effective_user
    msg = u.effective_message

    oid = c.user_data.get("pending_receipt_order") or next(
        (o["id"] for o in list_orders(user.id, 10) if o["status"] == "awaiting_receipt"),
        None
    )

    if not oid:
        await msg.reply_text(
            "سفارشی در انتظار رسید نداری. اول یک بسته انتخاب کن.",
            reply_markup=menu()
        )
        return

    o = get_order(oid)
    c.user_data.pop("pending_receipt_order", None)

    if not o or o["status"] != "awaiting_receipt":
        await msg.reply_text(
            "مهلت این سفارش تمام شده است. اگر پرداخت کرده‌ای، به پشتیبانی پیام بده.\n"
            + support_text()
        )
        return

    photo = msg.photo[-1].file_id
    kb = InlineKeyboardMarkup([[
        Btn("تأیید و ساخت کانفیگ", callback_data=f"admin:approve:{oid}"),
        Btn("رد رسید", callback_data=f"admin:reject:{oid}")
    ]])

    set_receipt(oid, photo)

    await c.bot.send_photo(
        ADMIN,
        photo,
        reply_markup=kb,
        caption=(
            f"رسید سفارش #{oid}\n"
            f"کاربر: {user.full_name}\n"
            f"بسته: {o['plan_name']}\n"
            f"مبلغ: {o['price_toman']:,} تومان"
        )
    )

    await msg.reply_text(
        "🎉 رسید شما دریافت شد.\n\n"
        "⏳ پس از تأیید پرداخت، لینک اشتراک به همین گفت‌وگو ارسال می‌شود."
    )


def find_link(v):
    if isinstance(v, dict):
        for k in ("subscription_url", "subscription_link", "sub_url",
                  "config_url", "config_link", "link", "url"):
            x = v.get(k)
            if isinstance(x, str) and x.startswith(("http://", "https://")):
                return x
        v = list(v.values())

    if isinstance(v, list):
        for x in v:
            found = find_link(x)
            if found:
                return found

    return None


async def provision(o):
    if not API_KEY:
        raise RuntimeError("TISHTAR_API_KEY is missing")

    body = {
        "name": f"PASARGAD-{o['customer_id']}-{o['id']}",
        "gb": int(o["gb"]),
        "days": DAYS,
        "devices": DEVICES,
        "start_on_first_use": True,
        "note": f"PASARGAD order #{o['id']}"
    }
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Accept": "application/json",
        "Idempotency-Key": f"pasargad-order-{o['id']}"
    }

    async with httpx.AsyncClient(timeout=35) as client:
        r = await client.post(f"{API}/configs", json=body, headers=headers)

    if r.status_code >= 400:
        raise RuntimeError(f"API HTTP {r.status_code}: {r.text[:300]}")

    data = r.json()
    link = find_link(data)
    if not link:
        raise RuntimeError("No subscription link in API response")

    config_id = str(data.get("id", "")) if isinstance(data, dict) else ""
    save_service(o["id"], config_id, link, str(data)[:4000])
    return link


async def admin_cb(u, c):
    q = u.callback_query

    if q.from_user.id != ADMIN:
        await q.answer("دسترسی ندارید.", show_alert=True)
        return

    _, action, sid = q.data.split(":")
    oid = int(sid)
    o = get_order_raw(oid)

    allowed = ("receipt_submitted",) if action == "reject" else ("receipt_submitted", "provision_failed")
    if not o or o["status"] not in allowed:
        await q.answer("این سفارش قابل تغییر نیست.", show_alert=True)
        return

    await q.answer()

    if action == "reject":
        set_order_status(oid, "rejected")
        await q.edit_message_caption(caption=f"سفارش #{oid}: رسید رد شد.")
        await c.bot.send_message(
            o["customer_id"],
            f"رسید سفارش #{oid} رد شد.\n{support_text()}"
        )
        return

    set_order_status(oid, "provisioning")

    try:
        await q.edit_message_caption(caption=f"سفارش #{oid}: در حال ساخت کانفیگ…")
        link = await provision(o)
    except Exception:
        log.exception("provision failed order=%s", oid)
        set_order_status(oid, "provision_failed")
        retry = InlineKeyboardMarkup([[
            Btn("🔄 تلاش دوباره", callback_data=f"admin:approve:{oid}")
        ]])
        await q.edit_message_caption(
            caption=f"سفارش #{oid}: ساخت کانفیگ ناموفق بود. خطا در Console است.",
            reply_markup=retry
        )
        return

    set_order_status(oid, "delivered")

    await c.bot.send_message(
        o["customer_id"],
        f"پرداخت تأیید شد و سرویس ساخته شد ✅\n\n"
        f"لینک اشتراک:\n{link}\n\n"
        f"حجم: {o['gb']} گیگابایت\n"
        f"اعتبار: {DAYS} روز\n"
        f"دستگاه مجاز: {DEVICES}\n\n"
        "📱 آموزش اتصال:\n"
        "۱. برنامه Hiddify را نصب کن\n"
        "۲. لینک بالا را کپی کن\n"
        "۳. در برنامه + و بعد «افزودن از کلیپ‌بورد» را بزن\n"
        "۴. دکمه اتصال را بزن"
    )

    await q.edit_message_caption(caption=f"سفارش #{oid}: کانفیگ ساخته و تحویل شد.")


async def addplan(u, c):
    if u.effective_user.id != ADMIN:
        return

    try:
        name = " ".join(c.args[:-2])
        gb = int(c.args[-2])
        price = int(c.args[-1])
        if not name or gb <= 0 or price <= 0:
            raise ValueError
    except (ValueError, IndexError):
        await u.effective_message.reply_text(
            "فرمت: /addplan نام حجم قیمت\nمثال: /addplan Silver 20 170000"
        )
        return

    add_plan(name, gb, price)
    await u.effective_message.reply_text(
        "بسته اضافه شد ✅ برای به‌روز شدن فروشگاه /start بزن."
    )


async def delplan(u, c):
    if u.effective_user.id != ADMIN:
        return

    arg = c.args[0] if c.args else ""
    ps = plans()
    ids = [p["id"] for p in ps if arg == "all" or arg == str(p["id"])]

    if not ids:
        rows = "\n".join(f"شماره {p['id']}: {label(p)}" for p in ps) or "بسته‌ای وجود ندارد."
        await u.effective_message.reply_text(
            f"{rows}\n\nحذف یکی: /delplan شماره\nحذف همه: /delplan all"
        )
        return

    with con() as x:
        x.executemany("UPDATE plans SET active=0 WHERE id=?", [(i,) for i in ids])

    await u.effective_message.reply_text(
        "حذف شد ✅ برای به‌روز شدن فروشگاه /start بزن."
    )


async def orders(u, c):
    if u.effective_user.id != ADMIN:
        return

    text = "\n".join(
        f"#{o['id']} | {o['plan_name']} | {STATUS.get(o['status'], o['status'])}"
        for o in list_orders(limit=20)
    )
    await u.effective_message.reply_text(text or "سفارشی وجود ندارد.")


async def on_error(u, c):
    if c.error:
        log.error(
            "Unhandled error",
            exc_info=(type(c.error), c.error, c.error.__traceback__)
        )


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    init_db()
    app = Application.builder().token(TOKEN).build()

    commands = {
        "start": start,
        "shop": start,
        "buy": cmd_plans,
        "plans": cmd_plans,
        "myvpn": cmd_myvpn,
        "support": cmd_support,
        "addplan": addplan,
        "delplan": delplan,
        "orders": orders,
    }
    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler))

    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^admin:"))
    app.add_handler(CallbackQueryHandler(user_cb))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, web_order))
    app.add_handler(MessageHandler(filters.PHOTO, receipt))
    app.add_error_handler(on_error)

    app.run_polling()


if __name__ == "__main__":
    main()
