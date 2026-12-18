import os
from telegram import Update
from telegram.ext import Application, CommandHandler

async def start(update: Update, context):
    await update.message.reply_text(
        "سلام 👋\nبه پارسگاد VPN خوش آمدید."
    )

app = Application.builder().token(
    os.environ["BOT_TOKEN"]
).build()

app.add_handler(CommandHandler("start", start))
app.run_polling()
