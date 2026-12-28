"""Тесты archives.py, zip.py, rar.py, files.py и functions.py.

Запуск из корня проекта: python -m pytest -v tests/parsers/docs/operations/extractions/test_extractors.py
Реальные ZIP/TXT и libmagic; OCR, unrar и LibreOffice изолированы.
Регрессионные проверки не отключены и выявляют нарушения ожидаемого контракта.
"""

import asyncio
import io
import stat
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import rarfile

from app.backend.parsers.docs.operations.extractors import (archives, files, functions, rar
                                                            as rar_extractor, zip as zip_extractor)
from app.backend.parsers.docs.schemas import ExtractInfo


# -------------------- functions.py --------------------


@pytest.mark.parametrize("name", ["document.pdf", "Документ.docx", "без расширения", "a" * 240])
def test_shorten_filename_preserves_names_within_byte_limit(name):
    assert functions._shorten_filename(name) == name


@pytest.mark.parametrize("name", ["a" * 300 + ".pdf", "Я" * 180 + ".docx", "📄" * 100, "я" * 200])
def test_shorten_filename_respects_utf8_limit_and_preserves_extension(name):
    result = functions._shorten_filename(name)
    assert len(result.encode("utf-8")) <= 240
    assert result == functions._shorten_filename(name)
    assert result != name
    assert Path(result).suffix == Path(name).suffix


def test_shorten_filename_keeps_different_long_names_distinct():
    prefix = "д" * 200
    assert functions._shorten_filename(prefix + "1.pdf") != functions._shorten_filename(prefix + "2.pdf")


@pytest.mark.parametrize("name", ["", ".", "../outside.txt", "a/../../outside.txt",
                                  "/absolute.txt", "C:/file.txt", "C:\\file.txt",
                                  "\\\\server\\file.txt", "a\\..\\file.txt", "a\x00b"])
def test_safe_member_target_rejects_unsafe_paths(tmp_path, name):
    with pytest.raises(ValueError):
        functions.safe_member_target(tmp_path, name)


@pytest.mark.parametrize("name", ["folder/document.txt", "folder\\document.txt", "./folder/document.txt"])
def test_safe_member_target_normalizes_valid_relative_paths(tmp_path, name):
    assert functions.safe_member_target(tmp_path, name) == tmp_path.resolve() / "folder/document.txt"


def test_safe_member_target_shortens_every_long_path_component(tmp_path):
    target = functions.safe_member_target(tmp_path, "п" * 160 + "/" + "я" * 160 + ".pdf")
    relative = target.relative_to(tmp_path.resolve())
    assert len(relative.parts) == 2
    assert all(len(part.encode()) <= 240 for part in relative.parts)
    assert target.suffix == ".pdf"


def test_safe_member_target_rejects_symlink_pointing_outside_root(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        functions.safe_member_target(root, "link/file.txt")


@pytest.mark.parametrize("data, expected", [
    (b"", False), (b"hello\r\n\tworld", False), ("Текст".encode(), False),
    (b"hello\x00world", True), (b"\x01\x02\x03\x04", True),
    (b"abc\x01", False), (b"ab\x01\x02", True),
    (b"a" * 4096 + b"\x00", False), (b"a" * 4095 + b"\x00", True),
])
def test_is_binary_bytes_distinguishes_text_binary_and_sample_boundaries(data, expected):
    assert functions.is_binary_bytes(data) is expected


def test_detect_encoding_decodes_real_utf8_text():
    text = "Победитель закупки, техническое задание и договор."
    data = text.encode("utf-8")
    assert data.decode(functions.detect_encoding(data)) == text


def test_detect_encoding_prefers_charset_normalizer_result(monkeypatch):
    detector = Mock()
    detector.best.return_value = SimpleNamespace(encoding="cp1251")
    mock = Mock(return_value=detector)
    monkeypatch.setattr(functions, "from_bytes", mock)
    assert functions.detect_encoding(b"abc") == "cp1251"
    mock.assert_called_once_with(b"abc")


@pytest.mark.parametrize("data, expected", [(b"abc", "utf-8"), ("Привет".encode("cp1251"), "cp1251")])
def test_detect_encoding_uses_fallback_when_detector_has_no_result(monkeypatch, data, expected):
    monkeypatch.setattr(functions, "from_bytes", Mock(return_value=SimpleNamespace(best=lambda: None)))
    assert functions.detect_encoding(data) == expected


def test_sniff_mime_reads_actual_file_content_not_extension(tmp_path):
    path = tmp_path / "document.pdf"
    path.write_text("A plain text document.\n", encoding="utf-8")
    assert functions.sniff_mime(path) == "text/plain"


def test_sniff_mime_returns_octet_stream_if_magic_fails(monkeypatch, tmp_path):
    mock = Mock(side_effect=OSError("cannot read"))
    monkeypatch.setattr(functions.magic, "from_file", mock)
    path = tmp_path / "missing"
    assert functions.sniff_mime(path) == "application/octet-stream"
    mock.assert_called_once_with(str(path), mime=True)


@pytest.mark.parametrize("filename, mime, expected", [
    ("fake.txt", "application/pdf", ".pdf"),
    ("fake.pdf", "text/plain", ".txt"),
    ("archive.dat", "application/zip", ".zip"),
    ("archive.dat", "application/vnd.rar", ".rar"),
    ("archive.dat", "application/x-rar-compressed", ".rar"),
    ("report.DOCX", "application/zip", ".docx"),
    ("report.xlsx", "application/zip", ".xlsx"),
    ("report.pptx", "application/zip", ".pptx"),
    ("report.odt", "application/zip", ".odt"),
    ("report.ods", "application/zip", ".ods"),
    ("fake.bin", "application/xml", ".xml"),
    ("fake.bin", "application/xhtml+xml", ".html"),
    ("fake.bin", "application/example+xml", ".xml"),
    ("page.HTML", "text/plain", ".html"),
    ("report.PDF", "application/octet-stream", ".pdf"),
    ("no_extension", "application/octet-stream", ""),
])
def test_detect_true_extension_routes_mime_and_preserves_special_suffixes(monkeypatch, tmp_path,
                                                                          filename, mime, expected):
    monkeypatch.setattr(functions, "sniff_mime", Mock(return_value=mime))
    assert functions.detect_true_extension(tmp_path / filename) == expected


@pytest.mark.parametrize("mime", ["application/x-dosexec", "application/x-executable",
                                  "application/x-sharedlib", "application/x-msdownload"])
def test_detect_true_extension_rejects_blocked_executable_mime(monkeypatch, tmp_path, mime):
    monkeypatch.setattr(functions, "sniff_mime", Mock(return_value=mime))
    with pytest.raises(ValueError, match="Исполняемый файл"):
        functions.detect_true_extension(tmp_path / "disguised.txt")


@pytest.fixture
def soffice(monkeypatch, tmp_path):
    monkeypatch.setattr(functions, "SOFFICE_BIN", "/fake/soffice")
    monkeypatch.setattr(functions, "SOFFICE_USER_PROFILE", f"file://{tmp_path}/profile")
    monkeypatch.setattr(functions, "MAX_SOFFICE_BATCH", 2)
    return tmp_path


def test_soffice_convert_batch_groups_formats_and_respects_batch_size(monkeypatch, soffice):
    paths = [soffice / n for n in ["a.doc", "b.DOC", "c.odt", "d.xls", "e.ppt"]]
    out = soffice / "converted"
    out.mkdir()

    def convert(cmd, **kwargs):
        fmt = cmd[cmd.index("--convert-to") + 1]
        output = Path(cmd[cmd.index("--outdir") + 1])
        for source in cmd[cmd.index("--outdir") + 2:]:
            (output / (Path(source).stem + "." + fmt)).write_bytes(b"converted")
        return SimpleNamespace(returncode=0)

    run = Mock(side_effect=convert)
    monkeypatch.setattr(functions.subprocess, "run", run)
    result = functions._soffice_convert_batch(paths, out)
    assert set(result) == set(paths)
    assert [result[p].name for p in paths] == ["a.docx", "b.docx", "c.docx", "d.xlsx", "e.pptx"]
    assert all(p.is_relative_to(out) and p.read_bytes() == b"converted" for p in result.values())
    assert len({p.parent for p in result.values()}) == 4
    assert run.call_count == 4
    profiles = set()
    for args, kwargs in run.call_args_list:
        cmd = args[0]
        assert cmd[0] == "/fake/soffice"
        assert "--headless" in cmd
        assert len(cmd[cmd.index("--outdir") + 2:]) <= 2
        assert kwargs["timeout"] == functions.SOFFICE_TIMEOUT
        profiles.add(cmd[1])
    assert len(profiles) == 4


def test_soffice_convert_batch_ignores_missing_and_empty_outputs(monkeypatch, soffice):
    sources = [soffice / "good.doc", soffice / "empty.doc", soffice / "missing.doc"]
    out = soffice / "out"
    out.mkdir()

    def convert(cmd, **kwargs):
        output = Path(cmd[cmd.index("--outdir") + 1])
        for filename in cmd[cmd.index("--outdir") + 2:]:
            name = Path(filename).stem
            if name == "good":
                (output / "good.docx").write_bytes(b"content")
            elif name == "empty":
                (output / "empty.docx").touch()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(functions.subprocess, "run", Mock(side_effect=convert))
    result = functions._soffice_convert_batch(sources, out)
    assert set(result) == {sources[0]}
    assert result[sources[0]].is_relative_to(out)
    assert result[sources[0]].name == "good.docx"
    assert result[sources[0]].read_bytes() == b"content"


def test_soffice_convert_batch_continues_after_timeout(monkeypatch, soffice):
    monkeypatch.setattr(functions, "MAX_SOFFICE_BATCH", 1)
    first, second = soffice / "first.doc", soffice / "second.doc"
    out = soffice / "out"
    out.mkdir()

    attempted_dirs = []

    def convert(cmd, **kwargs):
        output = Path(cmd[cmd.index("--outdir") + 1])
        attempted_dirs.append(output)
        if len(attempted_dirs) == 1:
            (output / "first.docx").write_bytes(b"partial")
            raise subprocess.TimeoutExpired("soffice", 1)
        (output / "second.docx").write_bytes(b"ok")
        return SimpleNamespace(returncode=0)

    run = Mock(side_effect=convert)
    monkeypatch.setattr(functions.subprocess, "run", run)
    result = functions._soffice_convert_batch([first, second], out)
    assert set(result) == {second}
    assert result[second].name == "second.docx"
    assert result[second].read_bytes() == b"ok"
    assert run.call_count == 2
    assert not attempted_dirs[0].exists()
    assert attempted_dirs[1].exists()


def test_soffice_convert_batch_without_binary_does_not_start_process(monkeypatch, tmp_path):
    monkeypatch.setattr(functions, "SOFFICE_BIN", None)
    run = Mock()
    monkeypatch.setattr(functions.subprocess, "run", run)
    assert functions._soffice_convert_batch([tmp_path / "a.doc"], tmp_path) == {}
    run.assert_not_called()


@pytest.mark.asyncio
async def test_convert_legacy_batch_ignores_non_legacy_files(monkeypatch, soffice):
    worker = Mock()
    monkeypatch.setattr(functions, "_soffice_convert_batch", worker)
    assert await functions.convert_legacy_batch([soffice / "a.pdf", soffice / "b.docx"]) == ({}, None)
    worker.assert_not_called()


@pytest.mark.asyncio
async def test_convert_legacy_batch_without_soffice_returns_empty_result(monkeypatch, tmp_path):
    monkeypatch.setattr(functions, "SOFFICE_BIN", None)
    assert await functions.convert_legacy_batch([tmp_path / "a.doc"]) == ({}, None)


@pytest.mark.asyncio
async def test_convert_legacy_batch_passes_only_legacy_files_and_returns_output_directory(monkeypatch, soffice):
    out = soffice / "temp"
    out.mkdir()
    monkeypatch.setattr(functions.tempfile, "mkdtemp", Mock(return_value=str(out)))
    source = soffice / "a.DOC"
    worker = Mock(return_value={source: out / "a.docx"})
    monkeypatch.setattr(functions, "_soffice_convert_batch", worker)
    assert (await functions.convert_legacy_batch([source, soffice / "b.pdf"], "task") ==
            ({source: out / "a.docx"}, out))
    worker.assert_called_once_with([source], out)
    assert out.exists()


@pytest.mark.asyncio
async def test_convert_legacy_batch_cleans_temp_directory_after_worker_error(monkeypatch, soffice):
    out = soffice / "temp"
    out.mkdir()
    (out / "partial.docx").touch()
    monkeypatch.setattr(functions.tempfile, "mkdtemp", Mock(return_value=str(out)))
    monkeypatch.setattr(functions, "_soffice_convert_batch", Mock(side_effect=OSError("failed")))
    assert await functions.convert_legacy_batch([soffice / "a.doc"]) == ({}, None)
    assert not out.exists()


# -------------------- zip.py --------------------


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return path


@pytest.mark.parametrize("name", ["plain.txt", "Документ.txt"])
def test_fix_zip_name_preserves_already_correct_names(name):
    assert zip_extractor._fix_zip_name(name) == name


def test_fix_zip_name_restores_cp866_cyrillic():
    name = "Документ.txt"
    broken = name.encode("cp866").decode("cp437")
    assert zip_extractor._fix_zip_name(broken) == name


def test_extract_zip_reads_real_nested_files_and_does_not_count_directories(tmp_path):
    path = make_zip(tmp_path / "a.zip", [("folder/", b""), ("folder/Документ.txt", b"first"),
                                         ("b.txt", b"second")])
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 2
    assert (out / "folder/Документ.txt").read_bytes() == b"first"
    assert (out / "b.txt").read_bytes() == b"second"


def test_extract_zip_returns_zero_for_empty_archive(tmp_path):
    assert zip_extractor.extract_zip(make_zip(tmp_path / "a.zip", []), tmp_path / "out") == 0


@pytest.mark.parametrize("bad_name", ["../outside.txt", "nested/../../outside.txt", "/absolute.txt", "C:/outside.txt"])
def test_extract_zip_rejects_traversal_but_extracts_valid_members(tmp_path, bad_name):
    path = make_zip(tmp_path / "a.zip", [(bad_name, b"bad"), ("ok.txt", b"ok")])
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 1
    assert list(out.rglob("*")) == [out / "ok.txt"]
    assert not (tmp_path / "outside.txt").exists()


def test_extract_zip_ignores_symlinks(tmp_path):
    link = zipfile.ZipInfo("link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    path = make_zip(tmp_path / "a.zip", [(link, b"../outside.txt"), ("ok.txt", b"ok")])
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 1
    assert not (out / "link").exists()
    assert not (out / "link").is_symlink()


def test_extract_zip_does_not_overwrite_existing_files(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_bytes(b"original")
    path = make_zip(tmp_path / "a.zip", [("a.txt", b"overwrite"), ("b.txt", b"new")])
    assert zip_extractor.extract_zip(path, out) == 1
    assert (out / "a.txt").read_bytes() == b"original"
    assert (out / "b.txt").read_bytes() == b"new"


def test_extract_zip_does_not_overwrite_first_file_on_normalized_name_conflict(tmp_path):
    path = make_zip(tmp_path / "a.zip", [("folder/a.txt", b"first"), ("folder\\a.txt", b"second")])
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 1
    assert (out / "folder/a.txt").read_bytes() == b"first"


def test_extract_zip_removes_blocked_mime_even_with_txt_extension(monkeypatch, tmp_path):
    path = make_zip(tmp_path / "a.zip", [("bad.txt", b"executable"), ("ok.txt", b"text")])
    monkeypatch.setattr(zip_extractor, "sniff_mime",
                        lambda p: "application/x-executable" if p.name == "bad.txt" else "text/plain")
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 1
    assert not (out / "bad.txt").exists()
    assert (out / "ok.txt").read_bytes() == b"text"


def test_extract_zip_removes_partial_output_on_write_error_and_continues(monkeypatch, tmp_path):
    path = make_zip(tmp_path / "a.zip", [("bad.txt", b"bad"), ("ok.txt", b"ok")])
    original = zip_extractor.shutil.copyfileobj

    def copy(src, dst, *args, **kwargs):
        if Path(dst.name).name == "bad.txt":
            dst.write(b"partial")
            raise OSError("disk error")
        return original(src, dst, *args, **kwargs)
    monkeypatch.setattr(zip_extractor.shutil, "copyfileobj", copy)
    out = tmp_path / "out"
    assert zip_extractor.extract_zip(path, out) == 1
    assert not (out / "bad.txt").exists()
    assert (out / "ok.txt").read_bytes() == b"ok"


@pytest.mark.parametrize("limit, expected_error", [
    ("MAX_ARCHIVE_MEMBERS", "Слишком много файлов"),
    ("MAX_ARCHIVE_TOTAL_BYTES", "Архив слишком большой"),
])
def test_extract_zip_rejects_over_limit_before_writing_files(monkeypatch, tmp_path, limit, expected_error):
    path = make_zip(tmp_path / "a.zip", [("a.txt", b"aa"), ("b.txt", b"bb")])
    monkeypatch.setattr(zip_extractor, limit, 1)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match=expected_error):
        zip_extractor.extract_zip(path, out)
    assert not out.exists()


def test_extract_zip_accepts_exact_member_and_size_limits(monkeypatch, tmp_path):
    path = make_zip(tmp_path / "a.zip", [("a.txt", b"abcd")])
    monkeypatch.setattr(zip_extractor, "MAX_ARCHIVE_MEMBERS", 1)
    monkeypatch.setattr(zip_extractor, "MAX_ARCHIVE_TOTAL_BYTES", 4)
    assert zip_extractor.extract_zip(path, tmp_path / "out") == 1


def test_extract_zip_raises_for_corrupt_archive(tmp_path):
    path = tmp_path / "corrupt.zip"
    path.write_bytes(b"not an archive")
    with pytest.raises(zipfile.BadZipFile):
        zip_extractor.extract_zip(path, tmp_path / "out")


# -------------------- rar.py --------------------


@pytest.fixture
def rar_reader(monkeypatch):
    reader = MagicMock()
    reader.needs_password.return_value = False
    reader.infolist.return_value = []
    reader.open.side_effect = lambda member: io.BytesIO(b"x" * member.file_size)
    opener = MagicMock()
    opener.return_value.__enter__.return_value = reader
    monkeypatch.setattr(rar_extractor.rarfile, "RarFile", opener)
    return reader


def rar_member(name, size=1, directory=False, symlink=False):
    return SimpleNamespace(filename=name, file_size=size, is_dir=lambda: directory,
                           is_symlink=lambda: symlink, is_file=lambda: not directory and not symlink,
                           isdir=lambda: directory, file_redir=None)


def test_extract_rar_counts_successful_members_and_continues_after_member_errors(rar_reader, tmp_path):
    members = [rar_member(name) for name in ["ok.txt", "locked.txt", "broken.txt", "last.txt"]]
    rar_reader.infolist.return_value = members
    rar_reader.open.side_effect = [io.BytesIO(b"a"), rarfile.PasswordRequired(
        "locked"), OSError("bad"), io.BytesIO(b"b")]
    out = tmp_path / "out"
    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 2
    assert rar_reader.open.call_count == 4
    assert (out / "ok.txt").read_bytes() == b"a"
    assert (out / "last.txt").read_bytes() == b"b"
    assert not (out / "locked.txt").exists()
    assert not (out / "broken.txt").exists()


def test_extract_rar_rejects_password_protected_archive(rar_reader, tmp_path):
    rar_reader.needs_password.return_value = True
    with pytest.raises(RuntimeError, match="защищён паролем"):
        rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out")
    rar_reader.open.assert_not_called()


def test_extract_rar_rejects_member_count_over_limit(rar_reader, monkeypatch, tmp_path):
    rar_reader.infolist.return_value = [rar_member("a"), rar_member("b")]
    monkeypatch.setattr(rar_extractor, "MAX_ARCHIVE_MEMBERS", 1)
    with pytest.raises(ValueError, match="Слишком много файлов"):
        rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out")
    rar_reader.open.assert_not_called()


@pytest.mark.parametrize("error, message", [
    (rarfile.BadRarFile("bad"), "повреждён"),
    (rarfile.NeedFirstVolume("missing", 2), "первый том"),
    (rarfile.PasswordRequired("locked"), "защищён паролем"),
    (rarfile.RarCannotExec("missing"), "unrar"),
    (OSError("io error"), "Не удалось распаковать RAR"),
])
def test_extract_rar_translates_archive_level_errors(monkeypatch, tmp_path, error, message):
    monkeypatch.setattr(rar_extractor.rarfile, "RarFile", Mock(side_effect=error))
    with pytest.raises(RuntimeError, match=message):
        rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out")


# -------------------- archives.py --------------------


@pytest.mark.asyncio
async def test_extract_archive_detects_real_zip_with_wrong_extension(tmp_path):
    path = make_zip(tmp_path / "archive.dat", [("a.txt", b"content")])
    out = tmp_path / "out"
    assert await archives.extract_archive(path, out, "task") is None
    assert (out / "a.txt").read_bytes() == b"content"


@pytest.mark.asyncio
@pytest.mark.parametrize("ext, validator", [(".zip", "is_zipfile"), (".rar", "is_rarfile")])
async def test_extract_archive_rejects_invalid_archive_signature(monkeypatch, tmp_path, ext, validator):
    monkeypatch.setattr(archives, "detect_true_extension", Mock(return_value=ext))
    module = archives.zipfile if ext == ".zip" else archives.rarfile
    monkeypatch.setattr(module, validator, Mock(return_value=False))
    with pytest.raises(ValueError, match="не " + ext[1:].upper()):
        await archives.extract_archive(tmp_path / ("a" + ext), tmp_path / "out")


@pytest.mark.asyncio
async def test_extract_archive_routes_rar_to_correct_worker(monkeypatch, tmp_path):
    monkeypatch.setattr(archives, "detect_true_extension", Mock(return_value=".rar"))
    monkeypatch.setattr(archives.rarfile, "is_rarfile", Mock(return_value=True))
    worker = Mock(return_value=3)
    zip_worker = Mock()
    monkeypatch.setattr(archives, "extract_rar", worker)
    monkeypatch.setattr(archives, "extract_zip", zip_worker)
    path, out = tmp_path / "a.rar", tmp_path / "out"
    await archives.extract_archive(path, out)
    worker.assert_called_once_with(path, out)
    zip_worker.assert_not_called()


# -------------------- files.py --------------------


@pytest.fixture(autouse=True)
def fresh_extract_semaphore(monkeypatch):
    monkeypatch.setattr(files, "extract_semaphore", asyncio.Semaphore(2))


@pytest.mark.parametrize("content", ["  Текст закупки\n", "   Plain English text. \n", ""])
def test_read_text_file_decodes_and_strips_real_text(tmp_path, content):
    path = tmp_path / "a.txt"
    path.write_text(content, encoding="utf-8")
    assert files._read_text_file(path) == content.strip()


def test_read_text_file_rejects_binary_content(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes(b"\x00\x01\x02")
    with pytest.raises(ValueError, match="бинарный"):
        files._read_text_file(path)


def test_read_text_file_rejects_oversized_file(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "MAX_TEXT_FILE_BYTES", 3)
    path = tmp_path / "a.txt"
    path.write_bytes(b"abcd")
    with pytest.raises(ValueError, match="TXT слишком большой"):
        files._read_text_file(path)


def test_read_text_file_accepts_exact_byte_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "MAX_TEXT_FILE_BYTES", 3)
    path = tmp_path / "a.txt"
    path.write_bytes(b"abc")
    assert files._read_text_file(path) == "abc"


def test_read_text_file_raises_for_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        files._read_text_file(tmp_path / "missing.txt")


@pytest.mark.asyncio
async def test_ocr_pdf_page_renders_requested_page_and_strips_ocr_text(monkeypatch, tmp_path):
    path = tmp_path / "a.pdf"
    render = Mock(return_value=b"png")
    extract = AsyncMock(return_value=SimpleNamespace(content="  OCR text\n"))
    monkeypatch.setattr(files, "render_pdf_page", render)
    monkeypatch.setattr(files, "extract_bytes", extract)
    assert await files._ocr_pdf_page(path, 2, "task") == "OCR text"
    render.assert_called_once_with(str(path), 2, dpi=files.PDF_TITLE_PAGE_RENDER_DPI)
    extract.assert_awaited_once_with(b"png", "image/png", config=files.OCR_CONFIG)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["render", "extract"])
async def test_ocr_pdf_page_returns_empty_string_after_external_error(monkeypatch, tmp_path, stage):
    render = Mock(return_value=b"png")
    extract = AsyncMock(return_value=SimpleNamespace(content="text"))
    (render if stage == "render" else extract).side_effect = RuntimeError("OCR failure")
    monkeypatch.setattr(files, "render_pdf_page", render)
    monkeypatch.setattr(files, "extract_bytes", extract)
    assert await files._ocr_pdf_page(tmp_path / "a.pdf") == ""
    if stage == "render":
        extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_ocr_pdf_page_returns_empty_string_for_missing_content(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "render_pdf_page", Mock(return_value=b"png"))
    monkeypatch.setattr(files, "extract_bytes", AsyncMock(return_value=SimpleNamespace(content=None)))
    assert await files._ocr_pdf_page(tmp_path / "a.pdf") == ""


@pytest.mark.asyncio
async def test_extract_pdf_title_text_uses_only_first_page_at_threshold(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "PDF_TITLE_PAGE_MIN_TEXT_CHARS", 5)
    extract = AsyncMock(return_value=SimpleNamespace(
        pages=[{"content": " first "}, {"content": "second"}], content="all"))
    ocr = AsyncMock()
    monkeypatch.setattr(files, "extract_file", extract)
    monkeypatch.setattr(files, "_ocr_pdf_page", ocr)
    path = tmp_path / "a.pdf"
    assert await files._extract_pdf_title_text(path) == "first"
    extract.assert_awaited_once_with(path, config=files.PDF_PAGES_CONFIG)
    ocr.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled, ocr_content, expected", [(True, "recognized", "recognized"), (True, "", "short"),
                                                            (False, "unused", "short")])
async def test_extract_pdf_title_text_uses_ocr_only_when_enabled_and_falls_back_to_text_layer(monkeypatch, tmp_path,
                                                                                              enabled, ocr_content,
                                                                                              expected):
    monkeypatch.setattr(files, "PDF_TITLE_PAGE_MIN_TEXT_CHARS", 10)
    monkeypatch.setattr(files, "PDF_TITLE_PAGE_IMAGE_TEXT_ENABLED", enabled)
    monkeypatch.setattr(files, "extract_file", AsyncMock(
        return_value=SimpleNamespace(pages=[{"content": " short "}], content="all")))
    ocr = AsyncMock(return_value=ocr_content)
    monkeypatch.setattr(files, "_ocr_pdf_page", ocr)
    path = tmp_path / "a.pdf"
    assert await files._extract_pdf_title_text(path, "task") == expected
    if enabled:
        ocr.assert_awaited_once_with(path, 0, "task")
    else:
        ocr.assert_not_awaited()


@pytest.mark.asyncio
async def test_extract_pdf_title_text_uses_document_content_when_pages_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "PDF_TITLE_PAGE_IMAGE_TEXT_ENABLED", False)
    monkeypatch.setattr(files, "extract_file", AsyncMock(return_value=SimpleNamespace(content=" fallback ")))
    assert await files._extract_pdf_title_text(tmp_path / "a.pdf") == "fallback"


@pytest.mark.asyncio
async def test_extract_pdf_full_text_preserves_order_skips_empty_pages_and_respects_page_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "MAX_PDF_PAGES", 3)
    extract = AsyncMock(return_value=SimpleNamespace(pages=[{"content": " first "}, {"content": None}, {
                        "content": "third"}, {"content": "excluded"}], content="all"))
    monkeypatch.setattr(files, "extract_file", extract)
    path = tmp_path / "a.pdf"
    assert await files._extract_pdf_full_text(path) == "first\nthird"
    extract.assert_awaited_once_with(path, config=files.PDF_PAGES_CONFIG)


@pytest.mark.asyncio
@pytest.mark.parametrize("pages, content, expected", [
    ([{"content": "abc"}, {"content": "defgh"}], "unused", "abc\nd"),
    ([], " abcdefgh ", "abcde"),
    ([], None, ""),
])
async def test_extract_pdf_full_text_applies_character_limit_with_and_without_pages(monkeypatch, tmp_path, pages,
                                                                                    content, expected):
    monkeypatch.setattr(files, "MAX_TEXT_CHARS", 5)
    monkeypatch.setattr(files, "extract_file", AsyncMock(return_value=SimpleNamespace(pages=pages,
                                                                                      content=content)))
    assert await files._extract_pdf_full_text(tmp_path / "a.pdf") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("full_text", [False, True])
async def test_extract_text_routes_pdf_to_title_or_full_text(monkeypatch, tmp_path, full_text):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".pdf"))
    title = AsyncMock(return_value="title")
    full = AsyncMock(return_value="full")
    monkeypatch.setattr(files, "_extract_pdf_title_text", title)
    monkeypatch.setattr(files, "_extract_pdf_full_text", full)
    path = tmp_path / "incorrect.txt"
    assert await files._extract_text(path, "task", full_text=full_text) == ("full" if full_text else "title")
    (full if full_text else title).assert_awaited_once_with(path, "task")
    (title if full_text else full).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", [".xml", ".html", ".exe", ".xlsx", ".unknown", ""])
async def test_extract_text_raises_skip_document_for_unsupported_format(monkeypatch, tmp_path, ext):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=ext))
    extract = AsyncMock()
    monkeypatch.setattr(files, "extract_file", extract)
    with pytest.raises(files.SkipDocument, match="неподдерживаемый формат"):
        await files._extract_text(tmp_path / "a.txt")
    extract.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", [".docx", ".rtf"])
async def test_extract_text_passes_detected_mime_to_kreuzberg(monkeypatch, tmp_path, ext):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=ext))
    extract = AsyncMock(return_value=SimpleNamespace(content="  extracted  "))
    monkeypatch.setattr(files, "extract_file", extract)
    path = tmp_path / "a.bin"
    assert await files._extract_text(path) == "extracted"
    extract.assert_awaited_once_with(path, mime_type=files.EXT_TO_MIME[ext])


@pytest.mark.asyncio
async def test_extract_text_uses_preconverted_legacy_file_without_reconversion(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".doc"))
    convert = AsyncMock()
    extract = AsyncMock(return_value=SimpleNamespace(content="converted"))
    monkeypatch.setattr(files, "convert_legacy_batch", convert)
    monkeypatch.setattr(files, "extract_file", extract)
    source, converted = tmp_path / "a.doc", tmp_path / "a.docx"
    converted.write_bytes(b"caller-owned")
    assert await files._extract_text(source, converted_legacy=converted) == "converted"
    extract.assert_awaited_once_with(converted)
    convert.assert_not_awaited()
    assert converted.read_bytes() == b"caller-owned"


@pytest.mark.asyncio
async def test_extract_text_uses_direct_legacy_read_when_soffice_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".doc"))
    monkeypatch.setattr(files, "SOFFICE_BIN", None)
    convert = AsyncMock()
    extract = AsyncMock(return_value=SimpleNamespace(content=" direct "))
    monkeypatch.setattr(files, "convert_legacy_batch", convert)
    monkeypatch.setattr(files, "extract_file", extract)
    path = tmp_path / "a.doc"
    assert await files._extract_text(path) == "direct"
    extract.assert_awaited_once_with(path, mime_type=files.EXT_TO_MIME[".doc"])
    convert.assert_not_awaited()


@pytest.mark.asyncio
async def test_extract_text_falls_back_and_cleans_failed_conversion_directory(monkeypatch, tmp_path):
    source, out = tmp_path / "a.doc", tmp_path / "converted"
    out.mkdir()
    (out / "partial").touch()
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".doc"))
    monkeypatch.setattr(files, "SOFFICE_BIN", "/fake/soffice")
    convert = AsyncMock(return_value=({}, out))
    extract = AsyncMock(return_value=SimpleNamespace(content="direct"))
    monkeypatch.setattr(files, "convert_legacy_batch", convert)
    monkeypatch.setattr(files, "extract_file", extract)
    assert await files._extract_text(source, "task") == "direct"
    convert.assert_awaited_once_with([source], "task")
    extract.assert_awaited_once_with(source, mime_type=files.EXT_TO_MIME[".doc"])
    assert not out.exists()


@pytest.mark.asyncio
async def test_extract_one_returns_success_for_real_txt_with_wrong_extension(tmp_path):
    path = tmp_path / "document.pdf"
    path.write_text("  Plain text procurement document.\n", encoding="utf-8")
    result = await files.extract_one(path, "task")
    assert isinstance(result, ExtractInfo)
    assert result.path == path
    assert result.text == "Plain text procurement document."
    assert result.error is None
    assert result.skipped is False


@pytest.mark.asyncio
async def test_extract_one_returns_skipped_for_real_xml(tmp_path):
    path = tmp_path / "a.xml"
    path.write_text('<?xml version="1.0"?><root>text</root>', encoding="utf-8")
    result = await files.extract_one(path, "task")
    assert result.path == path
    assert result.skipped is True
    assert result.text is None
    assert result.error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", " \n\t "])
async def test_extract_one_returns_error_not_skip_for_empty_text(tmp_path, content):
    path = tmp_path / "a.txt"
    path.write_text(content, encoding="utf-8")
    result = await files.extract_one(path, None)
    assert result.path == path
    assert result.text is None
    assert result.error == "Текст не извлечен"
    assert result.skipped is False


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("invalid format"), OSError("read failure"),
                                   RuntimeError("extractor failure")])
async def test_extract_one_returns_error_not_skip_after_extraction_exception(monkeypatch, tmp_path, error):
    extract = AsyncMock(side_effect=error)
    monkeypatch.setattr(files, "_extract_text", extract)
    path = tmp_path / "a.pdf"
    result = await files.extract_one(path, "task", full_text=True)
    assert result.path == path
    assert result.text is None
    assert result.error == str(error)
    assert result.skipped is False
    extract.assert_awaited_once_with(path, task_id="task", full_text=True, converted_legacy=None)


@pytest.mark.asyncio
async def test_extract_one_propagates_task_cancellation(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "_extract_text", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await files.extract_one(tmp_path / "a.txt", "task")


# -------------------- Регрессионные проверки --------------------


@pytest.mark.asyncio
async def test_extract_archive_rejects_non_archive_without_calling_rar_worker(monkeypatch, tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("not archive", encoding="utf-8")
    rar_worker = Mock(return_value=0)
    monkeypatch.setattr(archives, "extract_rar", rar_worker)
    with pytest.raises(ValueError):
        await archives.extract_archive(path, tmp_path / "out")
    rar_worker.assert_not_called()


def test_extract_rar_rejects_total_uncompressed_size_over_limit(rar_reader, monkeypatch, tmp_path):
    rar_reader.infolist.return_value = [rar_member("a.txt", 5), rar_member("b.txt", 6)]
    monkeypatch.setattr(rar_extractor, "MAX_ARCHIVE_TOTAL_BYTES", 10)
    with pytest.raises(ValueError, match="слишком большой"):
        rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out")
    rar_reader.open.assert_not_called()


def test_extract_rar_does_not_pass_unsafe_members_to_extractor(rar_reader, tmp_path):
    bad = rar_member("../outside.txt")
    rar_reader.infolist.return_value = [bad]
    assert rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out") == 0
    rar_reader.open.assert_not_called()


def test_extract_rar_does_not_extract_symbolic_links(rar_reader, tmp_path):
    rar_reader.infolist.return_value = [rar_member("link", symlink=True)]
    assert rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out") == 0
    rar_reader.open.assert_not_called()


def test_extract_rar_does_not_count_directories_as_files(rar_reader, tmp_path):
    rar_reader.infolist.return_value = [rar_member("folder/", directory=True)]
    assert rar_extractor.extract_rar(tmp_path / "a.rar", tmp_path / "out") == 0
    assert (tmp_path / "out/folder").is_dir()
    rar_reader.open.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("read_error", [False, True])
async def test_extract_text_cleans_own_successful_legacy_conversion_even_if_read_fails(monkeypatch, tmp_path,
                                                                                       read_error):
    source = tmp_path / "a.doc"
    out = tmp_path / "converted"
    out.mkdir()
    converted = out / "a.docx"
    converted.write_bytes(b"converted")
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".doc"))
    monkeypatch.setattr(files, "SOFFICE_BIN", "/fake/soffice")
    monkeypatch.setattr(files, "convert_legacy_batch", AsyncMock(return_value=({source: converted}, out)))
    extract = AsyncMock(return_value=SimpleNamespace(content="text"))
    if read_error:
        extract.side_effect = RuntimeError("read failed")
    monkeypatch.setattr(files, "extract_file", extract)
    if read_error:
        with pytest.raises(RuntimeError, match="read failed"):
            await files._extract_text(source)
    else:
        assert await files._extract_text(source) == "text"
    assert not out.exists()


@pytest.mark.asyncio
async def test_extract_text_falls_back_to_direct_read_when_converter_returns_no_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "detect_true_extension", Mock(return_value=".doc"))
    monkeypatch.setattr(files, "SOFFICE_BIN", "/fake/soffice")
    monkeypatch.setattr(files, "convert_legacy_batch", AsyncMock(return_value=({}, None)))
    extract = AsyncMock(return_value=SimpleNamespace(content="direct"))
    monkeypatch.setattr(files, "extract_file", extract)
    path = tmp_path / "a.doc"
    assert await files._extract_text(path) == "direct"
    extract.assert_awaited_once_with(path, mime_type=files.EXT_TO_MIME[".doc"])


def test_soffice_convert_batch_does_not_map_different_same_name_sources_to_one_output(monkeypatch, soffice):
    first, second = soffice / "a" / "report.doc", soffice / "b" / "report.doc"
    for source, content in [(first, b"first document"), (second, b"second document")]:
        source.parent.mkdir()
        source.write_bytes(content)
    out = soffice / "out"
    out.mkdir()

    def convert(cmd, **kwargs):
        output = Path(cmd[cmd.index("--outdir") + 1])
        fmt = cmd[cmd.index("--convert-to") + 1]
        for name in cmd[cmd.index("--outdir") + 2:]:
            p = Path(name)
            (output / (p.stem + "." + fmt)).write_bytes(p.read_bytes())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(functions.subprocess, "run", Mock(side_effect=convert))
    result = functions._soffice_convert_batch([first, second], out)
    assert set(result) == {first, second}
    assert result[first].parent != result[second].parent
    assert len(set(result.values())) == 2
    for source, converted in result.items():
        assert converted.read_bytes() == source.read_bytes()


# -------------------- Дополнительные интеграционные проверки --------------------


@pytest.mark.asyncio
async def test_extract_one_reads_real_cyrillic_txt(tmp_path):
    path = tmp_path / "purchase.txt"
    path.write_text("  Текст закупки  ", encoding="utf-8")
    result = await files.extract_one(path, "task")
    assert result.path == path
    assert result.text == "Текст закупки"
    assert result.error is None
    assert result.skipped is False


def make_pdf(path):
    """Минимальный двухстраничный PDF без дополнительных зависимостей."""
    streams = [
        b"BT /F1 14 Tf 50 700 Td (First page procurement title) Tj ET",
        b"BT /F1 14 Tf 50 700 Td (Second page additional details) Tj ET",
    ]
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> "
        b"/Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> "
        b"/Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *[b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream" for stream in streams],
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n" % i + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
    for offset in offsets[1:]:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets), xref))
    path.write_bytes(data)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("full_text", [False, True])
async def test_extract_one_reads_real_pdf_text_layer_and_distinguishes_title_from_full_text(monkeypatch, tmp_path,
                                                                                            full_text):
    monkeypatch.setattr(files, "PDF_TITLE_PAGE_IMAGE_TEXT_ENABLED", False)
    path = make_pdf(tmp_path / "purchase.pdf")
    result = await files.extract_one(path, "task", full_text=full_text)
    assert result.error is None
    assert result.skipped is False
    assert "First page procurement title" in result.text
    assert ("Second page additional details" in result.text) is full_text


# -------------------- Дополнительные сценарии после рефакторинга --------------------


def test_extract_rar_accepts_exact_total_size_and_member_limits(monkeypatch, rar_reader, tmp_path):
    monkeypatch.setattr(rar_extractor, "MAX_ARCHIVE_MEMBERS", 2)
    monkeypatch.setattr(rar_extractor, "MAX_ARCHIVE_TOTAL_BYTES", 5)
    rar_reader.infolist.return_value = [rar_member("a.txt", 2), rar_member("b.txt", 3)]
    out = tmp_path / "out"

    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 2
    assert (out / "a.txt").read_bytes() == b"xx"
    assert (out / "b.txt").read_bytes() == b"xxx"


def test_extract_rar_skips_redirected_entries_and_extracts_regular_file(rar_reader, tmp_path):
    redirect = rar_member("redirect.txt")
    redirect.file_redir = (4, 0, "source.txt")
    ordinary = rar_member("ordinary.txt", 3)
    rar_reader.infolist.return_value = [redirect, ordinary]
    out = tmp_path / "out"

    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 1
    assert not (out / "redirect.txt").exists()
    assert (out / "ordinary.txt").read_bytes() == b"xxx"
    rar_reader.open.assert_called_once_with(ordinary)


def test_extract_rar_preserves_existing_files_on_name_conflict(rar_reader, tmp_path):
    existing = rar_member("folder/a.txt")
    ordinary = rar_member("folder/b.txt")
    rar_reader.infolist.return_value = [existing, ordinary]
    out = tmp_path / "out"
    (out / "folder").mkdir(parents=True)
    (out / "folder/a.txt").write_bytes(b"original")

    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 1
    assert (out / "folder/a.txt").read_bytes() == b"original"
    assert (out / "folder/b.txt").read_bytes() == b"x"
    rar_reader.open.assert_called_once_with(ordinary)


def test_extract_rar_removes_blocked_mime_and_continues(monkeypatch, rar_reader, tmp_path):
    rar_reader.infolist.return_value = [rar_member("bad.txt"), rar_member("good.txt")]
    monkeypatch.setattr(
        rar_extractor, "sniff_mime",
        lambda p: "application/x-executable" if p.name == "bad.txt" else "text/plain",
    )
    out = tmp_path / "out"

    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 1
    assert not (out / "bad.txt").exists()
    assert (out / "good.txt").read_bytes() == b"x"


def test_extract_rar_removes_partial_output_on_write_error_and_continues(monkeypatch, rar_reader, tmp_path):
    rar_reader.infolist.return_value = [rar_member("broken.txt"), rar_member("good.txt", 3)]
    original = rar_extractor.shutil.copyfileobj

    def copy(src, dst, *args, **kwargs):
        if Path(dst.name).name == "broken.txt":
            dst.write(b"partial")
            raise OSError("disk write failed")
        return original(src, dst, *args, **kwargs)

    monkeypatch.setattr(rar_extractor.shutil, "copyfileobj", copy)
    out = tmp_path / "out"

    assert rar_extractor.extract_rar(tmp_path / "a.rar", out) == 1
    assert not (out / "broken.txt").exists()
    assert (out / "good.txt").read_bytes() == b"xxx"


@pytest.mark.parametrize("error, message", [
    (rarfile.NeedFirstVolume("missing", 2), "первый том"),
    (rarfile.RarCannotExec("missing"), "unrar"),
])
def test_extract_rar_propagates_fatal_errors_from_member_open(rar_reader, tmp_path, error, message):
    rar_reader.infolist.return_value = [rar_member("a.txt"), rar_member("b.txt")]
    rar_reader.open.side_effect = error
    out = tmp_path / "out"

    with pytest.raises(RuntimeError, match=message):
        rar_extractor.extract_rar(tmp_path / "a.rar", out)
    assert rar_reader.open.call_count == 1
    assert not (out / "a.txt").exists()
    assert not (out / "b.txt").exists()


@pytest.mark.parametrize("second_name", ["REPORT.DOC", "report.doc", "re\u0301port.doc"])
def test_soffice_convert_batch_isolates_case_and_unicode_name_conflicts(monkeypatch, soffice, second_name):
    first_name = "réport.doc" if second_name == "re\u0301port.doc" else "report.doc"
    first, second = soffice / "a" / first_name, soffice / "b" / second_name
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    out = soffice / "out"

    def convert(cmd, **kwargs):
        output = Path(cmd[cmd.index("--outdir") + 1])
        for filename in cmd[cmd.index("--outdir") + 2:]:
            source = Path(filename)
            (output / (source.stem + ".docx")).write_bytes(source.read_bytes())
        return SimpleNamespace(returncode=0)

    run = Mock(side_effect=convert)
    monkeypatch.setattr(functions.subprocess, "run", run)
    result = functions._soffice_convert_batch([first, second], out)

    assert set(result) == {first, second}
    assert result[first].parent != result[second].parent
    assert result[first].read_bytes() == b"first"
    assert result[second].read_bytes() == b"second"
    assert run.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", [".pdf", ".txt", ".docx", ""])
async def test_extract_archive_rejects_non_archive_without_calling_either_worker(monkeypatch, tmp_path, ext):
    monkeypatch.setattr(archives, "detect_true_extension", Mock(return_value=ext))
    zip_worker = Mock()
    rar_worker = Mock()
    monkeypatch.setattr(archives, "extract_zip", zip_worker)
    monkeypatch.setattr(archives, "extract_rar", rar_worker)

    with pytest.raises(ValueError, match="Неподдерживаемый формат архива"):
        await archives.extract_archive(tmp_path / ("document" + ext), tmp_path / "out")

    zip_worker.assert_not_called()
    rar_worker.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [
    "archive.zip",
    "archive.zip.zip",
    "archive.zip.zip.zip",
    "Проект.zip.zip",
    "10240530501.zip.zip",
])
async def test_extract_archive_handles_repeated_zip_extensions(
        tmp_path, filename
):
    path = make_zip(
        tmp_path / filename,
        [("document.txt", b"content")]
    )
    out = tmp_path / "out"

    assert functions.detect_true_extension(path) == ".zip"
    assert zipfile.is_zipfile(path) is True

    await archives.extract_archive(path, out)

    assert (out / "document.txt").read_bytes() == b"content"


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [
    "archive.zip",
    "archive.zip.zip",
])
async def test_extract_archive_rejects_truncated_zip(
        tmp_path, filename
):
    path = make_zip(
        tmp_path / filename,
        [("document.txt", b"content")]
    )

    # Удаляем окончание ZIP-архива.
    path.write_bytes(path.read_bytes()[:-22])

    out = tmp_path / "out"

    assert zipfile.is_zipfile(path) is False

    with pytest.raises(ValueError):
        await archives.extract_archive(path, out)

    assert not out.exists()


@pytest.mark.asyncio
async def test_extract_archive_rejects_binary_file_with_double_zip_extension(
        monkeypatch, tmp_path
):
    path = tmp_path / "archive.zip.zip"
    path.write_bytes(b"\x00\x01\x02\x03")

    monkeypatch.setattr(
        functions,
        "sniff_mime",
        Mock(return_value="application/octet-stream")
    )

    worker = Mock()
    monkeypatch.setattr(archives, "extract_zip", worker)

    assert functions.detect_true_extension(path) == ".zip"
    assert zipfile.is_zipfile(path) is False

    with pytest.raises(ValueError, match="Это не ZIP-архив"):
        await archives.extract_archive(path, tmp_path / "out")

    worker.assert_not_called()
