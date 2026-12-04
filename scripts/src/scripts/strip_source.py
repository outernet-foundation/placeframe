from __future__ import annotations

from io import StringIO
from pathlib import Path
from tokenize import COMMENT, DEDENT, ENDMARKER, INDENT, NL, TokenError, generate_tokens
from typing import Annotated

import typer

app = typer.Typer(add_completion=False, no_args_is_help=True)

STRUCTURAL_TOKENS = {NL, INDENT, DEDENT, ENDMARKER}


@app.command()
def strip(
    files: Annotated[list[Path], typer.Argument(help="Python source files to strip")],
    out: Annotated[Path, typer.Option("--out", help="Directory that receives one stripped copy per input")],
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for source_file in files:
        target_path = out / source_file.name
        target_path.write_text(strip_file(source_file), encoding="utf-8")
        typer.echo(str(target_path))


@app.command()
def check(
    original: Annotated[Path, typer.Argument(help="File with the original comments")],
    rewritten: Annotated[Path, typer.Argument(help="File with the rewritten comments")],
) -> None:
    original_stripped = strip_file(original)
    rewritten_stripped = strip_file(rewritten)
    if original_stripped == rewritten_stripped:
        typer.echo("stripped forms are identical")
        return

    original_lines = original_stripped.splitlines()
    rewritten_lines = rewritten_stripped.splitlines()
    first_difference = next(
        (
            (line_number, original_line, rewritten_line)
            for line_number, (original_line, rewritten_line) in enumerate(zip(original_lines, rewritten_lines), start=1)
            if original_line != rewritten_line
        ),
        None,
    )
    if first_difference is not None:
        line_number, original_line, rewritten_line = first_difference
        typer.echo(f"first difference at stripped line {line_number}:", err=True)
        typer.echo(f"  original:  {original_line}", err=True)
        typer.echo(f"  rewritten: {rewritten_line}", err=True)
    if len(original_lines) != len(rewritten_lines):
        typer.echo(
            f"line counts differ: original has {len(original_lines)}, rewritten has {len(rewritten_lines)}",
            err=True,
        )
    raise typer.Exit(1)


def strip_file(source_path: Path) -> str:
    try:
        text = source_path.read_text(encoding="utf-8-sig")
        tokens = list(generate_tokens(StringIO(text).readline))
    except (OSError, UnicodeError, SyntaxError, TokenError) as error:
        typer.echo(f"{source_path}: {error}", err=True)
        raise typer.Exit(1) from None

    comment_starts: dict[int, int] = {}
    verbatim_rows: set[int] = set()
    for token in tokens:
        if token.type == COMMENT:
            comment_starts[token.start[0]] = token.start[1]
            continue
        if token.type in STRUCTURAL_TOKENS:
            continue
        verbatim_rows.update(range(token.start[0] + 1, token.end[0]))

    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    stripped_lines: list[str] = []
    for row, line in enumerate(lines, start=1):
        if row in verbatim_rows:
            stripped_lines.append(line)
            continue
        comment_start = comment_starts.get(row)
        if comment_start is not None:
            line = line[:comment_start].rstrip()
        if line.strip() == "":
            continue
        stripped_lines.append(line)
    if not stripped_lines:
        return ""
    return "\n".join(stripped_lines) + "\n"


if __name__ == "__main__":
    app()
