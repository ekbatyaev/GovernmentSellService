"""Тесты normalize.py, process.py и functions.py XML-парсера.

Запуск: python -m pytest -v test_xml_parsers.py

XML и ZIP разбираются реальными библиотеками. База данных, внешние фильтры
и обработка вложений изолированы; схемы подменены только в тестах маппинга.
Нет автоматических пропусков тестов.
"""

import asyncio
import copy
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call
from uuid import UUID
from xml.parsers.expat import ExpatError

import pytest
from sqlalchemy.exc import IntegrityError

from app.backend.parsers.archives.xml import functions, normalize, process


FILE = "test.xml"
REGION = 52
REG = "1234567890"
ROSS = "Тендеры для Россетей"
OEM = "Тендеры для OEM"
ITM = "Тендеры для ITM"
TYPES = {1: ROSS, 2: OEM, 3: ITM}


@pytest.fixture
def schema_doubles(monkeypatch):
    """Проверяем преобразование данных независимо от Pydantic-валидации."""
    for name in ("Customer", "Contact", "ApplyRequest", "Lot", "Item", "NoticeParser"):
        monkeypatch.setattr(normalize, name, SimpleNamespace)
    monkeypatch.setattr(functions, "Document", SimpleNamespace)


def make_zip(content, name=FILE):
    """Настоящий ZIP-архив в памяти, без временных файлов."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, content)
    buffer.seek(0)
    return zipfile.ZipFile(buffer)


# -------------------- functions.py --------------------


def test_remove_ns_recursively_cleans_namespaced_keys_without_mutating_input():
    source = {"ns:root": {"x:items": [{"a:name": "Альфа"}, {"b:code": "42"}],
                          "x:value": None, "plain": "ok"}}
    original = copy.deepcopy(source)
    assert functions.remove_ns(source) == {
        "root": {"items": [{"name": "Альфа"}, {"code": "42"}], "value": None, "plain": "ok"}
    }
    assert source == original


@pytest.mark.parametrize("value", ["text", 0, False, None, 1.5])
def test_remove_ns_preserves_scalar_values(value):
    assert functions.remove_ns(value) is value


@pytest.mark.parametrize("value, expected", [
    pytest.param(None, [], id="none"),
    pytest.param([], [], id="empty_list"),
    pytest.param([1, 2], [1, 2], id="existing_list"),
    pytest.param({"name": "A"}, [{"name": "A"}], id="dict"),
    pytest.param("abc", ["abc"], id="string"),
    pytest.param(0, [0], id="zero"),
    pytest.param(False, [False], id="false"),
])
def test_ensure_list_normalizes_single_and_multiple_values(value, expected):
    result = functions.ensure_list(value)
    assert isinstance(result, list)
    assert result == expected
    if isinstance(value, list):
        assert result is value


@pytest.mark.parametrize("record", [None, SimpleNamespace(result_info=None, documents_list=None)])
def test_existing_info_returns_empty_collections_for_missing_data(record):
    assert functions.existing_info(record) == ({}, [])


def test_existing_info_returns_independent_top_level_copies():
    purchase = SimpleNamespace(result_info={"winner": "A"}, documents_list=["old.pdf"])
    info, docs = functions.existing_info(purchase)
    assert info == purchase.result_info
    assert docs == purchase.documents_list
    info["new"] = "value"
    docs.append("new.pdf")
    assert purchase.result_info == {"winner": "A"}
    assert purchase.documents_list == ["old.pdf"]


@pytest.mark.parametrize("attachments, expected", [
    pytest.param(None, [], id="none"),
    pytest.param({}, [], id="missing_document"),
    pytest.param({"document": []}, [], id="empty_list"),
    pytest.param({"document": "not JSON"}, [], id="invalid_json"),
    pytest.param({"document": "null"}, [], id="json_null"),
    pytest.param({"document": {"fileName": "a.pdf", "description": "Описание", "url": "https://example.invalid/a"}},
                 [("a.pdf", "Описание", "https://example.invalid/a")], id="single_document"),
    pytest.param({"document": [{"fileName": "a.pdf"}, {"fileName": "b.pdf"}]},
                 [("a.pdf", "", ""), ("b.pdf", "", "")], id="multiple_documents"),
    pytest.param({"document": json.dumps({"fileName": "a.pdf"})},
                 [("a.pdf", "", "")], id="json_object"),
    pytest.param({"document": json.dumps([{"fileName": "a.pdf"}, {"fileName": "b.pdf"}])},
                 [("a.pdf", "", ""), ("b.pdf", "", "")], id="json_list"),
    pytest.param({"document": {}}, [("", "", "")], id="missing_document_fields"),
])
def test_extract_documents_handles_supported_attachment_formats(schema_doubles, attachments, expected):
    result = functions.extract_documents(attachments)
    assert [(doc.filename, doc.description, doc.url) for doc in result] == expected


def test_extract_documents_currently_raises_for_non_mapping_document(schema_doubles):
    """Фиксирует текущее поведение для некорректного элемента вложения."""
    with pytest.raises(AttributeError):
        functions.extract_documents({"document": [123]})


def test_read_and_parse_xml_reads_real_zip_and_removes_namespaces():
    xml = '<ns:root xmlns:ns="urn:test"><ns:item>Альфа</ns:item><ns:item>Бета</ns:item></ns:root>'
    with make_zip(xml) as archive:
        result = functions.read_and_parse_xml(archive, FILE)
    # xmltodict также сохраняет декларацию xmlns; проверяем нужные поля.
    assert result["root"]["item"] == ["Альфа", "Бета"]


def test_read_and_parse_xml_raises_key_error_for_missing_archive_entry():
    with make_zip("<root/>") as archive:
        with pytest.raises(KeyError):
            functions.read_and_parse_xml(archive, "missing.xml")


@pytest.mark.parametrize("xml", ["", "<root>", "<root><a></root>"])
def test_read_and_parse_xml_propagates_malformed_xml_error(xml):
    with make_zip(xml) as archive:
        with pytest.raises(ExpatError):
            functions.read_and_parse_xml(archive, FILE)


# -------------------- normalize.py --------------------


@pytest.mark.parametrize("value, expected", [
    pytest.param(None, 0.0, id="none"),
    pytest.param("1 234 567,89", 1234567.89, id="spaces_and_comma"),
    pytest.param("1\u00a0234,50", 1234.5, id="nbsp"),
    pytest.param("1\u202f234.50", 1234.5, id="narrow_nbsp"),
    pytest.param("0", 0.0, id="zero"),
    pytest.param(42, 42.0, id="integer"),
    pytest.param(" 12.5 ", 12.5, id="decimal_point"),
])
def test_normalize_contract_sum_converts_valid_amounts_without_warning(monkeypatch, value, expected):
    logger = Mock()
    monkeypatch.setattr(normalize, "logger", logger)
    assert normalize._normalize_contract_sum(value) == pytest.approx(expected)
    logger.warning.assert_not_called()


@pytest.mark.parametrize("value", ["", "неизвестно", "123 руб.", "1,2,3"])
def test_normalize_contract_sum_returns_zero_and_logs_invalid_value(monkeypatch, value):
    logger = Mock()
    monkeypatch.setattr(normalize, "logger", logger)
    assert normalize._normalize_contract_sum(value) == 0.0
    logger.warning.assert_called_once()
    assert repr(value) in logger.warning.call_args.args[0]


def common_xml_fields():
    return {
        "name": "Закупка оборудования",
        "publicationDateTime": "2026-12-24T10:00:00",
        "customer": {"mainInfo": {"fullName": "АО Заказчик", "inn": "7701234567",
                                  "kpp": "770101001", "ogrn": "1027700000000"}},
        "contact": {"lastName": "Иванов", "firstName": "Иван", "middleName": "Иванович",
                    "phone": "+70000000000", "email": "test@example.com"},
        "applSubmisionOrder": "Электронно", "applSubmisionPlace": "ЭТП",
        "attachments": {"document": {"fileName": "spec.pdf", "description": "ТЗ",
                                     "url": "https://example.invalid/spec.pdf"}},
    }


def purchase_data(**changes):
    notice = common_xml_fields()
    notice.update({
        "registrationNumber": REG, "applSubmisionStartDate": "2026-12-24",
        "submissionCloseDateTime": "2026-12-31T12:00:00",
        "lots": {"lot": {"guid": "lot-1", "ordinalNumber": "1", "lotData": {
            "subject": "Оборудование", "initialSum": "1 234,50", "currency": {"code": "RUB"},
            "lotItems": {"lotItem": {"guid": "item-1", "okpd2": {"name": "Кабель", "code": "27.32"},
                                     "additionalInfo": "Характеристики"}},
        }}},
    })
    notice.update(changes)
    return {"purchaseNotice": {"body": {"item": {"purchaseNoticeData": notice}}}}


def protocol_data(**changes):
    protocol = common_xml_fields()
    protocol.update({
        "purchaseInfo": {"purchaseNoticeNumber": REG, "name": "Закупка оборудования"},
        "procedureDate": "2026-12-25T10:00:00",
        "lotApplicationsList": {"protocolLotApplications": {"lot": {
            "guid": "lot-1", "ordinalNumber": "1", "subject": "Оборудование",
            "initialSum": "1 234,50", "currency": {"code": "RUB"},
        }}},
    })
    protocol.update(changes)
    return {"purchaseProtocol": {"body": {"item": {"purchaseProtocolData": protocol}}}}


def assert_common_fields(result):
    assert result.registration_number == REG
    assert result.name == "Закупка оборудования"
    assert result.source_file == FILE
    assert result.publication_datetime == "2026-12-24T10:00:00"
    assert vars(result.customer) == {"full_name": "АО Заказчик", "inn": "7701234567",
                                     "kpp": "770101001", "ogrn": "1027700000000"}
    assert vars(result.contact) == {
        "last_name": "Иванов", "first_name": "Иван", "middle_name": "Иванович",
        "phone": "+70000000000", "email": "test@example.com"
    }
    assert vars(result.apply_request) == {"submission_order": "Электронно", "submission_place": "ЭТП"}
    assert vars(result.attached_files[0]) == {
        "filename": "spec.pdf", "description": "ТЗ", "url": "https://example.invalid/spec.pdf"
    }


def test_normalize_purchase_maps_notice_customer_contact_lot_item_and_attachment(schema_doubles):
    data = purchase_data()
    original = copy.deepcopy(data)
    result = normalize.normalize_purchase(data, FILE)
    assert_common_fields(result)
    assert result.submission_start_datetime == "2026-12-24T00:00:00"
    assert result.submission_close_datetime == "2026-12-31T12:00:00"
    assert len(result.lots) == 1
    lot = result.lots[0]
    assert (lot.guid, lot.ordinal_number, lot.subject, lot.initial_sum, lot.currency) == (
        "lot-1", "1", "Оборудование", 1234.5, "RUB")
    assert vars(lot.items[0]) == {"guid": "item-1", "okpd2_name": "Кабель",
                                  "okpd2_code": "27.32", "additional_info": "Характеристики"}
    assert data == original


def test_normalize_protocol_maps_lot_and_procedure_date_without_items(schema_doubles):
    data = protocol_data()
    original = copy.deepcopy(data)
    result = normalize.normalize_protocol(data, FILE)
    assert_common_fields(result)
    assert result.submission_start_datetime == result.submission_close_datetime == "2026-12-25T10:00:00"
    assert len(result.lots) == 1
    lot = result.lots[0]
    assert (lot.guid, lot.ordinal_number, lot.subject, lot.initial_sum, lot.currency) == (
        "lot-1", "1", "Оборудование", 1234.5, "RUB")
    assert lot.items == []
    assert data == original


def test_normalize_purchase_uses_delivery_dates_only_if_submission_dates_missing(schema_doubles):
    result = normalize.normalize_purchase(purchase_data(
        applSubmisionStartDate=None, submissionCloseDateTime=None,
        documentationDelivery={"deliveryStartDateTime": "2026-12-20", "deliveryEndDateTime": "2026-12-30"},
    ), FILE)
    assert result.submission_start_datetime == "2026-12-20T00:00:00"
    assert result.submission_close_datetime == "2026-12-30T23:59:59"


def test_normalize_purchase_prioritizes_explicit_submission_dates(schema_doubles):
    result = normalize.normalize_purchase(purchase_data(
        documentationDelivery={"deliveryStartDateTime": "2026-12-01", "deliveryEndDateTime": "2026-12-02"},
    ), FILE)
    assert result.submission_start_datetime == "2026-12-24T00:00:00"
    assert result.submission_close_datetime == "2026-12-31T12:00:00"


@pytest.mark.parametrize("normalizer", [normalize.normalize_purchase, normalize.normalize_protocol])
def test_normalize_empty_document_has_empty_optional_fields(schema_doubles, normalizer):
    result = normalizer({}, FILE)
    assert result.source_file == FILE
    assert result.registration_number is None
    assert result.name is None
    assert result.customer.full_name == ""
    assert result.contact.email == ""
    assert result.attached_files == []
    assert result.lots == []


def test_normalize_purchase_handles_multiple_lots_and_items(schema_doubles):
    result = normalize.normalize_purchase(purchase_data(lots={"lot": [
        {"guid": "first", "lotData": {"initialSum": "100", "lotItems": {"lotItem": [
            {"guid": "i1"}, {"guid": "i2"},
        ]}}},
        {"guid": "second", "lotData": {"initialSum": "200"}},
    ]}), FILE)
    assert [(lot.guid, lot.initial_sum) for lot in result.lots] == [("first", 100), ("second", 200)]
    assert [item.guid for item in result.lots[0].items] == ["i1", "i2"]
    assert result.lots[1].items == []


def test_normalize_protocol_handles_multiple_application_groups_and_lots(schema_doubles):
    result = normalize.normalize_protocol(protocol_data(lotApplicationsList={"protocolLotApplications": [
        {"lot": [{"guid": "first", "initialSum": "10"}, {"guid": "second", "maxContractPrice": "20"}]},
        {"lot": {"guid": "third", "initialSum": "30"}},
    ]}), FILE)
    assert [(lot.guid, lot.initial_sum) for lot in result.lots] == [
        ("first", 10), ("second", 20), ("third", 30)]


def test_normalize_protocol_ignores_non_mapping_application_group(schema_doubles):
    result = normalize.normalize_protocol(protocol_data(
        lotApplicationsList={"protocolLotApplications": ["invalid", {"lot": {"initialSum": "50"}}]}
    ), FILE)
    assert len(result.lots) == 1
    assert result.lots[0].initial_sum == 50


def test_normalize_purchase_uses_max_contract_price_when_initial_sum_absent(schema_doubles):
    """Регрессионный тест: корректный XML-ключ maxContractPrice, без лишней скобки."""
    result = normalize.normalize_purchase(purchase_data(lots={"lot": {
        "guid": "lot-1", "lotData": {"maxContractPrice": "1500,50"}
    }}), FILE)
    assert result.lots[0].initial_sum == 1500.5


# -------------------- process.py: поиск закупки --------------------


@pytest.fixture
def search_dependencies(monkeypatch):
    db = Mock()
    context = MagicMock()
    context.__aenter__.return_value = db
    context.__aexit__.return_value = False
    session = Mock(return_value=context)
    search = AsyncMock()
    logger = Mock()
    monkeypatch.setattr(process, "db_session", session)
    monkeypatch.setattr(process, "search_purchases", search)
    monkeypatch.setattr(process, "FilterNotice", SimpleNamespace)
    monkeypatch.setattr(process, "logger", logger)
    return SimpleNamespace(db=db, context=context, session=session, search=search, logger=logger)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 2])
async def test_query_search_purchases_returns_first_match_and_warns_about_duplicates(search_dependencies, count):
    deps = search_dependencies
    records = [SimpleNamespace(guid=str(i)) for i in range(count)]
    deps.search.return_value = records
    result = await process._query_search_purchases(registration_number=REG, list_filter_type_name=[OEM])
    assert result is (records[0] if records else None)
    deps.session.assert_called_once_with()
    deps.search.assert_awaited_once_with(deps.db, SimpleNamespace(registration_number=REG, list_filter_type_name=[OEM]))
    deps.context.__aexit__.assert_awaited_once()
    assert deps.logger.warning.call_count == (1 if count > 1 else 0)
    assert deps.logger.debug.call_count == (1 if count == 0 else 0)


@pytest.mark.asyncio
async def test_query_search_purchases_logs_integrity_error_and_returns_none(search_dependencies):
    deps = search_dependencies
    deps.search.side_effect = IntegrityError("SELECT", {}, Exception("db error"))
    assert await process._query_search_purchases(registration_number=REG) is None
    deps.logger.exception.assert_called_once()
    deps.context.__aexit__.assert_awaited_once()


# -------------------- process.py: обработка извещений и протоколов --------------------


@pytest.fixture(params=["purchase", "protocol"])
def pipeline(request, monkeypatch, tmp_path):
    kind = request.param
    entry = SimpleNamespace(registration_number=REG, name="Закупка оборудования",
                            customer=SimpleNamespace(full_name="АО Заказчик"),
                            lots=[SimpleNamespace(subject="Кабель")],
                            attached_files=["spec.pdf"])
    existing = SimpleNamespace(result_info={"old": "value"}, documents_list=["old.pdf"])
    read = Mock(return_value={"xml": "data"})
    norm = Mock(return_value=entry)
    ross = Mock(return_value=SimpleNamespace(result=True))
    oem = Mock(return_value=SimpleNamespace(result=True))
    itm = Mock(return_value=SimpleNamespace(result=True, filter_name="Категория 1"))
    query = AsyncMock(return_value=existing)
    merge = AsyncMock(side_effect=lambda **kwargs: (
        {**kwargs["result_info_old"], "new": "value"},
        [*kwargs["documents_list_old"], "new.pdf"]
    ))
    logger = Mock()
    for name, value in {
        "read_and_parse_xml": read, f"normalize_{kind}": norm,
        "request_filters_rosseti": ross, "request_filters_oem": oem, "request_filters_itm": itm,
        "_query_search_purchases": query, "process_attached_files_and_merge": merge,
        "logger": logger, "REGIONS_ROSSETI": {REGION: True},
        "settings": SimpleNamespace(tmp_dir=tmp_path),
    }.items():
        monkeypatch.setattr(process, name, value)
    return SimpleNamespace(kind=kind, execute=getattr(process, f"process_{kind}_entry"), entry=entry,
                           existing=existing, read=read, norm=norm, ross=ross, oem=oem, itm=itm,
                           query=query, merge=merge, logger=logger, tmp_dir=tmp_path, archive=object())


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_number, expected_types", [
    pytest.param(0, [1, 2, 3], id="all_filters"),
    pytest.param(1, [1], id="ross_only"),
    pytest.param(2, [2], id="oem_only"),
    pytest.param(3, [3], id="itm_only"),
    pytest.param(99, [], id="unsupported_filter"),
])
async def test_process_entry_applies_only_selected_filters_and_returns_independent_records(pipeline,
                                                                                           filter_number,
                                                                                           expected_types):
    p = pipeline
    result = await p.execute(p.archive, FILE, REGION, filter_number)
    p.read.assert_called_once_with(p.archive, FILE)
    p.norm.assert_called_once_with({"xml": "data"}, FILE)
    assert [entry.filter_type_name for entry in result] == [TYPES[k] for k in expected_types]
    assert p.query.await_args_list == [
        call(registration_number=REG, list_filter_type_name=[TYPES[k]]) for k in expected_types
    ]
    assert p.ross.call_count == (1 if 1 in expected_types else 0)
    assert p.oem.call_count == (1 if 2 in expected_types else 0)
    assert p.itm.call_count == (1 if 3 in expected_types else 0)
    if 1 in expected_types:
        p.ross.assert_called_once_with(p.entry.customer.full_name, p.entry.name)
    if 2 in expected_types:
        p.oem.assert_called_once_with(p.entry.name)
    if 3 in expected_types:
        p.itm.assert_called_once_with(p.entry.name, p.entry.lots)
    assert len({record.guid for record in result}) == len(result)
    expected_merge_calls = []
    for record, kind in zip(result, expected_types):
        assert UUID(record.guid).version == 4
        assert record.region_number == str(REGION)
        assert record is not p.entry
        assert record.customer is not p.entry.customer
        assert record.attached_files is not p.entry.attached_files
        if p.kind == "protocol" or kind != 3:
            kwargs = dict(attached_files=["spec.pdf"], tmp_dir=p.tmp_dir,
                          result_info_old={"old": "value"}, documents_list_old=["old.pdf"],
                          filter_type=kind)
            if p.kind == "protocol":
                kwargs["protocol_mode"] = True
            expected_merge_calls.append(call(**kwargs))
            assert record.documents_list == ["old.pdf", "new.pdf"]
            assert record.result_info["new"] == "value"
        else:
            assert record.documents_list == ["old.pdf"]
            assert "new" not in record.result_info
        assert record.result_info["old"] == "value"
        if kind == 3:
            assert record.result_info["Категория заявки"] == "Категория 1"
        elif kind == 2 and p.kind == "purchase":
            assert record.result_info["Слова маячки в тз"] == "Нету"
    assert p.merge.await_args_list == expected_merge_calls
    assert not hasattr(p.entry, "guid")
    assert p.existing.result_info == {"old": "value"}
    assert p.existing.documents_list == ["old.pdf"]
    p.logger.exception.assert_not_called()


@pytest.mark.asyncio
async def test_process_entry_returns_empty_when_all_department_filters_reject(pipeline):
    p = pipeline
    p.ross.return_value.result = False
    p.oem.return_value.result = False
    p.itm.return_value.result = False
    assert await p.execute(p.archive, FILE, REGION, 0) == []
    p.query.assert_not_awaited()
    p.merge.assert_not_awaited()
    p.logger.exception.assert_not_called()


@pytest.mark.asyncio
async def test_process_entry_does_not_run_ross_filter_for_unsupported_region(pipeline):
    p = pipeline
    assert await p.execute(p.archive, FILE, 999, 1) == []
    p.ross.assert_not_called()
    p.query.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_new_purchase_or_unmatched_protocol_handles_missing_db_record(pipeline):
    p = pipeline
    p.query.return_value = None
    result = await p.execute(p.archive, FILE, REGION, 2)
    if p.kind == "protocol":
        assert result == []
        p.merge.assert_not_awaited()
    else:
        assert len(result) == 1
        assert p.merge.await_args.kwargs["result_info_old"] == {}
        assert p.merge.await_args.kwargs["documents_list_old"] == []
        assert result[0].result_info["Слова маячки в тз"] == "Нету"


@pytest.mark.asyncio
async def test_process_entry_runs_independent_database_searches_concurrently(pipeline):
    p = pipeline
    started = set()
    all_started = asyncio.Event()

    async def lookup(**kwargs):
        started.add(kwargs["list_filter_type_name"][0])
        if len(started) == 3:
            all_started.set()
        await all_started.wait()
        return p.existing

    p.query.side_effect = lookup
    result = await asyncio.wait_for(p.execute(p.archive, FILE, REGION, 0), timeout=2)
    assert started == {ROSS, OEM, ITM}
    assert len(result) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read", "norm", "query", "merge"])
async def test_process_entry_logs_processing_error_and_returns_empty_list(pipeline, stage):
    p = pipeline
    getattr(p, stage).side_effect = RuntimeError(f"failure at {stage}")
    assert await p.execute(p.archive, FILE, REGION, 2) == []
    p.logger.exception.assert_called_once()
    assert FILE in p.logger.exception.call_args.args[0]
    assert f"failure at {stage}" in p.logger.exception.call_args.args[0]


@pytest.mark.asyncio
async def test_process_entry_preserves_previously_completed_entry_when_later_merge_fails(pipeline):
    p = pipeline
    p.merge.side_effect = [({"ok": True}, ["first.pdf"]), RuntimeError("second failed")]
    result = await p.execute(p.archive, FILE, REGION, 0)
    assert len(result) == 1
    assert result[0].filter_type_name == ROSS
    p.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_process_purchase_preserves_existing_oem_flag_and_skips_merge_for_itm(monkeypatch, tmp_path):
    entry = SimpleNamespace(registration_number=REG, name="Закупка", customer=SimpleNamespace(full_name="АО"),
                            lots=[], attached_files=[])
    monkeypatch.setattr(process, "read_and_parse_xml", Mock(return_value={}))
    monkeypatch.setattr(process, "normalize_purchase", Mock(return_value=entry))
    monkeypatch.setattr(process, "request_filters_oem", Mock(return_value=SimpleNamespace(result=True)))
    monkeypatch.setattr(process, "request_filters_itm", Mock(
        return_value=SimpleNamespace(result=True, filter_name="ITM")))
    query = AsyncMock(return_value=None)
    merge = AsyncMock(return_value=({"Слова маячки в тз": "Есть"}, []))
    monkeypatch.setattr(process, "_query_search_purchases", query)
    monkeypatch.setattr(process, "process_attached_files_and_merge", merge)
    monkeypatch.setattr(process, "settings", SimpleNamespace(tmp_dir=tmp_path))
    oem = await process.process_purchase_entry(object(), FILE, REGION, 2)
    itm = await process.process_purchase_entry(object(), FILE, REGION, 3)
    assert oem[0].result_info["Слова маячки в тз"] == "Есть"
    assert itm[0].result_info == {"Категория заявки": "ITM"}
    assert itm[0].documents_list == []
    merge.assert_awaited_once()


# -------------------- Сквозная проверка ZIP -> XML -> нормализация -> процесс --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["purchase", "protocol"])
async def test_real_zip_xml_passes_through_normalization_and_entry_pipeline(schema_doubles, monkeypatch,
                                                                            tmp_path, kind):
    """Само чтение архива и нормализация выполняются без моков."""
    if kind == "purchase":
        xml = f"""<purchaseNotice><body><item><purchaseNoticeData>
            <registrationNumber>{REG}</registrationNumber><name>Кабель</name>
            <customer><mainInfo><fullName>АО Заказчик</fullName></mainInfo></customer>
            <lots><lot><guid>lot-1</guid><lotData><initialSum>100,50</initialSum></lotData></lot></lots>
            </purchaseNoticeData></item></body></purchaseNotice>"""
    else:
        xml = f"""<purchaseProtocol><body><item><purchaseProtocolData>
            <purchaseInfo><purchaseNoticeNumber>{REG}</purchaseNoticeNumber><name>Кабель</name></purchaseInfo>
            <customer><mainInfo><fullName>АО Заказчик</fullName></mainInfo></customer>
            <lotApplicationsList><protocolLotApplications><lot><guid>lot-1</guid><initialSum>100,50</initialSum></lot>
            </protocolLotApplications></lotApplicationsList>
            </purchaseProtocolData></item></body></purchaseProtocol>"""
    monkeypatch.setattr(process, "request_filters_oem", Mock(return_value=SimpleNamespace(result=True)))
    monkeypatch.setattr(process, "_query_search_purchases", AsyncMock(
        return_value=SimpleNamespace(result_info={}, documents_list=[])))
    monkeypatch.setattr(process, "process_attached_files_and_merge", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(process, "settings", SimpleNamespace(tmp_dir=tmp_path))
    with make_zip(xml) as archive:
        result = await getattr(process, f"process_{kind}_entry")(archive, FILE, REGION, 2)
    assert len(result) == 1
    assert result[0].registration_number == REG
    assert result[0].name == "Кабель"
    assert result[0].customer.full_name == "АО Заказчик"
    assert result[0].lots[0].initial_sum == 100.5
    assert result[0].filter_type_name == OEM
