"""Language Server Protocol front-end built on pygls.

Exposes the linter as an LSP server so any LSP-capable editor (nvim,
VS Code, Helix, Emacs, Zed, ...) can show its diagnostics inline. Re-runs the
linter on document open and on every change.
"""

from __future__ import annotations

from lsprotocol import types as lsp
from pygls.lsp.server import LanguageServer

from .parser import parse
from .rules import lint
from .symbols import ClassLibrary


SERVER_NAME = "sclang-lint"
SERVER_VERSION = "0.1.0"


class SclangLintServer(LanguageServer):
    def __init__(self) -> None:
        super().__init__(name=SERVER_NAME, version=SERVER_VERSION)
        self.library = ClassLibrary.load()


server = SclangLintServer()


def _to_lsp(diag) -> lsp.Diagnostic:
    severity = {
        "error": lsp.DiagnosticSeverity.Error,
        "warning": lsp.DiagnosticSeverity.Warning,
        "info": lsp.DiagnosticSeverity.Information,
    }.get(diag.severity, lsp.DiagnosticSeverity.Warning)
    return lsp.Diagnostic(
        range=lsp.Range(
            start=lsp.Position(line=diag.line, character=diag.col),
            end=lsp.Position(line=diag.end_line, character=diag.end_col),
        ),
        message=diag.message,
        severity=severity,
        code=diag.code,
        source=SERVER_NAME,
    )


def _publish(ls: SclangLintServer, uri: str, source: str) -> None:
    prog, diags = parse(source, uri)
    lint(prog, diags, library=ls.library)
    ls.text_document_publish_diagnostics(
        lsp.PublishDiagnosticsParams(
            uri=uri,
            diagnostics=[_to_lsp(d) for d in diags],
        )
    )


@server.feature(lsp.TEXT_DOCUMENT_DID_OPEN)
def did_open(ls: SclangLintServer, params: lsp.DidOpenTextDocumentParams) -> None:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    _publish(ls, doc.uri, doc.source)


@server.feature(lsp.TEXT_DOCUMENT_DID_CHANGE)
def did_change(ls: SclangLintServer, params: lsp.DidChangeTextDocumentParams) -> None:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    _publish(ls, doc.uri, doc.source)


@server.feature(lsp.TEXT_DOCUMENT_DID_SAVE)
def did_save(ls: SclangLintServer, params: lsp.DidSaveTextDocumentParams) -> None:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    _publish(ls, doc.uri, doc.source)


def main() -> None:  # pragma: no cover
    server.start_io()


if __name__ == "__main__":  # pragma: no cover
    main()
