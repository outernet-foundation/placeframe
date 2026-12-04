from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from scripts.strip_source import app

runner = CliRunner()


def write_source(directory: Path, name: str, source: str) -> Path:
    source_path = directory / name
    source_path.write_text(source, encoding="utf-8")
    return source_path


def stripped_copy(tmp_path: Path, name: str, source: str) -> str:
    source_path = write_source(tmp_path, name, source)
    result = runner.invoke(app, ["strip", str(source_path), "--out", str(tmp_path / "stripped")])
    assert result.exit_code == 0
    return (tmp_path / "stripped" / name).read_text(encoding="utf-8")


def test_strip_removes_full_line_comments(tmp_path: Path) -> None:
    source = write_source(
        tmp_path,
        "sample.py",
        "# module comment\nVALUE = 1\n# block comment\nif VALUE:\n    # inner comment\n    print(VALUE)\n",
    )
    result = runner.invoke(app, ["strip", str(source), "--out", str(tmp_path / "stripped")])

    assert result.exit_code == 0
    stripped = (tmp_path / "stripped" / "sample.py").read_text(encoding="utf-8")
    assert stripped == "VALUE = 1\nif VALUE:\n    print(VALUE)\n"


def test_strip_removes_trailing_comments(tmp_path: Path) -> None:
    source = "VALUE = 1  # assignment\nCOUNT = 2\t# tab before the comment\n"

    assert stripped_copy(tmp_path, "sample.py", source) == "VALUE = 1\nCOUNT = 2\n"


def test_strip_keeps_hash_inside_string_literals(tmp_path: Path) -> None:
    source = (
        'HASH = "# not a comment"\n'
        'PAIR = ("# left", "# right")  # trailing after string literals\n'
        'TEMPLATE = """\n'
        "# heading\n"
        "\n"
        "body # marker\n"
        '"""\n'
    )

    assert stripped_copy(tmp_path, "sample.py", source) == (
        'HASH = "# not a comment"\nPAIR = ("# left", "# right")\nTEMPLATE = """\n# heading\n\nbody # marker\n"""\n'
    )


def test_strip_removes_blank_lines(tmp_path: Path) -> None:
    source = "\n\nVALUE = 1\n\n\nCOUNT = 2\n\n"

    assert stripped_copy(tmp_path, "sample.py", source) == "VALUE = 1\nCOUNT = 2\n"


def test_strip_removes_comment_and_blank_lines_between_multiple_files(tmp_path: Path) -> None:
    first = write_source(tmp_path, "first.py", "# first comment\nVALUE = 1\n\n")
    second = write_source(tmp_path, "second.py", "# second comment\nCOUNT = 2\n\n")
    out = tmp_path / "stripped"

    result = runner.invoke(app, ["strip", str(first), str(second), "--out", str(out)])

    assert result.exit_code == 0
    assert (out / "first.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (out / "second.py").read_text(encoding="utf-8") == "COUNT = 2\n"


def test_check_passes_when_only_comments_and_blank_lines_differ(tmp_path: Path) -> None:
    original = write_source(
        tmp_path,
        "original.py",
        "VALUE = 1\n\n# old comment\ndef double(value: int) -> int:\n    return value * 2  # inline\n",
    )
    rewritten = write_source(
        tmp_path,
        "rewritten.py",
        "VALUE = 1\n# new comment\n\n\ndef double(value: int) -> int:\n    # Double the value.\n    return value * 2\n",
    )

    result = runner.invoke(app, ["check", str(original), str(rewritten)])

    assert result.exit_code == 0
    assert "identical" in result.output


def test_check_passes_between_a_source_and_its_own_stripped_copy(tmp_path: Path) -> None:
    source = write_source(
        tmp_path,
        "sample.py",
        'VALUE = 1  # trailing\n\n# full-line\nTEMPLATE = "# inside"\n\n\n',
    )
    strip_result = runner.invoke(app, ["strip", str(source), "--out", str(tmp_path / "stripped")])
    stripped = tmp_path / "stripped" / "sample.py"

    assert strip_result.exit_code == 0
    check_result = runner.invoke(app, ["check", str(source), str(stripped)])

    assert check_result.exit_code == 0


def test_check_fails_on_a_code_change(tmp_path: Path) -> None:
    original = write_source(tmp_path, "original.py", "VALUE = 1  # comment\nCOUNT = 2\n")
    rewritten = write_source(tmp_path, "rewritten.py", "VALUE = 2  # comment\nCOUNT = 2\n")

    result = runner.invoke(app, ["check", str(original), str(rewritten)])

    assert result.exit_code == 1
    assert "first difference at stripped line 1" in result.output
    assert "original:  VALUE = 1" in result.output
    assert "rewritten: VALUE = 2" in result.output


def test_check_fails_on_an_added_line(tmp_path: Path) -> None:
    original = write_source(tmp_path, "original.py", "VALUE = 1\n")
    rewritten = write_source(tmp_path, "rewritten.py", "VALUE = 1\nCOUNT = 2\n")

    result = runner.invoke(app, ["check", str(original), str(rewritten)])

    assert result.exit_code == 1
    assert "line counts differ: original has 1, rewritten has 2" in result.output
