import asyncio
import copy
import uuid
import zipfile
from typing import List, Tuple
from app.backend.database.settings import db_session
from app.settings import settings, logger
from app.backend.parsers.filters.departments.rosseti import request_filters_rosseti
from app.backend.parsers.filters.departments.oem import request_filters_oem
from app.backend.parsers.filters.departments.itm import request_filters_itm
from app.backend.parsers.docs.process import process_attached_files_and_merge
from app.schemas.purchase import FilterNotice
from app.backend.parsers.archives.schemas import Notice
from app.backend.database.crud.purchase import search_purchases
from sqlalchemy.exc import IntegrityError
from app.backend.constraints import REGIONS_ROSSETI
from app.backend.parsers.archives.xml.normalize import normalize_purchase, normalize_protocol
from app.backend.parsers.archives.xml.functions import read_and_parse_xml, existing_info


async def _query_search_purchases(**kwargs) -> Notice | None:
    """
    Возвращает первую закупку, найденную по переданным фильтрам.
    При отсутствии совпадений или ошибке IntegrityError возвращает None.
    """
    async with db_session() as db:
        try:
            purchases: list[Notice] = await search_purchases(db, FilterNotice(**kwargs))
        except IntegrityError as e:
            logger.exception(f"Произошла ошибка получения данных поиска заявок: {e}, ")
            return None

    # Для новых закупок пустой результат — нормальная ситуация
    if not purchases:
        logger.debug(
            f"Заявка под регистрационным номером: {kwargs.get("registration_number")} "
            f"и фильтрами: {kwargs} не найдена.")
        return None

    if len(purchases) > 1:
        logger.warning(
            f"Найдены несколько заявок под одним регистрационным номером: {kwargs.get("registration_number")}"
        )
    return purchases[0]


async def process_protocol_entry(
    archive: zipfile.ZipFile, file_name: str, region: int, filter_number: int
) -> list[Notice]:
    """
    Разбирает XML-протокол и применяет выбранные фильтры.
    Для каждого совпадения с закупкой в БД возвращает запись, дополненную данными из вложений протокола.
    """
    entries: list[Notice] = []
    try:
        data = await asyncio.to_thread(read_and_parse_xml, archive, file_name)
        Protocol: Notice = normalize_protocol(data, file_name)

        customer_name = Protocol.customer.full_name

        work_name = Protocol.name

        candidates: List[Tuple[int, str]] = []
        if (
            filter_number in (0, 1)
            and REGIONS_ROSSETI.get(region, False)
            and request_filters_rosseti(customer_name, work_name).result
        ):
            candidates.append((1, "Тендеры для Россетей"))

        if filter_number in (0, 2) and request_filters_oem(work_name).result:
            candidates.append((2, "Тендеры для OEM"))

        itm_check = None
        if filter_number in (0, 3):
            itm_check = request_filters_itm(work_name, Protocol.lots)
            if itm_check.result:
                candidates.append((3, "Тендеры для ITM"))

        if not candidates:
            return entries

        # Независимые обращения к БД — параллельно.
        purchases = await asyncio.gather(*[
            _query_search_purchases(
                registration_number=Protocol.registration_number, list_filter_type_name=[name]
            )
            for _, name in candidates
        ])

        for (filter_type, filter_type_name), purchase in zip(candidates, purchases):
            if not purchase:
                logger.debug(
                    "Протокол прошёл фильтр, но закупка не найдена в БД | reg={} | filter={}".format(
                        Protocol.registration_number,
                        filter_type_name)
                )
                continue

            # Отдельная копия на каждый сработавший фильтр для того чтобы не изменялась
            # память общих заявок для разных фильтров

            ProtocolDeepCopy: Notice = copy.deepcopy(Protocol)
            ProtocolDeepCopy.guid = str(uuid.uuid4())
            ProtocolDeepCopy.region_number = str(region)
            ProtocolDeepCopy.filter_type_name = filter_type_name

            result_info, documents_list = existing_info(purchase)

            ProtocolDeepCopy.result_info, ProtocolDeepCopy.documents_list = await process_attached_files_and_merge(
                attached_files=ProtocolDeepCopy.attached_files,
                tmp_dir=settings.tmp_dir,
                result_info_old=result_info,
                documents_list_old=documents_list,
                protocol_mode=True,
                filter_type=filter_type,
            )

            if filter_type == 3 and itm_check:
                ProtocolDeepCopy.result_info["Категория заявки"] = itm_check.filter_name

            entries.append(ProtocolDeepCopy)

    except Exception as e:
        logger.exception("Ошибка в файле {}: {}".format(file_name, e))

    return entries


async def process_purchase_entry(
    archive: zipfile.ZipFile, file_name: str, region: int, filter_number: int
) -> list[Notice]:
    """
    Разбирает XML-извещение и формирует запись для каждого сработавшего фильтра.
    Для Россетей и OEM обрабатывает вложения, а для ITM добавляет категорию заявки к сохранённым данным.
    """
    entries: list[Notice] = []
    try:
        data = await asyncio.to_thread(read_and_parse_xml, archive, file_name)
        Purchase: Notice = normalize_purchase(data, file_name)

        customer_name = Purchase.customer.full_name
        work_name = Purchase.name

        candidates: List[Tuple[int, str]] = []
        if (
            filter_number in (0, 1)
            and REGIONS_ROSSETI.get(region, False)
            and request_filters_rosseti(customer_name, work_name).result
        ):
            candidates.append((1, "Тендеры для Россетей"))

        if filter_number in (0, 2) and request_filters_oem(work_name).result:
            candidates.append((2, "Тендеры для OEM"))

        itm_check = None
        if filter_number in (0, 3):
            itm_check = request_filters_itm(work_name, Purchase.lots)
            if itm_check.result:
                candidates.append((3, "Тендеры для ITM"))

        if not candidates:
            return entries

        purchases = await asyncio.gather(*[
            _query_search_purchases(
                registration_number=Purchase.registration_number, list_filter_type_name=[name]
            )
            for _, name in candidates
        ])

        for (filter_type, filter_type_name), purchase in zip(candidates, purchases):
            PurchaseDeepCopy: Notice = copy.deepcopy(Purchase)
            PurchaseDeepCopy.guid = str(uuid.uuid4())
            PurchaseDeepCopy.region_number = str(region)
            PurchaseDeepCopy.filter_type_name = filter_type_name

            # purchase is None — закупки ещё нет в БД (новая), берём пустые данные
            result_info, documents_list = existing_info(purchase)

            if filter_type == 1:

                PurchaseDeepCopy.result_info, PurchaseDeepCopy.documents_list = await process_attached_files_and_merge(
                    attached_files=PurchaseDeepCopy.attached_files,
                    tmp_dir=settings.tmp_dir,
                    result_info_old=result_info,
                    documents_list_old=documents_list,
                    filter_type=1,
                )

            elif filter_type == 2:
                PurchaseDeepCopy.result_info, PurchaseDeepCopy.documents_list = await process_attached_files_and_merge(
                    attached_files=PurchaseDeepCopy.attached_files,
                    tmp_dir=settings.tmp_dir,
                    result_info_old=result_info,
                    documents_list_old=documents_list,
                    filter_type=2,
                )

                if not PurchaseDeepCopy.result_info.get("Слова маячки в тз"):
                    PurchaseDeepCopy.result_info["Слова маячки в тз"] = "Нету"

            elif filter_type == 3:
                # Как и в оригинале: для ITM в purchases-выгрузке данные
                # берутся из purchase "как есть", без
                # process_attached_files_and_merge (эта ветка была
                # закомментирована в исходном коде — сохраняем как есть).
                PurchaseDeepCopy.result_info = result_info
                PurchaseDeepCopy.documents_list = documents_list
                if itm_check:
                    PurchaseDeepCopy.result_info["Категория заявки"] = itm_check.filter_name

            entries.append(PurchaseDeepCopy)

    except Exception as e:
        logger.exception("Ошибка в файле {}: {}".format(file_name, e))

    return entries
