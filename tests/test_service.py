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
        "Бон Пойтахт\nМикс салат 2 кг\nМята 1 упак": ("Пойтахт", {"mix": 2, "mint": 1}),
        "Bon status\nMiks salat 2kg\nSeldr 2ta": ("Статус", {"mix": 2, "celery": 2}),
        "Бон Пойтахт\nМята 5 пуч\nAysberg 3 dona": ("Пойтахт", {"mint": 5, "iceberg": 3}),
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
    assert s.handle_message(-100, 6, 2, "Бон Пойтахт\nМята 5 пуч", at(11, 14, 4)) is None
    r = s.handle_message(-100, 2, 2, "Бон Пойтахт\nМикс салат 2 кг\nМята", at(11, 14, 5))
    assert r.startswith("⚠️ Пойтахт: не понял") and "Микс салат 2 кг" in r, r
    assert s.handle_message(-100, 3, 3, "Bon Yunusobod\nMiks salat 2 kg", at(11, 14, 6)).startswith("⚠️ Юнусабад")
    assert s.handle_message(-100, 4, 9, "Мята 0.2 кг", at(11, 14, 7)).startswith("⚠️ Не понял, для какой")
    assert s.handle_message(-100, 1, 1, "Бон Беруний\nМикс 4 кг", at(11, 15, 0), edited=True) is None
    assert s.st.batch_orders(s.st.current_batch(at(11, 15, 0)))["Беруний"] == {"mix": 4}
    s.send_batch(at(11, 17, 30))
    r = s.handle_message(-100, 5, 1, "Бон Беруний\nМикс 3 кг", at(11, 17, 45))
    assert r.startswith("⏰ Беруний") and "сб 12.12" in r, r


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

    # после отправки заказ уходит в следующую партию (сб → на понедельник)
    r = s.handle_message(-100, 99, 1, "Усман Насыр\nМикс салат 1 кг", at(11, 18, 0))
    assert "сб 12.12 в 17:30" in r and "14.12" in r, r
    assert s.summary_text(at(11, 18, 1)).count("•") == 1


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
    r = s.handle_message(-100, 1, 1, "Бон Статус\nМикс 1 кг", at(13, 12, 0))
    assert "пн 14.12" in r, r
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
