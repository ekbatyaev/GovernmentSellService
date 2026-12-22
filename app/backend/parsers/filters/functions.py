import re


def normalize(text: str) -> str:
    """
    Заменяет «ё» на «е» с сохранением регистра,
    сводит пробельные символы к одному пробелу и обрезает пробелы по краям.
    """
    text = str(text or "")
    text = text.replace("ё", "е").replace("Ё", "Е")
    text = re.sub(r"[\u00A0\t\r\n]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def matches(patterns, text: str):
    """Возвращает строки регулярных выражений, которые нашли хотя бы одно совпадение в тексте."""
    return [p.pattern for p in patterns if p.search(text)]
