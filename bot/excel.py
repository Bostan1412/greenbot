"""Работа с Excel-шаблоном поставщика.

Бот заполняет ТОЛЬКО верхнюю таблицу «кофейня × позиция».
Строки «ИТОГО» и весь блок поставщика ниже остаются формулами шаблона.
"""
from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass
from pathlib import Path

import openpyxl

from .parser import PACK_KG, translit

# как распознать колонку позиции по заголовку шаблона
_HEADER_KEYS = {
    "mix": r"miks|mix",
    "iceberg": r"a[iy]sberg",
    "celery": r"sel'?d",
    "mint": r"myat",
}


@dataclass
class TemplateInfo:
    path: Path
    sheet: str
    restaurant_rows: dict[str, int]   # имя кофейни -> номер строки
    product_cols: dict[str, int]      # ключ позиции -> номер колонки

    @property
    def restaurant_names(self) -> list[str]:
        return list(self.restaurant_rows)


def read_template(path: str | Path) -> TemplateInfo:
    path = Path(path)
    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]

    header_row = name_col = None
    for row in ws.iter_rows(min_row=1, max_row=30):
        for c in row:
            if isinstance(c.value, str) and "наименование ресторан" in c.value.lower():
                header_row, name_col = c.row, c.column
                break
        if header_row:
            break
    if not header_row:
        raise ValueError("В шаблоне не найдена ячейка «Наименование ресторанов»")

    product_cols: dict[str, int] = {}
    for col in range(name_col + 1, ws.max_column + 1):
        v = ws.cell(header_row, col).value
        if not isinstance(v, str):
            continue
        t = translit(v)
        for key, rx in _HEADER_KEYS.items():
            if key not in product_cols and re.search(rx, t):
                product_cols[key] = col
                break
    missing = set(_HEADER_KEYS) - set(product_cols)
    if missing:
        raise ValueError(f"В шаблоне не найдены колонки: {missing}")

    restaurant_rows: dict[str, int] = {}
    r = header_row + 1
    while r <= ws.max_row:
        v = ws.cell(r, name_col).value
        if isinstance(v, str) and "итого" in v.lower():
            break
        if isinstance(v, str) and v.strip():
            restaurant_rows[v.strip()] = r
        r += 1
    if not restaurant_rows:
        raise ValueError("В шаблоне не найдены строки кофеен")
    return TemplateInfo(path, ws.title, restaurant_rows, product_cols)


def to_cell_value(product: str, kg: float, unit: str) -> float:
    """Что ставить в ячейку: кг как есть или количество упаковок (вверх)."""
    if unit == "packs":
        return math.ceil(round(kg / PACK_KG[product], 6))
    return round(kg, 3)


def build_order_file(tpl: TemplateInfo, orders: dict[str, dict[str, float]], unit: str = "packs") -> bytes:
    """orders: {кофейня: {позиция: кг}} -> байты готового xlsx."""
    wb = openpyxl.load_workbook(tpl.path)
    ws = wb.worksheets[0]
    # чистим только ячейки заказов
    for row in tpl.restaurant_rows.values():
        for col in tpl.product_cols.values():
            ws.cell(row, col).value = None
    for rest, items in orders.items():
        row = tpl.restaurant_rows.get(rest)
        if row is None:
            continue
        for product, kg in items.items():
            col = tpl.product_cols.get(product)
            if col is None or not kg:
                continue
            ws.cell(row, col).value = to_cell_value(product, kg, unit)
    # Excel пересчитает формулы поставщика при открытии
    wb.calculation.fullCalcOnLoad = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
