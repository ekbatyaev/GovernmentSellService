import re


ZIP_PART_RE = re.compile(
    r"^.+(?:\.zip\.\d{3,}|\.z\d{2,})$",
    re.IGNORECASE,
)


def is_zip_part_filename(name: str) -> bool:
    """Проверяет, соответствует ли имя файла формату тома ZIP."""
    return ZIP_PART_RE.fullmatch(name.strip()) is not None
