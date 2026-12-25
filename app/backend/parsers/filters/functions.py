import re
from collections.abc import Iterable


def normalize(text: object) -> str:
    """
    Преобразует значение в строку, заменяет «ё» на «е»
    с сохранением регистра и нормализует пробельные символы.
    """
    if text is None:
        return ""

    text = str(text).replace("ё", "е").replace("Ё", "Е")

    return " ".join(text.split())


def matches(
        patterns: Iterable[re.Pattern[str]],
        text: str
) -> list[str]:
    """
    Возвращает строки регулярных выражений, которые нашли
    хотя бы одно совпадение, сохраняя исходный порядок.
    """
    return [
        pattern.pattern
        for pattern in patterns
        if pattern.search(text)
    ]
