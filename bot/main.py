"""Telegram-бот: собирает заказы зелени из группы и в 17:30 (пн–сб) отправляет Excel поставщику."""
from __future__ import annotations

import io
import logging
import os
import time as _time
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import NetworkError, TimedOut
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler,
                          filters)

from .excel import read_template
from .parser import only_number
from .service import OrderService, Outgoing, is_closed
from .storage import Storage

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("greenbot")

ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------- настройки
BOT_TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tashkent"))
_h, _m = os.getenv("SEND_TIME", "17:30").split(":")
SEND_TIME = time(int(_h), int(_m))
TABLE_UNIT = os.getenv("TABLE_UNIT", "packs")           # packs — штуки (вверх) | kg
CONFIRM_ALL = os.getenv("CONFIRM_ALL", "0") == "1"   # 1 — подтверждать каждый заказ
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
TEMPLATE_PATH = Path(os.getenv("TEMPLATE_PATH", ROOT / "templates" / "template.xlsx"))
DB_PATH = Path(os.getenv("DB_PATH", ROOT / "data" / "bot.db"))
ENV_GROUP_ID = int(os.environ["GROUP_CHAT_ID"]) if os.getenv("GROUP_CHAT_ID") else None
# Запуск через GitHub Actions: бот не работает вечно, а выключается сам.
#   RUN_ONCE=1  — короткий проход: забрать накопившиеся сообщения и выйти (~1 мин)
#   RUN_MODE=actions — работать до отправки поставщику, потом выйти
RUN_ONCE = os.getenv("RUN_ONCE", "") == "1"
RUN_MODE = os.getenv("RUN_MODE", "server")
_sh, _sm = os.getenv("HARD_STOP", "19:30").split(":")
HARD_STOP = time(int(_sh), int(_sm))          # в режиме actions позже этого времени не работаем
RESET = os.getenv("RESET", "") == "1"         # очистить неотправленные заказы при запуске
RUN_STARTED = datetime.now(TZ)

storage = Storage(DB_PATH)
service = OrderService(storage, read_template(TEMPLATE_PATH), SEND_TIME, unit=TABLE_UNIT, tz=TZ,
                       confirm_all=CONFIRM_ALL)


def group_id() -> int | None:
    if ENV_GROUP_ID:
        return ENV_GROUP_ID
    v = storage.get_setting("group_chat_id")
    return int(v) if v else None   # "" — отвязан


def now() -> datetime:
    return datetime.now(TZ)


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Оператор: id в ADMIN_IDS или администратор группы заказов. Иначе — вежливый отказ."""
    user = update.effective_user
    if not user:
        return False
    if user.id in ADMIN_IDS:
        return True
    gid = group_id()
    if gid is not None:
        try:
            member = await context.bot.get_chat_member(gid, user.id)
            if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                return True
        except Exception:  # noqa: BLE001
            pass
    await update.effective_message.reply_text(
        "Эта команда только для администраторов группы. "
        f"Чтобы добавить вас в операторы, впишите ваш id {user.id} в секрет ADMIN_IDS.")
    return False


async def is_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Любой участник группы заказов (для команд, которые ничего не меняют)."""
    user = update.effective_user
    gid = group_id()
    if not user or gid is None:
        return False
    if user.id in ADMIN_IDS or update.effective_chat.id == gid:
        return True
    try:
        member = await context.bot.get_chat_member(gid, user.id)
        return member.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
    except Exception:  # noqa: BLE001
        return False


async def deliver(bot, chat_id: int, out: Outgoing) -> None:
    if out.content:
        await bot.send_document(chat_id, document=InputFile(io.BytesIO(out.content), filename=out.filename),
                                caption=out.caption)
    else:
        await bot.send_message(chat_id, out.caption)


async def send_to_supplier(bot) -> None:
    gid = group_id()
    if gid is None:
        log.warning("Группа не привязана — отправлять некуда. Выполните /bind в группе.")
        return
    t = now()
    batch, out = service.prepare_send(t)
    await deliver(bot, gid, out)          # если Telegram упадёт — партия не закроется и отправка повторится
    service.commit_send(batch, t)
    log.info("Отправлено поставщику: %s", out.caption)


# ---------------------------------------------------------------- обработчики
async def bind_group(bot, chat_id: int, title: str | None) -> None:
    previous = group_id()
    storage.set_setting("group_chat_id", str(chat_id))
    note = ""
    if previous is not None and previous != chat_id:
        # переехали в другую группу (например, из тестовой в рабочую) — старые заказы не нужны
        n = storage.clear_batch(storage.current_batch(now()))
        note = " Заказы из прежней группы сброшены." if n else ""
    log.info("Привязан к группе%s", note)
    await bot.send_message(chat_id, "✅ Готово: собираю заказы зелени в этой группе. "
                                    f"Файл поставщику — пн–пт в {SEND_TIME:%H:%M}, в субботу в 17:00.")


async def on_my_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Бота добавили в группу (или сделали админом) — привязываемся к ней, если это сделал админ группы."""
    cm = update.my_chat_member
    if not cm or cm.chat.type == ChatType.PRIVATE or ENV_GROUP_ID:
        return
    was_in = cm.old_chat_member.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR)
    now_in = cm.new_chat_member.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR)
    if not now_in:
        if group_id() == cm.chat.id:
            storage.set_setting("group_chat_id", "")
            log.info("Бота убрали из группы — отвязан")
        return
    if was_in and group_id() == cm.chat.id:
        return
    try:
        who = await context.bot.get_chat_member(cm.chat.id, cm.from_user.id)
        is_group_admin = who.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except Exception:  # noqa: BLE001
        is_group_admin = False
    if is_group_admin or cm.from_user.id in ADMIN_IDS:
        await bind_group(context.bot, cm.chat.id, cm.chat.title)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if msg and chat and group_id() is None and not ENV_GROUP_ID:
        # ещё ни к какой группе не привязан — привязываемся к первой, где видим сообщения
        await bind_group(context.bot, chat.id, chat.title)
    if not msg or not chat or chat.id != group_id():
        return
    user = msg.from_user
    if not user or user.is_bot:
        return
    text = msg.text or msg.caption or ""
    is_reply = bool(msg.reply_to_message) and not msg.is_topic_message
    # ответ числом на вопрос бота («0.2» на «не понял: Мята 200гр»):
    # через «Ответить» на сообщение бота или просто числом следом от того же человека (в течение часа)
    value = only_number(text)
    if value is not None and update.edited_message is None:
        pending = None
        if is_reply and msg.reply_to_message.from_user and msg.reply_to_message.from_user.id == context.bot.id:
            pending = storage.get_setting(f"fix:{chat.id}:{msg.reply_to_message.message_id}")
        if pending is None:
            last = storage.get_setting(f"fixuser:{chat.id}:{user.id}")
            if last:
                ts, _, p = last.partition("#")
                if msg.date and msg.date.timestamp() - float(ts) <= 3600:
                    pending = p
        if pending:
            sent_at = (msg.date.astimezone(TZ) if msg.date else now())
            answer = service.handle_fix(pending, value, msg.message_id, user.id, sent_at)
            storage.set_setting(f"fixuser:{chat.id}:{user.id}", "")
            log.info("Исправление ответом: %s", answer)
            await msg.reply_text(answer)
            return
        log.info("Сообщение-число без вопроса бота — пропущено")
    edited = update.edited_message is not None
    # время самого сообщения: при запуске через Actions сообщения разбираются позже, чем написаны
    sent_at = (msg.edit_date if edited and msg.edit_date else msg.date)
    sent_at = sent_at.astimezone(TZ) if sent_at else now()
    reply = service.handle_message(chat.id, msg.message_id, user.id, text, sent_at,
                                   edited=edited, is_reply=is_reply)
    if reply:
        log.info("Ответ в группу: %s", reply.splitlines()[0])   # без имён: логи Actions публичные
        pending = service.last_pending
        sent = await msg.reply_text(reply)
        if pending:
            storage.set_setting(f"fix:{chat.id}:{sent.message_id}", pending)
            ts = (msg.date or now()).timestamp()
            storage.set_setting(f"fixuser:{chat.id}:{user.id}", f"{ts}#{pending}")
    if service.ask_now:
        await ask_questions(context.bot)


async def ask_questions(bot) -> None:
    """Уточнения по пучкам и «0,2 гр»: ответом на сообщение менеджера, с кнопками."""
    for q in service.questions(now()):
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data)]
                                         for label, data in q["buttons"]])
        try:
            await bot.send_message(q["chat_id"], q["text"], reply_markup=keyboard,
                                   reply_to_message_id=q["message_id"], allow_sending_without_reply=True)
            storage.mark_nuance(q["id"], asked=True)
            log.info("Уточнение: %s", q["text"].split("«")[0])
        except Exception:  # noqa: BLE001
            log.exception("Не удалось задать уточнение")


async def evening_check(bot) -> None:
    """17:00: список филиалов без заказа и уточнения по пучкам/граммам."""
    gid = group_id()
    if gid is None:
        return
    t = now()
    service.mark_evening_done(t)
    text = service.no_order_text(t)
    if text:
        await bot.send_message(gid, text)
        log.info("Нет заказа: отправлен список")
    await ask_questions(bot)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Нажата кнопка под уточнением."""
    q = update.callback_query
    try:
        _, nid, choice = q.data.split(":")
        text, pending = service.resolve_nuance(int(nid), choice, now())
    except Exception:  # noqa: BLE001
        log.exception("Кнопка")
        await q.answer("Не получилось, напишите оператору.")
        return
    if pending and q.message:
        ts = now().timestamp()
        storage.set_setting(f"fixuser:{q.message.chat.id}:{q.from_user.id}", f"{ts}#{pending}")
        storage.set_setting(f"fix:{q.message.chat.id}:{q.message.message_id}", pending)
    await q.answer()
    try:
        await q.edit_message_text(text)
    except Exception:  # noqa: BLE001
        pass
    log.info("Кнопка: %s", text.split("—")[0])


async def scheduled_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Раз в минуту: 17:00 — уточнения и «Нет заказа»; 17:30 — отправка (догоняет после перезапуска)."""
    if service.evening_due(now()):
        try:
            await evening_check(context.bot)
        except Exception:  # noqa: BLE001
            log.exception("Вечерняя проверка не удалась")
    if service.should_send_now(now()):
        try:
            await send_to_supplier(context.bot)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить заказ, повторю через минуту")
    if RUN_MODE == "actions" and should_stop(now()):
        log.info("Работа на сегодня закончена, выключаюсь")
        context.application.stop_running()


def should_stop(t: datetime) -> bool:
    """Режим actions: выключаться в 18:00 (после отправки или в воскресенье), не позже HARD_STOP
    и не позже чем через 5 ч 50 мин после старта (GitHub обрывает запуск через 6 часов)."""
    if t.time() >= HARD_STOP or t - RUN_STARTED >= timedelta(hours=5, minutes=50):
        return True
    if t.time() < service.close_time(t.date()):
        return False
    return service.sent_today(t) or is_closed(t.date())


def short_pass_now(t: datetime) -> bool:
    """Режим actions: когда работать коротким проходом, а не до отправки.
    GitHub обрывает запуск через 6 часов и запускает расписание с опозданием, поэтому
    до отправки работаем, только если до неё (плюс 10 минут) не больше 5 ч 50 мин (с 11:50)."""
    if RUN_MODE != "actions":
        return False
    if is_closed(t.date()) or service.sent_today(t) or t.time() >= service.close_time(t.date()):
        return True
    send_at = datetime.combine(t.date(), service.send_time_for(t.date()), tzinfo=TZ)
    return t < send_at + timedelta(minutes=10) - timedelta(hours=5, minutes=50)


async def stop_once(context: ContextTypes.DEFAULT_TYPE) -> None:
    log.info("Короткий проход завершён")
    context.application.stop_running()


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Я собираю заказы зелени из группы и пн–сб в "
        f"{SEND_TIME:%H:%M} отправляю Excel поставщику.\n\n"
        "Менеджерам: пишите заказ одним сообщением —\n"
        "Бон Беруний\nМикс салат 3 кг\nАйсберг 2 кг\nМята 0,2 кг\n"
        "Чтобы исправить — отредактируйте сообщение или пришлите позицию заново.\n\n"
        "Оператору:\n"
        "/summary — текущие заказы\n"
        "/preview — показать файл, не отправляя\n"
        "/send — отправить поставщику сейчас\n"
        "/clear Беруний — удалить заказ кофейни\n"
        "/bind — привязать бота к этой группе\n"
        "/chatid — показать id чата"
    )


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"chat id: {update.effective_chat.id}")


async def cmd_bind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.effective_message.reply_text("Выполните /bind в группе заказов.")
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if update.effective_user.id not in ADMIN_IDS and member.status not in (
            ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        await update.effective_message.reply_text("Привязать бота может только администратор группы.")
        return
    if ENV_GROUP_ID and ENV_GROUP_ID != chat.id:
        await update.effective_message.reply_text("Группа задана в настройках сервера (GROUP_CHAT_ID).")
        return
    storage.set_setting("group_chat_id", str(chat.id))
    await update.effective_message.reply_text("✅ Готово: собираю заказы в этой группе.")


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_member(update, context):
        return
    await update.effective_message.reply_text(service.summary_text(now()))


async def cmd_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_member(update, context):
        return
    out = service.build_preview(now())
    out.caption = "👀 Предпросмотр (ещё не отправлено): " + out.caption
    await deliver(context.bot, update.effective_chat.id, out)


async def cmd_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    await send_to_supplier(context.bot)


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    await update.effective_message.reply_text(service.clear(" ".join(context.args), now()))


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("summary", "Текущие заказы"),
        BotCommand("preview", "Файл без отправки"),
        BotCommand("send", "Отправить поставщику сейчас"),
        BotCommand("clear", "Удалить заказ кофейни"),
        BotCommand("help", "Как пользоваться"),
    ])
    batch = storage.current_batch(now())   # открыть партию, если её ещё нет
    if RESET:
        log.info("Сброс: удалено позиций из текущей партии: %s", storage.clear_batch(batch))
    # тик ровно в начале каждой минуты
    t = now()
    app.job_queue.run_repeating(scheduled_tick, interval=60, first=60 - t.second - t.microsecond / 1e6)
    once = RUN_ONCE or short_pass_now(now())
    if once:
        app.job_queue.run_once(stop_once, 75)
    log.info("Бот запущен (%s%s). Группа: %s, отправка %s (пн–сб), единицы: %s",
             RUN_MODE, ", короткий проход" if once else "",
             group_id(), SEND_TIME.strftime("%H:%M"), TABLE_UNIT)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сбои сети Telegram бывают; библиотека сама повторяет запросы — пишем коротко."""
    err = context.error
    if isinstance(err, NetworkError):
        log.warning("Сбой сети Telegram: %s", err)
    else:
        log.error("Ошибка: %r", err, exc_info=err)


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CommandHandler("bind", cmd_bind))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("preview", cmd_preview))
    app.add_handler(CommandHandler("send", cmd_send))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^nz:"))
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND
        & (filters.UpdateType.MESSAGE | filters.UpdateType.EDITED_MESSAGE),
        on_message,
    ))
    return app


def main() -> None:
    # при старте Telegram иногда недоступен (httpx.ConnectError) — пробуем ещё раз, а не падаем
    for attempt in range(1, 11):
        try:
            build_app().run_polling(allowed_updates=Update.ALL_TYPES, close_loop=False)
            return
        except (NetworkError, TimedOut) as e:
            log.warning("Не удалось подключиться к Telegram (попытка %s): %s", attempt, e)
            if attempt == 10:
                raise
            _time.sleep(30)


if __name__ == "__main__":
    main()
