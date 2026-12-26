import os
import json
import base64
import html
import sqlite3
import time
import logging
from urllib.parse import urlencode

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Keyboard,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

# جلوگیری از چاپ توکن در لاگ‌های HTTP
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("pasargad")


def env_int(name, default):
    try:
        return int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN = env_int("ADMIN_ID", 5161088466)
CARD = os.getenv("PAYMENT_CARD", "").strip()
HOLDER = os.getenv("PAYMENT_HOLDER", "").strip()
WINDOW = env_int("PAYMENT_WINDOW_MINUTES", 30)

API_KEY = os.getenv("TISHTAR_API_KEY", "").strip()
API = os.getenv(
    "TISHTAR_API_BASE", "https://tishtar.site/api/v1"
).rstrip("/")

SUPPORT = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
APP_URL = os.getenv("MINI_APP_URL", "").strip()

DB_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "shop.db"
)

STATUS = {
    "awaiting_receipt": "⏳ در انتظار پرداخت",
    "receipt_submitted": "🔍 در حال بررسی",
    "provisioning": "⚙️ در حال ساخت",
    "delivered": "✅ تحویل شده",
    "rejected": "❌ رد شده",
    "provision_failed": "⚠️ خطا در ساخت",
    "expired": "⌛ منقضی شده",
    "canceled": "🚫 لغو شده",
}

RECEIPT_TEXT = """🎉 رسید پرداخت شما با موفقیت دریافت شد!

مشتری گرامی، از اعتمادتون به PASARGAD سپاسگزاریم. ❤️

📋 سفارش شما ثبت شد و رسید برای بررسی به مدیریت ارسال گردید.

⏳ پس از تأیید پرداخت، کانفیگ ساخته می‌شود و لینک اشتراک به همین گفتگو ارسال خواهد شد.

PASARGAD | اتصال پایدار، تجربه‌ای مطمئن"""


# ============================================================
# دیتابیس
# ============================================================

def db_connect():
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    return con


def q(sql, *args):
    con = db_connect()
    try:
        rows = con.execute(sql, args).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def ex(sql, *args):
    con = db_connect()
    try:
        with con:
            cur = con.execute(sql, args)
        return cur.lastrowid, cur.rowcount
    finally:
        con.close()


def ensure_column(con, table, column, definition):
    columns = {
        row[1] for row in con.execute(f"PRAGMA table_info({table})")
    }
    if column not in columns:
        con.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )


def init_db():
    con = db_connect()
    try:
        with con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS plans(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    gb INTEGER NOT NULL DEFAULT 0,
                    days INTEGER NOT NULL DEFAULT 30,
                    devices INTEGER NOT NULL DEFAULT 1,
                    price INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS orders(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id INTEGER NOT NULL,
                    plan_id INTEGER,
                    plan_name TEXT NOT NULL,
                    gb INTEGER NOT NULL DEFAULT 0,
                    days INTEGER NOT NULL DEFAULT 30,
                    devices INTEGER NOT NULL DEFAULT 1,
                    price INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    receipt TEXT,
                    link TEXT,
                    raw TEXT,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS customers(
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    username TEXT
                );
            """)

            # سازگاری با نسخه‌های قبلی بدون پاک کردن اطلاعات
            ensure_column(
                con, "plans", "days",
                "INTEGER NOT NULL DEFAULT 30"
            )
            ensure_column(
                con, "plans", "devices",
                "INTEGER NOT NULL DEFAULT 1"
            )
            ensure_column(
                con, "orders", "plan_id", "INTEGER"
            )
            ensure_column(
                con, "orders", "days",
                "INTEGER NOT NULL DEFAULT 30"
            )
            ensure_column(
                con, "orders", "devices",
                "INTEGER NOT NULL DEFAULT 1"
            )

            # تریگر وصله قبلی را حذف می‌کنیم؛ سفارش از plan_id می‌خورد
            con.execute("DROP TRIGGER IF EXISTS order_devices")

            con.execute(
                "UPDATE plans SET days=30 "
                "WHERE days IS NULL OR days<=0"
            )
            con.execute(
                "UPDATE plans SET devices=1 "
                "WHERE devices IS NULL OR devices<1"
            )
            con.execute(
                "UPDATE orders SET days=30 "
                "WHERE days IS NULL OR days<=0"
            )
            con.execute(
                "UPDATE orders SET devices=1 "
                "WHERE devices IS NULL OR devices<1"
            )

            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_orders_customer "
                "ON orders(customer_id,id)"
            )
    finally:
        con.close()


def all_plans():
    return q(
        "SELECT * FROM plans WHERE active=1 ORDER BY price,id"
    )


def get_plan(plan_id):
    rows = q(
        "SELECT * FROM plans WHERE id=? AND active=1",
        plan_id
    )
    return rows[0] if rows else None


def get_order(order_id):
    rows = q("SELECT * FROM orders WHERE id=?", order_id)
    return rows[0] if rows else None


def expire_old_orders():
    ex(
        "UPDATE orders SET status='expired' "
        "WHERE status='awaiting_receipt' AND created_at<?",
        int(time.time()) - WINDOW * 60
    )


# ============================================================
# نمایش بسته‌ها و منو
# ============================================================

def plan_text(plan):
    return (
        f"{plan['name']} | "
        f"{plan['gb']} گیگ | "
        f"{plan['days']} روز | "
        f"{plan['devices']} دستگاه | "
        f"{plan['price']:,} تومان"
    )


def shop_url():
    # فرمت سازگار با index.html فعلی:
    # id, name, gb, price, days
    data = [
        [
            p["id"],
            f"{p['name']} • {p['devices']} دستگاه",
            p["gb"],
            p["price"],
            p["days"],
        ]
        for p in all_plans()[:40]
    ]

    raw = json.dumps(
        data, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")

    code = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    separator = "&" if "?" in APP_URL else "?"

    return (
        f"{APP_URL}{separator}"
        + urlencode({"p": code, "s": SUPPORT})
    )


def menu():
    rows = []

    if APP_URL.startswith("https://"):
        rows.append([
            Btn(
                "🛒 ورود به فروشگاه",
                web_app=WebAppInfo(url=shop_url())
            )
        ])

    rows += [
        [Btn("🛍 مشاهده بسته‌ها", callback_data="plans")],
        [Btn("📦 سفارش‌های من", callback_data="myorders")],
        [Btn("☎️ پشتیبانی", callback_data="support")],
    ]
    return Keyboard(rows)


def home_view(uid):
    return "منوی اصلی PASARGAD VPN", menu()


def plans_view(uid):
    plans = all_plans()

    if not plans:
        return "فعلاً بسته فعالی ثبت نشده است.", menu()

    rows = [
        [Btn(plan_text(p), callback_data=f"buy:{p['id']}")]
        for p in plans
    ]
    rows.append([Btn("بازگشت", callback_data="home")])

    return "یک بسته انتخاب کن:", Keyboard(rows)


def orders_view(uid):
    expire_old_orders()

    items = q(
        "SELECT * FROM orders "
        "WHERE customer_id=? AND status!='canceled' "
        "ORDER BY id DESC LIMIT 10",
        uid
    )

    if not items:
        return "هنوز سفارشی ثبت نکرده‌ای.", menu()

    lines = []

    for o in items:
        text = (
            f"#{o['id']} — {o['plan_name']}\n"
            f"{STATUS.get(o['status'], o['status'])} | "
            f"{o['price']:,} تومان"
        )

        if o.get("link"):
            text += f"\n🔗 {o['link']}"

        lines.append(text)

    return (
        "سفارش‌های اخیر شما:\n\n" + "\n\n".join(lines)
    )[:3800], menu()


def support_view(uid):
    text = (
        f"پشتیبانی: @{SUPPORT}"
        if SUPPORT else
        "راه پشتیبانی تنظیم نشده است."
    )
    return text, menu()


VIEWS = {
    "home": home_view,
    "plans": plans_view,
    "myorders": orders_view,
    "support": support_view,
}


def view_command(name):
    async def handler(update, context):
        text, keyboard = VIEWS[name](update.effective_user.id)
        await update.effective_message.reply_text(
            text, reply_markup=keyboard
        )

    return handler


# ============================================================
# ساخت سفارش
# ============================================================

def create_order(user_id, plan_id):
    plan = get_plan(plan_id)

    if not plan:
        return None, "این بسته دیگر موجود نیست."

    if not CARD or not HOLDER:
        return None, "اطلاعات پرداخت هنوز تنظیم نشده است."

    order_id, _ = ex(
        """
        INSERT INTO orders(
            customer_id, plan_id, plan_name,
            gb, days, devices, price, status, created_at
        )
        VALUES(?,?,?,?,?,?,?,'awaiting_receipt',?)
        """,
        user_id,
        plan["id"],
        plan["name"],
        plan["gb"],
        plan["days"],
        plan["devices"],
        plan["price"],
        int(time.time()),
    )

    return order_id, None


def payment_text(order_id):
    order = get_order(order_id)

    if not order:
        return "سفارش پیدا نشد."

    return (
        f"سفارش #{order['id']}\n"
        f"بسته: {html.escape(order['plan_name'])}\n"
        f"حجم: {order['gb']} گیگابایت\n"
        f"مدت: {order['days']} روز\n"
        f"دستگاه مجاز: {order['devices']}\n"
        f"مبلغ: {order['price']:,} تومان\n\n"
        f"شماره کارت:\n<code>{html.escape(CARD)}</code>\n"
        f"به نام: {html.escape(HOLDER)}\n\n"
        f"مهلت پرداخت: {WINDOW} دقیقه\n"
        "پس از پرداخت، تصویر رسید را همین‌جا ارسال کن."
    )


async def start(update, context):
    user = update.effective_user

    ex(
        """
        INSERT INTO customers(id,name,username)
        VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            username=excluded.username
        """,
        user.id,
        user.full_name or "",
        user.username or "",
    )

    argument = context.args[0] if context.args else ""

    if argument.startswith("buy_") and argument[4:].isdigit():
        order_id, error = create_order(
            user.id, int(argument[4:])
        )

        if error:
            await update.effective_message.reply_text(
                error, reply_markup=menu()
            )
            return

        context.user_data["pending_receipt_order"] = order_id

        await update.effective_message.reply_text(
            payment_text(order_id),
            parse_mode="HTML",
            reply_markup=menu(),
        )
        return

    await update.effective_message.reply_text(
        "سلام! به PASARGAD VPN خوش آمدی.\n"
        "از منوی زیر استفاده کن:",
        reply_markup=menu(),
    )


async def user_cb(update, context):
    query = update.callback_query
    await query.answer()

    data = query.data or ""

    if data.startswith("buy:"):
        plan_id = int(data.split(":", 1)[1])
        order_id, error = create_order(
            query.from_user.id, plan_id
        )

        if error:
            await query.edit_message_text(
                error, reply_markup=menu()
            )
            return

        context.user_data["pending_receipt_order"] = order_id

        await query.edit_message_text(
            payment_text(order_id),
            parse_mode="HTML",
            reply_markup=menu(),
        )
        return

    if data in VIEWS:
        text, keyboard = VIEWS[data](query.from_user.id)
        await query.edit_message_text(
            text, reply_markup=keyboard
        )


# ============================================================
# دریافت رسید
# ============================================================

async def receipt(update, context):
    message = update.effective_message
    user = update.effective_user

    expire_old_orders()

    order_id = context.user_data.get("pending_receipt_order")
    order = get_order(order_id) if order_id else None

    if order_id:
        if (
            not order
            or order["customer_id"] != user.id
            or order["status"] != "awaiting_receipt"
        ):
            context.user_data.pop(
                "pending_receipt_order", None
            )
            await message.reply_text(
                "این سفارش دیگر در انتظار رسید نیست. "
                "اگر واریز انجام داده‌ای به پشتیبانی پیام بده.",
                reply_markup=menu(),
            )
            return
    else:
        # بازیابی سفارش پس از ری‌استارت ربات
        rows = q(
            "SELECT * FROM orders "
            "WHERE customer_id=? "
            "AND status='awaiting_receipt' "
            "ORDER BY id DESC LIMIT 1",
            user.id,
        )

        if not rows:
            await message.reply_text(
                "سفارشی در انتظار رسید نداری. "
                "اگر واریز انجام داده‌ای به پشتیبانی پیام بده.",
                reply_markup=menu(),
            )
            return

        order = rows[0]
        order_id = order["id"]

    photo = message.photo[-1].file_id

    _, changed = ex(
        """
        UPDATE orders
        SET receipt=?, status='receipt_submitted'
        WHERE id=? AND customer_id=?
          AND status='awaiting_receipt'
        """,
        photo,
        order_id,
        user.id,
    )

    if changed != 1:
        await message.reply_text(
            "ثبت رسید انجام نشد. لطفاً دوباره تلاش کن.",
            reply_markup=menu(),
        )
        return

    context.user_data.pop("pending_receipt_order", None)

    await message.reply_text(
        RECEIPT_TEXT, reply_markup=menu()
    )

    keyboard = Keyboard([[
        Btn(
            "✅ تأیید و ساخت کانفیگ",
            callback_data=f"admin:approve:{order_id}"
        ),
        Btn(
            "❌ رد رسید",
            callback_data=f"admin:reject:{order_id}"
        ),
    ]])

    caption = (
        f"رسید سفارش #{order_id}\n"
        f"کاربر: {user.full_name}\n"
        f"آیدی کاربر: {user.id}\n"
        f"بسته: {order['plan_name']}\n"
        f"مبلغ: {order['price']:,} تومان\n"
        f"مدت: {order['days']} روز\n"
        f"دستگاه: {order['devices']}"
    )

    try:
        await context.bot.send_photo(
            ADMIN,
            photo,
            caption=caption[:1000],
            reply_markup=keyboard,
        )
    except Exception:
        log.exception("Could not send receipt to admin")
        await message.reply_text(
            "رسیدت ثبت شد، ولی اطلاع‌رسانی به مدیریت "
            "ناموفق بود. لطفاً به پشتیبانی هم اطلاع بده."
        )


# ============================================================
# ساخت کانفیگ
# ============================================================

LINK_KEYS = (
    "subscription_url",
    "subscription_link",
    "sub_url",
    "config_url",
    "config_link",
    "link",
    "url",
)


def find_link(value):
    if isinstance(value, dict):
        for key in LINK_KEYS:
            item = value.get(key)
            if (
                isinstance(item, str)
                and item.startswith(("http://", "https://"))
            ):
                return item

        for item in value.values():
            result = find_link(item)
            if result:
                return result

    elif isinstance(value, list):
        for item in value:
            result = find_link(item)
            if result:
                return result

    return None


async def provision(order):
    if not API_KEY:
        raise RuntimeError("TISHTAR_API_KEY تنظیم نشده است")

    body = {
        "name": (
            f"PASARGAD-{order['customer_id']}-{order['id']}"
        ),
        "gb": int(order["gb"]),
        "days": int(order["days"]),
        "devices": int(order["devices"]),
        "start_on_first_use": True,
        "note": f"PASARGAD order #{order['id']}",
    }

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Accept": "application/json",
        # کلید ثابت باعث می‌شود تلاش دوباره سفارش تکراری نسازد
        "Idempotency-Key": f"pasargad-order-{order['id']}",
    }

    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(
            f"{API}/configs",
            json=body,
            headers=headers,
        )

    if response.status_code >= 400:
        raise RuntimeError(
            f"API HTTP {response.status_code}: "
            f"{response.text[:300]}"
        )

    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("پاسخ API JSON معتبر نبود")

    link = find_link(data)

    if not link:
        raise RuntimeError(
            "در پاسخ API لینک کانفیگ پیدا نشد"
        )

    return link, str(data)[:4000]


def safe_error(error):
    text = f"{type(error).__name__}: {error}"

    for secret in (TOKEN, API_KEY):
        if secret:
            text = text.replace(secret, "***")

    return text[:700]


async def edit_admin_message(query, text, keyboard=None):
    if query.message.caption is not None:
        await query.edit_message_caption(
            caption=text[:1000],
            reply_markup=keyboard,
        )
    else:
        await query.edit_message_text(
            text[:3500],
            reply_markup=keyboard,
        )


async def admin_cb(update, context):
    query = update.callback_query

    if query.from_user.id != ADMIN:
        await query.answer(
            "دسترسی نداری.", show_alert=True
        )
        return

    parts = (query.data or "").split(":", 2)

    if len(parts) != 3 or not parts[2].isdigit():
        await query.answer("درخواست نامعتبر است.")
        return

    _, action, order_id_text = parts
    order_id = int(order_id_text)
    order = get_order(order_id)

    if not order:
        await query.answer(
            "سفارش پیدا نشد.", show_alert=True
        )
        return

    if action == "reject":
        if order["status"] != "receipt_submitted":
            await query.answer(
                "این سفارش قابل رد نیست.",
                show_alert=True,
            )
            return

        _, changed = ex(
            "UPDATE orders SET status='rejected' "
            "WHERE id=? AND status='receipt_submitted'",
            order_id,
        )

        if changed != 1:
            await query.answer("سفارش قبلاً بررسی شده.")
            return

        await query.answer("رسید رد شد")

        try:
            await context.bot.send_message(
                order["customer_id"],
                f"رسید سفارش #{order_id} رد شد.",
            )
        except Exception:
            pass

        await edit_admin_message(
            query, f"سفارش #{order_id}: رسید رد شد."
        )
        return

    if action != "approve":
        await query.answer("عملیات نامعتبر است.")
        return

    if order["status"] not in (
        "receipt_submitted",
        "provision_failed",
    ):
        await query.answer(
            "این سفارش قابل تأیید نیست.",
            show_alert=True,
        )
        return

    # قفل اتمیک برای جلوگیری از ساخت هم‌زمان دو کانفیگ
    _, changed = ex(
        """
        UPDATE orders SET status='provisioning'
        WHERE id=?
          AND status IN (
              'receipt_submitted','provision_failed'
          )
        """,
        order_id,
    )

    if changed != 1:
        await query.answer(
            "سفارش در حال پردازش یا قبلاً بررسی شده است."
        )
        return

    await query.answer("در حال ساخت کانفیگ…")

    await edit_admin_message(
        query,
        f"سفارش #{order_id}: پرداخت تأیید شد؛ "
        "در حال ساخت کانفیگ…"
    )

    try:
        link, raw = await provision(order)
    except Exception as error:
        log.exception(
            "Provision failed for order %s", order_id
        )

        ex(
            "UPDATE orders SET status='provision_failed' "
            "WHERE id=?",
            order_id,
        )

        retry_keyboard = Keyboard([[
            Btn(
                "🔁 تلاش دوباره",
                callback_data=f"admin:approve:{order_id}"
            )
        ]])

        await edit_admin_message(
            query,
            f"سفارش #{order_id}: ساخت کانفیگ ناموفق بود.\n"
            f"{safe_error(error)}",
            retry_keyboard,
        )

        # در تلاش دوباره، پیام تکراری به مشتری نمی‌فرستیم
        if order["status"] == "receipt_submitted":
            try:
                await context.bot.send_message(
                    order["customer_id"],
                    f"پرداخت سفارش #{order_id} تأیید شد، "
                    "اما تحویل سرویس با خطا روبه‌رو شد. "
                    "پشتیبانی پیگیری می‌کند.",
                )
            except Exception:
                pass

        return

    ex(
        """
        UPDATE orders
        SET status='delivered', link=?, raw=?
        WHERE id=? AND status='provisioning'
        """,
        link,
        raw,
        order_id,
    )

    try:
        await context.bot.send_message(
            order["customer_id"],
            (
                "پرداخت تأیید شد و سرویس ساخته شد.\n\n"
                f"لینک اشتراک/کانفیگ:\n{link}\n\n"
                f"حجم: {order['gb']} گیگابایت\n"
                f"اعتبار: {order['days']} روز\n"
                f"دستگاه مجاز: {order['devices']}"
            ),
        )
        result = "کانفیگ ساخته و تحویل شد."
    except Exception:
        log.exception("Could not deliver order %s", order_id)
        result = (
            "کانفیگ ساخته شد، ولی ارسال به کاربر ناموفق بود."
        )

    await edit_admin_message(
        query, f"سفارش #{order_id}: {result}"
    )


# ============================================================
# مدیریت بسته‌ها و سفارش‌ها
# ============================================================

def admin_only(function):
    async def wrapper(update, context):
        if update.effective_user.id == ADMIN:
            await function(update, context)

    return wrapper


@admin_only
async def addplan(update, context):
    if len(context.args) < 5:
        await update.effective_message.reply_text(
            "فرمت:\n"
            "/addplan حجم روز قیمت تعداد_دستگاه نام\n\n"
            "مثال:\n"
            "/addplan 20 30 170000 1 استاندارد\n"
            "/addplan 50 90 450000 2 ویژه_سه‌ماهه"
        )
        return

    try:
        gb, days, price, devices = [
            int(value.replace(",", ""))
            for value in context.args[:4]
        ]
    except ValueError:
        await update.effective_message.reply_text(
            "حجم، روز، قیمت و دستگاه باید عدد باشند."
        )
        return

    name = " ".join(context.args[4:]).strip()

    if (
        gb < 0
        or days <= 0
        or price <= 0
        or devices <= 0
        or not name
        or len(name) > 80
    ):
        await update.effective_message.reply_text(
            "مقادیر واردشده معتبر نیست."
        )
        return

    plan_id, _ = ex(
        "INSERT INTO plans(name,gb,days,devices,price) "
        "VALUES(?,?,?,?,?)",
        name,
        gb,
        days,
        devices,
        price,
    )

    await update.effective_message.reply_text(
        f"بسته #{plan_id} اضافه شد ✅\n"
        f"{name} | {gb} گیگ | {days} روز | "
        f"{devices} دستگاه | {price:,} تومان"
    )


@admin_only
async def listplans(update, context):
    plans = all_plans()

    lines = [
        f"{p['id']}) {plan_text(p)}"
        for p in plans
    ]

    await update.effective_message.reply_text(
        (
            "\n".join(lines)
            if lines else
            "بسته‌ای ثبت نشده."
        )
        + "\n\n"
        + "/editplan شماره نام_جدید\n"
        + "/setprice شماره قیمت\n"
        + "/setgb شماره حجم\n"
        + "/setdays شماره روز\n"
        + "/setusers شماره تعداد_دستگاه\n"
        + "/delplan شماره"
    )


@admin_only
async def delplan(update, context):
    if (
        not context.args
        or not context.args[0].isdigit()
    ):
        await update.effective_message.reply_text(
            "فرمت: /delplan شماره"
        )
        return

    _, changed = ex(
        "UPDATE plans SET active=0 "
        "WHERE id=? AND active=1",
        int(context.args[0]),
    )

    await update.effective_message.reply_text(
        "بسته حذف شد ✅"
        if changed else
        "شماره بسته درست نیست."
    )


@admin_only
async def editplan(update, context):
    if (
        len(context.args) < 2
        or not context.args[0].isdigit()
    ):
        await update.effective_message.reply_text(
            "فرمت: /editplan شماره نام_جدید"
        )
        return

    name = " ".join(context.args[1:]).strip()

    if not name or len(name) > 80:
        await update.effective_message.reply_text(
            "نام بسته معتبر نیست."
        )
        return

    _, changed = ex(
        "UPDATE plans SET name=? "
        "WHERE id=? AND active=1",
        name,
        int(context.args[0]),
    )

    await update.effective_message.reply_text(
        "اسم بسته عوض شد ✅"
        if changed else
        "بسته پیدا نشد."
    )


async def set_plan_number(
    update, context, column, title, minimum
):
    if len(context.args) != 2:
        await update.effective_message.reply_text(
            f"شماره بسته و {title} را بفرست."
        )
        return

    if not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "شماره بسته باید عدد باشد."
        )
        return

    try:
        value = int(context.args[1].replace(",", ""))
    except ValueError:
        await update.effective_message.reply_text(
            f"{title} باید عدد باشد."
        )
        return

    if value < minimum:
        await update.effective_message.reply_text(
            f"حداقل مقدار مجاز {minimum} است."
        )
        return

    # column فقط از داخل کد و با مقدار ثابت ارسال می‌شود
    _, changed = ex(
        f"UPDATE plans SET {column}=? "
        "WHERE id=? AND active=1",
        value,
        int(context.args[0]),
    )

    await update.effective_message.reply_text(
        f"{title} بسته تغییر کرد ✅"
        if changed else
        "بسته پیدا نشد."
    )


@admin_only
async def setprice(update, context):
    await set_plan_number(
        update, context, "price", "قیمت", 1
    )


@admin_only
async def setgb(update, context):
    await set_plan_number(
        update, context, "gb", "حجم", 0
    )


@admin_only
async def setdays(update, context):
    await set_plan_number(
        update, context, "days", "مدت", 1
    )


@admin_only
async def setusers(update, context):
    await set_plan_number(
        update, context, "devices", "تعداد دستگاه", 1
    )


@admin_only
async def orders_cmd(update, context):
    orders = q(
        "SELECT * FROM orders ORDER BY id DESC LIMIT 20"
    )

    lines = [
        (
            f"#{o['id']} | کاربر {o['customer_id']} | "
            f"{o['plan_name']} | {o['price']:,} | "
            f"{STATUS.get(o['status'], o['status'])}"
        )
        for o in orders
    ]

    await update.effective_message.reply_text(
        "\n".join(lines) if lines else "سفارشی وجود ندارد."
    )


@admin_only
async def order_cmd(update, context):
    if (
        not context.args
        or not context.args[0].isdigit()
    ):
        await update.effective_message.reply_text(
            "فرمت: /order شماره_سفارش"
        )
        return

    order = get_order(int(context.args[0]))

    if not order:
        await update.effective_message.reply_text(
            "سفارش پیدا نشد."
        )
        return

    text = (
        f"سفارش #{order['id']}\n"
        f"کاربر: {order['customer_id']}\n"
        f"بسته: {order['plan_name']}\n"
        f"حجم: {order['gb']} گیگ\n"
        f"مدت: {order['days']} روز\n"
        f"دستگاه: {order['devices']}\n"
        f"مبلغ: {order['price']:,} تومان\n"
        f"وضعیت: {STATUS.get(order['status'], order['status'])}"
    )

    if order.get("link"):
        text += f"\n\nلینک:\n{order['link']}"

    keyboard = None

    if order["status"] == "receipt_submitted":
        keyboard = Keyboard([[
            Btn(
                "✅ تأیید و ساخت",
                callback_data=(
                    f"admin:approve:{order['id']}"
                ),
            ),
            Btn(
                "❌ رد",
                callback_data=(
                    f"admin:reject:{order['id']}"
                ),
            ),
        ]])
    elif order["status"] == "provision_failed":
        keyboard = Keyboard([[
            Btn(
                "🔁 تلاش دوباره",
                callback_data=(
                    f"admin:approve:{order['id']}"
                ),
            )
        ]])

    await update.effective_message.reply_text(
        text[:3500], reply_markup=keyboard
    )


@admin_only
async def stats(update, context):
    users = q(
        "SELECT COUNT(*) AS n FROM customers"
    )[0]["n"]

    delivered = q(
        "SELECT COUNT(*) AS n, "
        "COALESCE(SUM(price),0) AS total "
        "FROM orders WHERE status='delivered'"
    )[0]

    last_day = q(
        "SELECT COUNT(*) AS n, "
        "COALESCE(SUM(price),0) AS total "
        "FROM orders "
        "WHERE status='delivered' AND created_at>=?",
        int(time.time()) - 86400,
    )[0]

    pending = q(
        "SELECT COUNT(*) AS n FROM orders "
        "WHERE status IN ("
        "'awaiting_receipt','receipt_submitted',"
        "'provisioning','provision_failed')"
    )[0]["n"]

    await update.effective_message.reply_text(
        "📊 آمار پاسارگاد\n\n"
        f"کاربران ثبت‌شده: {users:,}\n"
        f"سفارش‌های در جریان: {pending:,}\n\n"
        f"کل فروش تحویل‌شده: {delivered['n']:,} سفارش\n"
        f"مبلغ کل: {delivered['total']:,} تومان\n\n"
        f"تحویل‌شده در ۲۴ ساعت اخیر: "
        f"{last_day['n']:,} سفارش\n"
        f"مبلغ: {last_day['total']:,} تومان"
    )


@admin_only
async def adminhelp(update, context):
    await update.effective_message.reply_text(
        "🔧 دستورهای مدیریت:\n\n"
        "/listplans — لیست بسته‌ها\n"
        "/addplan حجم روز قیمت دستگاه نام\n"
        "/editplan شماره نام_جدید\n"
        "/setprice شماره قیمت\n"
        "/setgb شماره حجم\n"
        "/setdays شماره روز\n"
        "/setusers شماره تعداد_دستگاه\n"
        "/delplan شماره\n\n"
        "/orders — آخرین سفارش‌ها\n"
        "/order شماره — جزئیات و مدیریت سفارش\n"
        "/stats — آمار فروش\n\n"
        "مثال:\n"
        "/addplan 20 30 170000 1 استاندارد"
    )


# ============================================================
# خطاها و اجرای ربات
# ============================================================

async def on_error(update, context):
    error = context.error

    log.error(
        "Handler error",
        exc_info=(
            type(error),
            error,
            error.__traceback__,
        ),
    )

    if "not modified" in str(error).lower():
        return

    try:
        await context.bot.send_message(
            ADMIN,
            "⚠️ خطای ربات:\n" + safe_error(error),
        )
    except Exception:
        pass


async def on_start(app):
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "شروع ربات"),
            BotCommand("buy", "خرید VPN"),
            BotCommand("plans", "تعرفه‌ها"),
            BotCommand("myvpn", "سرویس‌های من"),
            BotCommand("support", "پشتیبانی"),
        ])
    except Exception:
        log.exception("Could not set bot commands")

    text = (
        "✅ ربات روشن شد — نسخه کامل\n"
        f"بسته‌های فعال: {len(all_plans())}"
    )

    if not all_plans():
        text += (
            "\n\nنمونه ساخت بسته:\n"
            "/addplan 10 30 80000 1 اکونومی"
        )

    try:
        await app.bot.send_message(ADMIN, text)
    except Exception:
        log.exception("Could not send startup message")


def main():# ---------- پنل مدیریت مینی‌اپ ----------
def panel_db(sql, *args):
    con = sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop.db"), timeout=30)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
            cur = con.execute(sql, args)
            return cur.fetchall(), cur.rowcount
    finally:
        con.close()

panel_old_shop_url = shop_url
def shop_url():
    rows, _ = panel_db("SELECT v FROM settings WHERE k='flags'")
    return panel_old_shop_url() + (f"&f={rows[0][0]}" if rows else "")

panel_old_start = start
async def start(update, context):
    cmd, *nums = (context.args[0] if context.args else "").split("_")
    if cmd not in ("cfg", "edit", "del") or update.effective_user.id != ADMIN:
        return await panel_old_start(update, context)
    n = 0
    if all(x.isdigit() for x in nums):
        v = [int(x) for x in nums]
        if cmd == "cfg" and len(v) == 1:
            _, n = panel_db("INSERT OR REPLACE INTO settings VALUES('flags',?)", str(v[0]))
        elif cmd == "edit" and len(v) == 4 and v[2] > 0 and v[3] > 0:
            _, n = panel_db("UPDATE plans SET gb=?, days=?, price=? WHERE id=?", v[1], v[2], v[3], v[0])
        elif cmd == "del" and len(v) == 1:
            _, n = panel_db("UPDATE plans SET active=0 WHERE id=?", v[0])
    await update.effective_message.reply_text("✅ ذخیره شد." if n else "❌ ذخیره نشد.", reply_markup=menu())
    if not TOKEN:
        raise SystemExit("BOT_TOKEN تنظیم نشده است")

    if not ADMIN:
        raise SystemExit("ADMIN_ID تنظیم نشده است")

    init_db()

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(on_start)
        .build()
    )

    commands = {
        "start": start,
        "buy": view_command("plans"),
        "plans": view_command("plans"),
        "myvpn": view_command("myorders"),
        "support": view_command("support"),
        "addplan": addplan,
        "listplans": listplans,
        "delplan": delplan,
        "editplan": editplan,
        "setprice": setprice,
        "setgb": setgb,
        "setdays": setdays,
        "setusers": setusers,
        "orders": orders_cmd,
        "order": order_cmd,
        "stats": stats,
        "adminhelp": adminhelp,
    }

    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler))

    app.add_handler(
        CallbackQueryHandler(
            admin_cb, pattern=r"^admin:"
        )
    )
    app.add_handler(CallbackQueryHandler(user_cb))
    app.add_handler(
        MessageHandler(filters.PHOTO, receipt)
    )
    app.add_error_handler(on_error)

    app.run_polling()


if __name__ == "__main__":
    main()
