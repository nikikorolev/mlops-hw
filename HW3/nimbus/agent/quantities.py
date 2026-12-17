"""Exact comparisons against per-file limits in retrieved documentation.

Only explicit, unambiguous upper bounds are supported. Values, plan names,
boundary semantics and citations come from the current retrieved passages;
unsupported wording falls back to the ordinary grounded answerer.
"""
from decimal import Decimal
import re


FACTORS = {"киб": 1024, "миб": 1024**2, "гиб": 1024**3,
           "кб": 1000, "мб": 1000**2, "гб": 1000**3,
           "kib": 1024, "mib": 1024**2, "gib": 1024**3,
           "kb": 1000, "mb": 1000**2, "gb": 1000**3}
QUANTITY = r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>МиБ|ГиБ|КиБ|МБ|ГБ|КБ|MiB|GiB|KiB|MB|GB|KB)\b"
SIZE = re.compile(r"(?<![\w.,+\-])" + QUANTITY, re.IGNORECASE)
LIMIT = re.compile(r"(?P<plan>[\w-]+)\s*[—–:]\s*" + QUANTITY, re.IGNORECASE)


def has_file_size(question: str) -> bool:
    return bool(re.search(r"файл|\bfile\b", question, re.IGNORECASE) and SIZE.search(question))


def file_size_answer(question: str, sources: list[dict], *, account_plan: str | None = None) -> dict | None:
    """Return a cited calculation, never a model-generated comparison verdict."""
    if not has_file_size(question):
        return None
    # A size mentioned in a question about versions or restoration does not
    # turn that question into an upload-admissibility check.
    if not re.search(r"можно|могу|можем|смож|пройд|допуст|разреш|помест|влез|загрузится|удаст|примет", question, re.IGNORECASE):
        return None
    if not re.search(r"загруз|upload|пройд|помест|влез|примет", question, re.IGNORECASE):
        return None
    requested = list(SIZE.finditer(question))
    if len(requested) != 1:
        return None
    size = requested[0]
    matches = []
    available = []
    for source in sources:
        text = source["text"]
        # Do not mistake storage quota, retention, versions or an old limit
        # mentioned in prose for a current per-file upper bound.
        heading = re.search(r"максимальн\w*\s+размер\s+(?:одного\s+)?файла\s*:", text, re.IGNORECASE)
        if not heading or not re.search(r"граница включается", text, re.IGNORECASE):
            continue
        # A decimal point inside a number is not a sentence boundary.
        clause = re.split(r"\.(?!\d)", text[heading.end():], maxsplit=1)[0]
        for limit in LIMIT.finditer(clause):
            available.append((source, limit))
            if re.search(r"(?<!\w)" + re.escape(limit["plan"]) + r"(?!\w)", question, re.IGNORECASE):
                matches.append((source, limit))
    if not matches and account_plan and not re.search(r"(?:\bна|тариф\w*)\s+[A-Za-z][\w-]*", question, re.IGNORECASE):
        matches = [(source, limit) for source, limit in available if limit["plan"].casefold() == account_plan.casefold()]
    unique = {(m[1]["plan"].casefold(), m[1]["value"], m[1]["unit"].casefold()) for m in matches}
    if len(unique) != 1:
        return None
    source, limit = matches[0]
    amount = Decimal(size["value"].replace(",", ".")) * FACTORS[size["unit"].casefold()]
    maximum = Decimal(limit["value"].replace(",", ".")) * FACTORS[limit["unit"].casefold()]
    allowed = amount <= maximum
    relation = ">" if amount > maximum else "=" if amount == maximum else "<"
    requested_text = f"{size['value']} {size['unit']}"
    limit_text = f"{limit['value']} {limit['unit']}"
    citation = f"[{source['document_id']} v{source['version']}]"
    verdict = "не превышает" if allowed else "превышает"
    answer = (f"Размер {requested_text} {verdict} лимит одного файла на {limit['plan']}: {limit_text}. "
              f"{requested_text} {relation} {limit_text}. "
              + ("По ограничению размера файл можно загрузить; граница включается. " if allowed
                 else "Загрузить такой файл нельзя: уменьшите размер или измените тариф. ")
              + citation)
    return {"text": answer, "source": source, "calculation": {
        "requested_bytes": str(amount), "limit_bytes": str(maximum),
        "operator": "<=", "allowed": allowed, "source": citation,
    }}
