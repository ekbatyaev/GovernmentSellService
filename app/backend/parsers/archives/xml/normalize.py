from app.settings import logger
from app.schemas.purchase import Customer, Contact, ApplyRequest, Lot, Item
from app.backend.parsers.archives.schemas import NoticeParser
from app.backend.parsers.archives.xml.functions import ensure_list, extract_documents


def _normalize_contract_sum(text: str | None) -> float:
    """
    Убирает пробелы, заменяет десятичную запятую точкой и преобразует сумму в float.
    Возвращает 0.0, если значение отсутствует или не разбирается.
    """
    if text is None:
        return 0.0
    cleaned = "".join(str(text).split()).replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        logger.warning(f"Строка {text!r} не прошла валидацию на float.")
        return 0.0


def normalize_protocol(data: dict, file_name: str) -> NoticeParser:
    """Преобразует разобранный протокол в NoticeParser со сведениями о закупке, заказчике, лотах и вложениях."""
    body = (data.get("purchaseProtocol") or {}).get("body") or {}
    item = body.get("item", {}) or {}
    protocol = item.get("purchaseProtocolData", {}) or {}
    purchase_info = protocol.get("purchaseInfo", {}) or {}
    lots_protocol_info = (protocol.get("lotApplicationsList") or {}).get("protocolLotApplications") or {}

    result = {}

    result["registration_number"] = purchase_info.get("purchaseNoticeNumber")
    result["name"] = purchase_info.get("name")
    result["publication_datetime"] = protocol.get("publicationDateTime")
    result["submission_start_datetime"] = protocol.get("procedureDate", "")
    result["submission_close_datetime"] = protocol.get("procedureDate", "")

    customer = (protocol.get("customer") or {}).get("mainInfo") or {}
    result["customer"] = Customer(**{
        "full_name": customer.get("fullName", ""),
        "inn": customer.get("inn", ""),
        "kpp": customer.get("kpp", ""),
        "ogrn": customer.get("ogrn", ""),
    })

    contact = protocol.get("contact") or {}
    result["contact"] = Contact(**{
        "last_name": contact.get("lastName", ""),
        "first_name": contact.get("firstName", ""),
        "middle_name": contact.get("middleName", ""),
        "phone": contact.get("phone", ""),
        "email": contact.get("email", ""),
    })

    result["apply_request"] = ApplyRequest(**{
        "submission_order": protocol.get("applSubmisionOrder", ""),
        "submission_place": protocol.get("applSubmisionPlace", "")
    })

    result["attached_files"] = extract_documents(protocol.get("attachments") or {})

    protocol_lot_applications = ensure_list(lots_protocol_info)

    Lots: list[Lot] = []

    for protocol_lot_application in protocol_lot_applications:
        protocol_lot_application = (
            protocol_lot_application
            if isinstance(protocol_lot_application, dict)
            else {}
        )

        lots = ensure_list(protocol_lot_application.get("lot"))
        for lot in lots:
            lot = lot if isinstance(lot, dict) else {}

            initial_sum_val = _normalize_contract_sum(lot.get("initialSum") or lot.get("maxContractPrice"))

            Lots.append(Lot(
                guid=lot.get("guid", ""),
                ordinal_number=lot.get("ordinalNumber", ""),
                subject=lot.get("subject", ""),
                initial_sum=initial_sum_val,
                currency=(lot.get("currency") or {}).get("code", ""),
                items=[]
            ))

    return NoticeParser(**result, source_file=file_name, lots=Lots)


def normalize_purchase(data: dict, file_name: str) -> NoticeParser:
    """Преобразует разобранное извещение в NoticeParser со сроками подачи заявок, лотами, позициями и вложениями."""
    body = (data.get("purchaseNotice", {})).get("body", {})
    item = body.get("item", {}) or {}
    notice = item.get("purchaseNoticeData", {}) or {}
    documentation_delivery = notice.get("documentationDelivery", {}) or {}

    result = {}
    result["registration_number"] = notice.get("registrationNumber")
    result["name"] = notice.get("name")
    result["publication_datetime"] = notice.get("publicationDateTime")

    submission_start = notice.get("applSubmisionStartDate")
    result["submission_start_datetime"] = (
        f"{submission_start}T00:00:00" if submission_start else None
    )
    result["submission_close_datetime"] = notice.get("submissionCloseDateTime")

    if result["submission_start_datetime"] is None:
        delivery_start = documentation_delivery.get("deliveryStartDateTime")
        result["submission_start_datetime"] = f"{delivery_start}T00:00:00" if delivery_start else None

    if result["submission_close_datetime"] is None:
        delivery_end = documentation_delivery.get("deliveryEndDateTime")
        result["submission_close_datetime"] = f"{delivery_end}T23:59:59" if delivery_end else None

    customer = (notice.get("customer") or {}).get("mainInfo") or {}
    result["customer"] = Customer(**{
        "full_name": customer.get("fullName", ""),
        "inn": customer.get("inn", ""),
        "kpp": customer.get("kpp", ""),
        "ogrn": customer.get("ogrn", ""),
    })

    contact = notice.get("contact") or {}
    result["contact"] = Contact(**{
        "last_name": contact.get("lastName", ""),
        "first_name": contact.get("firstName", ""),
        "middle_name": contact.get("middleName", ""),
        "phone": contact.get("phone", ""),
        "email": contact.get("email", ""),
    })

    result["apply_request"] = ApplyRequest(**{
        "submission_order": notice.get("applSubmisionOrder", ""),
        "submission_place": notice.get("applSubmisionPlace", "")
    })

    result["attached_files"] = extract_documents(notice.get("attachments") or {})
    lots = ensure_list((notice.get("lots") or {}).get("lot"))

    Lots: list[Lot] = []
    for lot in lots:
        lot = lot or {}
        lot_data = (lot.get("lotData") or {}) if isinstance(lot, dict) else {}

        initial_sum_val = _normalize_contract_sum(lot_data.get("initialSum") or lot_data.get("maxContractPrice)"))

        Items: list[Item] = []

        lot_items = ensure_list((lot_data.get("lotItems") or {}).get("lotItem"))
        for it in lot_items:
            it = it or {}
            Items.append(Item(
                guid=it.get("guid", ""),
                okpd2_name=(it.get("okpd2") or {}).get("name", ""),
                okpd2_code=(it.get("okpd2") or {}).get("code", ""),
                additional_info=it.get("additionalInfo", "")
            ))

        Lots.append(Lot(guid=lot.get("guid", ""),
                        ordinal_number=lot.get("ordinalNumber", ""),
                        subject=lot_data.get("subject", ""),
                        initial_sum=initial_sum_val,
                        currency=(lot_data.get("currency", "") or {}).get("code", ""),
                        items=Items)
                    )

    return NoticeParser(**result, source_file=file_name, lots=Lots)
