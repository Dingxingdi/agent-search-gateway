import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_search_gateway.contracts.results import PaperIdentifiers, PaperRecord, SearchRecord
from agent_search_gateway.observability.request_ids import RequestIdRegistry
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url


def _paper(**overrides: object) -> PaperRecord:
    values: dict[str, object] = {
        "title": "Example Paper",
        "authors": ("A. Author",),
        "abstract": "",
        "identifiers": PaperIdentifiers(
            doi="10.1000/example",
            arxiv_id="2401.12345",
            semantic_scholar_id="ABCDEF12",
            openalex_id="W123",
            dblp_key="conf/example/Paper24",
            core_id="core-1",
        ),
        "published_date": date(2026, 1, 2),
        "updated_date": None,
        "url": normalize_url("https://doi.org/10.1000/example"),
        "pdf_url": normalize_url("https://example.test/paper.pdf"),
        "venue": "ExampleConf",
        "topics": ("Machine Learning",),
        "citation_counts": {"openalex": 12},
        "is_open_access": True,
        "oa_status": "gold",
        "license": "cc-by",
        "sources": ("openalex", "crossref"),
    }
    values.update(overrides)
    return PaperRecord(**values)  # type: ignore[arg-type]


def test_mixed_writer_publishes_one_typed_web_only_search(tmp_path: Path) -> None:
    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    target = ResultWriter(tmp_path).write_mixed_results([web], [], request_id="12ab34cd")
    assert target == tmp_path.resolve() / "search-12ab34cd.jsonl"
    assert target.read_bytes() == b'{"type":"web","url":"https://example.org/a","abstract":"A"}\n'
    assert list(tmp_path.iterdir()) == [target]


def test_result_writer_uses_exact_request_id_and_public_jsonl_schema(tmp_path: Path) -> None:
    results_dir = tmp_path / "nested" / "results"
    writer = ResultWriter(results_dir)
    records = [
        SearchRecord(normalize_url("https://EXAMPLE.com/a"), "Résumé 日本語"),
        SearchRecord(normalize_url("https://example.com/b"), "Second"),
    ]

    target = writer.write_mixed_results(records, [], request_id="a1b2c3d4")
    empty = writer.write_mixed_results([], [], request_id="11111111")

    assert target.is_absolute()
    assert empty.is_absolute()
    assert target.name == "search-a1b2c3d4.jsonl"
    assert empty.name == "search-11111111.jsonl"
    assert empty.read_text(encoding="utf-8") == ""

    expected = (
        '{"type":"web","url":"https://example.com/a","abstract":"Résumé 日本語"}\n'
        '{"type":"web","url":"https://example.com/b","abstract":"Second"}\n'
    )
    assert target.read_bytes() == expected.encode()


def test_result_writer_never_switches_request_id_on_collision(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    target = tmp_path / "search-a1b2c3d4.jsonl"
    target.write_text("original\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        writer.write_mixed_results([], [], request_id="a1b2c3d4")

    assert target.read_text(encoding="utf-8") == "original\n"
    assert list(tmp_path.glob("search-*.jsonl")) == [target]


def test_result_writer_serializes_before_creating_target(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)

    with pytest.raises(ValueError):
        writer.write_mixed_results(
            [SearchRecord(normalize_url("https://example.com"), " ")],
            [],
            request_id="a1b2c3d4",
        )

    assert not (tmp_path / "search-a1b2c3d4.jsonl").exists()


def test_result_writer_rejects_invalid_request_id_without_creating_directory(
    tmp_path: Path,
) -> None:
    results_dir = tmp_path / "missing" / "results"
    writer = ResultWriter(results_dir)

    with pytest.raises(ValueError, match="request ID"):
        writer.write_mixed_results([], [], request_id="bad")

    assert not results_dir.exists()


def test_paper_writer_uses_explicit_compact_schema_and_search_filename(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    target = writer.write_mixed_results([], [_paper()], request_id="1234abcd")

    assert target.name == "search-1234abcd.jsonl"
    assert target.read_text(encoding="utf-8") == (
        '{"type":"paper","title":"Example Paper","authors":["A. Author"],"abstract":"",'
        '"identifiers":{"doi":"10.1000/example","arxiv_id":"2401.12345",'
        '"semantic_scholar_id":"ABCDEF12","openalex_id":"W123",'
        '"dblp_key":"conf/example/Paper24","core_id":"core-1"},'
        '"published_date":"2026-01-02","updated_date":null,'
        '"url":"https://doi.org/10.1000/example",'
        '"pdf_url":"https://example.test/paper.pdf","venue":"ExampleConf",'
        '"topics":["Machine Learning"],"citation_counts":{"openalex":12},'
        '"is_open_access":true,"oa_status":"gold","license":"cc-by",'
        '"sources":["openalex","crossref"]}\n'
    )


def test_mixed_writer_adds_type_only_at_sink_and_preserves_order(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    web = SearchRecord(normalize_url("https://example.test/web"), "Web summary")
    target = writer.write_mixed_results([web], [_paper()], request_id="abcddcba")
    payloads = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]

    assert target.name == "search-abcddcba.jsonl"
    assert payloads[0] == {
        "type": "web",
        "url": "https://example.test/web",
        "abstract": "Web summary",
    }
    assert payloads[1]["type"] == "paper"
    assert payloads[1]["title"] == "Example Paper"


def test_paper_writer_validates_all_records_before_creating_target(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    invalid_records = [
        _paper(title=" "),
        _paper(url=NormalizedURL("HTTPS://EXAMPLE.test/not-normalized")),
        _paper(citation_counts={"openalex": -1}),
        _paper(sources=("openalex", "openalex")),
        _paper(published_date="2026-01-02"),
    ]
    for index, invalid in enumerate(invalid_records):
        request_id = f"0000000{index}"
        with pytest.raises(ValueError):
            writer.write_mixed_results([], [invalid], request_id=request_id)
        assert not (tmp_path / f"search-{request_id}.jsonl").exists()


def test_search_mixed_bytes_are_independent_of_request_id(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    web = [SearchRecord(normalize_url("https://example.test/web"), "Résumé")]
    papers = [_paper()]
    first = writer.write_mixed_results(web, papers, request_id="11111111")
    second = writer.write_mixed_results(web, papers, request_id="22222222")
    assert first.is_absolute()
    assert first.name == "search-11111111.jsonl"
    assert second.name == "search-22222222.jsonl"
    assert first.read_bytes() == second.read_bytes()
    assert [json.loads(row)["type"] for row in first.read_bytes().splitlines()] == [
        "web",
        "paper",
    ]
    with pytest.raises(FileExistsError):
        writer.write_mixed_results([], [], request_id="11111111")
    assert first.read_bytes() == second.read_bytes()


def test_search_serialization_and_partial_write_leave_no_file(tmp_path: Path) -> None:
    from collections.abc import Iterator

    writer = ResultWriter(tmp_path)
    with pytest.raises(ValueError):
        writer.write_mixed_results(
            [SearchRecord(normalize_url("https://example.test"), "")],
            [],
            request_id="11111111",
        )
    assert not (tmp_path / "search-11111111.jsonl").exists()

    def broken_rows() -> Iterator[str]:
        yield "one valid row"
        raise OSError("simulated write failure")

    with pytest.raises(OSError):
        writer._write_serialized("search-22222222.jsonl", broken_rows())
    assert not (tmp_path / "search-22222222.jsonl").exists()


def test_search_paper_only_preserves_full_compact_utf8_row(tmp_path: Path) -> None:
    paper = _paper(title="论文", updated_date=date(2026, 2, 3), is_open_access=None)
    target = ResultWriter(tmp_path).write_mixed_results([], [paper], request_id="1234abcd")
    assert target == tmp_path.resolve() / "search-1234abcd.jsonl"
    expected = (
        '{"type":"paper","title":"论文","authors":["A. Author"],"abstract":"",'
        '"identifiers":{"doi":"10.1000/example","arxiv_id":"2401.12345",'
        '"semantic_scholar_id":"ABCDEF12","openalex_id":"W123",'
        '"dblp_key":"conf/example/Paper24","core_id":"core-1"},'
        '"published_date":"2026-01-02","updated_date":"2026-02-03",'
        '"url":"https://doi.org/10.1000/example",'
        '"pdf_url":"https://example.test/paper.pdf","venue":"ExampleConf",'
        '"topics":["Machine Learning"],"citation_counts":{"openalex":12},'
        '"is_open_access":null,"oa_status":"gold","license":"cc-by",'
        '"sources":["openalex","crossref"]}\n'
    )
    assert target.read_bytes() == expected.encode()


def test_search_mixed_order_and_empty_success(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path)
    web = [SearchRecord(normalize_url(f"https://example.org/{x}"), x) for x in ("二", "一")]
    papers = [_paper(title="B"), _paper(title="A")]
    target = writer.write_mixed_results(web, papers, request_id="abcd0001")
    rows = [json.loads(line) for line in target.read_bytes().splitlines()]
    assert [(row["type"], row.get("title", row["abstract"])) for row in rows] == [
        ("web", "二"),
        ("web", "一"),
        ("paper", "B"),
        ("paper", "A"),
    ]
    empty = writer.write_mixed_results([], [], request_id="abcd0002")
    assert empty.name == "search-abcd0002.jsonl"
    assert empty.read_bytes() == b""


def test_search_validates_id_and_both_batches_before_creating_directory(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path / "missing")
    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    with pytest.raises(ValueError, match="request ID"):
        writer.write_mixed_results([], [], request_id="ABCD0001")
    with pytest.raises(ValueError, match="abstract"):
        writer.write_mixed_results([web, SearchRecord(web.url, " ")], [], request_id="abcd0001")
    with pytest.raises(ValueError, match="title"):
        writer.write_mixed_results([web], [_paper(), _paper(title=" ")], request_id="abcd0001")
    assert not (tmp_path / "missing").exists()


def test_search_serializes_utf8_before_creating_directory(tmp_path: Path) -> None:
    writer = ResultWriter(tmp_path / "missing")
    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    with pytest.raises(UnicodeEncodeError):
        writer.write_mixed_results([web], [_paper(title="bad\ud800")], request_id="abcd0001")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("replace", [False, True])
def test_search_resolution_failure_cleans_only_its_own_file(tmp_path: Path, replace: bool) -> None:
    target = tmp_path / "search-abcd0001.jsonl"
    replacement = tmp_path / "other"
    replacement.write_bytes(b"replacement")

    def fail_resolution() -> Path:
        if replace:
            replacement.replace(target)
        raise OSError("resolve failed")

    with (
        patch.object(Path, "resolve", side_effect=fail_resolution),
        pytest.raises(OSError, match="resolve failed"),
    ):
        ResultWriter(tmp_path).write_mixed_results([], [], request_id="abcd0001")
    if replace:
        assert target.read_bytes() == b"replacement"
    else:
        assert not target.exists()


def test_search_exclusive_create_loses_race_without_removing_winner(tmp_path: Path) -> None:
    registry = RequestIdRegistry(tmp_path, factory=lambda: "abcd0001")
    with registry.reserve(may_write_search_result=True) as request_id:
        winner = tmp_path / "search-abcd0001.jsonl"
        winner.write_bytes(b"winner\n")
        with pytest.raises(FileExistsError):
            ResultWriter(tmp_path).write_mixed_results([], [], request_id=request_id)
    assert winner.read_bytes() == b"winner\n"
    assert list(tmp_path.iterdir()) == [winner]


def test_search_does_not_publish_a_replacement_file(tmp_path: Path) -> None:
    target = tmp_path / "search-abcd0001.jsonl"
    replacement = tmp_path / "other"
    replacement.write_bytes(b"replacement")

    def replace_during_resolution() -> Path:
        return replacement.replace(target)

    with (
        patch.object(Path, "resolve", side_effect=replace_during_resolution),
        pytest.raises(OSError, match="replaced"),
    ):
        ResultWriter(tmp_path).write_mixed_results([], [], request_id="abcd0001")
    assert target.read_bytes() == b"replacement"


def test_search_short_write_removes_partial(tmp_path: Path) -> None:
    target = tmp_path / "search-abcd0001.jsonl"
    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    with (
        target.open("xb") as handle,
        patch.object(Path, "open", return_value=handle),
        patch.object(handle, "write", return_value=1),
        pytest.raises(OSError, match="incomplete"),
    ):
        ResultWriter(tmp_path).write_mixed_results([web], [], request_id="abcd0001")
    assert not target.exists()


def test_search_close_failure_removes_partial(tmp_path: Path) -> None:
    target = tmp_path / "search-abcd0001.jsonl"
    handle = target.open("xb")
    close = handle.close

    def failed_close() -> None:
        close()
        raise OSError("close failed")

    with (
        patch.object(Path, "open", return_value=handle),
        patch.object(handle, "close", failed_close),
        pytest.raises(OSError, match="close failed"),
    ):
        ResultWriter(tmp_path).write_mixed_results([], [], request_id="abcd0001")
    assert not target.exists()


def test_search_preserves_write_error_when_close_and_cleanup_fail(tmp_path: Path) -> None:
    target = tmp_path / "search-abcd0001.jsonl"
    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    with (
        target.open("xb") as handle,
        patch.object(Path, "open", return_value=handle),
        patch.object(handle, "write", side_effect=InterruptedError("write failed")),
        patch.object(handle, "close", side_effect=OSError("close failed")),
        patch.object(Path, "unlink", side_effect=PermissionError("cleanup failed")) as cleanup,
        pytest.raises(InterruptedError, match="write failed"),
    ):
        ResultWriter(tmp_path).write_mixed_results([web], [], request_id="abcd0001")
    cleanup.assert_called_once()


def test_interrupted_search_leaves_replacement_intact(tmp_path: Path) -> None:
    target = tmp_path / "search-abcd0001.jsonl"

    def replace_then_interrupt(line: bytes) -> int:
        target.unlink()
        with open(target, "xb") as replacement:
            replacement.write(b"replacement")
        raise InterruptedError("write failed")

    web = SearchRecord(normalize_url("https://example.org/a"), "A")
    with (
        target.open("xb") as handle,
        patch.object(Path, "open", return_value=handle),
        patch.object(handle, "write", replace_then_interrupt),
        pytest.raises(InterruptedError, match="write failed"),
    ):
        ResultWriter(tmp_path).write_mixed_results([web], [], request_id="abcd0001")
    assert target.read_bytes() == b"replacement"
