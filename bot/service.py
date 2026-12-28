"""Логика бота без привязки к Telegram — так её проще проверять тестами."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .excel import TemplateInfo, build_order_file
from .parser import MAX_KG, PRODUCT_TITLES, RestaurantMatcher, fmt, parse_message, translit
from .storage import Storage

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
# Распорядок дня (пн–пт). В субботу у поставщика короткий день: всё на 30 минут раньше
# (уточнения 16:30, файл 17:00, приём закрыт 17:30).
EVENING_BEFORE = timedelta(minutes=30)   # за сколько до отправки: уточнения и «Нет заказа»
CLOSE_AFTER = timedelta(minutes=30)      # через сколько после отправки сообщения не обрабатываются
SATURDAY_SEND = time(17, 0)

SUNDAY_TEXT = "⛔ В воскресенье заказы не принимаются. Оформите заказ в понедельник."
LATE_TEXT = "⛔ {who}Заказ уже сформирован, вы не успели. Оформите свой заказ на завтра повторно."
PRODUCT_ORDER = ["mix", "iceberg", "celery", "mint"]
# кофейни, которые не попадают в список «Нет заказа» (зелень им возит другой поставщик)
NO_REMINDER = {"ЦС Бектемир"}
IMMEDIATE = ("typo", "unknown")   # эти вопросы бот задаёт сразу, остальные — в 17:00
log = logging.getLogger("greenbot")


# Праздничный график поставщика (Новый год 2027):
# 30.12 — заказ на 31.12 и 01.01; 31.12 — двойной заказ на 02.01 и 03.01;
# 01.01 — заказы не принимаются; 02.01 (сб) — заказ на 04.01 (по обычному субботнему правилу).
HOLIDAY_DELIVERY: dict[date, list[date]] = {
    date(2026, 12, 30): [date(2026, 12, 31), date(2027, 1, 1)],
    date(2026, 12, 31): [date(2027, 1, 2), date(2027, 1, 3)],
}
CLOSED_DAYS: set[date] = {date(2027, 1, 1)}   # кроме воскресений
HOLIDAY_TEXT = "⛔ {day} заказы не принимаются (праздник). Оформите заказ {next}."
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
          "октября", "ноября", "декабря"]


def is_closed(day: date) -> bool:
    """В этот день заказы не принимаются и файл не отправляется."""
    return day.weekday() == 6 or day in CLOSED_DAYS


def delivery_dates(send_day: date) -> list[date]:
    """Пт → сб и вс; сб → пн; остальные дни → следующий день; праздники — по HOLIDAY_DELIVERY."""
    if send_day in HOLIDAY_DELIVERY:
        return HOLIDAY_DELIVERY[send_day]
    wd = send_day.weekday()
    if wd == 4:
        return [send_day + timedelta(days=1), send_day + timedelta(days=2)]
    if wd == 5:
        return [send_day + timedelta(days=2)]
    return [send_day + timedelta(days=1)]


def dates_text(days: list[date]) -> str:
    return " и ".join(d.strftime("%d.%m.%Y") + "г" for d in days)


@dataclass
class Outgoing:
    """Что отправить в группу в момент отправки поставщику."""
    caption: str
    filename: str | None = None
    content: bytes | None = None


class OrderService:
    def __init__(self, storage: Storage, template: TemplateInfo, send_time: time,
                 unit: str = "packs", tz=None, confirm_all: bool = False):
        self.confirm_all = confirm_all   # False — писать только когда что-то не понял
        self.st = storage
        self.tpl = template
        self.send_time = send_time
        self.unit = unit
        self.tz = tz
        self.matcher = RestaurantMatcher(template.restaurant_names)
        self.last_pending: str | None = None
        self.ask_now = False

    # ---------------- расписание ----------------
    def send_time_for(self, day: date) -> time:
        """Время отправки поставщику в этот день (в субботу — раньше)."""
        return SATURDAY_SEND if day.weekday() == 5 else self.send_time

    def _shift(self, day: date, delta: timedelta) -> time:
        return (datetime.combine(day, self.send_time_for(day)) + delta).time()

    def evening_time(self, day: date) -> time:
        return self._shift(day, -EVENING_BEFORE)

    def close_time(self, day: date) -> time:
        return self._shift(day, CLOSE_AFTER)

    def sent_today(self, now: datetime) -> bool:
        last = self.st.last_sent_at()
        return bool(last and last.date() == now.date())

    def next_send(self, now: datetime) -> datetime:
        """Ближайшая отправка, в которую попадёт заказ, пришедший сейчас."""
        d = now.date()
        for i in range(0, 8):
            day = d + timedelta(days=i)
            if is_closed(day):          # воскресенье или праздник — поставщик не работает
                continue
            at = datetime.combine(day, self.send_time_for(day), tzinfo=now.tzinfo)
            if i == 0 and (now >= at or self.sent_today(now)):
                continue
            return at
        raise RuntimeError("не удалось вычислить дату отправки")

    def should_send_now(self, now: datetime) -> bool:
        """Для плановой отправки и для догоняющей после перезапуска."""
        if is_closed(now.date()) or self.sent_today(now):
            return False
        at = datetime.combine(now.date(), self.send_time_for(now.date()), tzinfo=now.tzinfo)
        if not (at <= now <= at + timedelta(hours=3)):
            return False
        # партия должна быть открыта до времени отправки: иначе это первый запуск бота
        # вечером, и слать пустой файл не нужно
        opened = self.st.open_batch_opened_at()
        return opened is not None and opened <= at

    def holiday_text(self, now: datetime) -> str:
        d = now.date()
        nxt = self.next_send(now).date()
        deliv = " и ".join(f"{x.day} {MONTHS[x.month - 1]}" for x in delivery_dates(nxt))
        return HOLIDAY_TEXT.format(day=f"{d.day} {MONTHS[d.month - 1]}",
                                   next=f"{nxt.day} {MONTHS[nxt.month - 1]} (на {deliv})")

    def _when_text(self, now: datetime) -> str:
        at = self.next_send(now)
        day = "сегодня" if at.date() == now.date() else f"{WEEKDAYS[at.weekday()]} {at:%d.%m}"
        deliv = " и ".join(d.strftime("%d.%m") for d in delivery_dates(at.date()))
        return f"📦 Уйдёт поставщику {day} в {at:%H:%M} (заказ на {deliv})"

    # ---------------- входящие сообщения ----------------
    def handle_message(self, chat_id: int, message_id: int, user_id: int, text: str,
                       now: datetime, edited: bool = False, is_reply: bool = False) -> str | None:
        """Возвращает текст ответа менеджеру или None, если сообщение — не заказ.
        Если в ответе бот спрашивает про одну позицию, в self.last_pending остаётся
        «партия|кофейня|позиция» — чтобы менеджер мог ответить на сообщение бота одним числом."""
        self.last_pending = None
        self.ask_now = False
        order = parse_message(text, self.matcher)

        # окна приёма: в воскресенье — отказ; после 17:30 — «не успели»; после 18:00 — не обрабатываем
        if is_closed(now.date()):
            if not order.is_order:
                return None
            if now.weekday() == 6:
                return SUNDAY_TEXT
            return self.holiday_text(now)
        if now.time() >= self.close_time(now.date()):
            return None
        if now.time() >= self.send_time_for(now.date()):
            if not order.is_order:
                return None
            who = f"{order.restaurant}: " if order.restaurant else ""
            return LATE_TEXT.format(who=who)

        prev = self.st.get_message(chat_id, message_id) if edited else None
        if edited and prev is not None:
            if self.st.is_batch_sent(prev["batch_id"]):
                return ("⚠️ Этот заказ уже отправлен поставщику, исправление не попало в файл. "
                        "Напишите оператору.")
            self.st.delete_message_items(prev["batch_id"], message_id)
            if not order.is_order:
                return "🗑 Заказ из этого сообщения удалён." if self.confirm_all else None

        if not order.is_order:
            return None

        if order.unknown_restaurants and not order.restaurants:
            names = ", ".join(order.unknown_restaurants)
            return (f"⚠️ {names} нет в таблице поставщика — заказ не принят. "
                    "Обратитесь к оператору.")

        if len(order.restaurants) > 1:
            return ("⚠️ В сообщении несколько кофеен (" + ", ".join(order.restaurants) +
                    "). Отправьте заказ каждой кофейни отдельным сообщением.")

        restaurant = order.restaurant
        guessed = False
        if restaurant is None:
            remembered = self.st.get_sender(user_id)
            if remembered and not is_reply:
                restaurant, guessed = remembered, True
            else:
                return ("⚠️ Не понял, для какой кофейни заказ. "
                        "Напишите название в первой строке, например «Бон Беруний».")

        batch = self.st.current_batch(now)
        for it in order.items:
            self.st.upsert_item(batch, restaurant, it.product, it.kg, message_id, user_id, now)
            if it.nuance:
                # пучки / «0,2 гр»: в файл идёт значение по правилу, а в 17:00 бот уточнит;
                # опечатка: в файл идёт угаданная позиция, бот сразу спрашивает с кнопками
                self.st.add_nuance(batch, chat_id, message_id, user_id, restaurant, it.product, it.raw,
                                   it.nuance, it.kg, it.alt_kg)
                if it.nuance in IMMEDIATE or self.evening_done(now):
                    self.ask_now = True
            else:
                self.st.drop_nuance(batch, restaurant, it.product)
        for raw, kg in order.unknown_lines:
            # «Помидор 2»: позиция не распознана — в файл не идёт, бот сразу спрашивает, что это
            self.st.add_nuance(batch, chat_id, message_id, user_id, restaurant, "?", raw, "unknown", kg, None)
            self.ask_now = True
        log.info("Заказ: %s%s (сообщение %s%s): %s%s", restaurant, " — по отправителю" if guessed else "",
                 message_id, ", исправлено" if edited else "",
                 ", ".join(f"{i.product} {fmt(i.kg)}" + (f" [{i.nuance}]" if i.nuance else "") for i in order.items),
                 f"; не распознано строк: {len(order.unknown_lines)}" if order.unknown_lines else "")
        self.st.remember_message(chat_id, message_id, batch, restaurant)
        if not guessed:
            self.st.set_sender(user_id, restaurant)

        if order.problems:
            accepted = ", ".join(f"{PRODUCT_TITLES[i.product]} {fmt(i.kg)} кг" for i in order.items)
            accepted = f" Остальное принято: {accepted}." if accepted else ""
            if len(order.problem_products) == 1:
                self.last_pending = f"{batch}|{restaurant}|{order.problem_products[0]}"
                how = "Пришлите количество в кг одним числом (например 0,2)."
            else:
                how = "Пришлите эти позиции заново, с количеством в кг."
            return (f"⚠️ {restaurant}: не понял —\n" + "\n".join(order.problems) +
                    f"\n{how}{accepted}")

        if not self.confirm_all:
            return None

        full = self.st.batch_orders(batch).get(restaurant, {})
        lines = [f"✅ {restaurant}" + (" (определил по отправителю)" if guessed else "") +
                 (" — исправлено" if edited else "") + ":"]
        for p in PRODUCT_ORDER:
            if p in full:
                lines.append(f"• {PRODUCT_TITLES[p]} — {fmt(full[p])} кг")
        lines.append("")
        lines.append(self._when_text(now))
        return "\n".join(lines)

    # ---------------- 17:00: уточнения и «Нет заказа» ----------------
    def evening_done(self, now: datetime) -> bool:
        return self.st.get_setting("evening_done") == now.date().isoformat()

    def evening_due(self, now: datetime) -> bool:
        return (not is_closed(now.date())
                and self.evening_time(now.date()) <= now.time() < self.send_time_for(now.date())
                and not self.evening_done(now))

    def mark_evening_done(self, now: datetime) -> None:
        self.st.set_setting("evening_done", now.date().isoformat())

    def no_order_text(self, now: datetime) -> str | None:
        orders = self.st.batch_orders(self.st.current_batch(now))
        missing = [r for r in self.tpl.restaurant_names
                   if r not in orders and r.strip() not in NO_REMINDER]
        if not missing:
            return None
        return "⏰ Нет заказа: " + ", ".join(m.strip() for m in missing) + ". Когда ожидать?"

    def questions(self, now: datetime) -> list[dict]:
        """Незаданные вопросы текущей партии: текст и кнопки.
        Опечатки — сразу; пучки/граммы — только с 17:00 (после вечерней проверки)."""
        out = []
        evening = self.evening_done(now) or now.time() >= self.evening_time(now.date())
        for n in self.st.unasked_nuances(self.st.current_batch(now)):
            if not evening and n["kind"] not in IMMEDIATE:
                continue
            if n["kind"] in IMMEDIATE:
                if n["kind"] == "typo":
                    guess = PRODUCT_TITLES[n["product"]]
                    text = (f"❓ {n['restaurant']}: «{n['raw']}» — не понял позицию. "
                            f"Это {guess.lower()}, {fmt(n['rule_kg'])} кг?")
                    buttons = [(f"✅ {guess} {fmt(n['rule_kg'])} кг", f"nz:{n['id']}:r")]
                else:
                    text = (f"❓ {n['restaurant']}: «{n['raw']}» — не понял позицию. "
                            f"Выберите, что это ({fmt(n['rule_kg'])} кг):")
                    buttons = []
                for p in PRODUCT_ORDER:
                    if p != n["product"]:
                        buttons.append((f"{PRODUCT_TITLES[p]} {fmt(n['rule_kg'])} кг", f"nz:{n['id']}:p-{p}"))
                buttons.append(("❌ Не заказывать", f"nz:{n['id']}:x"))
                out.append({"id": n["id"], "chat_id": n["chat_id"], "message_id": n["message_id"],
                            "text": text, "buttons": buttons})
                continue
            title = PRODUCT_TITLES[n["product"]]
            if n["kind"] == "bunch":
                count = n["alt_kg"]
                text = (f"❓ {n['restaurant']}: «{n['raw']}» — это {fmt(count)} пучк. по 0,2 кг = "
                        f"{fmt(n['rule_kg'])} кг?")
                buttons = [(f"✅ {fmt(n['rule_kg'])} кг ({fmt(count)} пучк.)", f"nz:{n['id']}:r"),
                           (f"{fmt(count)} кг", f"nz:{n['id']}:a")]
            else:
                text = f"❓ {n['restaurant']}: «{n['raw']}» — это {fmt(n['rule_kg'])} кг {title.lower()}?"
                buttons = [(f"✅ {fmt(n['rule_kg'])} кг", f"nz:{n['id']}:r")]
            buttons.append(("✏️ Другое количество", f"nz:{n['id']}:o"))
            out.append({"id": n["id"], "chat_id": n["chat_id"], "message_id": n["message_id"],
                        "text": text, "buttons": buttons})
        return out

    def resolve_nuance(self, nuance_id: int, choice: str, now: datetime) -> tuple[str, str | None]:
        """Нажата кнопка под вопросом. Возвращает (новый текст сообщения, pending для «Другое»)."""
        n = self.st.get_nuance(nuance_id)
        if n is None:
            return "Вопрос устарел.", None
        if self.st.is_batch_sent(n["batch_id"]):
            return f"⚠️ {n['restaurant']}: заказ уже отправлен поставщику, изменить нельзя.", None
        if n["resolved"]:
            return "Уже отвечено.", None
        if n["kind"] in IMMEDIATE:
            # опечатка / незнакомая позиция: выбор позиции кнопкой
            if n["kind"] == "typo" and choice != "r":
                self.st.delete_item(n["batch_id"], n["restaurant"], n["product"], n["message_id"])
            self.st.mark_nuance(nuance_id, resolved=True)
            if choice == "x":
                return f"❌ {n['restaurant']}: «{n['raw']}» — не заказываем.", None
            product = n["product"] if choice == "r" else choice.split("-", 1)[1]
            if product not in PRODUCT_TITLES:
                return "Вопрос устарел.", None
            self.st.upsert_item(n["batch_id"], n["restaurant"], product, n["rule_kg"], n["message_id"],
                                n["user_id"], now)
            return f"✅ {n['restaurant']}: {PRODUCT_TITLES[product]} — {fmt(n['rule_kg'])} кг, принято.", None
        title = PRODUCT_TITLES[n["product"]]
        if choice == "o":
            return (f"✏️ {n['restaurant']}: «{n['raw']}» — пришлите количество {title.lower()} в кг "
                    "одним числом (например 0,4).", f"{n['batch_id']}|{n['restaurant']}|{n['product']}")
        kg = n["rule_kg"] if choice == "r" or n["alt_kg"] is None else n["alt_kg"]
        self.st.upsert_item(n["batch_id"], n["restaurant"], n["product"], kg, n["message_id"], n["user_id"], now)
        self.st.mark_nuance(nuance_id, resolved=True)
        return f"✅ {n['restaurant']}: {title} — {fmt(kg)} кг, принято.", None

    def handle_fix(self, pending: str, value: float, message_id: int, user_id: int, now: datetime) -> str:
        """Ответ числом на вопрос бота: ставим количество в ту позицию, о которой спрашивали."""
        batch_s, restaurant, product = pending.split("|")
        batch = int(batch_s)
        if self.st.is_batch_sent(batch):
            return "⚠️ Этот заказ уже отправлен поставщику, исправление не попало в файл. Напишите оператору."
        if value <= 0 or value > MAX_KG:
            return "⚠️ Странное количество. Напишите число в кг, например 0,2."
        if is_closed(now.date()) or now.time() >= self.send_time_for(now.date()):
            return LATE_TEXT.format(who=f"{restaurant}: ")
        self.st.upsert_item(batch, restaurant, product, value, message_id, user_id, now)
        self.st.drop_nuance(batch, restaurant, product)
        return f"✅ {restaurant}: {PRODUCT_TITLES[product]} — {fmt(value)} кг, принято."

    # ---------------- команды оператора ----------------
    def summary_text(self, now: datetime) -> str:
        batch = self.st.current_batch(now)
        orders = self.st.batch_orders(batch)
        if not orders:
            return "Пока заказов нет.\n" + self._when_text(now)
        lines = ["📋 Текущие заказы:"]
        totals = {p: 0.0 for p in PRODUCT_ORDER}
        for rest in self.tpl.restaurant_names:
            items = orders.get(rest)
            if not items:
                continue
            parts = []
            for p in PRODUCT_ORDER:
                if p in items:
                    parts.append(f"{PRODUCT_TITLES[p]} {fmt(items[p])}")
                    totals[p] += items[p]
            lines.append(f"• {rest}: " + ", ".join(parts))
        missing = [r for r in self.tpl.restaurant_names
                   if r not in orders and r.strip() not in NO_REMINDER]
        lines.append("")
        lines.append("Итого, кг: " + ", ".join(f"{PRODUCT_TITLES[p]} {fmt(totals[p])}" for p in PRODUCT_ORDER))
        if missing:
            lines.append("Нет заказа: " + ", ".join(missing))
        lines.append(self._when_text(now))
        return "\n".join(lines)

    def clear(self, restaurant_query: str, now: datetime) -> str:
        found, _ = self.matcher.find(translit(restaurant_query))
        if len(found) != 1:
            return "Укажите одну кофейню, например: /clear Беруний"
        n = self.st.clear_restaurant(self.st.current_batch(now), found[0])
        return f"🗑 Заказ «{found[0]}» удалён." if n else f"У «{found[0]}» нет заказа в текущей партии."

    def build_preview(self, now: datetime) -> Outgoing:
        batch = self.st.current_batch(now)
        return self._outgoing(self.st.batch_orders(batch), self.next_send(now).date())

    def prepare_send(self, now: datetime) -> tuple[int, Outgoing]:
        """Формирует файл текущей партии. Партию закрывает commit_send — после успешной отправки."""
        batch = self.st.current_batch(now)
        return batch, self._outgoing(self.st.batch_orders(batch), now.date())

    def commit_send(self, batch_id: int, now: datetime) -> None:
        self.st.mark_sent(batch_id, now)
        self.st.current_batch(now)    # сразу открываем следующую партию

    def send_batch(self, now: datetime) -> Outgoing:
        batch, out = self.prepare_send(now)
        self.commit_send(batch, now)
        return out

    def _outgoing(self, orders: dict, send_day: date) -> Outgoing:
        days = delivery_dates(send_day)
        if not orders:
            return Outgoing(caption=f"На {dates_text(days)} заказов не поступило.")
        content = build_order_file(self.tpl, orders, self.unit)
        filename = f"Green process {days[0]:%d.%m.%Y}.xlsx"
        return Outgoing(caption=f"✅Заказы на {dates_text(days)} оформлены✅",
                        filename=filename, content=content)

