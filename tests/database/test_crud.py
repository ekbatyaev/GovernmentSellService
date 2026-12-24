from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
from sqlalchemy import select, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.backend.database.crud import newsletter, purchase, service, user


GUID = "10000000-0000-4000-8000-000000000001"
EMAIL = "test@example.com"
NOW = datetime(2026, 12, 24, 10, 0, 0)
DATE = datetime(2026, 12, 15, 14, 30)
DAY_START = datetime(2026, 12, 15)
NEXT_DAY = datetime(2026, 12, 16)

CRUD_CASES = [
    pytest.param((newsletter, "newsletter", "NewsLetterDatabase", "NewsLetter", "search_newsletters"), id="newsletter"),
    pytest.param((purchase, "purchase", "NoticeDatabase", "Notice", "search_purchases"), id="purchase"),
    pytest.param((service, "auth_code", "AuthCodeDatabase", "AuthCode", "search_auth_codes"), id="auth_code"),
    pytest.param((user, "user", "UserDatabase", "User", "search_users"), id="user"),
]

FILTER_FIELDS = {
    "newsletter": ("list_emails", "list_filter_type_names", "list_district_names"),
    "purchase": (
        "name", "registration_number", "list_filter_type_name", "oem_flag", "itm_option",
        "region_numbers", "initial_sum_from", "initial_sum_to", "publication_datetime_from",
        "publication_datetime_to", "submission_start_datetime_from", "submission_start_datetime_to",
        "submission_close_datetime_from", "submission_close_datetime_to", "source_file",
    ),
    "auth_code": ("email", "created_at_from", "created_at_to", "last_checked_at_from", "last_checked_at_to"),
    "user": ("email", "role", "created_at_from", "created_at_to"),
}


@pytest.fixture
def db():
    """AsyncSession без реального соединения. add() — синхронный, остальные указанные методы — async."""
    session = Mock(spec=AsyncSession)
    session.add = Mock()
    for name in ("commit", "rollback", "refresh", "get", "delete", "scalar", "execute"):
        setattr(session, name, AsyncMock())
    return session


@pytest.fixture(params=CRUD_CASES)
def crud(request):
    module, entity, model, schema, search = request.param
    return SimpleNamespace(
        module=module, entity=entity, model_name=model, schema_name=schema,
        model=getattr(module, model),
        put=getattr(module, f"put_{entity}"), get=getattr(module, f"get_{entity}"),
        delete=getattr(module, f"delete_{entity}"), update=getattr(module, f"update_{entity}"),
        search=getattr(module, search),
    )


def integrity_error():
    return IntegrityError("TEST SQL", {}, Exception("constraint violation"))


def dto(**fields):
    """Имитируем model_dump входной Pydantic-схемы, не тестируя саму схему."""
    return Mock(model_dump=Mock(return_value=fields))


def filters(entity, **values):
    return SimpleNamespace(**{**dict.fromkeys(FILTER_FIELDS[entity]), **values})


def mock_search_result(db, rows):
    result = Mock()
    result.scalars.return_value.all.return_value = rows
    db.execute.return_value = result
    return result


def assert_query(actual, expected):
    """Структурное сравнение SQLAlchemy SELECT, включая параметры и сортировку."""
    assert actual.compare(expected), f"Actual: {actual}\nExpected: {expected}"


def order_by_for(crud):
    if crud.entity in ("newsletter", "user"):
        return crud.model.email.asc()
    if crud.entity == "purchase":
        return crud.model.publication_datetime.desc().nullslast()
    return crud.model.created_at.desc().nullslast()


# -------------------- Общий CRUD для всех четырех сущностей --------------------


@pytest.mark.asyncio
async def test_put_creates_record_commits_refreshes_and_returns_it(crud, db, monkeypatch):
    values = {"guid": GUID}
    record = SimpleNamespace(**values)
    constructor = Mock(return_value=record)
    monkeypatch.setattr(crud.module, crud.model_name, constructor)
    data = dto(**values)

    assert await crud.put(db, data) is record

    data.model_dump.assert_called_once_with()
    constructor.assert_called_once_with(**values)
    db.add.assert_called_once_with(record)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(record)
    db.rollback.assert_not_awaited()
    assert db.mock_calls == [call.add(record), call.commit(), call.refresh(record)]


@pytest.mark.asyncio
async def test_put_rolls_back_and_reraises_integrity_error(crud, db, monkeypatch):
    record = SimpleNamespace(guid=GUID)
    monkeypatch.setattr(crud.module, crud.model_name, Mock(return_value=record))
    error = integrity_error()
    db.commit.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await crud.put(db, dto(guid=GUID))

    assert exc.value is error
    db.add.assert_called_once_with(record)
    db.commit.assert_awaited_once()
    db.rollback.assert_awaited_once()
    db.refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [True, False], ids=["found", "not_found"])
async def test_get_returns_record_or_none_by_guid(crud, db, found):
    record = SimpleNamespace(guid=GUID) if found else None
    db.get.return_value = record

    assert await crud.get(db, GUID) is record

    db.get.assert_awaited_once_with(crud.model, GUID)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_propagates_database_exception(crud, db):
    error = integrity_error()
    db.get.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await crud.get(db, GUID)

    assert exc.value is error


@pytest.mark.asyncio
async def test_delete_existing_record_commits_and_returns_true(crud, db):
    record = SimpleNamespace(guid=GUID)
    db.get.return_value = record

    assert await crud.delete(db, GUID) is True

    assert db.mock_calls == [call.get(crud.model, GUID), call.delete(record), call.commit()]


@pytest.mark.asyncio
async def test_delete_missing_record_returns_false_without_commit(crud, db):
    db.get.return_value = None

    assert await crud.delete(db, GUID) is False

    db.get.assert_awaited_once_with(crud.model, GUID)
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_propagates_commit_error(crud, db):
    db.get.return_value = SimpleNamespace(guid=GUID)
    error = integrity_error()
    db.commit.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await crud.delete(db, GUID)

    assert exc.value is error
    db.delete.assert_awaited_once()
    db.commit.assert_awaited_once()


def setup_update(crud, db, record):
    if crud.entity == "auth_code":
        db.get.return_value = record
    else:
        db.scalar.return_value = record


def assert_update_lookup(crud, db):
    if crud.entity == "auth_code":
        db.get.assert_awaited_once_with(crud.model, GUID)
    else:
        db.scalar.assert_awaited_once()
        assert_query(db.scalar.await_args.args[0], select(crud.model).where(crud.model.guid == GUID))


@pytest.mark.asyncio
async def test_update_changes_only_provided_non_none_fields_and_commits(crud, db):
    record = SimpleNamespace(guid=GUID, field="old", unchanged="keep", omitted="keep")
    setup_update(crud, db, record)
    data = dto(field="new", unchanged=None)

    assert await crud.update(db, GUID, data) == "updated"

    assert record.field == "new"
    assert record.unchanged == "keep"
    assert record.omitted == "keep"
    data.model_dump.assert_called_once_with(exclude_unset=True)
    assert_update_lookup(crud, db)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(record)
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [False, 0, "", [], {}], ids=["false", "zero", "empty_string",
                                                               "empty_list", "empty_dict"])
async def test_update_preserves_explicit_falsy_values(crud, db, value):
    record = SimpleNamespace(field="old")
    setup_update(crud, db, record)

    assert await crud.update(db, GUID, dto(field=value)) == "updated"
    assert record.field == value
    assert type(record.field) is type(value)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_missing_record_returns_not_found_without_writing(crud, db):
    setup_update(crud, db, None)
    data = dto(field="new")

    assert await crud.update(db, GUID, data) == "not found"

    assert_update_lookup(crud, db)
    data.model_dump.assert_not_called()
    db.commit.assert_not_awaited()
    db.refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["commit", "refresh"])
async def test_update_rolls_back_and_reraises_integrity_error(crud, db, stage):
    record = SimpleNamespace(field="old")
    setup_update(crud, db, record)
    error = integrity_error()
    getattr(db, stage).side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await crud.update(db, GUID, dto(field="new"))

    assert exc.value is error
    db.rollback.assert_awaited_once()
    if stage == "commit":
        db.refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [0, 2], ids=["empty", "two_rows"])
async def test_search_without_filters_orders_and_validates_records(crud, db, monkeypatch, rows):
    records = [SimpleNamespace(guid=str(i)) for i in range(rows)]
    expected = [SimpleNamespace(value=i) for i in range(rows)]
    model_validate = Mock(side_effect=expected)
    monkeypatch.setattr(crud.module, crud.schema_name, Mock(model_validate=model_validate))
    mock_search_result(db, records)

    result = await crud.search(db, filters(crud.entity))

    assert result == expected
    assert model_validate.call_args_list == [call(record) for record in records]
    assert_query(db.execute.await_args.args[0], select(crud.model).order_by(order_by_for(crud)))
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_propagates_database_error(crud, db):
    error = integrity_error()
    db.execute.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await crud.search(db, filters(crud.entity))

    assert exc.value is error


# -------------------- Проверка фильтров SQLAlchemy --------------------


@pytest.mark.asyncio
async def test_search_newsletters_combines_email_type_and_district_filters(db):
    model = newsletter.NewsLetterDatabase
    mock_search_result(db, [])
    data = filters("newsletter", list_emails=[EMAIL], list_filter_type_names=["Тендеры для OEM"],
                   list_district_names=["Центральный"])

    assert await newsletter.search_newsletters(db, data) == []

    expected = select(model).where(
        model.email.in_([EMAIL]), model.filter_type_name.in_(["Тендеры для OEM"]),
        model.district_name.in_(["Центральный"]),
    ).order_by(model.email.asc())
    assert_query(db.execute.await_args.args[0], expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("email", EMAIL), ("role", "admin"), ("created_at_from", DATE), ("created_at_to", DATE),
])
async def test_search_users_applies_each_filter(db, field, value):
    model = user.UserDatabase
    mock_search_result(db, [])
    expressions = {
        "email": model.email == EMAIL, "role": model.role == "admin",
        "created_at_from": model.created_at >= DATE, "created_at_to": model.created_at <= DATE,
    }

    assert await user.search_users(db, filters("user", **{field: value})) == []

    assert_query(db.execute.await_args.args[0], select(model).where(expressions[field]).order_by(model.email.asc()))


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("email", EMAIL), ("created_at_from", DATE), ("created_at_to", DATE),
    ("last_checked_at_from", DATE), ("last_checked_at_to", DATE),
])
async def test_search_auth_codes_applies_each_filter(db, field, value):
    model = service.AuthCodeDatabase
    mock_search_result(db, [])
    expressions = {
        "email": model.email == EMAIL, "created_at_from": model.created_at >= DATE,
        "created_at_to": model.created_at <= DATE, "last_checked_at_from": model.last_checked_at >= DATE,
        "last_checked_at_to": model.last_checked_at <= DATE,
    }

    assert await service.search_auth_codes(db, filters("auth_code", **{field: value})) == []
    assert_query(db.execute.await_args.args[0],
                 select(model).where(expressions[field]).order_by(model.created_at.desc().nullslast()))


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("name", "трансформатор"), ("registration_number", "123456"),
    ("list_filter_type_name", ["Тендеры для OEM"]), ("region_numbers", [52, 77]),
    ("initial_sum_from", 100), ("initial_sum_to", 1000), ("source_file", "notice.pdf"),
])
async def test_search_purchases_applies_each_basic_filter(db, field, value):
    model = purchase.NoticeDatabase
    mock_search_result(db, [])
    expressions = {
        "name": model.name.ilike("%трансформатор%"), "registration_number": model.registration_number == "123456",
        "list_filter_type_name": model.filter_type_name.in_(["Тендеры для OEM"]),
        "region_numbers": model.region_number.in_([52, 77]), "initial_sum_from": model.initial_sum >= 100,
        "initial_sum_to": model.initial_sum <= 1000, "source_file": model.source_file == "notice.pdf",
    }

    assert await purchase.search_purchases(db, filters("purchase", **{field: value})) == []
    assert_query(db.execute.await_args.args[0],
                 select(model).where(expressions[field]).order_by(model.publication_datetime.desc().nullslast()))


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["publication_datetime", "submission_start_datetime", "submission_close_datetime"])
@pytest.mark.parametrize("bound", ["from", "to"])
async def test_search_purchases_uses_whole_day_date_boundaries(db, column, bound):
    model = purchase.NoticeDatabase
    mock_search_result(db, [])
    column_expr = getattr(model, column)
    expected_filter = column_expr >= DAY_START if bound == "from" else column_expr < NEXT_DAY

    assert await purchase.search_purchases(db, filters("purchase", **{f"{column}_{bound}": DATE})) == []

    assert_query(db.execute.await_args.args[0],
                 select(model).where(expected_filter).order_by(model.publication_datetime.desc().nullslast()))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, option, key, value", [
    ("Тендеры для OEM", "oem_flag", "Слова маячки в тз", "Да"),
    ("Тендеры для ITM", "itm_option", "Категория заявки", "Категория 1"),
])
async def test_search_purchases_json_filter_preserves_other_purchase_types(db, kind, option, key, value):
    model = purchase.NoticeDatabase
    mock_search_result(db, [])
    types = [kind, "Другой тип"]

    assert await purchase.search_purchases(db, filters("purchase",
                                                       list_filter_type_name=types, **{option: value})) == []

    expected = select(model).where(
        model.filter_type_name.in_(types),
        or_(model.filter_type_name != kind, model.result_info[key].astext == value),
    ).order_by(model.publication_datetime.desc().nullslast())
    assert_query(db.execute.await_args.args[0], expected)


@pytest.mark.asyncio
async def test_search_purchases_ignores_oem_and_itm_options_without_matching_types(db):
    model = purchase.NoticeDatabase
    mock_search_result(db, [])
    types = ["Другой тип"]

    assert await purchase.search_purchases(db, filters("purchase", list_filter_type_name=types,
                                                       oem_flag="Да", itm_option="Категория 1")) == []

    assert_query(db.execute.await_args.args[0], select(model).where(
        model.filter_type_name.in_(types)).order_by(model.publication_datetime.desc().nullslast()))


@pytest.mark.asyncio
async def test_search_purchases_combines_oem_and_itm_filters(db):
    model = purchase.NoticeDatabase
    mock_search_result(db, [])
    types = ["Тендеры для OEM", "Тендеры для ITM"]

    assert await purchase.search_purchases(db, filters("purchase", list_filter_type_name=types,
                                                       oem_flag="Да", itm_option="Категория 1")) == []

    expected = select(model).where(
        model.filter_type_name.in_(types),
        or_(model.filter_type_name != types[0], model.result_info["Слова маячки в тз"].astext == "Да"),
        or_(model.filter_type_name != types[1], model.result_info["Категория заявки"].astext == "Категория 1"),
    ).order_by(model.publication_datetime.desc().nullslast())
    assert_query(db.execute.await_args.args[0], expected)


# -------------------- upsert_notice --------------------


def incoming_notice():
    data = {
        "guid": "10000000-0000-4000-8000-000000000002", "registration_number": "123",
        "filter_type_name": "Тендеры для OEM",
        "name": "Новое название", "source_file": None,
        "documents_list": ["new.pdf"], "result_info": {"new": "value"},
    }
    return SimpleNamespace(**data, model_dump=Mock(return_value=data.copy()))


def existing_notice():
    return SimpleNamespace(guid="10000000-0000-4000-8000-000000000003", registration_number="123",
                           filter_type_name="Тендеры для OEM",
                           name="Старое название", source_file="old.pdf",
                           documents_list=["old.pdf"], result_info={"old": "value"})


@pytest.mark.asyncio
async def test_upsert_notice_creates_missing_record_with_locked_lookup(db):
    incoming = incoming_notice()
    db.scalar.return_value = None
    model = purchase.NoticeDatabase

    # Оставляем ORM-класс для построения SELECT; проверяем созданный реальный объект.
    result = await purchase.upsert_notice(db, incoming)

    assert result == "created"
    assert_query(db.scalar.await_args.args[0], select(model).where(
        model.registration_number == incoming.registration_number,
        model.filter_type_name == incoming.filter_type_name).with_for_update())
    db.add.assert_called_once()
    record = db.add.call_args.args[0]
    assert isinstance(record, model)
    assert record.name == incoming.name
    assert record.guid == incoming.guid
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_upsert_notice_updates_existing_record_and_merges_protected_data(db, monkeypatch):
    incoming = incoming_notice()
    record = existing_notice()
    db.scalar.return_value = record
    merge_docs = Mock(return_value=["old.pdf", "new.pdf"])
    merge_info = Mock(return_value={"old": "value", "new": "value"})
    monkeypatch.setattr(purchase, "merge_unique_list", merge_docs)
    monkeypatch.setattr(purchase, "merge_result_info", merge_info)

    assert await purchase.upsert_notice(db, incoming) == "updated"

    assert record.guid == "10000000-0000-4000-8000-000000000003"
    assert record.registration_number == "123"
    assert record.filter_type_name == "Тендеры для OEM"
    assert record.name == "Новое название"
    assert record.source_file == "old.pdf"
    merge_docs.assert_called_once_with(["old.pdf"], ["new.pdf"])
    merge_info.assert_called_once_with({"old": "value"}, {"new": "value"})
    assert record.documents_list == ["old.pdf", "new.pdf"]
    assert record.result_info == {"old": "value", "new": "value"}
    db.add.assert_not_called()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_upsert_notice_treats_missing_collections_as_empty(db, monkeypatch):
    incoming = incoming_notice()
    incoming.model_dump.return_value.update(documents_list=None, result_info=None)
    record = existing_notice()
    record.documents_list = record.result_info = None
    db.scalar.return_value = record
    merge_docs = Mock(return_value=[])
    merge_info = Mock(return_value={})
    monkeypatch.setattr(purchase, "merge_unique_list", merge_docs)
    monkeypatch.setattr(purchase, "merge_result_info", merge_info)

    assert await purchase.upsert_notice(db, incoming) == "updated"

    merge_docs.assert_called_once_with([], [])
    merge_info.assert_called_once_with({}, {})
    assert record.documents_list == []
    assert record.result_info == {}


@pytest.mark.asyncio
async def test_upsert_notice_retries_insert_conflict_and_updates_existing_row(db, monkeypatch):
    record = existing_notice()
    db.scalar.side_effect = [None, record]
    db.commit.side_effect = [integrity_error(), None]
    monkeypatch.setattr(purchase, "merge_unique_list", Mock(return_value=["old.pdf", "new.pdf"]))
    monkeypatch.setattr(purchase, "merge_result_info", Mock(return_value={"merged": True}))

    assert await purchase.upsert_notice(db, incoming_notice()) == "updated"

    assert db.scalar.await_count == 2
    assert db.commit.await_count == 2
    db.rollback.assert_awaited_once()
    db.add.assert_called_once()
    assert record.name == "Новое название"


@pytest.mark.asyncio
async def test_upsert_notice_reraises_second_integrity_error_after_rollback(db):
    first, second = integrity_error(), integrity_error()
    db.scalar.side_effect = [first, second]

    with pytest.raises(IntegrityError) as exc:
        await purchase.upsert_notice(db, incoming_notice())

    assert exc.value is second
    assert db.scalar.await_count == 2
    assert db.rollback.await_count == 2
    db.commit.assert_not_awaited()


# -------------------- check_auth_code / confirm_newsletter --------------------


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=tz)


@pytest.fixture(params=[service, newsletter], ids=["check_auth_code", "confirm_newsletter"])
def auth_flow(request, monkeypatch):
    module = request.param
    monkeypatch.setattr(module, "datetime", FrozenDateTime)
    get = AsyncMock()
    delete = AsyncMock(return_value=True)
    update = AsyncMock(return_value="updated")
    logger = Mock()
    monkeypatch.setattr(module, "get_auth_code", get)
    monkeypatch.setattr(module, "delete_auth_code", delete)
    monkeypatch.setattr(module, "update_auth_code", update)
    monkeypatch.setattr(module, "UpdateAuthCode", SimpleNamespace)
    monkeypatch.setattr(module, "logger", logger)

    put = AsyncMock()
    if module is newsletter:
        monkeypatch.setattr(module, "NewsLetter", SimpleNamespace)
        monkeypatch.setattr(module, "put_newsletter", put)

    async def execute(db, code=123456, email=EMAIL, option="subscribe"):
        if module is service:
            return await module.check_auth_code(db, GUID, code, email)
        return await module.confirm_newsletter(db, SimpleNamespace(
            guid=GUID, code=code, email=email, option=option,
            filter_type_name="Тендеры для OEM", district_name="Центральный"))

    return SimpleNamespace(module=module, get=get, delete=delete, update=update,
                           put=put, logger=logger, execute=execute)


def auth_record(**changes):
    values = dict(guid=GUID, email=EMAIL, code=123456,
                  created_at=NOW - timedelta(minutes=1), last_checked_at=NOW - timedelta(seconds=21))
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_auth_flow_returns_not_found_when_code_missing(db, auth_flow):
    auth_flow.get.return_value = None

    assert await auth_flow.execute(db) == "not found"
    auth_flow.get.assert_awaited_once_with(db, GUID)
    auth_flow.update.assert_not_awaited()
    auth_flow.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_flow_rejects_email_mismatch_without_changing_code(db, auth_flow):
    auth_flow.get.return_value = auth_record()

    assert await auth_flow.execute(db, email="other@example.com") == "invalid"
    auth_flow.update.assert_not_awaited()
    auth_flow.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_flow_deletes_expired_code(db, auth_flow):
    auth_flow.get.return_value = auth_record(created_at=NOW - timedelta(minutes=5, seconds=1))

    assert await auth_flow.execute(db) == "expired"
    auth_flow.delete.assert_awaited_once_with(db, GUID)
    auth_flow.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_flow_logs_expired_code_delete_error_and_still_returns_expired(db, auth_flow):
    auth_flow.get.return_value = auth_record(created_at=NOW - timedelta(minutes=6))
    auth_flow.delete.side_effect = integrity_error()

    assert await auth_flow.execute(db) == "expired"
    auth_flow.logger.exception.assert_called_once()
    auth_flow.update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, 19, 20])
async def test_auth_flow_rejects_attempts_within_twenty_seconds(db, auth_flow, seconds):
    auth_flow.get.return_value = auth_record(last_checked_at=NOW - timedelta(seconds=seconds))

    assert await auth_flow.execute(db) == "too many attempts"
    auth_flow.update.assert_not_awaited()
    auth_flow.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_flow_rejects_wrong_code_and_updates_attempt_timestamp(db, auth_flow):
    auth_flow.get.return_value = auth_record()

    assert await auth_flow.execute(db, code=999999) == "invalid"
    auth_flow.update.assert_awaited_once()
    assert auth_flow.update.await_args.args == (db, GUID, SimpleNamespace(last_checked_at=NOW))
    auth_flow.delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("age_seconds", [60, 300], ids=["normal_age", "exactly_five_minutes"])
async def test_auth_flow_accepts_correct_code_after_cooldown(db, auth_flow, age_seconds):
    auth_flow.get.return_value = auth_record(created_at=NOW - timedelta(seconds=age_seconds))

    result = await auth_flow.execute(db)

    auth_flow.update.assert_awaited_once_with(db, GUID, SimpleNamespace(last_checked_at=NOW))
    if auth_flow.module is service:
        assert result == "approved"
        auth_flow.delete.assert_not_awaited()
    else:
        assert result == "created"
        auth_flow.delete.assert_awaited_once_with(db, GUID)
        auth_flow.put.assert_awaited_once()
        created = auth_flow.put.await_args.args[1]
        assert UUID(created.guid).version == 4
        assert created.email == EMAIL
        assert created.filter_type_name == "Тендеры для OEM"
        assert created.district_name == "Центральный"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["get", "update"])
async def test_auth_flow_logs_and_propagates_integrity_error(db, auth_flow, stage):
    auth_flow.get.return_value = auth_record()
    error = integrity_error()
    getattr(auth_flow, stage).side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await auth_flow.execute(db)

    assert exc.value is error
    auth_flow.logger.exception.assert_called_once()
    auth_flow.delete.assert_not_awaited()


@pytest.fixture
def newsletter_confirmation(monkeypatch):
    monkeypatch.setattr(newsletter, "datetime", FrozenDateTime)
    monkeypatch.setattr(newsletter, "get_auth_code", AsyncMock(return_value=auth_record()))
    monkeypatch.setattr(newsletter, "update_auth_code", AsyncMock())
    monkeypatch.setattr(newsletter, "delete_auth_code", AsyncMock())
    monkeypatch.setattr(newsletter, "UpdateAuthCode", SimpleNamespace)
    monkeypatch.setattr(newsletter, "NewsLetter", SimpleNamespace)
    monkeypatch.setattr(newsletter, "put_newsletter", AsyncMock())
    monkeypatch.setattr(newsletter, "logger", Mock())
    return SimpleNamespace(guid=GUID, email=EMAIL, code=123456, option="unsubscribe",
                           filter_type_name="Тендеры для OEM", district_name="Центральный")


@pytest.mark.asyncio
async def test_confirm_newsletter_unsubscribes_matching_record(db, newsletter_confirmation):
    option = newsletter_confirmation
    record = SimpleNamespace(guid=GUID)
    db.scalar.return_value = record

    assert await newsletter.confirm_newsletter(db, option) == "deleted"

    model = newsletter.NewsLetterDatabase
    assert_query(db.scalar.await_args.args[0], select(model).where(
        model.email == EMAIL, model.filter_type_name == option.filter_type_name,
        model.district_name == option.district_name))
    db.delete.assert_awaited_once_with(record)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_newsletter_unsubscribe_missing_record_returns_not_found(db, newsletter_confirmation):
    db.scalar.return_value = None

    assert await newsletter.confirm_newsletter(db, newsletter_confirmation) == "not found"
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirm_newsletter_subscription_integrity_error_returns_failed(db, newsletter_confirmation):
    newsletter_confirmation.option = "subscribe"
    newsletter.put_newsletter.side_effect = integrity_error()

    assert await newsletter.confirm_newsletter(db, newsletter_confirmation) == "failed"
    newsletter.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_confirm_newsletter_unsubscribe_integrity_error_returns_failed(db, newsletter_confirmation):
    db.scalar.return_value = SimpleNamespace(guid=GUID)
    db.commit.side_effect = integrity_error()

    assert await newsletter.confirm_newsletter(db, newsletter_confirmation) == "failed"
    newsletter.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_confirm_newsletter_unknown_option_returns_invalid(db, newsletter_confirmation):
    newsletter_confirmation.option = "unknown"

    assert await newsletter.confirm_newsletter(db, newsletter_confirmation) == "invalid"
    newsletter.put_newsletter.assert_not_awaited()
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_auth_code_logs_lookup_integrity_error(db, monkeypatch):
    error = integrity_error()
    db.get.side_effect = error
    logger = Mock()
    monkeypatch.setattr(service, "logger", logger)

    with pytest.raises(IntegrityError) as exc:
        await service.update_auth_code(db, GUID, dto(code=123456))

    assert exc.value is error
    logger.exception.assert_called_once()
    db.commit.assert_not_awaited()


# -------------------- send_auth_code --------------------


@pytest.fixture
def auth_sender(monkeypatch):
    monkeypatch.setattr(service, "datetime", FrozenDateTime)
    monkeypatch.setattr(service, "randint", Mock(return_value=123456))
    monkeypatch.setattr(service, "FilterAuthCode", SimpleNamespace)
    monkeypatch.setattr(service, "AuthCode", SimpleNamespace)
    monkeypatch.setattr(service, "StatusAuthCode", SimpleNamespace)
    monkeypatch.setattr(service, "logger", Mock())
    search = AsyncMock(return_value=[])
    send = AsyncMock()
    put = AsyncMock()
    monkeypatch.setattr(service, "search_auth_codes", search)
    monkeypatch.setattr(service, "send_email", send)
    monkeypatch.setattr(service, "put_auth_code", put)
    return SimpleNamespace(search=search, send=send, put=put)


@pytest.mark.asyncio
async def test_send_auth_code_creates_code_with_email_guid_and_timestamps(db, auth_sender):
    result = await service.send_auth_code(db, EMAIL)

    assert result.status_message == "created"
    assert UUID(result.guid).version == 4
    auth_sender.search.assert_awaited_once_with(
        db, SimpleNamespace(email=EMAIL, created_at_from=NOW - timedelta(minutes=5)))
    service.randint.assert_called_once_with(100000, 999999)
    auth_sender.send.assert_awaited_once()
    email, subject, html = auth_sender.send.await_args.args
    assert email == EMAIL
    assert subject == "Проверочный код"
    assert "123456" in html
    auth_sender.put.assert_awaited_once_with(db, SimpleNamespace(
        guid=result.guid, email=EMAIL, code=123456, created_at=NOW,
        last_checked_at=NOW - timedelta(seconds=21)))


@pytest.mark.asyncio
async def test_send_auth_code_rejects_request_if_recent_code_exists(db, auth_sender):
    auth_sender.search.return_value = [auth_record()]

    assert (await service.send_auth_code(db, EMAIL)).status_message == "try later"
    auth_sender.send.assert_not_awaited()
    auth_sender.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_auth_code_returns_not_found_if_email_sending_fails(db, auth_sender):
    auth_sender.send.side_effect = RuntimeError("SMTP error")

    assert (await service.send_auth_code(db, EMAIL)).status_message == "not found"
    auth_sender.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_auth_code_returns_not_saved_on_database_integrity_error(db, auth_sender):
    auth_sender.put.side_effect = integrity_error()

    assert (await service.send_auth_code(db, EMAIL)).status_message == "not saved"
    auth_sender.send.assert_awaited_once()
    service.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_send_auth_code_propagates_error_when_search_fails(db, auth_sender):
    error = integrity_error()
    auth_sender.search.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await service.send_auth_code(db, EMAIL)

    assert exc.value is error
    auth_sender.send.assert_not_awaited()
    service.logger.exception.assert_called_once()


# -------------------- login_user --------------------


@pytest.fixture
def login_dependencies(monkeypatch):
    verify = Mock(return_value=True)
    token = Mock(return_value="test-access-token")
    monkeypatch.setattr(user, "verify_password", verify)
    monkeypatch.setattr(user, "create_access_token", token)
    monkeypatch.setattr(user, "LoginUser", SimpleNamespace)
    return SimpleNamespace(verify=verify, token=token)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["valid", "wrong_password", "missing_user"])
async def test_login_user_validates_password_and_creates_token_only_on_success(db, login_dependencies, scenario):
    record = None if scenario == "missing_user" else SimpleNamespace(password="hash")
    query_result = Mock()
    query_result.scalar_one_or_none.return_value = record
    db.execute.return_value = query_result
    login_dependencies.verify.return_value = scenario != "wrong_password"

    result = await user.login_user(db, EMAIL, "password")

    assert_query(db.execute.await_args.args[0], select(user.UserDatabase).where(user.UserDatabase.email == EMAIL))
    if scenario == "valid":
        assert result.status == "updated"
        assert result.payload == "test-access-token"
        login_dependencies.token.assert_called_once_with(record)
    else:
        assert result.status == "invalid"
        login_dependencies.token.assert_not_called()
    if record is None:
        login_dependencies.verify.assert_not_called()
    else:
        login_dependencies.verify.assert_called_once_with("password", "hash")


@pytest.mark.asyncio
async def test_login_user_propagates_database_error_without_creating_token(db, login_dependencies):
    error = integrity_error()
    db.execute.side_effect = error

    with pytest.raises(IntegrityError) as exc:
        await user.login_user(db, EMAIL, "password")

    assert exc.value is error
    login_dependencies.verify.assert_not_called()
    login_dependencies.token.assert_not_called()
