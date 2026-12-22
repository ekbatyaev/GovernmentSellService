import json
import zipfile
import xmltodict
from app.schemas.purchase import Document
from app.backend.parsers.archives.schemas import Notice


def remove_ns(obj):
    """Рекурсивно удаляет префиксы пространств имён XML из ключей словарей."""
    if isinstance(obj, dict):
        new_dict = {}
        for k, v in obj.items():
            clean_key = k.split(":")[-1]
            new_dict[clean_key] = remove_ns(v)
        return new_dict
    if isinstance(obj, list):
        return [remove_ns(item) for item in obj]
    return obj


def ensure_list(value):
    """Возвращает пустой список для None, исходный список для списка и одноэлементный список для прочих значений."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def existing_info(purchase: Notice | None) -> tuple[dict, list]:
    """
    Возвращает поверхностные копии результатов и списка документов сохранённой закупки.
    Если закупки нет, возвращает пустой словарь и пустой список.
    """
    if purchase is None:
        return {}, []
    return dict(purchase.result_info or {}), list(purchase.documents_list or [])


def extract_documents(attachments: dict) -> list[Document]:
    """
    Преобразует вложения из поля document в список объектов Document, при необходимости разбирая JSON-строку.
    """
    document = (attachments or {}).get("document")
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except Exception:
            document = None

    document = ensure_list(document)
    return [
        Document(
            filename=doc.get("fileName", ""),
            description=doc.get("description", ""),
            url=doc.get("url", "")
        )
        for doc in document
    ]


def read_and_parse_xml(archive: zipfile.ZipFile, file_name: str) -> dict:
    """Читает XML-файл из ZIP-архива и возвращает словарь без префиксов пространств имён."""
    with archive.open(file_name) as file:
        xml_content = file.read()
    data = xmltodict.parse(xml_content)
    return remove_ns(data)
