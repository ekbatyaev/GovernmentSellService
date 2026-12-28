"""Единый набор тестов accumulate, analyze, classify, compute, download.

Запуск: python -m pytest -v test_document_operations.py
HTTPX MockTransport, временные файлы и настоящие схемы Pydantic.
OCR, модель, LibreOffice и внешние HTTP-сервисы изолированы.
Регрессионные тесты проверяют желаемый контракт и могут выявить дефекты.
"""

import asyncio
import gzip
import io
import zipfile
from collections import OrderedDict, deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
import pytest_asyncio

from app.backend.parsers.docs import config
from app.backend.parsers.docs.operations import accumulate, analyze, classify, compute, download
from app.backend.parsers.docs.schemas import Entry, ExtractInfo, AnalyzeStats
from app.schemas.purchase import Document


URL = "https://files.example.invalid/document"
PDF = b"%PDF-1.7\nSynthetic test content\n%%EOF"


def document(name):
    return Document(filename=name, description="", url=f"{URL}/{name}")


# -------------------- accumulate.py --------------------


@pytest.mark.parametrize("mode, expected", [
    (1, ["Победитель", "Другие участники", "Ячейки", "Кол-во ячеек", "Типовой проект",
         "Проектировщик", "Дата исполнения договора", "Филиал/РЭС"]),
    (2, ["Победитель", "Слова маячки в тз", "Итоговая цена контракта"]),
    (3, ["Победитель", "ИНН", "Итоговая цена контракта", "Другие участники"]),
])
def test_init_result_accumulator_creates_exact_fields_for_department(mode, expected):
    result = accumulate.init_result_accumulator(mode)
    assert list(result) == expected
    assert all(isinstance(value, OrderedDict) and not value for value in result.values())
    result[expected[0]]["changed"] = None
    assert not accumulate.init_result_accumulator(mode)[expected[0]]


@pytest.mark.parametrize("mode", [0, 4, -1])
def test_init_result_accumulator_rejects_unknown_mode(mode):
    with pytest.raises(KeyError):
        accumulate.init_result_accumulator(mode)


@pytest.mark.parametrize("old, expected", [
    (None, []), ([], []), ([" A.pdf ", "B.pdf", "A.pdf", " ", ""], ["A.pdf", "B.pdf"]),
])
def test_init_documents_accumulator_removes_duplicates_and_empty_names(old, expected):
    result = accumulate.init_documents_accumulator(old)
    assert isinstance(result, OrderedDict)
    assert list(result) == expected


def test_add_and_finalize_documents_keep_first_occurrence_order():
    docs = accumulate.init_documents_accumulator(["old.pdf"])
    for name in (" new.pdf ", "old.pdf", "", "  ", "third.pdf", "new.pdf"):
        accumulate.add_processed_document(docs, name)
    assert accumulate.finalize_documents_accumulator(docs) == ["old.pdf", "new.pdf", "third.pdf"]


def test_merge_extracted_splits_semicolons_and_newlines_preserves_order_and_deduplicates():
    acc = accumulate.init_result_accumulator(3)
    accumulate.merge_extracted_into_accumulator(acc, {"Победитель": " A; B\nA; ", "ИНН": "123"})
    accumulate.merge_extracted_into_accumulator(acc, {"Победитель": "B; C", "ИНН": "123; 456"})
    assert accumulate.finalize_result_accumulator(acc) == {
        "Победитель": "A; B; C", "ИНН": "123; 456",
        "Итоговая цена контракта": "", "Другие участники": "",
    }


@pytest.mark.parametrize("input_value", [{}, None, {"Победитель": None}, {"Победитель": " ; \n "}])
def test_merge_extracted_ignores_empty_results(input_value):
    acc = accumulate.init_result_accumulator(2)
    accumulate.merge_extracted_into_accumulator(acc, input_value)
    assert all(value == "" for value in accumulate.finalize_result_accumulator(acc).values())


def test_merge_extracted_converts_numeric_values_and_rejects_unknown_field(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(accumulate, "logger", logger)
    acc = accumulate.init_result_accumulator(3)
    accumulate.merge_extracted_into_accumulator(acc, {
        "Итоговая цена контракта": 0, "ИНН": 123, "Лишнее поле": "ignored",
    })
    result = accumulate.finalize_result_accumulator(acc)
    assert result["Итоговая цена контракта"] == "0"
    assert result["ИНН"] == "123"
    assert "Лишнее поле" not in result
    logger.warning.assert_called_once()


def test_accumulate_attached_files_groups_new_rar_parts_sorts_numerically_and_preserves_singles():
    groups = accumulate.accumulate_attached_files([
        document("data.part10.rar"), document("data.part02.rar"), document("ordinary.pdf"),
        document("data.part01.rar"), document("other.part1.rar"),
    ])
    singles = [g for g in groups if g.group_type == "single"]
    assert [g.parts[0].doc.filename for g in singles] == ["ordinary.pdf"]
    multipart = {g.base: g for g in groups if g.group_type == "multipart_rar"}
    assert set(multipart) == {"data", "other"}
    assert multipart["data"].scheme == "part"
    assert [p.part_num for p in multipart["data"].parts] == [1, 2, 10]
    assert [p.is_start for p in multipart["data"].parts] == [True, False, False]


def test_accumulate_attached_files_groups_oldstyle_rar_and_unpaired_main():
    groups = accumulate.accumulate_attached_files([
        document("archive.r01"), document("alone.rar"), document("archive.rar"), document("archive.r00"),
    ])
    multi = next(g for g in groups if g.group_type == "multipart_rar")
    assert multi.scheme == "oldstyle"
    assert [p.doc.filename for p in multi.parts] == ["archive.rar", "archive.r00", "archive.r01"]
    assert [p.part_num for p in multi.parts] == [0, 1, 2]
    single = next(g for g in groups if g.group_type == "single")
    assert single.parts[0].doc.filename == "alone.rar"


def test_accumulate_attached_files_handles_missing_start_and_empty_input():
    assert accumulate.accumulate_attached_files([]) == []
    group, = accumulate.accumulate_attached_files([document("missing.r01"), document("missing.r00")])
    assert group.group_type == "multipart_rar"
    assert [p.part_num for p in group.parts] == [1, 2]
    assert all(not p.is_start for p in group.parts)


# -------------------- classify.py --------------------


@pytest.mark.parametrize("filename, protocol_mode, filter_type, expected", [
    ("Протокол.pdf", True, 1, "protocol"), ("ПРОТОКОЛ.docx", True, 2, "protocol"),
    ("протокол.txt", True, 3, "protocol"), ("протокол.pdf", True, 0, "none"),
    ("протокол.pdf", False, 1, "designer"), ("титульник.PDF", False, 1, "designer"),
    ("проект.docx", False, 1, "designer"), ("проект.docs", False, 1, "designer"),
    ("проект.odt", False, 1, "designer"), ("проект.txt", False, 1, "none"),
    ("проект.pdf", True, 1, "none"), ("  ТЗ.pdf  ", False, 2, "tz_markers"),
    ("01_ТЗ_поставка.pdf", False, 2, "tz_markers"),
    ("Отзыв_ТЗ.pdf", False, 2, "tz_markers"),
    ("Техническое задание.docx", False, 2, "tz_markers"),
    ("техзадание.docx", False, 2, "tz_markers"),
    ("Протокол ТЗ.pdf", True, 2, "protocol"), ("ТЗ.pdf", False, 3, "none"),
    ("ТЗ.pdf", True, 2, "tz_markers"), ("смета.pdf", False, 2, "none"),
    ("", False, 1, "none"), ("unknown.pdf", False, 99, "none"),
])
def test_classify_document_separates_department_task_protocol_and_file_type(filename, protocol_mode, filter_type,
                                                                            expected):
    assert classify.classify_document(filename, protocol_mode, filter_type) == expected


def test_full_text_tasks_only_include_protocol_and_tz_markers():
    assert classify.FULL_TEXT_TASKS == {config.TASK_PROTOCOL, config.TASK_TZ_MARKERS}
    assert config.TASK_DESIGNER not in classify.FULL_TEXT_TASKS


# -------------------- compute.py --------------------


@pytest.fixture
def compute_deps(monkeypatch):
    models = {n: AsyncMock(return_value={"result": str(n)}) for n in (1, 2, 3)}
    designer = Mock(return_value="ООО Проектировщик")
    title = Mock(return_value=True)
    markers = Mock(return_value="Есть")
    logger = Mock()
    monkeypatch.setattr(compute, "PROTOCOL_EXTRACTORS", models)
    monkeypatch.setattr(compute, "llm_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(compute, "extract_designer_from_title_text", designer)
    monkeypatch.setattr(compute, "is_working_documentation_title_page", title)
    monkeypatch.setattr(compute, "check_availability_of_fields_from_text", markers)
    monkeypatch.setattr(compute, "logger", logger)
    return SimpleNamespace(models=models, designer=designer, title=title, markers=markers, logger=logger)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [1, 2, 3])
async def test_compute_fields_routes_protocol_to_correct_department_llm(compute_deps, mode):
    d = compute_deps
    assert await compute.compute_fields("protocol text", "Протокол.pdf", True, mode) == {"result": str(mode)}
    for number, extractor in d.models.items():
        if number == mode:
            extractor.assert_awaited_once_with("protocol text")
        else:
            extractor.assert_not_awaited()
    d.designer.assert_not_called()
    d.markers.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, None])
async def test_compute_fields_empty_llm_response_returns_empty_dict(compute_deps, response):
    compute_deps.models[1].return_value = response
    assert await compute.compute_fields("text", "Протокол.pdf", True, 1) == {}


@pytest.mark.asyncio
async def test_run_llm_truncates_input_only_above_limit_and_logs_warning(compute_deps, monkeypatch):
    monkeypatch.setattr(compute, "MAX_TEXT_CHARS", 4)
    model = compute_deps.models[1]
    await compute._run_llm(model, "абвг")
    compute_deps.logger.warning.assert_not_called()
    await compute._run_llm(model, "абвгд")
    assert model.await_args_list == [call("абвг"), call("абвг")]
    compute_deps.logger.warning.assert_called_once()
    assert "LLM INPUT TRUNCATED" in compute_deps.logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_run_llm_respects_concurrency_limit(compute_deps, monkeypatch):
    monkeypatch.setattr(compute, "llm_semaphore", asyncio.Semaphore(2))
    active = peak = 0

    async def extractor(text):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return {"value": text}
        finally:
            active -= 1

    results = await asyncio.gather(*(compute._run_llm(extractor, str(i)) for i in range(5)))
    assert peak == 2
    assert [r["value"] for r in results] == list(map(str, range(5)))


@pytest.mark.asyncio
@pytest.mark.parametrize("title, designer, expected", [
    (True, "ООО Проектировщик", {"Проектировщик": "ООО Проектировщик"}),
    (True, "", {}), (False, "ООО Проектировщик", {}),
])
async def test_compute_fields_extracts_designer_only_from_working_title_page(compute_deps, title, designer, expected):
    d = compute_deps
    d.title.return_value = title
    d.designer.return_value = designer
    assert await compute.compute_fields("text", "project.pdf", False, 1) == expected
    d.title.assert_called_once_with("text")
    assert d.designer.call_count == int(title)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_result", ["Есть", "Нету"])
async def test_compute_fields_returns_marker_value_without_llm(compute_deps, marker_result):
    d = compute_deps
    d.markers.return_value = marker_result
    assert await compute.compute_fields("text", "ТЗ.pdf", False, 2) == {"Слова маячки в тз": marker_result}
    d.markers.assert_called_once_with("text")
    assert all(model.await_count == 0 for model in d.models.values())


@pytest.mark.asyncio
async def test_compute_fields_none_task_returns_empty_dict_without_extraction(compute_deps):
    d = compute_deps
    assert await compute.compute_fields("text", "other.txt", False, 3) == {}
    assert all(model.await_count == 0 for model in d.models.values())
    d.title.assert_not_called()
    d.markers.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["llm", "designer", "markers"])
async def test_compute_fields_logs_dependency_error_and_returns_none(compute_deps, branch):
    d = compute_deps
    if branch == "llm":
        d.models[1].side_effect = RuntimeError("failure")
        args = ("Протокол.pdf", True, 1)
    elif branch == "designer":
        d.designer.side_effect = RuntimeError("failure")
        args = ("project.pdf", False, 1)
    else:
        d.markers.side_effect = RuntimeError("failure")
        args = ("ТЗ.pdf", False, 2)
    assert await compute.compute_fields("text", *args, task_id="test-id") is None
    d.logger.exception.assert_called_once()
    assert "test-id" in d.logger.exception.call_args.args[0]


@pytest.mark.asyncio
async def test_compute_fields_propagates_cancellation(compute_deps):
    compute_deps.models[1].side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await compute.compute_fields("text", "Протокол.pdf", True, 1)
    compute_deps.logger.exception.assert_not_called()


# -------------------- analyze.py --------------------


@pytest.mark.parametrize("name, expected", [
    ("~$doc.docx", True), (".~lock.doc.odt#", True), ("._a.pdf", True),
    ("__MACOSX/a.pdf", True), ("folder/a.pdf", False), ("report.docx", False),
])
def test_is_temp_or_junk_file_detects_office_and_macos_artifacts(name, expected):
    assert analyze.is_temp_or_junk_file(Path(name)) is expected


@pytest.mark.parametrize("name, expected", [
    ("a.DOCX", True), ("a.xlsx", True), ("a.odt", True), ("a.zip", False), ("a.pdf", False),
])
def test_is_office_zip_distinguishes_office_containers(name, expected):
    assert analyze.is_office_zip(Path(name)) is expected


def test_iter_candidate_files_returns_sorted_files_and_skips_symlinks(tmp_path):
    (tmp_path / "folder").mkdir()
    (tmp_path / "b.txt").write_text("b")
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "folder" / "c.txt").write_text("c")
    (tmp_path / "link.txt").symlink_to(tmp_path / "a.txt")
    assert [p.relative_to(tmp_path).as_posix() for p in analyze.iter_candidate_files(tmp_path)] == [
        "a.txt", "b.txt", "folder/c.txt"]


@pytest.fixture
def analyze_deps(monkeypatch):
    detect = Mock(side_effect=lambda path: path.suffix.lower())
    convert = AsyncMock(return_value=({}, None))
    extract = AsyncMock(side_effect=lambda path, *args, **kwargs: ExtractInfo(path=path, text="text"))
    fields = AsyncMock(return_value={"Победитель": "Альфа"})
    archive = AsyncMock()
    logger = Mock()
    for name, value in {
        "detect_true_extension": detect, "convert_legacy_batch": convert,
        "extract_one": extract, "compute_fields": fields, "extract_archive": archive, "logger": logger,
    }.items():
        monkeypatch.setattr(analyze, name, value)
    return SimpleNamespace(detect=detect, convert=convert, extract=extract, fields=fields,
                           archive=archive, logger=logger, acc=accumulate.init_result_accumulator(1),
                           docs=accumulate.init_documents_accumulator())


async def run_analysis(p, deps, **kwargs):
    return await analyze.analyze_file_and_merge_results(p, deps.acc, deps.docs, **kwargs)


def assert_stats(stats, *, ok=0, failed=0, skipped=0):
    assert isinstance(stats, AnalyzeStats)
    assert stats.model_dump() == {"ok": ok, "failed": failed, "skipped": skipped, "total": ok + failed + skipped}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "empty_dir", "unsupported", "junk"])
async def test_analyze_distinguishes_missing_empty_unsupported_and_junk_paths(tmp_path, analyze_deps, kind):
    p = tmp_path / {"missing": "missing.pdf", "empty_dir": "folder",
                    "unsupported": "test.exe", "junk": "~$doc.docx"}[kind]
    if kind == "empty_dir":
        p.mkdir()
    elif kind != "missing":
        p.write_bytes(b"test")
    stats = await run_analysis(p, analyze_deps)
    if kind == "missing":
        assert_stats(stats, failed=1)
    else:
        assert_stats(stats, skipped=1)
    analyze_deps.extract.assert_not_awaited()
    analyze_deps.fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name, protocol, mode, full_text", [
    ("Протокол.pdf", True, 1, True), ("ТЗ.pdf", False, 2, True),
    ("designer.pdf", False, 1, False), ("ordinary.txt", False, 3, False),
])
async def test_analyze_passes_correct_full_text_mode_and_merges_result(tmp_path, analyze_deps, name, protocol,
                                                                       mode, full_text):
    d = analyze_deps
    p = tmp_path / name
    p.write_bytes(b"test")
    stats = await run_analysis(p, d, protocol_mode=protocol, filter_type=mode, task_id="id")
    assert_stats(stats, ok=1)
    d.extract.assert_awaited_once_with(p, "id", full_text=full_text, converted_legacy=None)
    d.fields.assert_awaited_once_with("text", name, protocol, mode, "id")
    assert list(d.docs) == [name]
    assert accumulate.finalize_result_accumulator(d.acc)["Победитель"] == "Альфа"


@pytest.mark.asyncio
@pytest.mark.parametrize("result_kind", ["skip", "error", "empty_text", "already_processed"])
async def test_analyze_does_not_compute_fields_for_skipped_failed_or_duplicate_documents(tmp_path,
                                                                                         analyze_deps, result_kind):
    d = analyze_deps
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"test")
    if result_kind == "skip":
        d.extract.side_effect = None
        d.extract.return_value = ExtractInfo(path=p, skipped=True)
    elif result_kind == "error":
        d.extract.side_effect = None
        d.extract.return_value = ExtractInfo(path=p, error="OCR failed")
    elif result_kind == "empty_text":
        d.extract.side_effect = None
        d.extract.return_value = ExtractInfo(path=p, text="")
    else:
        d.docs[p.name] = None
    stats = await run_analysis(p, d)
    if result_kind in {"skip", "already_processed"}:
        assert_stats(stats, skipped=1)
    else:
        assert_stats(stats, failed=1)
    d.fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response, expected_ok", [({}, True), (None, False), (RuntimeError("LLM failed"), False)])
async def test_analyze_distinguishes_empty_success_from_compute_failure(tmp_path, analyze_deps, response, expected_ok):
    d = analyze_deps
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"test")
    if isinstance(response, Exception):
        d.fields.side_effect = response
    else:
        d.fields.return_value = response
    stats = await run_analysis(p, d)
    assert_stats(stats, ok=int(expected_ok), failed=int(not expected_ok))
    assert list(d.docs) == ([p.name] if expected_ok else [])


@pytest.mark.asyncio
async def test_analyze_deduplicates_same_basename_and_retains_order_within_batch(tmp_path, analyze_deps):
    d = analyze_deps
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "same.pdf").write_bytes(b"test")
    (tmp_path / "z.pdf").write_bytes(b"test")
    stats = await run_analysis(tmp_path, d)
    assert_stats(stats, ok=2, skipped=1)
    assert list(d.docs) == ["same.pdf", "z.pdf"]
    assert d.fields.await_count == 2


@pytest.mark.asyncio
async def test_analyze_computation_error_in_one_document_does_not_discard_other_results(tmp_path, analyze_deps):
    d = analyze_deps
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (tmp_path / name).write_bytes(b"test")
    d.fields.side_effect = [{"Победитель": "Альфа"}, RuntimeError("LLM"), {"Победитель": "Бета"}]
    stats = await run_analysis(tmp_path, d)
    assert_stats(stats, ok=2, failed=1)
    assert list(d.docs) == ["a.pdf", "c.pdf"]
    assert accumulate.finalize_result_accumulator(d.acc)["Победитель"] == "Альфа; Бета"


@pytest.mark.asyncio
@pytest.mark.parametrize("error, skipped", [(ValueError("unsupported format"), True), (OSError("read error"), False)])
async def test_analyze_detection_error_is_classified_correctly(tmp_path, analyze_deps, error, skipped):
    d = analyze_deps
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"test")
    d.detect.side_effect = error
    stats = await run_analysis(p, d)
    assert_stats(stats, skipped=int(skipped), failed=int(not skipped))
    d.extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyze_cleans_legacy_conversion_directory_after_success_or_failure(tmp_path, analyze_deps):
    d = analyze_deps
    p = tmp_path / "old.doc"
    p.write_bytes(b"test")
    for fail in (False, True):
        converted_dir = tmp_path / f"converted-{fail}"
        converted_dir.mkdir()
        converted = converted_dir / "old.docx"
        converted.write_bytes(b"test")
        d.convert.return_value = ({p: converted}, converted_dir)
        d.docs.clear()
        if fail:
            d.extract.side_effect = RuntimeError("extract failed")
        stats = await run_analysis(p, d)
        assert_stats(stats, ok=int(not fail), failed=int(fail))
        assert not converted_dir.exists()


@pytest.mark.asyncio
async def test_analyze_passes_converted_file_to_extractor(tmp_path, analyze_deps):
    d = analyze_deps
    p = tmp_path / "old.doc"
    p.write_bytes(b"test")
    converted = tmp_path / "prepared.docx"
    d.convert.return_value = ({p: converted}, None)
    assert_stats(await run_analysis(p, d), ok=1)
    assert d.extract.await_args.kwargs["converted_legacy"] == converted


@pytest.mark.asyncio
async def test_analyze_recurses_into_real_zip_fixture_and_cleans_extraction_directory(tmp_path, analyze_deps):
    d = analyze_deps
    archive = tmp_path / "archive.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("doc.pdf", PDF)
    extracted_dirs = []

    async def extract_zip(source, target, **kwargs):
        extracted_dirs.append(target)
        with zipfile.ZipFile(source) as z:
            # Only the known synthetic member; no untrusted archive paths.
            (target / "doc.pdf").write_bytes(z.read("doc.pdf"))

    d.archive.side_effect = extract_zip
    assert_stats(await run_analysis(archive, d), ok=1)
    assert list(d.docs) == ["doc.pdf"]
    assert not extracted_dirs[0].exists()


@pytest.mark.asyncio
async def test_analyze_stops_nested_archive_at_configured_depth(tmp_path, analyze_deps, monkeypatch):
    d = analyze_deps
    monkeypatch.setattr(analyze, "MAX_ARCHIVE_DEPTH", 1)
    p = tmp_path / "outer.zip"
    p.write_bytes(b"test")

    async def unpack(source, target, **kwargs):
        (target / "inner.zip").write_bytes(b"test")

    d.archive.side_effect = unpack
    stats = await run_analysis(p, d)
    assert_stats(stats, failed=1)
    d.archive.assert_awaited_once()
    d.extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyze_propagates_compute_cancellation_and_removes_conversion_directory(tmp_path, analyze_deps):
    d = analyze_deps
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"test")
    converted = tmp_path / "converted"
    converted.mkdir()
    d.convert.return_value = ({}, converted)
    d.fields.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run_analysis(p, d)
    assert not converted.exists()


# -------------------- download.py --------------------


def status_error(code, headers=None):
    request = httpx.Request("GET", URL)
    response = httpx.Response(code, headers=headers, request=request)
    return httpx.HTTPStatusError(str(code), request=request, response=response)


@pytest.mark.parametrize("status, retryable", [
    (301, False), (400, False), (401, False), (403, False), (404, False),
    (408, False), (422, False), (429, True), (500, True), (502, True), (503, True),
])
def test_download_retry_classifier_distinguishes_http_statuses(status, retryable):
    assert download._is_retryable_download_error(status_error(status)) is retryable


@pytest.mark.parametrize("error, retryable", [
    (httpx.ConnectError("network"), True), (httpx.ReadTimeout("timeout"), True),
    (download.InvalidDownloadContentError("bad content"), True),
    (ValueError("bad argument"), False), (OSError("disk"), False),
    (asyncio.CancelledError(), False),
])
def test_download_retry_classifier_distinguishes_transport_content_and_programming_errors(error, retryable):
    assert download._is_retryable_download_error(error) is retryable


@pytest.mark.parametrize("status, header, expected", [
    (429, "0", 0), (429, "15", 15), (429, "999", 300),
    (429, "-1", 42), (429, "Wed, 21 Oct 2015 07:28:00 GMT", 42),
    (429, "", 42), (503, "15", 42),
])
def test_wait_retry_after_honors_numeric_429_header_and_caps_wait(monkeypatch, status, header, expected):
    fallback = Mock(return_value=42)
    monkeypatch.setattr(download, "fallback_wait", fallback)
    state = Mock()
    state.outcome.exception.return_value = status_error(status, {"Retry-After": header})
    assert download._wait_retry_after(state) == expected
    assert fallback.call_count == int(expected == 42)


@pytest.mark.parametrize("url, headers, expected", [
    (URL, {"Content-Disposition": 'attachment; filename="report.pdf"'}, "report.pdf"),
    (URL, {"Content-Disposition": "attachment; filename*=UTF-8''%D0%A2%D0%97.pdf"}, "ТЗ.pdf"),
    (URL, {"Content-Disposition": 'attachment; filename="../../outside.pdf"'}, "outside.pdf"),
    ("https://files.example.invalid/Report%20Name.pdf?q=1", {}, "Report Name.pdf"),
    ("https://files.example.invalid/", {"Content-Type": "application/pdf"}, "downloaded_file.pdf"),
    ("https://files.example.invalid/", {"Content-Type": "application/x-unknown"}, "downloaded_file"),
])
def test_guess_filename_uses_safe_header_url_or_mime_fallback(url, headers, expected):
    response = httpx.Response(200, headers=headers, request=httpx.Request("GET", url))
    assert download._guess_filename(response, url) == expected


@pytest_asyncio.fixture
async def download_http(monkeypatch):
    responses = deque()
    requests = []

    async def handler(request):
        requests.append(request)
        assert responses, "Unexpected HTTP request"
        response = responses.popleft()
        if isinstance(response, BaseException):
            raise response
        return response

    logger, sleep = Mock(), AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(download, "get_client", AsyncMock(return_value=client))
        monkeypatch.setattr(download, "download_semaphore", asyncio.Semaphore(2))
        monkeypatch.setattr(download, "filestore_limiter", asyncio.Semaphore(1))
        monkeypatch.setattr(download, "logger", logger)
        monkeypatch.setattr(download.download_file.retry, "sleep", sleep)
        yield SimpleNamespace(responses=responses, requests=requests, logger=logger, sleep=sleep)


def assert_no_partial_files(path):
    assert not list(path.glob("*.part"))


@pytest.mark.asyncio
async def test_download_file_accepts_gzip_decoded_body_without_comparing_compressed_length(tmp_path, download_http):
    h = download_http
    compressed = gzip.compress(PDF)
    h.responses.append(httpx.Response(200, content=compressed, headers={
        "Content-Encoding": "gzip", "Content-Length": str(len(compressed)),
    }))
    result = await download.download_file(URL, tmp_path, filename="file.pdf")
    assert result.read_bytes() == PDF
    assert len(h.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_download_file_permanent_http_error_does_not_retry_or_leave_files(tmp_path, download_http, status):
    h = download_http
    h.responses.append(httpx.Response(status))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await download.download_file(URL, tmp_path, filename="file.pdf")
    assert exc.value.response.status_code == status
    assert len(h.requests) == 1
    h.sleep.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_download_file_retries_transient_status_and_saves_successful_response(tmp_path, download_http, status):
    h = download_http
    h.responses.extend([
        httpx.Response(status, headers={"Retry-After": "9"}),
        httpx.Response(200, content=PDF),
    ])
    result = await download.download_file(URL, tmp_path, filename="file.pdf", task_id="test-id")
    assert result.read_bytes() == PDF
    assert len(h.requests) == 2
    h.sleep.assert_awaited_once()
    if status == 429:
        assert h.sleep.await_args.args[0] == 9
    assert "DOWNLOAD RETRY" in h.logger.warning.call_args.args[0]
    assert_no_partial_files(tmp_path)


@pytest.mark.asyncio
async def test_download_file_reraises_last_http_error_after_five_attempts(tmp_path, download_http):
    h = download_http
    h.responses.extend(httpx.Response(503) for _ in range(5))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await download.download_file(URL, tmp_path, filename="file.pdf")
    assert exc.value.response.status_code == 503
    assert len(h.requests) == 5
    assert h.sleep.await_count == 4
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["empty", "wrong_length", "html"])
async def test_download_file_rejects_invalid_content_retries_and_cleans_partial_files(tmp_path, download_http, case):
    h = download_http

    def invalid_response():
        if case == "empty":
            return httpx.Response(200, content=b"")
        if case == "wrong_length":
            return httpx.Response(200, content=PDF, headers={"Content-Length": "999"})
        return httpx.Response(200, content=b" \n<!DOCTYPE html><html>Maintenance</html>",
                              headers={"Content-Type": "text/html"})
    h.responses.extend(invalid_response() for _ in range(5))
    with pytest.raises(download.InvalidDownloadContentError):
        await download.download_file(URL, tmp_path, filename="file.pdf")
    assert len(h.requests) == 5
    assert h.sleep.await_count == 4
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_download_file_recovers_from_html_response_and_preserves_existing_file_until_success(tmp_path,
                                                                                                   download_http):
    h = download_http
    target = tmp_path / "file.pdf"
    target.write_bytes(b"old")
    h.responses.extend([httpx.Response(200, content=b"<html>error</html>"), httpx.Response(200, content=PDF)])

    async def verify_old_file_during_retry(_):
        assert target.read_bytes() == b"old"
        assert_no_partial_files(tmp_path)

    h.sleep.side_effect = verify_old_file_during_retry
    result = await download.download_file(URL, tmp_path, filename="file.pdf")
    assert result == target
    assert result.read_bytes() == PDF
    assert len(h.requests) == 2
    assert_no_partial_files(tmp_path)


class InterruptedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"x" * (1024 * 1024)
        raise httpx.ReadError("interrupted")

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_download_file_restarts_after_interrupted_stream_and_removes_part(tmp_path, download_http):
    h = download_http
    h.responses.extend([httpx.Response(200, stream=InterruptedStream()), httpx.Response(200, content=PDF)])
    result = await download.download_file(URL, tmp_path, filename="file.pdf")
    assert result.read_bytes() == PDF
    assert len(h.requests) == 2
    assert_no_partial_files(tmp_path)


@pytest.mark.asyncio
async def test_download_file_does_not_retry_disk_error(tmp_path, download_http, monkeypatch):
    h = download_http
    h.responses.append(httpx.Response(200, content=PDF))
    monkeypatch.setattr(download.aiofiles, "open", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        await download.download_file(URL, tmp_path, filename="file.pdf")
    assert len(h.requests) == 1
    h.sleep.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_download_file_cancellation_propagates_without_retry(tmp_path, download_http):
    h = download_http
    h.responses.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await download.download_file(URL, tmp_path, filename="file.pdf")
    h.sleep.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("filename, expected", [
    ("archive.zip", "archive.zip"),
    ("archive.zip.001", "archive.zip.001"),
    ("archive.zip.013", "archive.zip.013"),
    ("archive.z01", "archive.z01"),
    ("Проект.zip.001", "Проект.zip.001"),
    ("archive.bin", "archive.zip"),
])
async def test_download_file_preserves_zip_volume_names(
        monkeypatch, tmp_path, filename, expected
):
    buffer = io.BytesIO()

    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("document.txt", b"content")

    content = buffer.getvalue()

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            status_code=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(content)),
            },
            content=content,
        )
    )

    async with httpx.AsyncClient(
        transport=transport
    ) as client:

        monkeypatch.setattr(
            download,
            "get_client",
            AsyncMock(return_value=client)
        )

        monkeypatch.setattr(
            download,
            "download_semaphore",
            asyncio.Semaphore(1)
        )

        monkeypatch.setattr(
            download,
            "filestore_limiter",
            asyncio.Semaphore(1)
        )

        result = await download.download_file(
            url="https://example.com/archive",
            download_dir=tmp_path,
            filename=filename,
        )

    assert result.name == expected
    assert result.is_file()
    assert result.read_bytes() == content

    assert list(tmp_path.iterdir()) == [result]


# -------------------- download_multipart_rar --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("marked_start", [True, False])
async def test_download_multipart_rar_selects_marked_start_or_lowest_part_number(tmp_path, monkeypatch, marked_start):
    parts = [
        Entry(doc=document("a.part3.rar"), part_num=3, is_start=marked_start),
        Entry(doc=document("a.part1.rar"), part_num=1, is_start=False),
        Entry(doc=document("a.part2.rar"), part_num=2, is_start=False),
    ]
    downloaded = AsyncMock(side_effect=lambda **kw: tmp_path / kw["filename"])
    monkeypatch.setattr(download, "download_file", downloaded)
    result = await download.download_multipart_rar(parts, tmp_path, task_id="id")
    assert result.name == ("a.part3.rar" if marked_start else "a.part1.rar")
    assert downloaded.await_count == 3
    for part in parts:
        downloaded.assert_any_await(url=part.doc.url, download_dir=tmp_path, filename=part.doc.filename, task_id="id")


@pytest.mark.asyncio
async def test_download_multipart_rar_unwraps_task_group_exception(tmp_path, monkeypatch):
    original_error = httpx.ReadError("failed part")
    monkeypatch.setattr(download, "download_file", AsyncMock(side_effect=original_error))
    with pytest.raises(httpx.ReadError) as exc:
        await download.download_multipart_rar([Entry(doc=document("a.part1.rar"), part_num=1, is_start=True)], tmp_path)
    assert exc.value is original_error


# -------------------- Регрессии: ошибки, которые нельзя смешивать с успехом --------------------


def test_regression_classify_tz_recognizes_genitive_form_of_technical_specification():
    assert classify.classify_document("технического-задания.pdf", False, 2) == config.TASK_TZ_MARKERS


def test_regression_classify_tz_does_not_match_unrelated_word_otzyv():
    """Подстрока «тз» в слове «Отзыв» не означает техническое задание."""
    assert classify.classify_document("Отзыв.pdf", False, 2) == config.TASK_NONE


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    "not a dict", ["invalid"], 123, "", [], 0, False
], ids=["string", "list", "integer", "empty_string", "empty_list", "zero", "false"])
async def test_regression_compute_fields_rejects_invalid_llm_result_type(compute_deps, response):
    """Неверный тип ответа модели должен стать None (ошибка), а не результатом."""
    compute_deps.models[1].return_value = response
    assert await compute.compute_fields("text", "Протокол.pdf", True, 1) is None
    compute_deps.logger.exception.assert_called_once()
    assert "Некорректный тип ответа LLM" in compute_deps.logger.exception.call_args.args[0]


@pytest.mark.asyncio
async def test_regression_analyze_extraction_failure_does_not_discard_other_documents(tmp_path, analyze_deps):
    """Сбой извлечения одного файла не должен останавливать весь пакет."""
    d = analyze_deps
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"test")

    async def extract(path, *args, **kwargs):
        if path.name == "a.pdf":
            raise RuntimeError("OCR crashed")
        return ExtractInfo(path=path, text="valid")

    d.extract.side_effect = extract
    stats = await run_analysis(tmp_path, d)
    assert_stats(stats, ok=1, failed=1)
    assert list(d.docs) == ["b.pdf"]
    d.logger.error.assert_called_once()
    assert "a.pdf" in d.logger.error.call_args.args[0]
    assert "OCR crashed" in d.logger.error.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/json", "application/problem+json"])
async def test_regression_download_file_rejects_json_error_instead_of_expected_pdf(tmp_path, download_http,
                                                                                   content_type):
    """HTTP 200 + JSON с ошибкой не должен сохраняться как запрошенный PDF."""
    h = download_http
    h.responses.extend(httpx.Response(
        200, json={"error": "temporarily unavailable"}, headers={"Content-Type": content_type}
    ) for _ in range(5))
    with pytest.raises(download.InvalidDownloadContentError):
        await download.download_file(URL, tmp_path, filename="file.pdf")
    assert len(h.requests) == 5
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_download_file_accepts_json_when_json_document_explicitly_requested(tmp_path, download_http):
    """Корректный JSON-файл не должен считаться ошибкой из-за MIME."""
    h = download_http
    content = b'{"value": 42}'
    h.responses.append(httpx.Response(200, content=content, headers={"Content-Type": "application/json"}))
    result = await download.download_file(URL, tmp_path, filename="data.json")
    assert result.name == "data.json"
    assert result.read_bytes() == content
    assert len(h.requests) == 1
    h.sleep.assert_not_awaited()
    assert_no_partial_files(tmp_path)
