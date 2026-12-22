import re

_DESIGNER_PATTERNS = [
    r"(Общество\s+с\s+Ограниченной\s+Ответственностью\s*[«\"“]\s*[^»\"”\n]{2,120}\s*[»\"”])",
    r"(Общество\s+с\s+Ограниченной\s+Ответственностью\s+[A-ZА-ЯЁ0-9][A-ZА-ЯЁа-яё0-9\s\-]{2,120})",
    r"(ООО\s*[«\"“]\s*[^»\"”\n]{2,120}\s*[»\"”])",
    r"(ПАО\s*[«\"“]\s*[^»\"”\n]{2,120}\s*[»\"”])",
    r"(АО\s*[«\"“]\s*[^»\"”\n]{2,120}\s*[»\"”])",
]

_DESIGNER_STOP_WORDS = (
    "генеральный директор", "главный инженер", "инн", "кпп", "огрн",
    "e-mail", "email", "лист", "стадия", "раздел", "объект",
)

_DESIGNER_LEGAL_FORM_RE = re.compile(
    r"(ООО|АО|ПАО|Общество\s+с\s+Ограниченной\s+Ответственностью)", re.IGNORECASE
)


def pick_longest_designer(value: str) -> str:
    """
    Выбирает самое длинное непустое название из строки с разделителем «точка с запятой».
    Если названий нет, возвращает пустую строку.
    """
    parts = []
    for x in (value or "").split(";"):
        x = x.strip()
        if x and x not in parts:
            parts.append(x)
    return max(parts, key=len) if parts else ""


def _normalize_designer_name(value: str) -> str:
    """Нормализует кавычки, пробелы, написание «М-ЭНЕРГО» и полную форму ООО в названии проектировщика."""
    value = (value or "").replace(" ", " ").replace("“", "«").replace("”", "»")
    if value.count('"') >= 2:
        value = value.replace('"', "«", 1).replace('"', "»", 1)

    value = value.replace("« ", "«").replace(" »", "»")
    value = re.sub(r"\s+", " ", value).strip()

    value = re.sub(r"\bМ\s*-\s*ЭНЕРГО\b", "М-ЭНЕРГО", value, flags=re.IGNORECASE)
    value = re.sub(r"\bМ\s+ЭНЕРГО\b", "М-ЭНЕРГО", value, flags=re.IGNORECASE)
    value = re.sub(
        r"Общество\s+с\s+Ограниченной\s+Ответственностью",
        "Общество с Ограниченной Ответственностью",
        value,
        flags=re.IGNORECASE,
    )
    return value.strip(" ,.;:-")


def normalize_for_title_check(text: str) -> str:
    """
    Приводит текст к нижнему регистру, заменяет «ё» на «е» и сводит последовательности
    пробельных символов к одному пробелу.
    """
    text = (text or "").replace(" ", " ").replace("Ё", "Е").replace("ё", "е")
    return re.sub(r"\s+", " ", text).strip().lower()


def is_working_documentation_title_page(text: str) -> bool:
    """Проверяет, содержит ли текст фразу «рабочая документация», используемую как признак титульного листа."""
    normalized = normalize_for_title_check(text)
    return bool(normalized) and bool(re.search(r"рабочая\s+документация", normalized))


def check_availability_of_fields_from_text(text: str) -> str:
    """
    Ищет в тексте аббревиатуры и словесные признаки оборудования и систем управления.
    Возвращает «Есть» при совпадении или «Нету».
    """
    pattern = r"(ПЧ|ЧП|УПП|SCADA|ШУ|преобразоват.*частот|устройств.*плавн.*пуск|шкаф.*управл)"
    return "Есть" if re.search(pattern, text, re.IGNORECASE) else "Нету"


def extract_designer_from_title_text(text: str) -> str:
    """
    Ищет на титульном листе названия организаций по их правовой форме.
    Отбрасывает дубликаты и неподходящие варианты, затем возвращает самое длинное название или пустую строку.
    """
    if not text or not text.strip():
        return ""

    lines = [
        re.sub(r"\s+", " ", line).strip()
        for line in text.replace(" ", " ").splitlines()
        if line and line.strip()
    ]
    candidates = []

    for source_text in ("\n".join(lines), " ".join(lines)):
        for pattern in _DESIGNER_PATTERNS:
            for match in re.finditer(pattern, source_text, flags=re.IGNORECASE | re.MULTILINE):
                candidates.append(_normalize_designer_name(match.group(1)))

    # Правовая форма и название на соседних строках.
    for i, line in enumerate(lines):
        if re.fullmatch(r"Общество\s+с\s+Ограниченной\s+Ответственностью", line, flags=re.IGNORECASE):
            if i + 1 < len(lines) and lines[i + 1]:
                candidates.append(_normalize_designer_name(f"{line} {lines[i + 1]}"))

    # ООО/АО/ПАО без кавычек в шапке титульника.
    for line in lines[:8]:
        if re.match(r"^(ООО|АО|ПАО)\b", line, flags=re.IGNORECASE):
            candidates.append(_normalize_designer_name(line))

    cleaned, seen = [], set()
    for candidate in candidates:
        candidate = _normalize_designer_name(candidate)
        lower = candidate.lower()

        if len(candidate) < 5 or lower in seen:
            continue
        if any(word in lower for word in _DESIGNER_STOP_WORDS):
            continue
        if not _DESIGNER_LEGAL_FORM_RE.search(candidate):
            continue

        cleaned.append(candidate)
        seen.add(lower)

    return max(cleaned, key=len) if cleaned else ""
