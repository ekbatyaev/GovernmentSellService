from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from sqlalchemy.exc import IntegrityError

from app.backend.database import functions


# -------------------- merge_unique_list --------------------


@pytest.mark.parametrize(
    "old, new, expected",
    [
        pytest.param(["a", "b", "a"], ["b", "c"], ["a", "b", "c"], id="duplicates"),
        pytest.param([], [], [], id="both_empty"),
        pytest.param([], ["b", "a", "b"], ["b", "a"], id="empty_old"),
        pytest.param(["b", "a", "b"], [], ["b", "a"], id="empty_new"),
    ],
)
def test_merge_unique_list_removes_duplicates_preserves_order_and_inputs(old, new, expected):
    old_copy, new_copy = old.copy(), new.copy()

    assert functions.merge_unique_list(old, new) == expected
    assert old == old_copy
    assert new == new_copy


def test_merge_unique_list_raises_type_error_for_unhashable_elements():
    with pytest.raises(TypeError):
        functions.merge_unique_list([{"name": "a"}], [])


# -------------------- merge_result_info --------------------


@pytest.mark.parametrize(
    "old, new, expected",
    [
        pytest.param(
            {"Победитель": "Альфа; Бета"},
            {"Победитель": "Бета; Гамма"},
            {"Победитель": "Альфа; Бета; Гамма"},
            id="deduplicate_shared_field",
        ),
        pytest.param(
            {"Победитель": "Альфа", "ИНН": "123"},
            {"Другие участники": "Бета"},
            {"Победитель": "Альфа", "ИНН": "123", "Другие участники": "Бета"},
            id="preserve_fields_from_both_dicts",
        ),
        pytest.param(
            {"Победитель": " ; Альфа ; ; Бета; "},
            {"Победитель": " Бета ; Альфа ; "},
            {"Победитель": "Альфа; Бета"},
            id="strip_whitespace_and_empty_fragments",
        ),
        pytest.param(
            {"a": None, "b": "", "c": 123},
            {"a": "новое", "b": None, "c": "123"},
            {"a": "новое", "b": "", "c": "123"},
            id="none_empty_and_numeric_values",
        ),
        pytest.param({}, {}, {}, id="empty_dicts"),
    ],
)
def test_merge_result_info_combines_fields_and_preserves_input_dicts(old, new, expected):
    old_copy, new_copy = old.copy(), new.copy()

    assert functions.merge_result_info(old, new) == expected
    assert old == old_copy
    assert new == new_copy


# -------------------- create_admin_user --------------------


@pytest.fixture
def admin_dependencies(monkeypatch):
    db = Mock()
    context = MagicMock()
    context.__aenter__.return_value = db
    context.__aexit__.return_value = False

    session = Mock(return_value=context)
    search = AsyncMock(return_value=[])
    put = AsyncMock()
    logger = Mock()

    monkeypatch.setattr(functions, "db_session", session)
    monkeypatch.setattr(functions, "search_users", search)
    monkeypatch.setattr(functions, "put_user", put)
    monkeypatch.setattr(functions, "logger", logger)

    return SimpleNamespace(
        db=db, context=context, session=session, search=search, put=put, logger=logger
    )


@pytest.mark.asyncio
async def test_create_admin_user_creates_user_when_email_not_registered(admin_dependencies):
    deps = admin_dependencies
    admin = SimpleNamespace(email="admin@example.com", role="admin")

    assert await functions.create_admin_user(admin) is None

    deps.session.assert_called_once_with()
    deps.context.__aenter__.assert_awaited_once()
    deps.search.assert_awaited_once()
    assert deps.search.await_args.args[0] is deps.db
    assert deps.search.await_args.args[1].email == admin.email
    deps.put.assert_awaited_once_with(deps.db, admin)
    deps.logger.exception.assert_not_called()
    deps.context.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
async def test_create_admin_user_does_not_create_duplicate_email(admin_dependencies):
    deps = admin_dependencies
    admin = SimpleNamespace(email="admin@example.com", role="admin")
    deps.search.return_value = [SimpleNamespace(email=admin.email, role="user")]

    assert await functions.create_admin_user(admin) is None

    deps.search.assert_awaited_once()
    assert deps.search.await_args.args[1].email == admin.email
    deps.put.assert_not_awaited()
    deps.logger.exception.assert_not_called()
    deps.context.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["search", "put"], ids=["search_error", "insert_error"])
async def test_create_admin_user_logs_and_reraises_integrity_error(admin_dependencies, stage):
    deps = admin_dependencies
    admin = SimpleNamespace(email="admin@example.com", role="admin")
    error = IntegrityError("TEST SQL", {}, Exception("constraint violation"))
    getattr(deps, stage).side_effect = error

    with pytest.raises(IntegrityError) as exc_info:
        await functions.create_admin_user(admin)

    assert exc_info.value is error
    deps.logger.exception.assert_called_once_with(
        f"Пользователь админ не создан, произошла ошибка: {error}"
    )
    deps.context.__aexit__.assert_awaited_once()
    assert deps.context.__aexit__.await_args.args[1] is error
    if stage == "search":
        deps.put.assert_not_awaited()
    else:
        deps.put.assert_awaited_once_with(deps.db, admin)
