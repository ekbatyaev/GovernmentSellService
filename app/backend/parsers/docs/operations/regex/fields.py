import re

_DESIGNER_LEGAL_FORM = (
    r"(?:Общество\s+с\s+Ограниченной\s+Ответственностью"
    r"|ООО|ПАО|АО)"
)

_DESIGNER_LEGAL_FORM_RE = re.compile(
    rf"(?<!\w){_DESIGNER_LEGAL_FORM}(?!\w)",
    re.IGNORECASE,
)

_DESIGNER_QUOTED_RE = re.compile(
    rf"(?P<form>(?<!\w){_DESIGNER_LEGAL_FORM}(?!\w))\s*"
    r'(?:«(?P<angle>[^«»]{1,120})»'
    r'|"(?P<straight>[^"]{1,120})"'
    r'|“(?P<curly>[^“”]{1,120})”)',
    re.IGNORECASE,
)

_DESIGNER_STOP_WORDS = (
    "генеральный директор",
    "главный инженер",
    "инн",
    "кпп",
    "огрн",
    "e-mail",
    "email",
    "лист",
    "стадия",
    "раздел",
    "объект",
    "рабочая документация",
    "проектная документация",
    "техническое задание",
)

_DESIGNER_STOP_RE = re.compile(
    "|".join(
        rf"(?<!\w){re.escape(word)}(?!\w)"
        for word in _DESIGNER_STOP_WORDS
    ),
    re.IGNORECASE,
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

    value = re.sub(r"\s+", " ", value).strip()

    value = re.sub(r"«\s+", "«", value)
    value = re.sub(r"\s+»", "»", value)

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
    """
    Проверяет наличие фразы «рабочая документация»
    как признака титульного листа.
    """
    normalized = normalize_for_title_check(text)

    return bool(normalized) and bool(
        re.search(
            r"\bрабочая\s+документация\b",
            normalized
        )
    )


def check_availability_of_fields_from_text(text: str) -> str:
    """
    Ищет аббревиатуры и словесные признаки
    оборудования и систем управления.
    """
    normalized = normalize_for_title_check(text)

    pattern = (
        r"\b(?:ПЧ|ЧП|УПП|SCADA|ШУ)\b"
        r"|\bпреобразоват\w*(?:\s+[\w-]+){0,3}\s+частот\w*\b"
        r"|\bустройств\w*(?:\s+[\w-]+){0,3}\s+плавн\w*"
        r"(?:\s+[\w-]+){0,2}\s+пуск\w*\b"
        r"|\bшкаф\w*(?:\s+[\w-]+){0,3}\s+управл\w*\b"
    )

    return "Есть" if re.search(
        pattern,
        normalized,
        re.IGNORECASE
    ) else "Нету"


def extract_designer_from_title_text(text: str) -> str:
    """
    Извлекает самое длинное подходящее название
    организации из текста титульного листа.
    """
    if not text or not text.strip():
        return ""

    lines = [
        re.sub(r"\s+", " ", line).strip()
        for line in text.splitlines()
        if line and line.strip()
    ]

    candidates: list[str] = []
    seen: set[str] = set()

    def add_candidate(
        form: str,
        name: str,
        quoted: bool
    ) -> None:
        name = name.strip()

        # Название должно содержать буквы или цифры
        if not name or not any(
            char.isalnum() for char in name
        ):
            return

        # Стоп-слова проверяем только вне кавычек
        if not quoted:
            if _DESIGNER_STOP_RE.search(name):
                return

            if _DESIGNER_LEGAL_FORM_RE.match(name):
                return

        value = (
            f"{form} «{name}»"
            if quoted
            else f"{form} {name}"
        )

        value = _normalize_designer_name(value)
        key = value.casefold()

        # Удаляем дубликаты без учёта регистра
        if key not in seen:
            candidates.append(value)
            seen.add(key)

    # 1. Названия организаций в кавычках
    for match in _DESIGNER_QUOTED_RE.finditer(
        " ".join(lines)
    ):
        name = (
            match.group("angle")
            or match.group("straight")
            or match.group("curly")
            or ""
        )

        add_candidate(
            match.group("form"),
            name,
            quoted=True
        )

    # 2. Названия организаций без кавычек
    for i, line in enumerate(lines):

        match = _DESIGNER_LEGAL_FORM_RE.search(line)

        if not match:
            continue

        form = match.group()

        is_full_form = form.casefold().startswith(
            "общество"
        )

        # Сокращённые формы без кавычек ищем
        # только в первых восьми строках
        if not is_full_form and (
            i >= 8 or match.start() != 0
        ):
            continue

        name = line[match.end():].strip()

        # Полная правовая форма может находиться
        # на отдельной строке перед названием
        if (
            not name
            and is_full_form
            and i + 1 < len(lines)
        ):
            name = lines[i + 1]

        # Названия в кавычках уже обрабатываются
        # отдельным регулярным выражением
        if any(quote in name for quote in '«»"“”'):
            continue

        add_candidate(
            form,
            name,
            quoted=False
        )

    return max(candidates, key=len) if candidates else ""
