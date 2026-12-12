"""Логика бота без привязки к Telegram — так её проще проверять тестами."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .excel import TemplateInfo, build_order_file
from .parser import MAX_KG, PRODUCT_TITLES, RestaurantMatcher, fmt, parse_message, translit
from .storage import Storage

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
PRODUCT_ORDER = ["mix", "iceberg", "celery", "mint"]


def delivery_dates(send_day: date) -> list[date]:
    """Пт → сб и вс; сб → пн; остальные дни → следующий день."""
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

    # ---------------- расписание ----------------
    def sent_today(self, now: datetime) -> bool:
        last = self.st.last_sent_at()
        return bool(last and last.date() == now.date())

    def next_send(self, now: datetime) -> datetime:
        """Ближайшая отправка, в которую попадёт заказ, пришедший сейчас."""
        d = now.date()
        for i in range(0, 8):
            day = d + timedelta(days=i)
            if day.weekday() == 6:      # воскресенье — поставщик не работает
                continue
            at = datetime.combine(day, self.send_time, tzinfo=now.tzinfo)
            if i == 0 and (now >= at or self.sent_today(now)):
                continue
            return at
        raise RuntimeError("не удалось вычислить дату отправки")

    def should_send_now(self, now: datetime) -> bool:
        """Для плановой отправки и для догоняющей после перезапуска."""
        if now.weekday() == 6 or self.sent_today(now):
            return False
        at = datetime.combine(now.date(), self.send_time, tzinfo=now.tzinfo)
        if not (at <= now <= at + timedelta(hours=3)):
            return False
        # партия должна быть открыта до времени отправки: иначе это первый запуск бота
        # вечером, и слать пустой файл не нужно
        opened = self.st.open_batch_opened_at()
        return opened is not None and opened <= at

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
        order = parse_message(text, self.matcher)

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

        if not order.items:
            return f"⚠️ {restaurant}: не удалось разобрать заказ.\n" + "\n".join(order.problems)

        batch = self.st.current_batch(now)
        for it in order.items:
            self.st.upsert_item(batch, restaurant, it.product, it.kg, message_id, user_id, now)
        self.st.remember_message(chat_id, message_id, batch, restaurant)
        if not guessed:
            self.st.set_sender(user_id, restaurant)

        if order.problems:
            accepted = ", ".join(f"{PRODUCT_TITLES[i.product]} {fmt(i.kg)} кг" for i in order.items)
            if len(order.problem_products) == 1:
                self.last_pending = f"{batch}|{restaurant}|{order.problem_products[0]}"
                how = "Ответьте на это сообщение числом в кг (например 0,2)."
            else:
                how = "Пришлите эти позиции заново, с количеством в кг."
            return (f"⚠️ {restaurant}: не понял —\n" + "\n".join(order.problems) +
                    f"\n{how} Остальное принято: " + accepted + ".")

        if self.sent_today(now) and not self.confirm_all:
            # опоздал: сегодняшний файл уже ушёл, предупреждаем, куда попадёт заказ
            return f"⏰ {restaurant}: сегодняшний заказ уже отправлен поставщику.\n" + self._when_text(now)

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

    def handle_fix(self, pending: str, value: float, message_id: int, user_id: int, now: datetime) -> str:
        """Ответ числом на вопрос бота: ставим количество в ту позицию, о которой спрашивали."""
        batch_s, restaurant, product = pending.split("|")
        batch = int(batch_s)
        if self.st.is_batch_sent(batch):
            return "⚠️ Этот заказ уже отправлен поставщику, исправление не попало в файл. Напишите оператору."
        if value <= 0 or value > MAX_KG:
            return "⚠️ Странное количество. Напишите число в кг, например 0,2."
        self.st.upsert_item(batch, restaurant, product, value, message_id, user_id, now)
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
        missing = [r for r in self.tpl.restaurant_names if r not in orders]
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

