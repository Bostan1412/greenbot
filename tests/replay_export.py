"""Прогоняет парсер по выгрузке группы и печатает, что он понял.

python tests/replay_export.py путь/к/выгрузке.xlsx
"""
import re
import sys
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.parser import RestaurantMatcher, parse_message, fmt, PRODUCT_TITLES  # noqa: E402
from bot.excel import read_template  # noqa: E402

HDR = re.compile(r"^\[(\d\d\.\d\d\.\d{4}) (\d{1,2}:\d\d)\] (.+?): ?(.*)$")


def messages(path):
    ws = openpyxl.load_workbook(path).worksheets[0]
    cur = None
    for (v,) in ws.iter_rows(values_only=True):
        if v is None or not isinstance(v, (str, int, float)):
            continue
        v = str(v)
        m = HDR.match(v)
        if m:
            if cur:
                yield cur
            cur = {"date": m.group(1), "time": m.group(2), "who": m.group(3), "lines": [m.group(4)]}
        elif cur:
            cur["lines"].append(v)
    if cur:
        yield cur


def main():
    tpl = read_template(Path(__file__).resolve().parents[1] / "templates" / "template.xlsx")
    matcher = RestaurantMatcher(tpl.restaurant_names)
    only = sys.argv[2] if len(sys.argv) > 2 else None
    stats = {"orders": 0, "no_rest": 0, "problems": 0}
    for msg in messages(sys.argv[1]):
        if only and msg["date"] != only:
            continue
        text = "\n".join(msg["lines"])
        o = parse_message(text, matcher)
        if not o.is_order:
            continue
        stats["orders"] += 1
        rest = o.restaurant or ("?? " + ",".join(o.restaurants) + ("" if not o.unknown_restaurants else " NOT:" + ",".join(o.unknown_restaurants)))
        if not o.restaurant:
            stats["no_rest"] += 1
        if o.problems:
            stats["problems"] += 1
        items = "; ".join(f"{PRODUCT_TITLES[i.product]} {fmt(i.kg)}" for i in o.items)
        print(f"{msg['date']} {msg['time']} [{msg['who'][:14]}] {rest}: {items}"
              + (f"  !! {o.problems}" if o.problems else ""))
    print(stats)


if __name__ == "__main__":
    main()
