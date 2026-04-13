"""Command-line linter front-end.

Usage:

    sclang-lint <file.sc> [<file2.sc> ...]
    sclang-lint <directory>
    sclang-lint -                 # read from stdin

Output is one diagnostic per line in `file:line:col: severity[code]: message`
format, suitable for use with vim's `errorformat` or any tool that consumes
gcc-style messages.
"""

from __future__ import annotations

import argparse
import os
import sys

from .parser import parse
from .rules import lint
from .symbols import ClassLibrary, default_path


def _find_sc_files(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if p == "-":
            out.append("-")
            continue
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for f in files:
                    if f.endswith(".sc") or f.endswith(".scd"):
                        out.append(os.path.join(root, f))
        else:
            out.append(p)
    return out


def _format(path: str, diag) -> str:
    return (
        f"{path}:{diag.line + 1}:{diag.col + 1}: "
        f"{diag.severity}[{diag.code}]: {diag.message}"
    )


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8", errors="replace") as fp:
        return fp.read()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sclang-lint", description=__doc__)
    ap.add_argument("paths", nargs="+", help="files or directories to lint")
    ap.add_argument(
        "--library",
        help=f"path to dumped class library JSON (default: {default_path()})",
    )
    ap.add_argument(
        "--no-library",
        action="store_true",
        help="don't load the class library; disables medium-difficulty rules",
    )
    ap.add_argument(
        "--max-errors",
        type=int,
        default=0,
        help="stop after N errors per file (0 = no limit)",
    )
    ap.add_argument(
        "--show-warnings",
        action="store_true",
        default=True,
        help="show warning-level diagnostics (default on)",
    )
    ap.add_argument(
        "--errors-only",
        action="store_true",
        help="suppress warnings, only show errors",
    )
    args = ap.parse_args(argv)

    library = ClassLibrary() if args.no_library else ClassLibrary.load(args.library)

    files = _find_sc_files(args.paths)
    n_errors = 0
    n_warnings = 0
    for path in files:
        try:
            src = _read(path)
        except OSError as e:
            print(f"{path}: cannot read: {e}", file=sys.stderr)
            continue
        prog, diags = parse(src, path)
        lint(prog, diags, library=library)
        # Sort diagnostics by position for stable output
        diags.sort(key=lambda d: (d.line, d.col, d.code))
        shown = 0
        for d in diags:
            if args.errors_only and d.severity != "error":
                continue
            print(_format(path, d))
            if d.severity == "error":
                n_errors += 1
            else:
                n_warnings += 1
            shown += 1
            if args.max_errors and shown >= args.max_errors:
                break

    if n_errors:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
