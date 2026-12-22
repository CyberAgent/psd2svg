import io
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from psd2svg import Diagnostic, Severity
from psd2svg.__main__ import (
    format_report,
    format_summary,
    main,
    parse_args,
    resolve_log_level,
)
from tests.conftest import get_fixture

NESTED_FIXTURE = "clipping/nested-group-with-clip.psd"


@dataclass
class _FakeDocument:
    diagnostics: list[Diagnostic]


def _level(monkeypatch: pytest.MonkeyPatch, *flags: str) -> int:
    monkeypatch.setattr(sys, "argv", ["psd2svg", "input.psd", *flags])
    args, _ = parse_args()
    return resolve_log_level(args)


@pytest.mark.parametrize(
    "flags, expected",
    [
        ((), logging.WARNING),
        (("-v",), logging.INFO),
        (("--verbose",), logging.INFO),
        (("-vv",), logging.DEBUG),
        (("-v", "-v", "-v"), logging.DEBUG),
        (("-q",), logging.ERROR),
        (("--quiet",), logging.ERROR),
        (("--loglevel", "debug"), logging.DEBUG),
        (("--loglevel", "ERROR", "-vv"), logging.ERROR),
        (("--loglevel", "bogus"), logging.WARNING),
    ],
)
def test_log_level(
    monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...], expected: int
) -> None:
    assert _level(monkeypatch, *flags) == expected


def test_verbose_and_quiet_are_mutually_exclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["psd2svg", "input.psd", "-v", "-q"])
    with pytest.raises(SystemExit):
        parse_args()


def _diagnostics() -> list[Diagnostic]:
    return [
        Diagnostic("a-note", Severity.NOTE, "n1", layer="L", layer_path=(0, 2)),
        Diagnostic("b-note", Severity.NOTE, "n2"),
        Diagnostic("c-warn", Severity.WARNING, "w", detail={"size": 3}),
    ]


def test_summary_counts_and_pluralizes() -> None:
    assert (
        format_summary("out.svg", _diagnostics())
        == "out.svg: 2 notes, 1 warning (use --report for details)"
    )
    assert format_summary("out.svg", _diagnostics()[:1]).startswith("out.svg: 1 note ")


def test_summary_empty_when_no_diagnostics() -> None:
    assert format_summary("out.svg", []) == ""


def test_report_json() -> None:
    data = json.loads(format_report(_diagnostics(), "json"))
    assert [d["code"] for d in data] == ["a-note", "b-note", "c-warn"]
    assert data[0]["layer_path"] == [0, 2]
    assert data[1]["layer"] is None
    assert data[2]["severity"] == "warning"
    assert data[2]["detail"] == {"size": 3}
    assert json.loads(format_report([], "json")) == []


def test_report_json_replaces_non_finite_with_null() -> None:
    diagnostic = Diagnostic(
        code="x",
        severity=Severity.NOTE,
        message="m",
        detail={"a": float("nan"), "b": float("inf"), "c": 1.5},
    )
    text = format_report([diagnostic], "json")
    assert "NaN" not in text and "Infinity" not in text
    assert json.loads(text)[0]["detail"] == {"a": None, "b": None, "c": 1.5}


def test_cli_report_file_requires_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--report-file", str(tmp_path / "r.txt"))
    assert exc.value.code == 2


def test_report_text() -> None:
    lines = format_report(_diagnostics(), "text").splitlines()
    assert lines[0] == "note a-note [layer 0/2 'L']: n1"
    assert lines[1] == "note b-note: n2"
    assert lines[2] == "warning c-warn: w"


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *flags: str) -> Path:
    out = tmp_path / "out.svg"
    monkeypatch.setattr(
        sys, "argv", ["psd2svg", get_fixture(NESTED_FIXTURE), str(out), *flags]
    )
    main()
    return out


def test_cli_prints_summary_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "psd2svg.__main__.convert", lambda *a, **k: _FakeDocument(_diagnostics())
    )
    _run(monkeypatch, tmp_path)
    err = capsys.readouterr().err
    assert "2 notes, 1 warning (use --report for details)" in err


def test_cli_quiet_suppresses_summary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "psd2svg.__main__.convert", lambda *a, **k: _FakeDocument(_diagnostics())
    )
    _run(monkeypatch, tmp_path, "-q")
    assert capsys.readouterr().err == ""


def test_cli_report_to_file_replaces_summary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "psd2svg.__main__.convert", lambda *a, **k: _FakeDocument(_diagnostics())
    )
    report = tmp_path / "r.json"
    _run(monkeypatch, tmp_path, "--report", "json", "--report-file", str(report))
    assert len(json.loads(report.read_text())) == 3
    assert capsys.readouterr().err == ""


def test_cli_report_to_stdout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("psd2svg.__main__.convert", lambda *a, **k: _FakeDocument([]))
    _run(monkeypatch, tmp_path, "--report", "json")
    assert json.loads(capsys.readouterr().out) == []


def test_cli_end_to_end_silent_without_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = _run(monkeypatch, tmp_path)
    assert out.exists()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("report_format", ["text", "json"])
def test_cli_report_stdout_survives_legacy_encoding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    report_format: str,
) -> None:
    buffer = io.BytesIO()
    stdout = io.TextIOWrapper(buffer, encoding="cp1252", errors="strict")
    diagnostics = [Diagnostic("c", Severity.NOTE, "m", layer="日本語", layer_path=(0,))]
    monkeypatch.setattr(
        "psd2svg.__main__.convert", lambda *a, **k: _FakeDocument(diagnostics)
    )
    monkeypatch.setattr(sys, "stdout", stdout)
    _run(monkeypatch, tmp_path, "--report", report_format)
    stdout.flush()
    assert buffer.getvalue()


def test_cli_emit_diagnostics_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_convert(*args: object, **kwargs: object) -> _FakeDocument:
        seen.update(kwargs)
        return _FakeDocument([])

    monkeypatch.setattr("psd2svg.__main__.convert", fake_convert)
    _run(monkeypatch, tmp_path, "--emit-diagnostics")
    assert seen["emit_diagnostics"] is True
    _run(monkeypatch, tmp_path)
    assert seen["emit_diagnostics"] is False


def test_report_category_filters_and_json_has_category(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = _FakeDocument(_diagnostics())
    monkeypatch.setattr("psd2svg.__main__.convert", lambda *a, **k: document)
    out = tmp_path / "r.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["psd2svg", "in.psd", "out.svg", "--report", "json", "--report-file", str(out)]
        + ["--report-category", "a", "--report-category", "c"],
    )
    main()
    data = json.loads(out.read_text())
    assert [(d["code"], d["category"]) for d in data] == [
        ("a-note", "a"),
        ("c-warn", "c"),
    ]


def test_cli_report_category_requires_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--report-category", "font")
    assert exc.value.code == 2


def test_report_category_warns_on_unknown_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "psd2svg.__main__.convert", lambda *a, **k: _FakeDocument(_diagnostics())
    )
    out = tmp_path / "r.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["psd2svg", "in.psd", "out.svg", "--report", "json", "--report-file", str(out)]
        + ["--report-category", "fonts", "--report-category", "font"],
    )
    main()
    err = capsys.readouterr().err
    assert "unknown --report-category 'fonts'" in err
    assert "'font'" not in err
    assert json.loads(out.read_text()) == []
