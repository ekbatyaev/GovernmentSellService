from app.backend.parsers.docs.schemas import RarAnalysisInfo
import re


RAR_PART_RE = re.compile(
    r"^(?P<base>.+)\.part(?P<part>\d+)\.rar$",
    re.IGNORECASE
)

RAR_OLDSTYLE_MAIN_RE = re.compile(
    r"^(?P<base>.+)\.rar$",
    re.IGNORECASE
)

RAR_OLDSTYLE_SUBPART_RE = re.compile(
    r"^(?P<base>.+)\.r(?P<part>\d{2})$",
    re.IGNORECASE
)


def is_rar_part_filename(name: str) -> bool:
    """
    Проверяет, соответствует ли имя файла
    формату тома RAR вида .partN.rar или .rNN.
    """
    info = get_rar_group_info(name)

    return (
        info is not None
        and info.scheme in {
            "part",
            "oldstyle_subpart"
        }
    )


def get_rar_group_info(
    filename: str
) -> RarAnalysisInfo | None:
    """
    Определяет схему именования RAR, базовое имя,
    номер тома и признак первого тома.
    """
    filename = (filename or "").strip()

    # Новая схема: archive.part01.rar
    match = RAR_PART_RE.fullmatch(filename)

    if match:
        part = int(match.group("part"))

        if part < 1:
            return None

        return RarAnalysisInfo(
            scheme="part",
            base=match.group("base"),
            part_num=part,
            is_start=part == 1
        )

    # Старая схема: archive.r00, archive.r01
    match = RAR_OLDSTYLE_SUBPART_RE.fullmatch(filename)

    if match:
        return RarAnalysisInfo(
            scheme="oldstyle_subpart",
            base=match.group("base"),
            part_num=int(match.group("part")) + 1,
            is_start=False
        )

    # Первый том старой схемы: archive.rar
    match = RAR_OLDSTYLE_MAIN_RE.fullmatch(filename)

    if match:
        return RarAnalysisInfo(
            scheme="oldstyle_main",
            base=match.group("base"),
            part_num=0,
            is_start=True
        )

    return None
