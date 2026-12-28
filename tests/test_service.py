"""Проверки логики бота. Запуск: python -m pytest tests  (или python tests/test_service.py)"""
import sys
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot.excel import read_template  # noqa: E402
from bot.parser import RestaurantMatcher, parse_message  # noqa: E402
from bot.service import OrderService, delivery_dates  # noqa: E402
from bot.storage import Storage  # noqa: E402

TZ = ZoneInfo("Asia/Tashkent")
TPL = read_template(ROOT / "templates" / "template.xlsx")


def at(d, hh, mm):
    return datetime(2026, 12, d, hh, mm, tzinfo=TZ)


def make_service(unit="kg", confirm_all=True):  # kg — чтобы проверять разбор без пересчёта
    tmp = tempfile.mkdtemp()
    return OrderService(Storage(Path(tmp) / "t.db"), TPL, time(17, 30), unit=unit, confirm_all=confirm_all)


def test_parser_variants():
    m = RestaurantMatcher(TPL.restaurant_names)
    cases = {
        "Бон Чехова\n05.12.2026\nМикс Салат - 9 кг\nМята - 0.800 гр\nСелдерей - 0.200 гр":
            ("Чехова", {"mix": 9, "mint": 0.8, "celery": 0.2}),
        "Bon Atlas chilonzor\nMiks salat 6kg\nAysberg 4kg": ("Атлас", {"mix": 6, "iceberg": 4}),
        "Бон ТБС\nАйзберк 3кг\nМикс салат\xa0\xa0\xa03.кг\xa0": ("TBC", {"iceberg": 3, "mix": 3}),
        "Бон Пойтахт\nМикс салат 2 кг\nМята 1 упак": ("Пойтахт", {"mix": 2, "mint": 0.2}),
        "Bon status\nMiks salat 2kg\nSeldr 2ta": ("Статус", {"mix": 2, "celery": 0.4}),
        "Бон Пойтахт\nМята 5 пуч\nAysberg 3 dona": ("Пойтахт", {"mint": 1, "iceberg": 0.6}),
        "Bon status\nMyata 3 puchok\nSeldr 2 sht": ("Статус", {"mint": 0.6, "celery": 0.4}),
        "Бон Самарканд Дарвоза\nмята 0.200гр": ("Самарканд Дарвоза", {"mint": 0.2}),
        "Bon Riveria\nMiks 0,5\nSilderi 0,2": ("Ривера", {"mix": 0.5, "celery": 0.2}),
        "Bon Magic\nMiks salat 1.2 kg": ("Межик сити", {"mix": 1.2}),
        "Усман Насыр\nКапуста 2 кг": ("Усмон Носир", {"iceberg": 2}),
        "Bon Beruniy\nAyzberk 2,5 kg": ("Беруний", {"iceberg": 2.5}),
        "Бон ТБС\n2.5-микс салат\n2 кг Айсберг": ("TBC", {"mix": 2.5, "iceberg": 2}),
        "Bon Sergeli\nAysberg 250 gr\nYalpiz 200 GR\nSelderey 100г": ("Сергели", {"iceberg": 0.25, "mint": 0.2, "celery": 0.1}),
    }
    for text, (rest, items) in cases.items():
        o = parse_message(text, m)
        assert o.restaurant == rest, (text, o.restaurants)
        assert {i.product: i.kg for i in o.items} == items, (text, o.items)


def test_absurd_qty_and_abay():
    m = RestaurantMatcher(TPL.restaurant_names)
    o = parse_message("Бон Пойтахт\nМикс салат 1,5 кг\nМята 200", m)
    assert [i.product for i in o.items] == ["mix"] and o.problems
    for t in ["Bon Alisher Navoiy (Abay)\nMiks salat 2 kg", "Bon Abay\nMiks salat 2 kg", "Бон Абай\nМикс 2 кг"]:
        o = parse_message(t, m)
        assert o.restaurant == "Навои" and not o.unknown_restaurants, (t, o)


def test_not_orders_ignored():
    s = make_service()
    for t in ["Добрый день !\nРивера\nМежик сити\nЧирчик\n\nВам нужна зелень?",
              "Можете пожалуйста сказать когда зелень приедет ?", "Qabul",
              "Бон ТБС\nИз микс салата вышел живой червь"]:
        assert s.handle_message(1, 1, 5, t, at(11, 12, 0)) is None


def test_quiet_mode_replies_only_on_problems():
    s = make_service(confirm_all=False)
    s.st.current_batch(at(11, 9, 0))
    assert s.handle_message(-100, 1, 1, "Бон Беруний\nМикс 3 кг\nАйсберг 2 кг", at(11, 14, 0)) is None
    assert s.handle_message(-100, 6, 2, "Бон Пойтахт\nМята 5 пуч", at(11, 14, 4)) is None   # спросит в 17:00
    r = s.handle_message(-100, 2, 2, "Бон Пойтахт\nМикс салат 2 кг\nМята", at(11, 14, 5))
    assert r.startswith("⚠️ Пойтахт: не понял") and "Микс салат 2 кг" in r, r
    assert s.handle_message(-100, 3, 3, "Bon Yunusobod\nMiks salat 2 kg", at(11, 14, 6)).startswith("⚠️ Юнусабад")
    assert s.handle_message(-100, 4, 9, "Мята 0.2 кг", at(11, 14, 7)).startswith("⚠️ Не понял, для какой")
    assert s.handle_message(-100, 1, 1, "Бон Беруний\nМикс 4 кг", at(11, 15, 0), edited=True) is None
    assert s.st.batch_orders(s.st.current_batch(at(11, 15, 0)))["Беруний"] == {"mix": 4}
    s.send_batch(at(11, 17, 30))
    r = s.handle_message(-100, 5, 1, "Бон Беруний\nМикс 3 кг", at(11, 17, 45))
    assert r.startswith("⛔ Беруний: Заказ уже сформирован, вы не успели"), r
    assert "Беруний" not in str(s.st.batch_orders(s.st.current_batch(at(11, 17, 46))))


def test_kg_to_pieces_round_up():
    from bot.excel import to_cell_value
    cases = [("mix", 2, 7), ("mix", 3.3, 11), ("mix", 6, 20), ("mix", 0.5, 2), ("mix", 1, 4),
             ("iceberg", 3, 6), ("iceberg", 3.6, 8), ("iceberg", 0.5, 1),
             ("mint", 0.6, 3), ("mint", 0.2, 1), ("mint", 0.4, 2), ("celery", 0.3, 3), ("celery", 0.25, 3)]
    for product, kg, pcs in cases:
        assert to_cell_value(product, kg, "packs") == pcs, (product, kg)


def test_fix_by_reply_number():
    s = make_service(confirm_all=False)
    s.st.current_batch(at(12, 9, 0))
    r = s.handle_message(-100, 1, 1, "Бон Глобус\nМикс салат 2,1\nМята 200", at(12, 15, 42))
    assert "Пришлите количество в кг одним числом" in r and s.last_pending, r
    ok = s.handle_fix(s.last_pending, 0.2, 2, 1, at(12, 15, 43))
    assert ok.startswith("✅ Глобус: Мята — 0,2 кг"), ok
    assert s.st.batch_orders(s.st.current_batch(at(12, 15, 44)))["Глобус"] == {"mix": 2.1, "mint": 0.2}
    # сообщение только из одной непонятной строки — тоже можно исправить числом
    r = s.handle_message(-100, 3, 1, "Бон Глобус\nМята 200", at(12, 16, 0))
    assert s.last_pending and "Остальное" not in r, r
    s.handle_fix(s.last_pending, 0.3, 4, 1, at(12, 16, 1))
    assert s.st.batch_orders(s.st.current_batch(at(12, 16, 2)))["Глобус"]["mint"] == 0.3


def test_evening_questions_and_no_order():
    s = make_service(confirm_all=False)
    s.st.current_batch(at(14, 9, 0))
    assert s.handle_message(-100, 1, 1, "Бон Пойтахт\nМикс 2 кг\nМята 5 пуч", at(14, 12, 0)) is None
    assert s.handle_message(-100, 2, 2, "Бон Чехова\nМята - 0.400 гр\nСельдерей 0,2", at(14, 13, 0)) is None
    orders = s.st.batch_orders(s.st.current_batch(at(14, 13, 1)))
    assert orders["Пойтахт"]["mint"] == 1.0 and orders["Чехова"]["mint"] == 0.4   # по правилу
    assert not s.evening_due(at(14, 16, 59)) and s.evening_due(at(14, 17, 0))
    no = s.no_order_text(at(14, 17, 0))
    assert no.startswith("⏰ Нет заказа: Ривера, Навои") and "Пойтахт" not in no and no.endswith("Когда ожидать?")
    assert "Бектемир" not in no and "Чирчик" in no   # ЦС Бектемир — другой поставщик
    qs = s.questions(at(14, 17, 0))
    assert len(qs) == 2 and qs[0]["message_id"] == 1, qs
    assert "5 пучк. по 0,2 кг = 1 кг" in qs[0]["text"] and len(qs[0]["buttons"]) == 3
    s.mark_evening_done(at(14, 17, 0))
    for q in qs:
        s.st.mark_nuance(q["id"], asked=True)
    assert not s.evening_due(at(14, 17, 5)) and s.questions(at(14, 17, 5)) == []
    # менеджер выбрал «5 кг»
    text, _ = s.resolve_nuance(qs[0]["id"], "a", at(14, 17, 10))
    assert text == "✅ Пойтахт: Мята — 5 кг, принято.", text
    # «Другое» по Чехова → число
    text, pending = s.resolve_nuance(qs[1]["id"], "o", at(14, 17, 11))
    assert pending and "пришлите количество" in text
    assert s.handle_fix(pending, 0.6, 50, 2, at(14, 17, 12)).startswith("✅ Чехова: Мята — 0,6")
    orders = s.st.batch_orders(s.st.current_batch(at(14, 17, 13)))
    assert orders["Пойтахт"]["mint"] == 5 and orders["Чехова"]["mint"] == 0.6
    # нюанс после 17:00 — спросить сразу
    s.handle_message(-100, 3, 3, "Бон Беруний\nМята 2 шт", at(14, 17, 15))
    assert s.ask_now and len(s.questions(at(14, 17, 15))) == 1
    # после отправки кнопки и числа уже не меняют файл
    s.send_batch(at(14, 17, 30))
    text, _ = s.resolve_nuance(s.questions(at(14, 17, 15))[0]["id"] if s.questions(at(14, 17, 15)) else qs[0]["id"], "r", at(14, 17, 31))
    assert "уже отправлен" in text, text


def test_saturday_short_day():
    s = make_service(confirm_all=False)
    s.st.current_batch(at(19, 9, 0))                         # 19.12 — суббота
    assert s.handle_message(-100, 1, 1, "Бон Пойтахт\nМята 5 пуч", at(19, 12, 0)) is None
    assert not s.evening_due(at(19, 16, 29)) and s.evening_due(at(19, 16, 30))
    assert not s.should_send_now(at(19, 16, 59)) and s.should_send_now(at(19, 17, 0))
    s.send_batch(at(19, 17, 0))
    assert "не успели" in s.handle_message(-100, 2, 1, "Бон Атлас\nМикс 2 кг", at(19, 17, 10))
    assert s.handle_message(-100, 3, 1, "Бон Атлас\nМикс 2 кг", at(19, 17, 30)) is None
    # в будни — как раньше
    assert s.send_time_for(date(2026, 12, 18)) == time(17, 30) and s.close_time(date(2026, 12, 18)) == time(18, 0)


def test_delivery_dates():
    assert delivery_dates(date(2026, 12, 11)) == [date(2026, 12, 12), date(2026, 12, 13)]   # пт
    assert delivery_dates(date(2026, 12, 12)) == [date(2026, 12, 14)]                       # сб
    assert delivery_dates(date(2026, 12, 14)) == [date(2026, 12, 15)]                       # пн


def test_full_day_and_file():
    s = make_service()
    s.st.current_batch(at(11, 9, 0))
    msgs = [
        (13, 41, "Усман Насыр\n\nМикс салат 8 кг\nАйсберг 4.5 кг\nСельдерей 0.3 кг"),
        (14, 21, "Bon Atlas chilonzor\nMiks salat 4kg\nAysberg 3kg\nMyata 0.2"),
        (16, 58, "Добрый день\nБон Чехова\n12.12.2026\n\nМикс Салат - 9 кг\nАйсберг - 6 кг\nМята - 0.400 гр"),
    ]
    for i, (hh, mm, t) in enumerate(msgs):
        r = s.handle_message(-100, i + 10, i + 1, t, at(11, hh, mm))
        assert r and r.startswith("✅"), r
        assert "сегодня в 17:30" in r and "12.12 и 13.12" in r, r
    # повторное сообщение кофейни заменяет только указанные позиции
    s.handle_message(-100, 50, 2, "Bon Atlas\nAysberg 2kg", at(11, 16, 0))

    assert s.should_send_now(at(11, 17, 30))
    out = s.send_batch(at(11, 17, 30))
    assert out.caption == "✅Заказы на 12.12.2026г и 13.12.2026г оформлены✅"
    assert out.filename == "Green process 12.12.2026.xlsx"
    assert not s.should_send_now(at(11, 17, 31))

    path = Path(tempfile.mkdtemp()) / out.filename
    path.write_bytes(out.content)
    ws = openpyxl.load_workbook(path).worksheets[0]
    rows, cols = TPL.restaurant_rows, TPL.product_cols
    assert ws.cell(rows["Атлас"], cols["iceberg"]).value == 2
    assert ws.cell(rows["Атлас"], cols["mix"]).value == 4
    assert ws.cell(rows["Чехова"], cols["mint"]).value == 0.4
    assert ws.cell(rows["Усмон Носир"], cols["celery"]).value == 0.3
    assert ws.cell(rows["Ривера"], cols["mix"]).value is None
    # формулы поставщика на месте
    assert ws["C20"].value == "=SUM(C4:C19)" and ws["E26"].value == "=C26*D26"

    # после отправки — «не успели», после 18:00 — не обрабатывается, на следующий день — принимается
    assert "не успели" in s.handle_message(-100, 98, 1, "Усман Насыр\nМикс салат 1 кг", at(11, 17, 50))
    assert s.handle_message(-100, 99, 1, "Усман Насыр\nМикс салат 1 кг", at(11, 18, 0)) is None
    r = s.handle_message(-100, 100, 1, "Усман Насыр\nМикс салат 1 кг", at(12, 9, 0))
    assert "сегодня в 17:00" in r and "14.12" in r, r   # суббота — 17:00
    assert s.summary_text(at(12, 9, 1)).count("•") == 1


def test_edit_and_sender_fallback():
    s = make_service()
    s.handle_message(-100, 1, 7, "Bon Sergeli\nMiks salat 1.5\nAysberg 1kg", at(14, 15, 0))
    r = s.handle_message(-100, 1, 7, "Bon Sergeli\nMiks salat 2", at(14, 15, 5), edited=True)
    assert "исправлено" in r and "Айсберг" not in r, r
    r = s.handle_message(-100, 2, 7, "Мята 0.2 кг", at(14, 15, 10))
    assert "по отправителю" in r and "Мята — 0,2" in r, r
    r = s.handle_message(-100, 3, 8, "Мята 0.2 кг", at(14, 15, 10))
    assert r.startswith("⚠️ Не понял, для какой кофейни"), r


def test_first_start_in_evening_does_not_send_empty():
    s = make_service()
    s.st.current_batch(at(14, 18, 0))                       # бот впервые запущен в 18:00
    assert not s.should_send_now(at(14, 18, 1))
    assert s.should_send_now(at(15, 17, 30))                # а на следующий день — отправит
    assert not s.should_send_now(at(15, 17, 29))


def test_no_sunday_send_and_packs_mode():
    s = make_service(unit="packs")
    assert not s.should_send_now(at(13, 17, 30))           # воскресенье
    assert s.handle_message(-100, 2, 1, "Бон Статус\nМикс 1 кг", at(13, 12, 0)).startswith("⛔ В воскресенье")
    r = s.handle_message(-100, 1, 1, "Бон Статус\nМикс 1 кг", at(14, 9, 0))
    assert "сегодня" in r, r
    out = s.send_batch(at(14, 17, 30))
    path = Path(tempfile.mkdtemp()) / "x.xlsx"
    path.write_bytes(out.content)
    ws = openpyxl.load_workbook(path).worksheets[0]
    assert ws.cell(TPL.restaurant_rows["Статус"], TPL.product_cols["mix"]).value == 4   # 1 кг / 0,3 вверх


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_typo_and_unknown_product():
    s = make_service(confirm_all=False)
    s.st.current_batch(at(14, 9, 0))
    # опечатка «Айсьерг»: позиция угадана, вопрос задаётся сразу (не ждёт 17:00)
    assert s.handle_message(-100, 1, 1, "Бон глобус\n19.12.2026\n\nМикс салат 1,8\nАйсьерг 1,5\nМята 0,2",
                            at(14, 15, 6)) is None
    assert s.ask_now
    batch = s.st.current_batch(at(14, 15, 7))
    assert s.st.batch_orders(batch)["Глобус"] == {"mix": 1.8, "mint": 0.2, "iceberg": 1.5}
    qs = s.questions(at(14, 15, 7))
    assert len(qs) == 1 and "Айсьерг 1,5" in qs[0]["text"] and qs[0]["message_id"] == 1
    labels = [b[0] for b in qs[0]["buttons"]]
    assert labels[0] == "✅ Айсберг 1,5 кг" and labels[-1] == "❌ Не заказывать" and len(labels) == 5
    # выбрал другую позицию — угаданная убирается
    nid = qs[0]["id"]
    text, _ = s.resolve_nuance(nid, "p-celery", at(14, 15, 8))
    assert text.startswith("✅ Глобус: Сельдерей — 1,5 кг")
    assert s.st.batch_orders(batch)["Глобус"] == {"mix": 1.8, "mint": 0.2, "celery": 1.5}
    assert s.resolve_nuance(nid, "r", at(14, 15, 9))[0] == "Уже отвечено."
    # незнакомая позиция: в файл не идёт, бот спрашивает
    assert s.handle_message(-100, 2, 2, "Бон Ривера\nМикс 2\nПомидор 3", at(14, 15, 10)) is None
    qs = s.questions(at(14, 15, 11))
    assert len(qs) == 1 and "Помидор 3" in qs[0]["text"] and len(qs[0]["buttons"]) == 5
    assert s.st.batch_orders(batch)["Ривера"] == {"mix": 2.0}
    s.st.mark_nuance(qs[0]["id"], asked=True)
    assert s.resolve_nuance(qs[0]["id"], "x", at(14, 15, 12))[0].startswith("❌ Ривера")
    assert s.st.batch_orders(batch)["Ривера"] == {"mix": 2.0}
    # пучки до 17:00 по-прежнему не спрашиваются
    s.handle_message(-100, 3, 3, "Бон Навои\nМята 5 пуч", at(14, 15, 20))
    assert s.questions(at(14, 15, 21)) == []
    # «не заказывать» при опечатке убирает угаданную позицию
    s.handle_message(-100, 4, 4, "Бон Атлас\nСаладмикс 1", at(14, 15, 30))
    q = [q for q in s.questions(at(14, 15, 31))][0]
    assert s.st.batch_orders(batch)["Атлас"] == {"mix": 1.0}
    s.resolve_nuance(q["id"], "x", at(14, 15, 32))
    assert "Атлас" not in s.st.batch_orders(batch)


def test_packs_unit():
    from bot.parser import RestaurantMatcher, parse_message
    m = RestaurantMatcher(["Пойтахт"])
    o = parse_message("Бон Пойтахт\n\nМикс салат 0,9 кг\nАйсберг 1,5 кг\nМята 1 упак", m)
    assert {i.product: (i.kg, i.nuance) for i in o.items} == {"mix": (0.9, None), "iceberg": (1.5, None),
                                                              "mint": (0.2, None)}
    o = parse_message("Бон Пойтахт\nМикс 2 упаковки\nАйсберг 3 пачки", m)
    assert {i.product: i.kg for i in o.items} == {"mix": 0.6, "iceberg": 1.5}


def test_new_year_holidays():
    from datetime import date
    from bot.service import delivery_dates, is_closed
    assert delivery_dates(date(2026, 12, 29)) == [date(2026, 12, 30)]
    assert delivery_dates(date(2026, 12, 30)) == [date(2026, 12, 31), date(2027, 1, 1)]
    assert delivery_dates(date(2026, 12, 31)) == [date(2027, 1, 2), date(2027, 1, 3)]
    assert delivery_dates(date(2027, 1, 2)) == [date(2027, 1, 4)]
    assert is_closed(date(2027, 1, 1)) and not is_closed(date(2026, 12, 31))
    s = make_service(confirm_all=False)
    tz = at(14, 9, 0).tzinfo
    d = lambda y, m, dd, hh, mm: datetime(y, m, dd, hh, mm, tzinfo=tz)
    # 31.12: двойной заказ, подпись на 02.01 и 03.01
    s.st.current_batch(d(2026, 12, 31, 9, 0))
    assert s.handle_message(-100, 1, 1, "Бон Ривера\nМикс 2", d(2026, 12, 31, 12, 0)) is None
    assert s.should_send_now(d(2026, 12, 31, 17, 30))
    out = s.send_batch(d(2026, 12, 31, 17, 30))
    assert out.caption == "✅Заказы на 02.01.2027г и 03.01.2027г оформлены✅"
    assert out.filename == "Green process 02.01.2027.xlsx"
    # 01.01: заказы не принимаются, ни уточнений, ни отправки
    txt = s.handle_message(-100, 2, 1, "Бон Ривера\nМикс 2", d(2027, 1, 1, 12, 0))
    assert txt == "⛔ 1 января заказы не принимаются (праздник). Оформите заказ 2 января (на 4 января)."
    assert not s.evening_due(d(2027, 1, 1, 17, 0)) and not s.should_send_now(d(2027, 1, 1, 17, 30))
    assert s.handle_message(-100, 3, 1, "С Новым годом!", d(2027, 1, 1, 12, 0)) is None
    # 02.01 (сб): обычная суббота, файл в 17:00 на 04.01
    s.st.current_batch(d(2027, 1, 2, 9, 0))
    s.handle_message(-100, 4, 1, "Бон Ривера\nМикс 1", d(2027, 1, 2, 12, 0))
    assert s.should_send_now(d(2027, 1, 2, 17, 0))
    assert s.send_batch(d(2027, 1, 2, 17, 0)).caption == "✅Заказы на 04.01.2027г оформлены✅"
