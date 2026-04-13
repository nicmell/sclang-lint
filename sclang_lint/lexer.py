"""Tokenizer for SuperCollider sclang.

Mirrors the FSM in lang/LangSource/PyrLexer.cpp closely enough for a linter:
the goal is to produce tokens with accurate spans, not to evaluate numeric
literals or unescape strings perfectly.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import Iterator


BINOP_CHARS = set("!@%&*-+=|<>?/")


class TK(Enum):
    # literals
    INTEGER = auto()
    FLOAT = auto()
    SYMBOL = auto()
    STRING = auto()
    CHAR = auto()
    # identifiers
    NAME = auto()         # lowercase ident
    CLASSNAME = auto()    # uppercase ident
    PRIMITIVENAME = auto()  # _foo
    CURRYARG = auto()     # bare _
    KEYBINOP = auto()     # name: (no space before colon)
    # keywords
    VAR = auto()
    ARG = auto()
    CLASSVAR = auto()
    CONST = auto()
    NIL = auto()
    TRUE = auto()
    FALSE = auto()
    PI = auto()
    INF = auto()
    WHILE = auto()
    # operators / punctuation
    BINOP = auto()
    LEFTARROW = auto()    # <-
    READWRITEVAR = auto() # <>
    EQ = auto()           # =
    LPAREN = auto()
    RPAREN = auto()
    LBRACK = auto()
    RBRACK = auto()
    LCURLY = auto()
    RCURLY = auto()
    HASH = auto()
    HASHCURLY = auto()    # #{ closed function
    COMMA = auto()
    SEMI = auto()
    DOT = auto()
    DOTDOT = auto()
    ELLIPSIS = auto()
    COLON = auto()
    CARET = auto()
    TILDE = auto()
    BACKTICK = auto()
    PIPE = auto()         # | as standalone (block arg delimiter)
    # end
    EOF = auto()
    ERROR = auto()


KEYWORDS = {
    "var": TK.VAR,
    "arg": TK.ARG,
    "classvar": TK.CLASSVAR,
    "const": TK.CONST,
    "nil": TK.NIL,
    "true": TK.TRUE,
    "false": TK.FALSE,
    "pi": TK.PI,
    "inf": TK.INF,
    "while": TK.WHILE,
}


@dataclass
class Token:
    kind: TK
    value: str         # raw lexeme
    start: int         # byte offset in source
    end: int
    line: int          # 0-based
    col: int           # 0-based, of first char
    end_line: int
    end_col: int

    def __repr__(self) -> str:  # pragma: no cover
        return f"Token({self.kind.name}, {self.value!r}, {self.line}:{self.col})"


class LexError(Exception):
    def __init__(self, msg: str, line: int, col: int) -> None:
        super().__init__(msg)
        self.line = line
        self.col = col


class Lexer:
    def __init__(self, source: str) -> None:
        self.src = source
        self.n = len(source)
        self.pos = 0
        self.line = 0
        self.col = 0
        self.errors: list[tuple[str, int, int, int, int]] = []  # msg, line, col, end_line, end_col

    # --- low-level helpers ----------------------------------------------------

    def _peek(self, off: int = 0) -> str:
        p = self.pos + off
        return self.src[p] if p < self.n else ""

    def _advance(self) -> str:
        if self.pos >= self.n:
            return ""
        c = self.src[self.pos]
        self.pos += 1
        if c == "\n":
            self.line += 1
            self.col = 0
        elif c == "\r":
            # treat CR or CRLF as one line break
            if self.pos < self.n and self.src[self.pos] == "\n":
                self.pos += 1
            self.line += 1
            self.col = 0
        else:
            self.col += 1
        return c

    def _at_eof(self) -> bool:
        return self.pos >= self.n

    def _make(
        self, kind: TK, start: int, sline: int, scol: int, value: str | None = None
    ) -> Token:
        return Token(
            kind=kind,
            value=value if value is not None else self.src[start:self.pos],
            start=start,
            end=self.pos,
            line=sline,
            col=scol,
            end_line=self.line,
            end_col=self.col,
        )

    def _err(self, msg: str, sline: int, scol: int) -> None:
        self.errors.append((msg, sline, scol, self.line, self.col))

    # --- main loop ------------------------------------------------------------

    def tokens(self) -> Iterator[Token]:
        while True:
            tok = self._next()
            if tok is None:
                continue
            yield tok
            if tok.kind == TK.EOF:
                return

    def _next(self) -> Token | None:
        self._skip_ws_and_comments()
        start = self.pos
        sline, scol = self.line, self.col
        if self._at_eof():
            return self._make(TK.EOF, start, sline, scol, value="")

        c = self._peek()

        # identifiers / keywords / class names / primitive names
        if c.isalpha() or c == "_":
            return self._lex_ident(start, sline, scol)

        # numbers
        if c.isdigit():
            return self._lex_number(start, sline, scol)

        # strings
        if c == '"':
            return self._lex_string(start, sline, scol)

        # symbols
        if c == "\\":
            return self._lex_symbol_backslash(start, sline, scol)
        if c == "'":
            return self._lex_symbol_quoted(start, sline, scol)

        # char literal
        if c == "$":
            return self._lex_char(start, sline, scol)

        # punctuation / operators
        return self._lex_punct(start, sline, scol)

    # --- whitespace + comments -----------------------------------------------

    def _skip_ws_and_comments(self) -> None:
        while not self._at_eof():
            c = self._peek()
            if c in " \t\n\r\v\f":
                self._advance()
                continue
            if c == "/" and self._peek(1) == "/":
                # line comment
                while not self._at_eof() and self._peek() not in "\n\r":
                    self._advance()
                continue
            if c == "/" and self._peek(1) == "*":
                self._advance()
                self._advance()
                level = 1
                start_line, start_col = self.line, self.col
                while not self._at_eof() and level > 0:
                    a = self._peek()
                    b = self._peek(1)
                    if a == "*" and b == "/":
                        self._advance()
                        self._advance()
                        level -= 1
                    elif a == "/" and b == "*":
                        self._advance()
                        self._advance()
                        level += 1
                    else:
                        self._advance()
                if level > 0:
                    self._err(
                        "unterminated block comment", start_line, start_col
                    )
                continue
            return

    # --- identifiers ----------------------------------------------------------

    def _lex_ident(self, start: int, sline: int, scol: int) -> Token:
        first = self._advance()
        while not self._at_eof():
            c = self._peek()
            if c.isalnum() or c == "_":
                self._advance()
            else:
                break

        # keyword arg `name:` (no whitespace) — matches PyrLexer.cpp ident → ':' branch
        if self._peek() == ":":
            self._advance()  # consume ':'
            text = self.src[start:self.pos]
            return self._make(TK.KEYBINOP, start, sline, scol, value=text)

        text = self.src[start:self.pos]

        # primitive name `_foo`
        if first == "_":
            if len(text) == 1:
                return self._make(TK.CURRYARG, start, sline, scol, value=text)
            return self._make(TK.PRIMITIVENAME, start, sline, scol, value=text)

        # classname (uppercase first letter)
        if first.isupper():
            return self._make(TK.CLASSNAME, start, sline, scol, value=text)

        # keywords
        kw = KEYWORDS.get(text)
        if kw is not None:
            return self._make(kw, start, sline, scol, value=text)

        return self._make(TK.NAME, start, sline, scol, value=text)

    # --- numbers --------------------------------------------------------------

    def _lex_number(self, start: int, sline: int, scol: int) -> Token:
        # consume integer part
        while not self._at_eof() and self._peek().isdigit():
            self._advance()

        # radix: NNrXXX or NNr0.A...
        if self._peek() == "r":
            self._advance()
            had_digit = False
            while not self._at_eof() and (self._peek().isdigit() or self._peek().isalpha()):
                self._advance()
                had_digit = True
            if self._peek() == ".":
                self._advance()
                while not self._at_eof() and (
                    self._peek().isdigit() or self._peek().isalpha()
                ):
                    self._advance()
                return self._make(TK.FLOAT, start, sline, scol)
            if not had_digit:
                self._err("expected digits after radix marker", sline, scol)
            return self._make(TK.INTEGER, start, sline, scol)

        # hex: 0xFFFF
        if self._peek() == "x" and self.src[start:self.pos] == "0":
            self._advance()
            while not self._at_eof() and (
                self._peek().isdigit()
                or "a" <= self._peek() <= "f"
                or "A" <= self._peek() <= "F"
            ):
                self._advance()
            return self._make(TK.INTEGER, start, sline, scol)

        # accidental: e.g. `1b`, `4s`, `5bb`, `1b50` (flat with cents), `4s25`
        if self._peek() in "bs":
            self._advance()
            d = self._peek()
            if d.isdigit():
                while not self._at_eof() and self._peek().isdigit():
                    self._advance()
            elif d in "bs":
                while not self._at_eof() and self._peek() in "bs":
                    self._advance()
            return self._make(TK.FLOAT, start, sline, scol)

        # decimal point + fractional (only if followed by digit)
        if self._peek() == "." and self._peek(1).isdigit():
            self._advance()  # .
            while not self._at_eof() and self._peek().isdigit():
                self._advance()
            self._maybe_exponent()
            return self._make(TK.FLOAT, start, sline, scol)

        # exponent without decimal point: 1e3
        if self._peek() in "eE":
            self._maybe_exponent()
            return self._make(TK.FLOAT, start, sline, scol)

        return self._make(TK.INTEGER, start, sline, scol)

    def _maybe_exponent(self) -> None:
        if self._peek() in "eE":
            self._advance()
            if self._peek() in "+-":
                self._advance()
            while not self._at_eof() and self._peek().isdigit():
                self._advance()

    # --- strings --------------------------------------------------------------

    def _lex_string(self, start: int, sline: int, scol: int) -> Token:
        self._advance()  # opening "
        while not self._at_eof():
            c = self._peek()
            if c == "\\":
                self._advance()
                if not self._at_eof():
                    self._advance()
                continue
            if c == '"':
                self._advance()
                # string concatenation across whitespace: "a" "b" -> single string
                save = self.pos
                save_line, save_col = self.line, self.col
                while not self._at_eof() and self._peek() in " \t\n\r\v\f":
                    self._advance()
                if self._peek() == '"':
                    self._advance()  # opening of next part
                    continue
                self.pos = save
                self.line = save_line
                self.col = save_col
                return self._make(TK.STRING, start, sline, scol)
            self._advance()
        self._err("unterminated string literal", sline, scol)
        return self._make(TK.STRING, start, sline, scol)

    # --- symbols --------------------------------------------------------------

    def _lex_symbol_backslash(self, start: int, sline: int, scol: int) -> Token:
        self._advance()  # \
        c = self._peek()
        if c.isalpha() or c == "_":
            self._advance()
            while not self._at_eof() and (self._peek().isalnum() or self._peek() == "_"):
                self._advance()
        elif c.isdigit():
            while not self._at_eof() and self._peek().isdigit():
                self._advance()
        # bare \ is a valid empty symbol
        return self._make(TK.SYMBOL, start, sline, scol)

    def _lex_symbol_quoted(self, start: int, sline: int, scol: int) -> Token:
        self._advance()  # '
        while not self._at_eof():
            c = self._peek()
            if c == "\\":
                self._advance()
                if not self._at_eof():
                    self._advance()
                continue
            if c == "'":
                self._advance()
                return self._make(TK.SYMBOL, start, sline, scol)
            if c in "\n\r":
                self._err("unterminated quoted symbol", sline, scol)
                return self._make(TK.SYMBOL, start, sline, scol)
            self._advance()
        self._err("unterminated quoted symbol", sline, scol)
        return self._make(TK.SYMBOL, start, sline, scol)

    # --- char literal ---------------------------------------------------------

    def _lex_char(self, start: int, sline: int, scol: int) -> Token:
        self._advance()  # $
        if self._peek() == "\\":
            self._advance()
            if not self._at_eof():
                self._advance()
        elif not self._at_eof():
            self._advance()
        return self._make(TK.CHAR, start, sline, scol)

    # --- punctuation ----------------------------------------------------------

    def _lex_punct(self, start: int, sline: int, scol: int) -> Token:
        c = self._advance()
        if c == "(":
            return self._make(TK.LPAREN, start, sline, scol)
        if c == ")":
            return self._make(TK.RPAREN, start, sline, scol)
        if c == "[":
            return self._make(TK.LBRACK, start, sline, scol)
        if c == "]":
            return self._make(TK.RBRACK, start, sline, scol)
        if c == "{":
            return self._make(TK.LCURLY, start, sline, scol)
        if c == "}":
            return self._make(TK.RCURLY, start, sline, scol)
        if c == ",":
            return self._make(TK.COMMA, start, sline, scol)
        if c == ";":
            return self._make(TK.SEMI, start, sline, scol)
        if c == ":":
            return self._make(TK.COLON, start, sline, scol)
        if c == "^":
            return self._make(TK.CARET, start, sline, scol)
        if c == "~":
            return self._make(TK.TILDE, start, sline, scol)
        if c == "`":
            return self._make(TK.BACKTICK, start, sline, scol)
        if c == "#":
            if self._peek() == "{":
                self._advance()
                return self._make(TK.HASHCURLY, start, sline, scol)
            return self._make(TK.HASH, start, sline, scol)
        if c == ".":
            if self._peek() == ".":
                self._advance()
                if self._peek() == ".":
                    self._advance()
                    return self._make(TK.ELLIPSIS, start, sline, scol)
                return self._make(TK.DOTDOT, start, sline, scol)
            return self._make(TK.DOT, start, sline, scol)
        if c in BINOP_CHARS:
            # gather binop chars
            while not self._at_eof() and self._peek() in BINOP_CHARS:
                self._advance()
            text = self.src[start:self.pos]
            if text == "=":
                return self._make(TK.EQ, start, sline, scol, value=text)
            if text == "<-":
                return self._make(TK.LEFTARROW, start, sline, scol, value=text)
            if text == "<>":
                return self._make(TK.READWRITEVAR, start, sline, scol, value=text)
            if text == "|":
                return self._make(TK.PIPE, start, sline, scol, value=text)
            return self._make(TK.BINOP, start, sline, scol, value=text)
        # `|` is in BINOP_CHARS so handled above; nothing else for `|` standalone
        self._err(f"illegal character {c!r}", sline, scol)
        return self._make(TK.ERROR, start, sline, scol, value=c)


def tokenize(source: str) -> tuple[list[Token], list[tuple[str, int, int, int, int]]]:
    lex = Lexer(source)
    toks = list(lex.tokens())
    return toks, lex.errors
