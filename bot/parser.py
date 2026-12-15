"""Разбор текстовых заказов менеджеров из Telegram-группы.

Менеджеры пишут как придётся: кириллицей и латиницей, с опечатками.
Поэтому весь текст сначала переводится в латиницу (транслит), и уже по ней
ищутся кофейни и позиции. Количество — первое число после позиции, всегда в кг;
единицы после числа не читаются.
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

# Больше этого на одну позицию — скорее опечатка («мята 200гр»), бот попросит уточнить
MAX_KG = 50

_ONLY_NUMBER = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*\S{0,10}\s*$")


def only_number(text: str) -> float | None:
    """«0.2», «0,5 кг» — сообщение из одного числа (ответ на вопрос бота)."""
    m = _ONLY_NUMBER.match(translit(text or ""))
    return round(float(m.group(1).replace(",", ".")), 3) if m else None

_NUM = re.compile(r"(\d+(?:[.,]\d+)?)")
_GRAMS = re.compile(r"^\s*-?\s*g")   # «гр», «gr», «г», «gramm» (после транслита)
# пучки и штуки: «пучок», «пуч», «puchok», «шт», «sht», «2ta», «dona» — 1 пучок = BUNCH_KG
_BUNCH = re.compile(r"^\s*-?\s*(?:puch|push|pu4|bog'?|sht|dona|ta\b)")
BUNCH_KG = 0.2
_DATE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b")


# --------------------------------------------------------------------------
# Кофейни
# --------------------------------------------------------------------------
# Кофейни, которые пишут в группу, но которых нет в шаблоне.
# Если такая кофейня найдена в сообщении, бот ответит, что её нет в шаблоне.
# (Абай — это Навои, см. RESTAURANT_ALIASES.)
NOT_IN_TEMPLATE: dict[str, str] = {
    "Юнусабад": r"\byunus",
}

# Каноническое имя (как в шаблоне) -> регулярка по транслиту.
# Строки шаблона, которых здесь нет, получат алиас автоматически из своего названия.
RESTAURANT_ALIASES: dict[str, str] = {
    "Ривера": r"\bri[vw]i?er",
    "Навои": r"\bnavo|\bnaviy|\babay|\babai",   # Абай — это Навои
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
        return found, unknown


# --------------------------------------------------------------------------
# Разбор сообщения
# --------------------------------------------------------------------------
@dataclass
class ParsedLine:
    product: str
    kg: float
    raw: str
    note: str = ""
    nuance: str | None = None     # "bunch" (пучки/штуки) или "gram" («0,2 гр») — бот уточнит в 17:00
    alt_kg: float | None = None   # другое возможное прочтение (для кнопки)


@dataclass
class ParsedOrder:
    restaurants: list[str] = field(default_factory=list)
    unknown_restaurants: list[str] = field(default_factory=list)
    items: list[ParsedLine] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)   # строки, которые не удалось понять
    problem_products: list[str] = field(default_factory=list)   # их позиции (для исправления ответом)

    @property
    def restaurant(self) -> str | None:
        return self.restaurants[0] if len(self.restaurants) == 1 else None

    @property
    def is_order(self) -> bool:
        """Похоже ли сообщение на заказ (есть хоть одна позиция)."""
        return bool(self.items) or bool(self.problems and self.restaurants)


def _parse_qty(product: str, line_tr: str, start: int, end: int):
    """Количество — первое число после названия позиции (или перед ним: «2 кг Айсберг»).
    Возвращает (кг, пояснение, нюанс, другое_прочтение).
    - «кг» или без единицы — килограммы;
    - «пучок / пуч / шт / sht / 2ta / dona» — пучки по 0,2 кг (нюанс «bunch», бот уточнит);
    - «0,2 гр» (маленькое число с «гр») — килограммы (нюанс «gram», бот уточнит);
    - «250 гр» (число больше MAX_KG с «гр») — граммы, 0,25 кг."""
    after = line_tr[end:]
    m = _NUM.search(after)
    tail = after[m.end():] if m else ""
    if not m:
        m = _NUM.search(line_tr[:start])
        tail = line_tr[:start][m.end():] if m else ""
    if not m:
        return None, "не указано количество", None, None
    value = float(m.group(1).replace(",", "."))
    if _BUNCH.match(tail):
        return round(value * BUNCH_KG, 3), "", "bunch", round(value, 3)
    if _GRAMS.match(tail):
        if value > MAX_KG:
            return round(value / 1000, 3), "", None, None
        return round(value, 3), "", "gram", None
    return round(value, 3), "", None, None


def parse_message(text: str, matcher: RestaurantMatcher) -> ParsedOrder:
    order = ParsedOrder()
    if not text:
        return order
    # строки-цитаты («> ...») — это не текст менеджера
    lines = [ln for ln in text.splitlines() if not translit(ln).strip().startswith(">")]
    text_tr = translit("\n".join(lines))
    order.restaurants, order.unknown_restaurants = matcher.find(text_tr)

    seen: dict[str, ParsedLine] = {}
    no_qty: list[tuple[str, str]] = []   # строки с позицией, но без числа
    bad: list[tuple[str, str]] = []      # строки с нереальным количеством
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
        kg, note, nuance, alt = _parse_qty(key, line_tr, m.start(), m.end())
        if kg is None:
            no_qty.append((key, f"«{raw_line.strip()}» — {note}"))
            continue
        if kg <= 0 or kg > MAX_KG:
            bad.append((key, f"«{raw_line.strip()}» — странное количество, укажите в кг"))
            continue
        seen[key] = ParsedLine(key, kg, raw_line.strip(), note, nuance, alt)   # повтор позиции — берём последнюю
    order.items = list(seen.values())
    # строка без числа — проблема только внутри заказа; иначе это разговор («из микс салата вышел…»)
    issues = (no_qty if order.items else []) + bad
    order.problems = [txt for _, txt in issues]
    order.problem_products = [key for key, _ in issues]
    return order


def fmt(x: float) -> str:
    s = f"{x:.3f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")
