"""Тесты docs/config.py, docs/functions.py и docs/process.py.

Запуск: python -m pytest -v tests/parsers/docs/test_docs_process.py

HTTP-клиент, Pydantic-схемы, накопители и файловая система реальные.
Скачивание и внешние модели изолированы; один сценарий проходит реальный
ZIP/TXT-конвейер с локально созданными вложениями.
Регрессионные проверки не отключены.
"""

import asyncio
import hashlib
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio

from app.backend.parsers.docs import config, functions, process
from app.backend.parsers.docs.operations import accumulate
from app.backend.parsers.docs.schemas import AnalyzeStats, Entry, GroupFileAnalysis, ProcessStats
from app.schemas.purchase import Document


URL = "https://files.example.invalid"


def make_document(name, url=None):
    return Document(filename=name, description="", url=url or f"{URL}/{name}")


def single_group(doc):
    return GroupFileAnalysis(group_type="single", parts=[Entry(doc=doc)])


def multipart_group(base="archive"):
    return GroupFileAnalysis(
        group_type="multipart_rar",
        base=base,
        scheme="part",
        parts=[
            Entry(doc=make_document(f"{base}.part1.rar"), part_num=1, is_start=True, base=base),
            Entry(doc=make_document(f"{base}.part2.rar"), part_num=2, is_start=False, base=base),
        ],
    )


@pytest.fixture
def filename_limit(monkeypatch):
    def set_limit(limit):
        monkeypatch.setattr(functions, "settings", SimpleNamespace(max_filename_bytes=limit))
    set_limit(150)
    return set_limit


# -------------------- config.py --------------------


def test_config_has_distinct_processing_tasks_and_correct_full_text_routing():
    from app.backend.parsers.docs.operations.classify import FULL_TEXT_TASKS
    assert {config.TASK_PROTOCOL, config.TASK_TZ_MARKERS, config.TASK_DESIGNER, config.TASK_NONE} == {
        "protocol", "tz_markers", "designer", "none",
    }
    assert FULL_TEXT_TASKS == {config.TASK_PROTOCOL, config.TASK_TZ_MARKERS}


@pytest.mark.parametrize("mode, name, extractor", [
    (1, "rosseti", "rosseti_get_model_extraction"),
    (2, "oem", "oem_get_model_extraction"),
    (3, "itm", "itm_get_model_extraction"),
])
def test_config_maps_each_filter_mode_to_correct_fields_and_protocol_extractor(mode, name, extractor):
    assert config.PROTOCOL_EXTRACTORS[mode] is getattr(config, extractor)
    assert accumulate.FIELD_SETS[mode] == config.FIELDS[name]
    assert config.FIELDS[name]
    assert len(config.FIELDS[name]) == len(set(config.FIELDS[name]))


@pytest.mark.parametrize("extension, mime", [
    (".pdf", "application/pdf"),
    (".txt", "text/plain"),
    (".zip", "application/zip"),
    (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    (".doc", "application/msword"),
    (".xls", "application/vnd.ms-excel"),
    (".ppt", "application/vnd.ms-powerpoint"),
])
def test_config_maps_known_mime_types_and_extensions_consistently(extension, mime):
    assert config.MIME_TO_EXTENSION[mime] == extension
    assert config.EXT_TO_MIME[extension] == mime


def test_config_reverse_mime_map_round_trips_even_with_mime_aliases():
    for extension, mime in config.EXT_TO_MIME.items():
        assert config.MIME_TO_EXTENSION[mime] == extension
    assert set(config.EXT_TO_MIME) == set(config.MIME_TO_EXTENSION.values())


def test_config_legacy_conversion_targets_cover_every_declared_legacy_extension():
    assert set(config.LEGACY_TARGET_FORMAT) == config.LEGACY_OFFICE_EXTENSIONS
    assert {"." + target for target in config.LEGACY_TARGET_FORMAT.values()} <= config.OFFICE_ZIP_EXTENSIONS


def test_config_skipped_supported_and_archive_extensions_are_disjoint():
    assert config.SKIPPED_EXTENSIONS.isdisjoint(config.SUPPORTED_EXTENSIONS)
    assert config.ARCHIVE_EXTENSIONS.isdisjoint(config.SUPPORTED_EXTENSIONS)
    assert set(config.SKIPPED_MIME_TO_EXTENSION.values()) <= config.SKIPPED_EXTENSIONS


def test_config_odf_mime_markers_map_to_office_extensions():
    assert config.ODF_MIMETYPES == {
        b"application/vnd.oasis.opendocument.text": ".odt",
        b"application/vnd.oasis.opendocument.spreadsheet": ".ods",
        b"application/vnd.oasis.opendocument.presentation": ".odp",
    }


def test_config_pdf_extraction_and_ocr_settings_are_consistent():
    assert config.PDF_PAGES_CONFIG.pages.extract_pages is True
    assert config.OCR_CONFIG.force_ocr is True
    assert config.OCR_CONFIG.ocr.backend == "tesseract"
    assert config.OCR_CONFIG.ocr.language == config.PDF_TITLE_PAGE_IMAGE_TEXT_LANG
    assert config.OCR_CONFIG.ocr.tesseract_config.psm == 6
    assert config.MAX_PDF_PAGES > 0
    assert 0 < config.PDF_TITLE_PAGE_MIN_TEXT_CHARS <= config.MAX_TEXT_CHARS
    assert config.PDF_TITLE_PAGE_RENDER_DPI > 0


def test_config_processing_limits_are_positive_and_chunk_fits_text_limit():
    assert 0 < config.CHUNK_SIZE <= config.MAX_TEXT_FILE_BYTES
    assert config.MAX_ARCHIVE_TOTAL_BYTES > 0
    assert config.MAX_ARCHIVE_MEMBERS > 0
    assert config.MAX_ARCHIVE_DEPTH > 0
    assert config.MAX_SOFFICE_BATCH > 0
    assert config.SOFFICE_TIMEOUT > 0


@pytest.mark.parametrize("attr, limit_attr", [
    ("download_semaphore", "DOWNLOAD_CONCURRENCY"),
    ("extract_semaphore", "EXTRACT_CONCURRENCY"),
    ("llm_semaphore", "LLM_CONCURRENCY"),
])
@pytest.mark.asyncio
async def test_config_semaphore_capacity_matches_declared_concurrency(attr, limit_attr):
    semaphore = getattr(config, attr)
    limit = getattr(config, limit_attr)
    assert limit > 0
    acquired = 0
    try:
        # Не создаём ожидающих на глобальном семафоре, чтобы не привязать его к тестовому loop.
        for _ in range(limit):
            assert not semaphore.locked()
            await semaphore.acquire()
            acquired += 1
        assert semaphore.locked()
    finally:
        for _ in range(acquired):
            semaphore.release()
    assert not semaphore.locked()


@pytest.mark.parametrize("attempt, expected", [(1, 5), (2, 5), (3, 8), (4, 16), (10, 120)])
def test_config_retry_wait_is_exponential_and_bounded(attempt, expected):
    assert config.fallback_wait(SimpleNamespace(attempt_number=attempt)) == expected


@pytest_asyncio.fixture
async def isolated_client(monkeypatch):
    # Не используем или не закрываем ранее созданный клиент приложения.
    monkeypatch.setattr(config, "_client", None)
    monkeypatch.setattr(config, "_client_lock", asyncio.Lock())
    # Локальная конфигурация прокси не должна влиять на создание тестового клиента.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)

    yield

    if config._client is not None and not config._client.is_closed:
        await config._client.aclose()


@pytest.mark.asyncio
async def test_get_client_creates_real_httpx_client_with_configured_timeouts_and_headers(isolated_client):
    client = await config.get_client()
    assert isinstance(client, httpx.AsyncClient)
    assert not client.is_closed
    assert client.follow_redirects is True
    assert client.timeout.connect == config.CONNECT_TIMEOUT
    assert client.timeout.pool == config.READ_TIMEOUT
    assert client.timeout.read == config.READ_TIMEOUT
    assert client.timeout.write == config.READ_TIMEOUT
    assert client.headers["Referer"] == "https://zakupki.gov.ru/"
    assert client.headers["Accept"] == "*/*"
    assert client.headers["User-Agent"].startswith("Mozilla/")


@pytest.mark.asyncio
async def test_get_client_reuses_existing_open_client(isolated_client):
    first = await config.get_client()
    second = await config.get_client()
    assert second is first


@pytest.mark.asyncio
async def test_get_client_reuses_one_instance_for_concurrent_requests(isolated_client):
    clients = await asyncio.gather(*(config.get_client() for _ in range(20)))
    assert all(client is clients[0] for client in clients)
    assert not clients[0].is_closed


@pytest.mark.asyncio
async def test_get_client_recreates_closed_client(isolated_client):
    old = await config.get_client()
    await old.aclose()
    new = await config.get_client()
    assert old.is_closed
    assert new is not old
    assert not new.is_closed
    assert await config.get_client() is new


@pytest.mark.asyncio
async def test_get_client_releases_lock_after_constructor_failure_and_can_retry(monkeypatch, isolated_client):
    real_constructor = httpx.AsyncClient
    real = real_constructor(trust_env=False)
    constructor = Mock(side_effect=[RuntimeError("constructor failed"), real])
    monkeypatch.setattr(config.httpx, "AsyncClient", constructor)
    try:
        with pytest.raises(RuntimeError, match="constructor failed"):
            await config.get_client()
        assert config._client is None
        assert not config._client_lock.locked()
        assert await config.get_client() is real
        assert constructor.call_count == 2
    finally:
        await real.aclose()


# -------------------- functions.py --------------------


@pytest.mark.parametrize("as_string", [True, False])
def test_ensure_dir_creates_nested_directories_and_returns_path(tmp_path, as_string):
    target = tmp_path / "a" / "b"
    result = functions.ensure_dir(str(target) if as_string else target)
    assert isinstance(result, Path)
    assert result == target
    assert target.is_dir()


def test_ensure_dir_keeps_existing_directory_contents(tmp_path):
    target = tmp_path / "existing"
    target.mkdir()
    (target / "a.txt").write_bytes(b"data")
    assert functions.ensure_dir(target) == target
    assert (target / "a.txt").read_bytes() == b"data"


def test_ensure_dir_raises_when_target_is_existing_file(tmp_path):
    target = tmp_path / "file"
    target.write_bytes(b"data")
    with pytest.raises(FileExistsError):
        functions.ensure_dir(target)
    assert target.read_bytes() == b"data"


def test_ensure_dir_raises_when_parent_is_not_a_directory(tmp_path):
    parent = tmp_path / "file"
    parent.touch()
    with pytest.raises(OSError):
        functions.ensure_dir(parent / "subdirectory")


@pytest.mark.parametrize("values, expected", [
    ({}, ""),
    ({"task": "abc", "count": 2}, "task=abc | count=2"),
    ({"task": None, "count": 0, "valid": False, "empty": ""}, "count=0 | valid=False | empty="),
    ({"path": Path("a.txt"), "message": "Текст"}, "path=a.txt | message=Текст"),
    ({"a": None, "b": None}, ""),
])
def test_format_log_kv_preserves_order_and_false_values_while_skipping_none(values, expected):
    assert functions.format_log_kv(**values) == expected


@pytest.mark.parametrize("value, expected", [
    ("", "d41d8cd98f00b204e9800998ecf8427e"),
    ("abc", "900150983cd24fb0d6963f7d28e17f72"),
    ("Документ", hashlib.md5("Документ".encode()).hexdigest()),
])
def test_stable_id_returns_expected_md5_hex_digest(value, expected):
    assert functions.stable_id(value) == expected


@pytest.mark.parametrize("length", [1, 8, 16, 32, 100])
def test_stable_id_truncates_to_requested_maximum_length(length):
    assert functions.stable_id("abc", length) == "900150983cd24fb0d6963f7d28e17f72"[:length]


def test_stable_id_is_deterministic_and_distinguishes_different_sources():
    assert functions.stable_id(URL) == functions.stable_id(URL)
    assert functions.stable_id(URL + "/a") != functions.stable_id(URL + "/b")


@pytest.mark.parametrize("name, expected", [
    ("report.pdf", "report.pdf"),
    ("/tmp/report.pdf", "report.pdf"),
    (r"C:\\documents\\report.pdf", "report.pdf"),
    ("../../report.pdf", "report.pdf"),
    ("folder/subfolder/Документ.docx", "Документ.docx"),
    ('a<>:"|?*b.pdf', "a_b.pdf"),
    ("a\x00b.txt", "ab.txt"),
    ("  report.pdf.  ", "report.pdf"),
    ("", "downloaded_file"),
    (None, "downloaded_file"),
    ("..", "downloaded_file"),
    ("folder/", "downloaded_file"),
])
def test_safe_filename_keeps_only_safe_basename_and_falls_back_when_empty(filename_limit, name, expected):
    assert functions.safe_filename(name) == expected


@pytest.mark.parametrize("name", ["а" * 75, "a" * 150, "a" * 146 + ".pdf"])
def test_safe_filename_preserves_names_exactly_at_utf8_limit(filename_limit, name):
    assert len(name.encode()) == 150
    assert functions.safe_filename(name) == name


@pytest.mark.parametrize("name", ["a" * 300 + ".pdf", "Я" * 100 + ".docx", "📄" * 50, "а" * 200])
def test_safe_filename_shortens_long_names_by_utf8_bytes_and_preserves_extension(filename_limit, name):
    safe = functions.safe_filename(name)
    assert len(safe.encode()) <= 150
    assert safe != name
    assert Path(safe).suffix == Path(name).suffix
    assert safe == functions.safe_filename(name)
    assert hashlib.sha256(name.encode()).hexdigest()[:12] in safe


def test_safe_filename_uses_different_hashes_for_long_names_with_same_prefix(filename_limit):
    prefix = "а" * 120
    assert functions.safe_filename(prefix + "1.pdf") != functions.safe_filename(prefix + "2.pdf")


def test_safe_filename_raises_when_limit_cannot_fit_suffix_and_hash(filename_limit):
    filename_limit(12)
    with pytest.raises(ValueError, match="max_filename_bytes"):
        functions.safe_filename("long_filename.pdf")


@pytest.mark.parametrize("data, original_name, extension", [
    (b"%PDF-1.7\n", "a.txt", ".pdf"),
    (b"Rar!\x1a\x07\x00abc", "a.zip", ".rar"),
    (b"Rar!\x1a\x07\x01\x00abc", "a.pdf", ".rar"),
    (b"PK\x03\x04abc", "a.bin", ".zip"),
    (b"PK\x03\x04abc", "a.DOCX", ".docx"),
    (b"PK\x03\x04abc", "a.XLSX", ".xlsx"),
    (b"PK\x03\x04abc", "a.pptx", ".pptx"),
    (b"PK\x03\x04abc", "a.odt", ".odt"),
    (b"PK\x03\x04abc", "a.ods", ".ods"),
    (b"hello", "a.pdf", None),
    (b"", "a.rar", None),
    (b"\x00%PDF", "a.pdf", None),
    (b"Rar!", "a.rar", None),
    (b"PK\x03", "a.zip", None),
    (b"PK\x03\x04", None, ".zip"),
])
def test_guess_extension_from_magic_distinguishes_signatures_and_ignores_misleading_name(data, original_name, extension):
    assert functions.guess_extension_from_magic(data, original_name) == extension


@pytest.mark.parametrize("mime, expected", [
    (b"application/vnd.oasis.opendocument.text", ".odt"),
    (b"application/vnd.oasis.opendocument.spreadsheet", ".ods"),
    (b"application/vnd.oasis.opendocument.presentation", ".odp"),
])
def test_guess_extension_from_magic_reads_odf_mimetype_from_real_zip(mime, expected):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("mimetype", mime)
        archive.writestr("content.xml", "<document/>")

    assert functions.guess_extension_from_magic(stream.getvalue(), "misleading.docx") == expected


def test_guess_extension_from_magic_does_not_read_odf_marker_beyond_header():
    data = b"PK\x03\x04" + b"x" * 128 + b"application/vnd.oasis.opendocument.text"
    assert functions.guess_extension_from_magic(data, "plain.zip") == ".zip"


# -------------------- process.py --------------------


@pytest.fixture
def processing_dependencies(monkeypatch, filename_limit):
    """Реальные накопители; скачивание создаёт локальные файлы, анализ контролируется."""
    async def download(*, url, download_dir, filename, task_id):
        target = download_dir / functions.safe_filename(filename)
        target.write_bytes(b"document")
        return target

    async def multipart(parts, work_dir, *, task_id):
        target = work_dir / "assembled.rar"
        target.write_bytes(b"rar")
        return target

    download_mock = AsyncMock(side_effect=download)
    multipart_mock = AsyncMock(side_effect=multipart)
    analyze_mock = AsyncMock(return_value=AnalyzeStats(ok=1, total=1))
    monkeypatch.setattr(process, "download_file", download_mock)
    monkeypatch.setattr(process, "download_multipart_rar", multipart_mock)
    monkeypatch.setattr(process, "analyze_file_and_merge_results", analyze_mock)
    return SimpleNamespace(download=download_mock, multipart=multipart_mock, analyze=analyze_mock)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode, filter_type", [(False, 1), (False, 2), (True, 3)])
async def test_process_one_single_attachment_downloads_analyzes_and_cleans_work_directory(
    tmp_path, processing_dependencies, protocol_mode, filter_type
):
    deps = processing_dependencies
    doc = make_document("document.pdf", f"{URL}/file-1")
    accumulator = accumulate.init_result_accumulator(filter_type)
    documents = accumulate.init_documents_accumulator(["old.pdf"])
    original_stats = AnalyzeStats(ok=1, failed=1, skipped=1, total=3)
    deps.analyze.return_value = original_stats

    result = await process.process_one_attached_file_and_merge(
        single_group(doc), tmp_path, accumulator, documents, protocol_mode, filter_type
    )

    assert isinstance(result, ProcessStats)
    assert result.error is None
    assert result.source_url == doc.url
    assert result.stats == original_stats
    kwargs = deps.download.await_args.kwargs
    work_dir = kwargs["download_dir"]
    assert work_dir.parent == tmp_path
    assert kwargs["url"] == doc.url
    assert kwargs["filename"] == doc.filename
    assert kwargs["task_id"] == functions.stable_id(doc.url, 8)
    deps.analyze.assert_awaited_once_with(
        work_dir / doc.filename, accumulator, documents, protocol_mode, filter_type,
        task_id=kwargs["task_id"],
    )
    deps.multipart.assert_not_awaited()
    assert not work_dir.exists()
    assert tmp_path.exists()


@pytest.mark.asyncio
async def test_process_one_multipart_downloads_all_parts_and_analyzes_only_assembled_archive(tmp_path, processing_dependencies):
    deps = processing_dependencies
    group = multipart_group()
    accumulator = accumulate.init_result_accumulator()
    documents = accumulate.init_documents_accumulator()
    result = await process.process_one_attached_file_and_merge(group, tmp_path, accumulator, documents)

    source_url = " | ".join(part.doc.url for part in group.parts)
    parts, work_dir = deps.multipart.await_args.args
    assert parts == group.parts
    assert result.source_url == source_url
    assert result.error is None
    assert result.stats == AnalyzeStats(ok=1, total=1)
    assert deps.multipart.await_args.kwargs["task_id"] == functions.stable_id(source_url, 8)
    deps.analyze.assert_awaited_once_with(
        work_dir / "assembled.rar", accumulator, documents, False, 1,
        task_id=functions.stable_id(source_url, 8),
    )
    deps.download.assert_not_awaited()
    assert not work_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("timeout"),
    httpx.HTTPStatusError(
        "server error",
        request=httpx.Request("GET", URL),
        response=httpx.Response(503),
    ),
])
async def test_process_one_returns_download_error_without_running_analysis(tmp_path, processing_dependencies, error):
    deps = processing_dependencies
    deps.download.side_effect = error
    result = await process.process_one_attached_file_and_merge(
        single_group(make_document("a.pdf")), tmp_path, {}, {}
    )
    assert result.error == f"Ошибка скачивания: {error}"
    assert result.stats is None
    deps.analyze.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_process_one_returns_download_error_when_multipart_download_fails(tmp_path, processing_dependencies):
    deps = processing_dependencies
    deps.multipart.side_effect = httpx.ConnectError("missing volume")
    result = await process.process_one_attached_file_and_merge(multipart_group(), tmp_path, {}, {})
    assert result.error == "Ошибка скачивания: missing volume"
    assert result.stats is None
    deps.analyze.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("analysis failed"), ValueError("invalid format"), OSError("read error")])
async def test_process_one_returns_processing_error_and_removes_downloaded_file(tmp_path, processing_dependencies, error):
    deps = processing_dependencies
    deps.analyze.side_effect = error
    result = await process.process_one_attached_file_and_merge(single_group(make_document("a.pdf")), tmp_path, {}, {})
    assert result.error == f"Ошибка обработки: {error}"
    assert result.stats is None
    deps.download.assert_awaited_once()
    deps.analyze.assert_awaited_once()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_process_one_preserves_unrelated_files_when_cleaning_own_work_directory(tmp_path, processing_dependencies):
    unrelated = tmp_path / "keep.txt"
    unrelated.write_bytes(b"keep")
    await process.process_one_attached_file_and_merge(single_group(make_document("a.pdf")), tmp_path, {}, {})
    assert unrelated.read_bytes() == b"keep"
    assert list(tmp_path.iterdir()) == [unrelated]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["download", "analysis"])
async def test_process_one_propagates_cancellation_and_removes_work_directory(tmp_path, processing_dependencies, stage):
    deps = processing_dependencies
    worker = deps.download if stage == "download" else deps.analyze
    worker.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await process.process_one_attached_file_and_merge(single_group(make_document("a.pdf")), tmp_path, {}, {})
    assert not list(tmp_path.iterdir())
    if stage == "download":
        deps.analyze.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_one_returns_error_for_empty_single_group_without_downloading(tmp_path, processing_dependencies):
    group = GroupFileAnalysis(group_type="single", parts=[])
    result = await process.process_one_attached_file_and_merge(group, tmp_path, {}, {})
    assert result.error and result.error.startswith("Ошибка обработки:")
    assert result.stats is None
    processing_dependencies.download.assert_not_awaited()
    processing_dependencies.analyze.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_process_one_handles_unknown_group_type_defensively(tmp_path, processing_dependencies):
    group = GroupFileAnalysis.model_construct(group_type="unknown", parts=[])
    result = await process.process_one_attached_file_and_merge(group, tmp_path, {}, {})
    assert result.error == "Ошибка обработки: Неизвестный group_type: unknown"
    assert result.stats is None
    processing_dependencies.download.assert_not_awaited()
    processing_dependencies.multipart.assert_not_awaited()
    processing_dependencies.analyze.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [1, 2, 3])
async def test_process_batch_initializes_correct_fields_and_deduplicates_old_documents(monkeypatch, tmp_path, mode):
    worker = AsyncMock()
    monkeypatch.setattr(process, "process_one_attached_file_and_merge", worker)
    result, documents = await process.process_attached_files_and_merge(
        [], tmp_path / "batch", {"Победитель": "Альфа; Альфа\nБета", "unexpected": "value"},
        [" old.pdf ", "old.pdf", "", "previous.docx"], filter_type=mode,
    )
    assert set(result) == set(accumulate.FIELD_SETS[mode])
    assert result["Победитель"] == "Альфа; Бета"
    assert "unexpected" not in result
    assert documents == ["old.pdf", "previous.docx"]
    assert (tmp_path / "batch").is_dir()
    worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_batch_groups_rar_parts_and_processes_groups_sequentially_in_grouping_order(monkeypatch, tmp_path):
    docs = [
        make_document("archive.part2.rar"),
        make_document("one.pdf"),
        make_document("archive.part1.rar"),
        make_document("two.pdf"),
    ]
    seen = []
    active = False

    async def worker(item, tmp, result_acc, docs_acc, protocol_mode, filter_type):
        nonlocal active
        assert not active
        active = True
        await asyncio.sleep(0)
        seen.append((item.group_type, [p.doc.filename for p in item.parts]))
        accumulate.merge_extracted_into_accumulator(result_acc, {"Победитель": item.parts[0].doc.filename})
        accumulate.add_processed_document(docs_acc, item.parts[0].doc.filename)
        active = False
        return ProcessStats(stats=AnalyzeStats(ok=1, total=1))

    mock = AsyncMock(side_effect=worker)
    monkeypatch.setattr(process, "process_one_attached_file_and_merge", mock)
    result, documents = await process.process_attached_files_and_merge(docs, tmp_path, {}, [], True, 3)

    assert seen == [
        ("single", ["one.pdf"]),
        ("single", ["two.pdf"]),
        ("multipart_rar", ["archive.part1.rar", "archive.part2.rar"]),
    ]
    assert documents == ["one.pdf", "two.pdf", "archive.part1.rar"]
    assert result["Победитель"] == "one.pdf; two.pdf; archive.part1.rar"
    assert all(c.args[-2:] == (True, 3) for c in mock.await_args_list)
    assert len({id(c.args[2]) for c in mock.await_args_list}) == 1
    assert len({id(c.args[3]) for c in mock.await_args_list}) == 1


@pytest.mark.asyncio
async def test_process_batch_continues_after_failed_group_and_merges_only_successful_results(monkeypatch, tmp_path):
    docs = [make_document("first.pdf"), make_document("bad.pdf"), make_document("last.pdf")]

    async def worker(item, tmp, result_acc, docs_acc, protocol_mode, filter_type):
        name = item.parts[0].doc.filename
        if name == "bad.pdf":
            return ProcessStats(error="Ошибка скачивания: failed")
        accumulate.merge_extracted_into_accumulator(result_acc, {"Победитель": name})
        accumulate.add_processed_document(docs_acc, name)
        return ProcessStats(stats=AnalyzeStats(ok=1, total=1))

    mock = AsyncMock(side_effect=worker)
    monkeypatch.setattr(process, "process_one_attached_file_and_merge", mock)
    result, documents = await process.process_attached_files_and_merge(
        docs, tmp_path, {"Победитель": "old"}, ["old.pdf"], filter_type=3
    )
    assert mock.await_count == 3
    assert result["Победитель"] == "old; first.pdf; last.pdf"
    assert documents == ["old.pdf", "first.pdf", "last.pdf"]


@pytest.mark.asyncio
async def test_process_batch_rosseti_selects_longest_designer_across_old_and_new_results(monkeypatch, tmp_path):
    async def worker(item, tmp, result_acc, docs_acc, protocol_mode, filter_type):
        accumulate.merge_extracted_into_accumulator(result_acc, {
            "Проектировщик": "ООО «М-ЭНЕРГО»; Общество с Ограниченной Ответственностью «Энергосервис»",
            "Победитель": "Бета",
        })
        return ProcessStats(stats=AnalyzeStats(ok=1, total=1))

    monkeypatch.setattr(process, "process_one_attached_file_and_merge", AsyncMock(side_effect=worker))
    result, _ = await process.process_attached_files_and_merge(
        [make_document("title.pdf")], tmp_path, {"Проектировщик": "АО «Альфа»", "Победитель": "Альфа"}, [],
        filter_type=1,
    )
    assert result["Проектировщик"] == "Общество с Ограниченной Ответственностью «Энергосервис»"
    assert result["Победитель"] == "Альфа; Бета"


@pytest.mark.asyncio
@pytest.mark.parametrize("old, new, expected", [
    ("Нету", "Есть", "Есть"),
    ("Есть", "Нету", "Есть"),
    ("Нету", "Нету", "Нету"),
    ("", "", "Нету"),
    ("", "Есть; Нету", "Есть"),
])
async def test_process_batch_oem_reduces_marker_results_to_one_flag(monkeypatch, tmp_path, old, new, expected):
    async def worker(item, tmp, result_acc, docs_acc, protocol_mode, filter_type):
        accumulate.merge_extracted_into_accumulator(result_acc, {"Слова маячки в тз": new})
        return ProcessStats(stats=AnalyzeStats(ok=1, total=1))

    monkeypatch.setattr(process, "process_one_attached_file_and_merge", AsyncMock(side_effect=worker))
    result, _ = await process.process_attached_files_and_merge(
        [make_document("ТЗ.pdf")], tmp_path, {"Слова маячки в тз": old}, [], filter_type=2
    )
    assert result["Слова маячки в тз"] == expected


@pytest.mark.asyncio
async def test_process_batch_passes_cancellation_to_caller(monkeypatch, tmp_path):
    worker = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(process, "process_one_attached_file_and_merge", worker)
    with pytest.raises(asyncio.CancelledError):
        await process.process_attached_files_and_merge(
            [make_document("a.pdf"), make_document("b.pdf")], tmp_path, {}, []
        )
    worker.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_batch_real_zip_txt_pipeline_finds_oem_markers_and_merges_unique_documents(monkeypatch, tmp_path, filename_limit):
    """Реальный анализ ZIP и TXT, без HTTP и без вызовов модели."""
    async def download(*, url, download_dir, filename, task_id):
        path = download_dir / filename
        if path.suffix == ".zip":
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("ТЗ.txt", "Поставка шкафа управления SCADA".encode())
                archive.writestr("readme.txt", b"General information.")
        else:
            path.write_text("No equipment markers.", encoding="utf-8")
        return path

    monkeypatch.setattr(process, "download_file", AsyncMock(side_effect=download))

    result, documents = await process.process_attached_files_and_merge(
        [make_document("documents.zip"), make_document("ТЗ.txt")],
        tmp_path, {"Победитель": "previous"}, ["old.txt"], filter_type=2,
    )

    assert result["Слова маячки в тз"] == "Есть"
    assert result["Победитель"] == "previous"
    assert set(documents) == {"old.txt", "ТЗ.txt", "readme.txt"}
    assert documents.count("ТЗ.txt") == 1
    assert not list(tmp_path.iterdir())


# -------------------- Регрессионные проверки --------------------


def test_guess_extension_from_magic_recognizes_valid_empty_zip_archive():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w"):
        pass
    assert zipfile.is_zipfile(io.BytesIO(stream.getvalue()))
    assert functions.guess_extension_from_magic(stream.getvalue(), "unknown.bin") == ".zip"


@pytest.mark.parametrize("name", ["line\nbreak.txt", "tab\tname.txt", "control\x01name.pdf"])
def test_safe_filename_removes_control_characters_for_portable_filesystem_names(filename_limit, name):
    # Управляющие символы не подходят для переносимых имён файлов и строк журналов.
    safe = functions.safe_filename(name)
    assert all(ord(ch) >= 32 for ch in safe)
    assert Path(safe).suffix == Path(name).suffix


@pytest.mark.asyncio
async def test_process_one_handles_maximum_length_filename_when_adding_work_directory_suffix(
    tmp_path, processing_dependencies, filename_limit
):
    filename_limit(255)
    doc = make_document("a" * 251 + ".pdf", f"{URL}/long")
    result = await process.process_one_attached_file_and_merge(single_group(doc), tmp_path, {}, {})
    assert result.error is None
    assert result.stats is not None
    processing_dependencies.download.assert_awaited_once()
    processing_dependencies.analyze.assert_awaited_once()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("group_type", ["single", "multipart_rar"])
async def test_process_one_keeps_source_url_in_error_result_after_download_failure(
    tmp_path, processing_dependencies, group_type
):
    group = single_group(make_document("a.pdf")) if group_type == "single" else multipart_group()
    worker = processing_dependencies.download if group_type == "single" else processing_dependencies.multipart
    worker.side_effect = httpx.ConnectError("failed")
    result = await process.process_one_attached_file_and_merge(group, tmp_path, {}, {})
    assert result.error
    assert result.stats is None
    assert result.source_url == " | ".join(part.doc.url for part in group.parts)


@pytest.mark.asyncio
async def test_process_one_keeps_source_url_in_error_result_after_analysis_failure(tmp_path, processing_dependencies):
    doc = make_document("a.pdf")
    processing_dependencies.analyze.side_effect = RuntimeError("failed")
    result = await process.process_one_attached_file_and_merge(single_group(doc), tmp_path, {}, {})
    assert result.error
    assert result.stats is None
    assert result.source_url == doc.url


@pytest.mark.asyncio
async def test_process_one_classifies_http_error_during_analysis_as_processing_error(tmp_path, processing_dependencies):
    # HTTPError может прийти из LLM/анализа, а не только из скачивания.
    processing_dependencies.analyze.side_effect = httpx.ConnectError("analysis service unavailable")
    result = await process.process_one_attached_file_and_merge(single_group(make_document("a.pdf")), tmp_path, {}, {})
    assert result.error == "Ошибка обработки: analysis service unavailable"
    assert result.stats is None
    processing_dependencies.download.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, old, field, expected", [
    (1, {"Проектировщик": "АО «Альфа»; ООО «Энергопроект»"}, "Проектировщик", "ООО «Энергопроект»"),
    (2, {"Слова маячки в тз": "Нету; Есть"}, "Слова маячки в тз", "Есть"),
    (2, {}, "Слова маячки в тз", "Нету"),
])
async def test_process_batch_applies_same_final_normalization_even_without_new_attachments(monkeypatch, tmp_path, mode, old, field, expected):
    worker = AsyncMock()
    monkeypatch.setattr(process, "process_one_attached_file_and_merge", worker)
    result, _ = await process.process_attached_files_and_merge([], tmp_path, old, [], filter_type=mode)
    assert result[field] == expected
    worker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["Не Есть", "Есть ли маркеры?"])
async def test_process_batch_oem_requires_exact_positive_marker_not_substring(monkeypatch, tmp_path, invalid):
    monkeypatch.setattr(
        process, "process_one_attached_file_and_merge",
        AsyncMock(return_value=ProcessStats(stats=AnalyzeStats())),
    )
    result, _ = await process.process_attached_files_and_merge(
        [make_document("a.pdf")], tmp_path, {"Слова маячки в тз": invalid}, [], filter_type=2
    )
    assert result["Слова маячки в тз"] == "Нету"
