"""Разбор текстовых заказов менеджеров из Telegram-группы.

Менеджеры пишут как придётся: кириллицей и латиницей, с опечатками,
«кг», «гр», «упак», без единиц. Поэтому весь текст сначала переводится
в латиницу (транслит), и уже по ней ищутся кофейни и позиции.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Транслитерация
# --------------------------------------------------------------------------
_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "j", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "x", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    # узбекская кириллица
    "ў": "o", "қ": "q", "ғ": "g", "ҳ": "x",
}


def translit(text: str) -> str:
    """Нижний регистр + кириллица -> латиница + чистка мусорных символов."""
    text = text.lower()
    text = text.replace("\xa0", " ").replace("\u200e", "").replace("\u2068", "").replace("\u2069", "")
    text = text.replace("ʻ", "'").replace("‘", "'").replace("’", "'")
    return "".join(_CYR.get(ch, ch) for ch in text)


# --------------------------------------------------------------------------
# Позиции
# --------------------------------------------------------------------------
# Ключ позиции -> регулярка по транслиту
PRODUCTS: dict[str, re.Pattern] = {
    "mix": re.compile(r"\bmi(?:ks|x|sk|kc)|\bsalat\s*mi"),
    "iceberg": re.compile(r"\ba[iy]?[sz]+ber[gk]|\bkapust|\biceberg"),
    "celery": re.compile(r"\bs[ei]l+[d]|\bsel'?der|\bsellery"),
    "mint": re.compile(r"\b(?:myat|miyat|mutat|mayat|miyta|yalpiz|mint)"),
}

PRODUCT_TITLES = {
    "mix": "Микс салат",
    "iceberg": "Айсберг",
    "celery": "Сельдерей",
    "mint": "Мята",
}

# Вес одной упаковки, кг (из шаблона поставщика)
PACK_KG = {"mix": 0.3, "iceberg": 0.5, "celery": 0.1, "mint": 0.2}

_NUM = re.compile(r"(\d+(?:[.,]\d+)?)")
_UNIT_PACK = re.compile(r"^\s*-?\s*(?:upak|up\b|ta\b|dona|sht|pachk|qadoq)")
_UNIT_BUNCH = re.compile(r"^\s*-?\s*(?:puch|push|bog|pu4)")
_UNIT_GRAM = re.compile(r"^\s*-?\s*(?:gr|g\b|gramm)")
_UNIT_KG = re.compile(r"^\s*-?\s*(?:kg|k\b|kilo)")
_DATE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b")


# --------------------------------------------------------------------------
# Кофейни
# --------------------------------------------------------------------------
# Кофейни, которые пишут в группу, но которых нет в шаблоне.
# Если такая кофейня найдена в сообщении, бот ответит, что её нет в шаблоне.
NOT_IN_TEMPLATE: dict[str, str] = {
    "Абай": r"\babay",
    "Юнусабад": r"\byunus",
}

# Каноническое имя (как в шаблоне) -> регулярка по транслиту.
# Строки шаблона, которых здесь нет, получат алиас автоматически из своего названия.
RESTAURANT_ALIASES: dict[str, str] = {
    "Ривера": r"\bri[vw]i?er",
    "Навои": r"\bnavo|\bnaviy",
    "Атлас": r"\batlas",
    "Самарканд Дарвоза": r"samar[kq]and|darvoz",
    "Беруний": r"\bberun",
    "Глобус": r"\bglobus",
    "Сергели": r"\bsergel",
    "Пойтахт": r"\bpoyt",
    "Статус": r"\bstatus",
    "Некст": r"\bne(?:kst|xt)\b",
    "Межик сити": r"\b(?:me?d?jik|magic|majik|mejik|medjik|mejic)",
    "Усмон Носир": r"\busm[ao]n|\bnos[iy]r|\bnas[iy]r",
    "TBC": r"\b(?:tb[sc]|tvs)\b",
    "Чирчик": r"\bchirchi",
    "Чехова": r"\bche[xh]+ov",
    "ЦС Бектемир": r"bektemir",
}


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", translit(name)).strip()


class RestaurantMatcher:
    """Сопоставляет текст с кофейнями из шаблона."""

    def __init__(self, template_names: list[str]):
        self.patterns: list[tuple[str, re.Pattern]] = []
        known = {_norm_name(k): (k, v) for k, v in RESTAURANT_ALIASES.items()}
        for raw in template_names:
            name = raw.strip()
            n = _norm_name(name)
            alias = None
            # сначала ищем встроенный алиас, подходящий под название из шаблона
            for _, (canon, rx) in known.items():
                if re.search(rx, n) or _norm_name(canon) == n:
                    alias = rx
                    break
            if alias is None:
                # автоалиас: каждое слово названия длиной >= 4 (кроме "bon")
                words = [re.escape(w[:5]) for w in re.findall(r"[a-z0-9']+", n) if len(w) >= 3 and w != "bon"]
                alias = r"\b(?:" + "|".join(words) + ")" if words else re.escape(n)
            self.patterns.append((name, re.compile(alias)))

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.patterns]

    def find(self, text_tr: str) -> tuple[list[str], list[str]]:
        """Возвращает (кофейни из шаблона, кофейни которых нет в шаблоне)."""
        found = []
        for name, rx in self.patterns:
            if rx.search(text_tr) and name not in found:
                found.append(name)
        unknown = []
        for name, rx in NOT_IN_TEMPLATE.items():
            if re.search(rx, text_tr) and not any(_norm_name(name) == _norm_name(f) for f in found):
                unknown.append(name)
        if unknown:
            # «Bon Alisher Navoiy (Abay)» — это Абай, а не Навои
            found = [f for f in found if not (f == "Навои" and "Абай" in unknown)]
        return found, unknown


# --------------------------------------------------------------------------
# Разбор сообщения
# --------------------------------------------------------------------------
@dataclass
class ParsedLine:
    product: str
    kg: float
    raw: str
    note: str = ""          # например «1 упак → 0,2 кг»


@dataclass
class ParsedOrder:
    restaurants: list[str] = field(default_factory=list)
    unknown_restaurants: list[str] = field(default_factory=list)
    items: list[ParsedLine] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)   # строки, которые не удалось понять

    @property
    def restaurant(self) -> str | None:
        return self.restaurants[0] if len(self.restaurants) == 1 else None

    @property
    def is_order(self) -> bool:
        """Похоже ли сообщение на заказ (есть хоть одна позиция)."""
        return bool(self.items) or bool(self.problems and self.restaurants)


def _parse_qty(product: str, line_tr: str, start: int) -> tuple[float | None, str]:
    """Ищет количество в строке после названия позиции. Возвращает (кг, пояснение)."""
    rest = line_tr[start:]
    m = _NUM.search(rest)
    if not m:
        return None, "не указано количество"
    value = float(m.group(1).replace(",", "."))
    after = rest[m.end():]
    if _UNIT_BUNCH.match(after):
        return None, "пучки не принимаются — укажите кг"
    if _UNIT_PACK.match(after):
        kg = round(value * PACK_KG[product], 3)
        return kg, f"{fmt(value)} уп → {fmt(kg)} кг"
    if _UNIT_GRAM.match(after):
        # «200гр» = 0,2 кг; но «0.400 гр» менеджеры пишут, имея в виду 0,4 кг
        kg = value / 1000 if value >= 10 else value
        return round(kg, 3), ""
    # кг или без единицы — считаем килограммами
    return round(value, 3), ""


def parse_message(text: str, matcher: RestaurantMatcher) -> ParsedOrder:
    order = ParsedOrder()
    if not text:
        return order
    # строки-цитаты («> ...») — это не текст менеджера
    lines = [ln for ln in text.splitlines() if not translit(ln).strip().startswith(">")]
    text_tr = translit("\n".join(lines))
    order.restaurants, order.unknown_restaurants = matcher.find(text_tr)

    seen: dict[str, ParsedLine] = {}
    for raw_line in lines:
        line_tr = translit(raw_line).strip()
        if not line_tr or line_tr.startswith(">"):
            continue
        line_tr = _DATE.sub(" ", line_tr)
        hit = None
        for key, rx in PRODUCTS.items():
            m = rx.search(line_tr)
            if m and (hit is None or m.start() < hit[1].start()):
                hit = (key, m)
        if not hit or len(line_tr.split()) > 7:   # длинная фраза — это разговор, не позиция
            continue
        key, m = hit
        kg, note = _parse_qty(key, line_tr, m.end())
        if kg is None:
            order.problems.append(f"«{raw_line.strip()}» — {note}")
            continue
        if kg <= 0 or kg > 200:
            order.problems.append(f"«{raw_line.strip()}» — странное количество")
            continue
        seen[key] = ParsedLine(key, kg, raw_line.strip(), note)   # повтор позиции — берём последнюю
    order.items = list(seen.values())
    return order


def fmt(x: float) -> str:
    s = f"{x:.3f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")
