"""Количество дней или версий файла не подтверждает календарную дату."""
import calendar
import re
from datetime import date

RU_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря")
MONTHS = {name.casefold(): n for n in range(1, 13)
          for name in (RU_MONTHS[n - 1], calendar.month_name[n])}


def requests_date(question):
    return bool(re.search(
        r"\bдат(?:а|у|ы|е|ой|ам|ами|ах)\b|какого числа|\bкогда\b.*(?:выйд|выпуст|появ|релиз|выход)",
        question, re.IGNORECASE | re.DOTALL))


def has_date(text):
    candidates = []
    for year, month, day in re.findall(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", text):
        candidates.append((int(year), int(month), int(day)))
    for day, month, year in re.findall(r"(?<!\d)(\d{1,2})[./](\d{1,2})[./](\d{4})(?!\d)", text):
        candidates.append((int(year), int(month), int(day)))
    pattern = r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})\b"
    for day, month, year in re.findall(pattern, text, re.IGNORECASE):
        candidates.append((int(year), MONTHS[month.casefold()], int(day)))
    for values in candidates:
        try:
            date(*values)
            return True
        except ValueError:
            continue
    return False


def supports_date(question, passage):
    if not requests_date(question) or has_date(question) or has_date(passage):
        return True
    return bool(re.search(
        r"дат\w*.{0,100}(?:неизвест|не\s+(?:объяв|опублик|указ|назнач|определ))|нет\s+(?:точн\w+\s+)?дат",
        passage, re.IGNORECASE | re.DOTALL))
