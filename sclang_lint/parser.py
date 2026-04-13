"""Recursive-descent parser for sclang.

Goals:
- Build an AST sufficient for linter rules — not a faithful 1:1 translation
  of the bison grammar.
- Recover gracefully from errors so a bad file still produces useful
  diagnostics for the surrounding code.
- Always make progress — never loop on a token.

Things that are intentionally simplified:
- Operator precedence: all binary operators are left-associative at one level
  (matching the bison grammar's single-precedence binop rule, which is sclang's
  actual behaviour).
- Adverbs (`*.t`, `+.x`) are parsed and attached but not deeply analysed.
- List comprehensions are parsed for shape only (we recognize `{ : ... }` and
  walk into the qualifiers as best we can).
- Some valrange / valrangeassign forms collapse onto Series / IndexCall.
"""

from __future__ import annotations

from dataclasses import dataclass

from .ast import (
    ArgDecl,
    ArgList,
    Assign,
    BinOp,
    Block,
    BoolLit,
    CharLit,
    ClassDef,
    ClassExt,
    ClassName,
    CurryArg,
    DynDict,
    DynList,
    EnvirGet,
    EnvirSet,
    Expr,
    FloatLit,
    IndexAssign,
    IndexCall,
    IntLit,
    InterpreterCode,
    KeyArg,
    LitList,
    MethodCall,
    MethodDef,
    MultiAssign,
    Name,
    NilLit,
    Paren,
    Program,
    PSEUDOVAR_NAMES,
    PseudoVar,
    Ref,
    Return,
    Setter,
    Span,
    StringLit,
    SymbolLit,
    VarDecl,
    VarDeclGroup,
)
from .lexer import TK, Token, tokenize


@dataclass
class Diagnostic:
    line: int
    col: int
    end_line: int
    end_col: int
    message: str
    severity: str = "error"  # "error" | "warning" | "info"
    code: str = ""


class _ParseError(Exception):
    """Used for local recovery; never escapes the parser."""


class Parser:
    def __init__(self, source: str, filename: str = "<input>") -> None:
        self.src = source
        self.filename = filename
        toks, lex_errors = tokenize(source)
        self.tokens = toks
        self.pos = 0
        self.diagnostics: list[Diagnostic] = []
        # When > 0, `|` is treated as an arg-list delimiter rather than a binop.
        self._pipe_arg_depth = 0
        for msg, l, c, el, ec in lex_errors:
            self.diagnostics.append(
                Diagnostic(l, c, el, ec, msg, severity="error", code="lex")
            )

    # --- token helpers --------------------------------------------------------

    def _cur(self) -> Token:
        return self.tokens[self.pos]

    def _peek(self, off: int = 0) -> Token:
        p = self.pos + off
        if p >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[p]

    def _eat(self, kind: TK) -> Token | None:
        t = self._cur()
        if t.kind == kind:
            self.pos += 1
            return t
        return None

    def _expect(self, kind: TK, what: str) -> Token:
        t = self._cur()
        if t.kind == kind:
            self.pos += 1
            return t
        self._error(t, f"expected {what}, got {t.kind.name}")
        raise _ParseError()

    def _at(self, *kinds: TK) -> bool:
        return self._cur().kind in kinds

    def _error(self, tok: Token, msg: str, severity: str = "error", code: str = "syntax") -> None:
        self.diagnostics.append(
            Diagnostic(
                line=tok.line,
                col=tok.col,
                end_line=tok.end_line,
                end_col=tok.end_col,
                message=msg,
                severity=severity,
                code=code,
            )
        )

    def _span_from(self, start: Token) -> Span:
        prev = self.tokens[self.pos - 1] if self.pos > 0 else start
        return Span(
            start_line=start.line,
            start_col=start.col,
            end_line=prev.end_line,
            end_col=prev.end_col,
            start_offset=start.start,
            end_offset=prev.end,
        )

    def _span_of(self, tok: Token) -> Span:
        return Span(tok.line, tok.col, tok.end_line, tok.end_col, tok.start, tok.end)

    # --- error recovery -------------------------------------------------------

    SYNC_TOKENS = {TK.SEMI, TK.RCURLY, TK.RPAREN, TK.RBRACK, TK.EOF}

    def _sync(self) -> None:
        while not self._at(*self.SYNC_TOKENS):
            self.pos += 1
        if self._at(TK.SEMI):
            self.pos += 1

    # --- top level ------------------------------------------------------------

    def parse(self) -> Program:
        prog = Program()
        # A sclang file is either:
        #   - one or more class definitions / extensions, OR
        #   - interpreter code (a .scd file)
        # We decide based on the first non-trivial token.
        # If we see CLASSNAME at top followed by `:` or `{` or `[`, it's a class file.
        # If we see `+` then CLASSNAME, it's a class extension.
        # Otherwise treat the whole thing as interpreter code.
        if self._is_class_file_start():
            while not self._at(TK.EOF):
                before = self.pos
                try:
                    if self._at(TK.BINOP) and self._cur().value == "+":
                        prog.extensions.append(self._parse_class_ext())
                    elif self._at(TK.CLASSNAME):
                        prog.classes.append(self._parse_class_def())
                    else:
                        self._error(self._cur(), "expected class definition")
                        self._sync()
                except _ParseError:
                    self._sync()
                if self.pos == before:
                    self.pos += 1  # guarantee forward progress
        else:
            try:
                prog.interpreter = self._parse_interpreter_code()
            except _ParseError:
                self._sync()
        return prog

    def _is_class_file_start(self) -> bool:
        # Scan forward, skipping comments (already handled by lexer), to decide.
        # If first meaningful token is CLASSNAME and is followed by `{`, `:`, or `[`,
        # treat as class file. If it's `+ CLASSNAME { ... }` likewise.
        i = 0
        while i < len(self.tokens):
            t = self.tokens[i]
            if t.kind == TK.EOF:
                return False
            if t.kind == TK.BINOP and t.value == "+":
                # Look at next token
                nxt = self.tokens[i + 1] if i + 1 < len(self.tokens) else None
                return nxt is not None and nxt.kind == TK.CLASSNAME
            if t.kind == TK.CLASSNAME:
                nxt = self.tokens[i + 1] if i + 1 < len(self.tokens) else None
                if nxt and nxt.kind in (TK.LCURLY, TK.COLON, TK.LBRACK):
                    return True
                return False
            return False
        return False

    # --- class definitions ----------------------------------------------------

    def _parse_class_def(self) -> ClassDef:
        start = self._cur()
        name_tok = self._expect(TK.CLASSNAME, "class name")
        indexed = None
        if self._eat(TK.LBRACK):
            it = self._eat(TK.NAME)
            if it is not None:
                indexed = it.value
            self._expect(TK.RBRACK, "']'")
        parent = None
        parent_span = None
        if self._eat(TK.COLON):
            pt = self._expect(TK.CLASSNAME, "parent class name")
            parent = pt.value
            parent_span = self._span_of(pt)
        self._expect(TK.LCURLY, "'{'")
        classvar_groups: list[VarDeclGroup] = []
        methods: list[MethodDef] = []
        # Class body: classvardecls then methods, but in practice they can mix
        # somewhat. We accept either.
        while not self._at(TK.RCURLY, TK.EOF):
            before = self.pos
            try:
                kind = self._classify_class_member()
                if kind == "vardecl":
                    classvar_groups.append(self._parse_var_decl_group())
                elif kind == "method":
                    methods.append(self._parse_method_def(is_class=False))
                elif kind == "class_method":
                    self.pos += 1  # consume '*'
                    methods.append(self._parse_method_def(is_class=True))
                elif kind == "binop_method":
                    methods.append(self._parse_binop_method_def(is_class=False))
                elif kind == "class_binop_method":
                    self.pos += 1  # consume '*'
                    methods.append(self._parse_binop_method_def(is_class=True))
                else:
                    self._error(self._cur(), "expected var/classvar/const or method definition")
                    self._sync_to_class_member()
            except _ParseError:
                self._sync_to_class_member()
            if self.pos == before:
                self.pos += 1
        self._expect(TK.RCURLY, "'}'")
        return ClassDef(
            name=name_tok.value,
            name_span=self._span_of(name_tok),
            parent=parent,
            parent_span=parent_span,
            indexed_type=indexed,
            classvar_groups=classvar_groups,
            methods=methods,
            span=self._span_from(start),
        )

    def _parse_class_ext(self) -> ClassExt:
        start = self._cur()
        self.pos += 1  # consume '+'
        name_tok = self._expect(TK.CLASSNAME, "class name")
        self._expect(TK.LCURLY, "'{'")
        methods: list[MethodDef] = []
        while not self._at(TK.RCURLY, TK.EOF):
            before = self.pos
            try:
                kind = self._classify_class_member()
                if kind == "method":
                    methods.append(self._parse_method_def(is_class=False))
                elif kind == "class_method":
                    self.pos += 1
                    methods.append(self._parse_method_def(is_class=True))
                elif kind == "binop_method":
                    methods.append(self._parse_binop_method_def(is_class=False))
                elif kind == "class_binop_method":
                    self.pos += 1
                    methods.append(self._parse_binop_method_def(is_class=True))
                else:
                    self._error(self._cur(), "expected method definition")
                    self._sync_to_class_member()
            except _ParseError:
                self._sync_to_class_member()
            if self.pos == before:
                self.pos += 1
        self._expect(TK.RCURLY, "'}'")
        return ClassExt(
            name=name_tok.value,
            name_span=self._span_of(name_tok),
            methods=methods,
            span=self._span_from(start),
        )

    def _sync_to_class_member(self) -> None:
        depth = 0
        while not self._at(TK.EOF):
            t = self._cur()
            if t.kind == TK.LCURLY:
                depth += 1
                self.pos += 1
                continue
            if t.kind == TK.RCURLY:
                if depth == 0:
                    return
                depth -= 1
                self.pos += 1
                continue
            if depth == 0:
                if t.kind in (TK.VAR, TK.CLASSVAR, TK.CONST, TK.NAME, TK.WHILE, TK.CLASSNAME):
                    return
                if t.kind == TK.BINOP and t.value in ("*",):
                    return
            self.pos += 1

    def _is_binop_method_start(self) -> bool:
        # binop methoddef: <binop> { args body }
        t = self._cur()
        if t.kind in (TK.BINOP, TK.READWRITEVAR, TK.PIPE):
            nxt = self._peek(1)
            return nxt.kind == TK.LCURLY
        return False

    def _classify_class_member(self) -> str:
        """Decide what kind of class-body member starts at the current token.

        Returns one of:
          - "vardecl"
          - "method"          - `name { ... }` or `*name { ... }` style
          - "class_method"    - `* name { ... }`
          - "binop_method"    - `<binop> { ... }` (instance-side operator)
          - "class_binop_method" - `* <binop> { ... }` (class-side operator)
          - "" (unknown)
        """
        t = self._cur()
        if t.kind in (TK.VAR, TK.CLASSVAR, TK.CONST):
            return "vardecl"
        if t.kind in (TK.NAME, TK.WHILE, TK.CLASSNAME):
            return "method"
        if t.kind in (TK.BINOP, TK.READWRITEVAR, TK.PIPE):
            nxt = self._peek(1)
            # `* name { ... }` -> class method; otherwise it's a binop method `*` { ... }`
            if t.kind == TK.BINOP and t.value == "*":
                if nxt.kind in (TK.NAME, TK.WHILE, TK.CLASSNAME):
                    return "class_method"
                if nxt.kind in (TK.BINOP, TK.READWRITEVAR, TK.PIPE):
                    nxt2 = self._peek(2)
                    if nxt2.kind == TK.LCURLY:
                        return "class_binop_method"
                if nxt.kind == TK.LCURLY:
                    return "binop_method"
                return ""
            if nxt.kind == TK.LCURLY:
                return "binop_method"
        return ""

    def _parse_binop_method_def(self, is_class: bool) -> MethodDef:
        start = self._cur()
        op_tok = self._cur()
        self.pos += 1
        return self._parse_method_body_after_name(
            name=op_tok.value, name_span=self._span_of(op_tok),
            is_class=is_class, start=start,
        )

    def _parse_method_def(self, is_class: bool) -> MethodDef:
        start = self._cur()
        name_tok = self._cur()
        self.pos += 1
        return self._parse_method_body_after_name(
            name=name_tok.value, name_span=self._span_of(name_tok),
            is_class=is_class, start=start,
        )

    def _parse_method_body_after_name(
        self, name: str, name_span: Span, is_class: bool, start: Token
    ) -> MethodDef:
        self._expect(TK.LCURLY, "'{' to begin method body")
        args = self._parse_optional_argdecls()
        var_groups: list[VarDeclGroup] = []
        while self._at(TK.VAR):
            var_groups.append(self._parse_var_decl_group())
        primitive: str | None = None
        if self._at(TK.PRIMITIVENAME):
            primitive = self._cur().value
            self.pos += 1
            self._eat(TK.SEMI)
        body = self._parse_block_body_until(TK.RCURLY)
        self._expect(TK.RCURLY, "'}' to end method body")
        return MethodDef(
            name=name,
            name_span=name_span,
            is_class=is_class,
            args=args,
            var_groups=var_groups,
            body=body,
            primitive=primitive,
            span=self._span_from(start),
        )

    # --- arg / var declarations ----------------------------------------------

    def _parse_optional_argdecls(self) -> ArgList | None:
        if self._at(TK.ARG):
            return self._parse_arg_decls_arg()
        if self._at(TK.PIPE):
            return self._parse_arg_decls_pipe()
        return None

    def _parse_arg_decls_arg(self) -> ArgList:
        start = self._cur()
        self._expect(TK.ARG, "'arg'")
        args: list[ArgDecl] = []
        first = True
        while True:
            # The bison grammar allows `arg a, b ... rest;` where the rest name
            # follows ELLIPSIS without a comma.
            if self._at(TK.ELLIPSIS):
                self.pos += 1
                if self._at(TK.NAME):
                    nt = self._cur()
                    self.pos += 1
                    args.append(ArgDecl(nt.value, self._span_of(nt), None, True))
                break
            if not first:
                if not self._eat(TK.COMMA):
                    break
            first = False
            if self._at(TK.ELLIPSIS):
                continue
            if not self._at(TK.NAME):
                break
            args.append(self._parse_one_arg_decl())
        self._expect(TK.SEMI, "';' after arg declarations")
        return ArgList(args, self._span_from(start))

    def _parse_arg_decls_pipe(self) -> ArgList:
        start = self._cur()
        self._expect(TK.PIPE, "'|'")
        self._pipe_arg_depth += 1
        try:
            return self._parse_arg_decls_pipe_inner(start)
        finally:
            self._pipe_arg_depth -= 1

    def _parse_arg_decls_pipe_inner(self, start: Token) -> ArgList:
        args: list[ArgDecl] = []
        while not self._at(TK.PIPE, TK.EOF):
            if self._at(TK.ELLIPSIS):
                self.pos += 1
                if self._at(TK.NAME):
                    nt = self._cur()
                    self.pos += 1
                    args.append(ArgDecl(nt.value, self._span_of(nt), None, True))
                # the grammar allows an extra trailing name; just accept it
                if self._eat(TK.COMMA) and self._at(TK.NAME):
                    nt2 = self._cur()
                    self.pos += 1
                    args.append(ArgDecl(nt2.value, self._span_of(nt2), None, True))
                break
            if not self._at(TK.NAME):
                self._error(self._cur(), "expected argument name")
                break
            args.append(self._parse_one_arg_decl())
            if not self._eat(TK.COMMA):
                # also accept ; or whitespace separation as a sloppiness allowance
                if self._at(TK.SEMI):
                    self.pos += 1
        self._expect(TK.PIPE, "'|' to close argument list")
        return ArgList(args, self._span_from(start))

    def _parse_one_arg_decl(self) -> ArgDecl:
        nt = self._expect(TK.NAME, "argument name")
        default: Expr | None = None
        if self._eat(TK.EQ):
            default = self._parse_expr()
        elif self._eat(TK.LPAREN):
            default = self._parse_expr()
            self._expect(TK.RPAREN, "')'")
        elif self._is_literal_default_start():
            # sclang's `slotdef : name optequal slotliteral` allows the `=` to
            # be omitted before a literal default (e.g. `arg foo -1`).
            default = self._parse_literal_default()
        return ArgDecl(nt.value, self._span_of(nt), default, False)

    def _is_literal_default_start(self) -> bool:
        t = self._cur()
        if t.kind in (TK.INTEGER, TK.FLOAT, TK.STRING, TK.SYMBOL, TK.CHAR,
                      TK.NIL, TK.TRUE, TK.FALSE, TK.PI, TK.INF, TK.HASH):
            return True
        if t.kind == TK.BINOP and t.value == "-":
            nxt = self._peek(1)
            return nxt.kind in (TK.INTEGER, TK.FLOAT, TK.PI)
        return False

    def _parse_literal_default(self) -> Expr:
        # Accept: literal | '-' literal | listlit
        return self._parse_unary()

    def _parse_var_decl_group(self) -> VarDeclGroup:
        start = self._cur()
        kind_tok = self._cur()
        self.pos += 1
        kind = kind_tok.value  # "var" / "classvar" / "const"
        decls: list[VarDecl] = []
        allow_rw = kind in ("var", "classvar")
        decls.append(self._parse_one_var_decl(allow_rw=allow_rw))
        while self._eat(TK.COMMA):
            decls.append(self._parse_one_var_decl(allow_rw=allow_rw))
        self._expect(TK.SEMI, f"';' after {kind} declaration")
        return VarDeclGroup(decls=decls, kind=kind, span=self._span_from(start))

    def _parse_one_var_decl(self, allow_rw: bool) -> VarDecl:
        rw = ""
        # const declarations allow only `<` (read-only); var/classvar allow all
        if self._at(TK.BINOP) and self._cur().value in ("<", ">") and (
            allow_rw or self._cur().value == "<"
        ):
            rw = self._cur().value
            self.pos += 1
        elif allow_rw and self._at(TK.READWRITEVAR):
            rw = "<>"
            self.pos += 1
        nt = self._expect(TK.NAME, "variable name")
        default: Expr | None = None
        if self._eat(TK.EQ):
            default = self._parse_expr()
        elif self._eat(TK.LPAREN):
            default = self._parse_expr()
            self._expect(TK.RPAREN, "')'")
        return VarDecl(nt.value, self._span_of(nt), default, rw)

    # --- interpreter code -----------------------------------------------------

    def _parse_interpreter_code(self) -> InterpreterCode:
        # `.scd` files commonly contain a sequence of top-level statements
        # and `( ... )` blocks. Parse each one and concatenate the bodies
        # so the linter sees them all.
        start = self._cur()
        args = self._parse_optional_argdecls()
        var_groups: list[VarDeclGroup] = []
        while self._at(TK.VAR):
            var_groups.append(self._parse_var_decl_group())
        body = self._parse_block_body_until(TK.EOF)
        return InterpreterCode(
            var_groups=var_groups, args=args, body=body, span=self._span_from(start)
        )

    # --- statements / block body ---------------------------------------------

    def _parse_block_body_until(self, *enders: TK) -> list[Expr]:
        """Parse a sequence of `expr (';' expr)* ';'?` plus optional trailing
        `^expr` return."""
        body: list[Expr] = []
        while not self._at(*enders, TK.EOF):
            before = self.pos
            if self._at(TK.VAR):
                # var declared after first stmt → still parse it but record diag
                vg = self._parse_var_decl_group()
                self._error(
                    self.tokens[self.pos - 1] if self.pos > 0 else self._cur(),
                    "var declarations must appear at the top of a block (before any statements)",
                    severity="error",
                    code="var-not-at-top",
                )
                # Wrap into a fake expr by appending each decl as a no-op marker.
                # Simpler: stash the group on a sidecar attribute via Block builder.
                # We instead append the defaults (if any) as expressions so the
                # rules pass still see them; actual decl is reported above.
                for d in vg.decls:
                    if d.default is not None:
                        body.append(d.default)
                continue
            try:
                e = self._parse_stmt()
                if e is not None:
                    body.append(e)
            except _ParseError:
                self._sync_in_block(enders)
                continue
            # Optional separator
            if self._at(TK.SEMI):
                self.pos += 1
                continue
            if self._at(*enders, TK.EOF):
                break
            # Special: a `^return` may follow the last statement without a
            # preceding `;` (per the bison grammar's `exprseq funretval` rule).
            if self._at(TK.CARET):
                continue
            # `.scd` files often contain a sequence of top-level `( ... )`
            # blocks not separated by `;`. Sclang's IDE evaluates each one
            # individually, so the linter should be lenient at the file level.
            if TK.EOF in enders:
                continue
            # No semi and not at end: implicit statement end is allowed only
            # between method body and `^return`. Otherwise this is an error,
            # but to be lenient we just continue.
            tok = self._cur()
            self._error(tok, f"expected ';' between statements (got {tok.kind.name})")
            self._sync_in_block(enders)
            if self.pos == before:
                self.pos += 1
        return body

    def _sync_in_block(self, enders: tuple[TK, ...]) -> None:
        depth_curly = 0
        depth_paren = 0
        depth_brack = 0
        while not self._at(TK.EOF):
            t = self._cur()
            if depth_curly == 0 and depth_paren == 0 and depth_brack == 0:
                if t.kind in enders:
                    return
                if t.kind == TK.SEMI:
                    self.pos += 1
                    return
            if t.kind == TK.LCURLY:
                depth_curly += 1
            elif t.kind == TK.RCURLY:
                if depth_curly == 0:
                    return
                depth_curly -= 1
            elif t.kind == TK.LPAREN:
                depth_paren += 1
            elif t.kind == TK.RPAREN:
                if depth_paren == 0:
                    return
                depth_paren -= 1
            elif t.kind == TK.LBRACK:
                depth_brack += 1
            elif t.kind == TK.RBRACK:
                if depth_brack == 0:
                    return
                depth_brack -= 1
            self.pos += 1

    def _parse_stmt(self) -> Expr | None:
        if self._at(TK.CARET):
            return self._parse_return()
        return self._parse_expr()

    def _parse_return(self) -> Return:
        start = self._cur()
        self.pos += 1  # ^
        value = None
        if not self._at(TK.SEMI, TK.RCURLY, TK.RPAREN, TK.EOF):
            value = self._parse_expr()
        return Return(value=value, span=self._span_from(start))

    # --- expressions ----------------------------------------------------------

    def _parse_expr(self) -> Expr:
        return self._parse_assign()

    def _parse_assign(self) -> Expr:
        start = self._cur()
        if self._at(TK.HASH) and self._peek(1).kind in (TK.NAME, TK.ELLIPSIS):
            return self._parse_multi_assign(start)

        lhs = self._parse_binop_seq()
        if self._at(TK.EQ):
            self.pos += 1
            rhs = self._parse_assign()
            return self._build_assign(lhs, rhs, start)
        return lhs

    def _parse_multi_assign(self, start: Token) -> MultiAssign:
        self.pos += 1  # '#'
        names: list[tuple[str, Span]] = []
        rest: tuple[str, Span] | None = None
        if self._at(TK.NAME):
            nt = self._cur()
            self.pos += 1
            names.append((nt.value, self._span_of(nt)))
            while self._eat(TK.COMMA):
                if self._at(TK.NAME):
                    nt2 = self._cur()
                    self.pos += 1
                    names.append((nt2.value, self._span_of(nt2)))
        if self._eat(TK.ELLIPSIS):
            if self._at(TK.NAME):
                rt = self._cur()
                self.pos += 1
                rest = (rt.value, self._span_of(rt))
        self._expect(TK.EQ, "'=' in multi-assignment")
        value = self._parse_expr()
        return MultiAssign(names=names, rest=rest, value=value, span=self._span_from(start))

    def _build_assign(self, lhs: Expr, rhs: Expr, start: Token) -> Expr:
        if isinstance(lhs, Name):
            return Assign(name=lhs.name, name_span=lhs.span, value=rhs, span=self._span_from(start))
        if isinstance(lhs, PseudoVar) and lhs.name in ("currentEnvironment", "topEnvironment"):
            return Assign(name=lhs.name, name_span=lhs.span, value=rhs, span=self._span_from(start))
        if isinstance(lhs, EnvirGet):
            return EnvirSet(
                name=lhs.name, name_span=lhs.name_span, value=rhs, span=self._span_from(start)
            )
        if isinstance(lhs, MethodCall) and lhs.receiver is not None and not lhs.args and not lhs.keyargs and not lhs.trailing_blocks:
            # `recv.name = rhs` -> setter
            return Setter(
                receiver=lhs.receiver,
                name=lhs.selector,
                name_span=lhs.selector_span,
                value=rhs,
                span=self._span_from(start),
            )
        if isinstance(lhs, IndexCall):
            return IndexAssign(
                receiver=lhs.receiver, args=lhs.args, value=rhs, span=self._span_from(start)
            )
        # `expr binop name = rhs` — sclang's bison apparently accepts this
        # as `expr binop (name = rhs)` in some real-world code; downgrade to a
        # warning so parsing of the surrounding code still succeeds.
        if isinstance(lhs, BinOp) and isinstance(lhs.rhs, Name):
            inner_assign = Assign(
                name=lhs.rhs.name, name_span=lhs.rhs.span,
                value=rhs, span=self._span_from(start),
            )
            return BinOp(
                op=lhs.op, op_span=lhs.op_span,
                lhs=lhs.lhs, rhs=inner_assign, adverb=lhs.adverb,
                span=self._span_from(start),
            )
        self._error(
            self.tokens[self.pos - 1] if self.pos > 0 else self._cur(),
            "invalid assignment target",
            severity="warning",
            code="invalid-assign",
        )
        return rhs

    def _parse_binop_seq(self) -> Expr:
        # All binops at one precedence level, left-associative.
        lhs = self._parse_unary()
        while True:
            t = self._cur()
            is_pipe = t.kind == TK.PIPE
            if is_pipe and self._pipe_arg_depth > 0:
                return lhs
            if t.kind in (TK.BINOP, TK.READWRITEVAR, TK.PIPE):
                op_tok = t
                self.pos += 1
                adverb = self._parse_optional_adverb()
                rhs = self._parse_unary()
                lhs = BinOp(
                    op=op_tok.value,
                    op_span=self._span_of(op_tok),
                    lhs=lhs,
                    rhs=rhs,
                    adverb=adverb,
                    span=Span(
                        lhs.span.start_line if hasattr(lhs, "span") else op_tok.line,
                        lhs.span.start_col if hasattr(lhs, "span") else op_tok.col,
                        rhs.span.end_line if hasattr(rhs, "span") else op_tok.end_line,
                        rhs.span.end_col if hasattr(rhs, "span") else op_tok.end_col,
                    ),
                )
                continue
            if t.kind == TK.KEYBINOP:
                # `name: expr` as a binop — used in dict literals; in expr context
                # this is unusual but the bison grammar allows it. Treat like binop.
                op_tok = t
                self.pos += 1
                rhs = self._parse_unary()
                lhs = BinOp(
                    op=op_tok.value,
                    op_span=self._span_of(op_tok),
                    lhs=lhs, rhs=rhs, adverb=None,
                    span=Span(
                        lhs.span.start_line, lhs.span.start_col,
                        rhs.span.end_line, rhs.span.end_col,
                    ),
                )
                continue
            return lhs

    def _parse_optional_adverb(self) -> Expr | None:
        if not self._at(TK.DOT):
            return None
        # Look ahead for `.name`, `.integer`, `.(expr)`
        nxt = self._peek(1)
        if nxt.kind in (TK.NAME, TK.INTEGER, TK.LPAREN):
            self.pos += 1  # eat '.'
            if self._at(TK.LPAREN):
                self.pos += 1
                e = self._parse_expr()
                self._expect(TK.RPAREN, "')'")
                return e
            t = self._cur()
            self.pos += 1
            if t.kind == TK.NAME:
                return SymbolLit(value="\\" + t.value, span=self._span_of(t))
            return IntLit(value=t.value, span=self._span_of(t))
        return None

    def _parse_unary(self) -> Expr:
        t = self._cur()
        if t.kind == TK.BINOP and t.value == "-":
            # unary minus: only meaningful before a number literal in sclang,
            # but we accept any expression and just wrap as 0 - rhs.
            self.pos += 1
            rhs = self._parse_postfix()
            zero = IntLit("0", self._span_of(t))
            return BinOp(
                op="-", op_span=self._span_of(t),
                lhs=zero, rhs=rhs, adverb=None,
                span=Span(
                    t.line, t.col, rhs.span.end_line, rhs.span.end_col,
                ),
            )
        if t.kind == TK.BACKTICK:
            self.pos += 1
            inner = self._parse_unary()
            return Ref(inner=inner, span=Span(
                t.line, t.col, inner.span.end_line, inner.span.end_col,
            ))
        return self._parse_postfix()

    # --- postfix chain --------------------------------------------------------

    def _parse_postfix(self) -> Expr:
        e = self._parse_primary()
        while True:
            t = self._cur()
            if t.kind == TK.DOT:
                # `.name`, `.name(args)`, `.(args)`, `.[args]`
                e = self._parse_dot_postfix(e)
                continue
            if t.kind == TK.LBRACK:
                self.pos += 1
                args, is_range = self._parse_arglist_or_range()
                self._expect(TK.RBRACK, "']'")
                if is_range:
                    e = self._build_indexed_range(e, args)
                else:
                    e = IndexCall(
                        receiver=e, args=args,
                        span=Span(
                            e.span.start_line, e.span.start_col,
                            self.tokens[self.pos - 1].end_line,
                            self.tokens[self.pos - 1].end_col,
                        ),
                    )
                continue
            # Trailing `{ block }` after a callable expression: only valid as
            # a "block argument" after a name or method call; we already attach
            # those during call parsing. Standalone `expr { ... }` is
            # `expr.value({ ... })` semantically; we don't attempt that here.
            return e

    def _is_new_toplevel_unit(self, prev_end_line: int) -> bool:
        """Heuristic: a `(` or `{` at column 0 separated from the previous
        token by a **blank line** is the start of a new top-level `.scd`
        evaluation unit, not a continuation of the preceding call. This
        matches the idiomatic sclang convention where each `( ... )` block
        is left-flush *and* padded with an empty line so you can
        select-and-eval it.

        The blank-line requirement (line gap ≥ 2) is what distinguishes
        `s.boot\\n\\n( var f; ... )` — two separate top-level evaluation
        units — from `inf.do\\n{ ... }` — a single method call whose block
        argument happens to live on the next line.
        """
        t = self._cur()
        if t.kind not in (TK.LPAREN, TK.LCURLY, TK.HASHCURLY):
            return False
        if t.col != 0:
            return False
        return t.line > prev_end_line + 1

    def _parse_dot_postfix(self, recv: Expr) -> Expr:
        self.pos += 1  # eat '.'
        t = self._cur()
        if t.kind == TK.LPAREN:
            # expr.(args) -> `value` call
            self.pos += 1
            args, keyargs, has_splat = self._parse_call_args_until(TK.RPAREN)
            self._expect(TK.RPAREN, "')'")
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=recv, selector="value",
                selector_span=self._span_of(t),
                args=args, keyargs=keyargs, trailing_blocks=blocks,
                span=Span(
                    recv.span.start_line, recv.span.start_col,
                    self.tokens[self.pos - 1].end_line if self.pos > 0 else t.end_line,
                    self.tokens[self.pos - 1].end_col if self.pos > 0 else t.end_col,
                ),
                has_splat=has_splat,
            )
        if t.kind == TK.LBRACK:
            # expr.[args]
            self.pos += 1
            args, _ = self._parse_arglist_or_range()
            self._expect(TK.RBRACK, "']'")
            return IndexCall(
                receiver=recv, args=args,
                span=Span(
                    recv.span.start_line, recv.span.start_col,
                    self.tokens[self.pos - 1].end_line,
                    self.tokens[self.pos - 1].end_col,
                ),
            )
        # `.name` form
        if t.kind not in (TK.NAME, TK.WHILE, TK.CLASSNAME):
            self._error(t, "expected method name after '.'")
            return recv
        name_tok = t
        self.pos += 1
        # call-with-parens? But a `(` at col 0 on a later line is the start
        # of a new top-level block, not arguments to this call.
        if self._at(TK.LPAREN) and not self._is_new_toplevel_unit(name_tok.end_line):
            self.pos += 1
            args, keyargs, has_splat = self._parse_call_args_until(TK.RPAREN)
            self._expect(TK.RPAREN, "')'")
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=recv, selector=name_tok.value,
                selector_span=self._span_of(name_tok),
                args=args, keyargs=keyargs, trailing_blocks=blocks,
                span=Span(
                    recv.span.start_line, recv.span.start_col,
                    self.tokens[self.pos - 1].end_line,
                    self.tokens[self.pos - 1].end_col,
                ),
                has_splat=has_splat,
            )
        # bare `recv.name` getter; may have trailing block — but a `{` at
        # col 0 on a later line is a new top-level unit.
        blocks: list[Block] = []
        if not self._is_new_toplevel_unit(name_tok.end_line):
            blocks = self._parse_trailing_blocks()
        end_l = name_tok.end_line
        end_c = name_tok.end_col
        if blocks:
            end_l = blocks[-1].span.end_line
            end_c = blocks[-1].span.end_col
        return MethodCall(
            receiver=recv, selector=name_tok.value,
            selector_span=self._span_of(name_tok),
            args=[], keyargs=[], trailing_blocks=blocks,
            span=Span(recv.span.start_line, recv.span.start_col, end_l, end_c),
        )

    def _parse_trailing_blocks(self) -> list[Block]:
        blocks: list[Block] = []
        while self._at(TK.LCURLY) or self._at(TK.HASHCURLY):
            blocks.append(self._parse_block())
        return blocks

    # --- primary --------------------------------------------------------------

    def _parse_primary(self) -> Expr:
        t = self._cur()

        if t.kind == TK.INTEGER:
            self.pos += 1
            # `2pi` -> float
            if self._at(TK.PI):
                pt = self._cur()
                self.pos += 1
                return FloatLit(t.value + "pi", Span(t.line, t.col, pt.end_line, pt.end_col))
            return IntLit(t.value, self._span_of(t))
        if t.kind == TK.FLOAT:
            self.pos += 1
            # Concatenate `1.5pi` -> single float
            if self._at(TK.PI):
                pt = self._cur()
                self.pos += 1
                return FloatLit(t.value + "pi", Span(t.line, t.col, pt.end_line, pt.end_col))
            return FloatLit(t.value, self._span_of(t))
        if t.kind == TK.PI:
            self.pos += 1
            return FloatLit("pi", self._span_of(t))
        if t.kind == TK.INF:
            self.pos += 1
            return FloatLit("inf", self._span_of(t))
        if t.kind == TK.STRING:
            self.pos += 1
            return StringLit(t.value, self._span_of(t))
        if t.kind == TK.SYMBOL:
            self.pos += 1
            return SymbolLit(t.value, self._span_of(t))
        if t.kind == TK.CHAR:
            self.pos += 1
            return CharLit(t.value, self._span_of(t))
        if t.kind == TK.NIL:
            self.pos += 1
            return NilLit(self._span_of(t))
        if t.kind == TK.TRUE:
            self.pos += 1
            return BoolLit(True, self._span_of(t))
        if t.kind == TK.FALSE:
            self.pos += 1
            return BoolLit(False, self._span_of(t))
        if t.kind == TK.CURRYARG:
            self.pos += 1
            return CurryArg(self._span_of(t))
        if t.kind == TK.PRIMITIVENAME:
            # bare _foo in expression position (rare; usually only in method body
            # at the very start). Treat as a name reference.
            self.pos += 1
            return Name(t.value, self._span_of(t))

        if t.kind == TK.TILDE:
            self.pos += 1
            nt = self._expect(TK.NAME, "name after '~'")
            return EnvirGet(
                name=nt.value, name_span=self._span_of(nt),
                span=Span(t.line, t.col, nt.end_line, nt.end_col),
            )

        if t.kind == TK.LCURLY or t.kind == TK.HASHCURLY:
            return self._parse_block()

        if t.kind == TK.LPAREN:
            return self._parse_paren_expr()

        if t.kind == TK.LBRACK:
            return self._parse_array_literal()

        if t.kind == TK.HASH:
            return self._parse_lit_list_or_hash()

        if t.kind == TK.CLASSNAME:
            return self._parse_classname_primary()

        if t.kind == TK.NAME or t.kind == TK.WHILE:
            return self._parse_name_primary()

        if t.kind == TK.KEYBINOP:
            # bare keyword in expression position is unusual, but tolerate it
            self.pos += 1
            return Name(t.value.rstrip(":"), self._span_of(t))

        if t.kind == TK.EOF:
            self._error(t, "unexpected end of input")
            raise _ParseError()

        self._error(t, f"unexpected token {t.kind.name} ({t.value!r})")
        # Don't lose forward progress
        self.pos += 1
        raise _ParseError()

    def _parse_block(self) -> Block:
        start = self._cur()
        is_closed = start.kind == TK.HASHCURLY
        self.pos += 1  # { or #{
        args = self._parse_optional_argdecls()
        var_groups: list[VarDeclGroup] = []
        while self._at(TK.VAR):
            var_groups.append(self._parse_var_decl_group())
        # list-comprehension generator: `{ : expr, qual1, qual2 }` or `{ ; ... }`
        if self._at(TK.COLON) or (self._at(TK.SEMI) and not var_groups):
            self.pos += 1
            body: list[Expr] = []
            while not self._at(TK.RCURLY, TK.EOF):
                if self._at(TK.VAR):
                    self._parse_var_decl_group()
                    continue
                if self._at(TK.COLON):
                    self.pos += 1
                    if self._at(TK.WHILE):  # `:while expr`
                        self.pos += 1
                if self._at(TK.RCURLY):
                    break
                # `name <- expr` or `name name <- expr` (two-name destructuring)
                if self._at(TK.NAME) and self._peek(1).kind == TK.LEFTARROW:
                    self.pos += 2  # skip name and <-
                    body.append(self._parse_expr())
                elif (self._at(TK.NAME) and self._peek(1).kind == TK.NAME
                      and self._peek(2).kind == TK.LEFTARROW):
                    self.pos += 3
                    body.append(self._parse_expr())
                else:
                    body.append(self._parse_expr())
                if not self._eat(TK.COMMA):
                    break
            self._expect(TK.RCURLY, "'}'")
            return Block(args=args, var_groups=var_groups, body=body,
                         span=self._span_from(start), is_closed=is_closed)
        body = self._parse_block_body_until(TK.RCURLY)
        self._expect(TK.RCURLY, "'}'")
        return Block(args=args, var_groups=var_groups, body=body,
                     span=self._span_from(start), is_closed=is_closed)

    def _parse_paren_expr(self) -> Expr:
        start = self._cur()
        self.pos += 1  # (
        if self._at(TK.RPAREN):
            # `()` is an empty Event literal in sclang
            self.pos += 1
            return DynDict(pairs=[], span=self._span_from(start))
        # `( var x; expr; expr )` — top-level paren block with declarations
        if self._at(TK.VAR, TK.ARG):
            return self._parse_paren_block(start)
        # `(: ...)` — generator-style range (rare in source code)
        if self._at(TK.COLON):
            self.pos += 1
            inner = self._parse_expr()
            self._expect(TK.RPAREN, "')'")
            return Paren(inner=inner, span=self._span_from(start))
        # `(.. end)` — open-start range
        if self._at(TK.DOTDOT):
            self.pos += 1
            end = self._parse_expr()
            self._expect(TK.RPAREN, "')'")
            return Paren(inner=end, span=self._span_from(start))
        # dict literal beginning with `key:` or `'sym': value` etc.
        if self._at(TK.KEYBINOP):
            return self._parse_dict_literal_after_lparen(start)
        first = self._parse_expr()
        if self._at(TK.COLON):
            # `(expr: expr, ...)` — dict literal with arbitrary key
            self.pos += 1
            val = self._parse_expr()
            pairs: list[tuple[Expr, Expr]] = [(first, val)]
            while self._eat(TK.COMMA):
                if self._at(TK.RPAREN):
                    break
                if self._at(TK.KEYBINOP):
                    kt = self._cur()
                    self.pos += 1
                    key2 = SymbolLit("\\" + kt.value.rstrip(":"), self._span_of(kt))
                    pairs.append((key2, self._parse_expr()))
                    continue
                k2 = self._parse_expr()
                self._expect(TK.COLON, "':' between key and value")
                v2 = self._parse_expr()
                pairs.append((k2, v2))
            self._expect(TK.RPAREN, "')'")
            return DynDict(pairs=pairs, span=self._span_from(start))
        # arithmetic series forms inside parens:
        #   (a..)         (a..b)         (a..b)
        #   (a, b..)      (a, b..c)
        if self._at(TK.DOTDOT):
            self.pos += 1
            if self._at(TK.RPAREN):
                self.pos += 1
                return Paren(inner=first, span=self._span_from(start))
            end = self._parse_expr()
            self._expect(TK.RPAREN, "')'")
            return Paren(inner=end, span=self._span_from(start))
        if self._at(TK.COMMA):
            self.pos += 1
            second = self._parse_expr()
            if self._at(TK.DOTDOT):
                self.pos += 1
                if self._at(TK.RPAREN):
                    self.pos += 1
                    return Paren(inner=second, span=self._span_from(start))
                end = self._parse_expr()
                self._expect(TK.RPAREN, "')'")
                return Paren(inner=end, span=self._span_from(start))
            # not a range — fall through; this is unusual in practice
            self._expect(TK.RPAREN, "')'")
            return Paren(inner=first, span=self._span_from(start))
        # `(expr; expr; expr)` — semicolon-separated expressions inside parens
        # form a Smalltalk-style sequence. Treat as a Block-like expression
        # (Paren wrapping the body) so the linter walks all statements.
        if self._at(TK.SEMI):
            stmts: list[Expr] = [first]
            while self._eat(TK.SEMI):
                if self._at(TK.RPAREN):
                    break
                stmts.append(self._parse_expr())
            self._expect(TK.RPAREN, "')'")
            return Block(
                args=None, var_groups=[], body=stmts,
                span=self._span_from(start), is_closed=False,
            )
        if self._at(TK.RPAREN):
            self.pos += 1
            return Paren(inner=first, span=self._span_from(start))
        self._error(self._cur(), "expected ')'")
        return Paren(inner=first, span=self._span_from(start))

    def _parse_paren_block(self, start: Token) -> Block:
        args = self._parse_optional_argdecls()
        var_groups: list[VarDeclGroup] = []
        while self._at(TK.VAR):
            var_groups.append(self._parse_var_decl_group())
        body = self._parse_block_body_until(TK.RPAREN)
        self._expect(TK.RPAREN, "')'")
        return Block(
            args=args,
            var_groups=var_groups,
            body=body,
            span=self._span_from(start),
            is_closed=False,
        )

    def _parse_dict_literal_after_lparen(self, start: Token) -> DynDict:
        pairs: list[tuple[Expr, Expr]] = []
        while not self._at(TK.RPAREN, TK.EOF):
            if self._at(TK.KEYBINOP):
                key_tok = self._cur()
                self.pos += 1
                key = SymbolLit("\\" + key_tok.value.rstrip(":"), self._span_of(key_tok))
                val = self._parse_expr()
                pairs.append((key, val))
            else:
                key = self._parse_expr()
                self._expect(TK.COLON, "':' between key and value")
                val = self._parse_expr()
                pairs.append((key, val))
            if not self._eat(TK.COMMA):
                break
        self._expect(TK.RPAREN, "')'")
        return DynDict(pairs=pairs, span=self._span_from(start))

    def _parse_array_literal(self) -> DynList:
        start = self._cur()
        self.pos += 1  # [
        elems: list[Expr] = []
        while not self._at(TK.RBRACK, TK.EOF):
            if self._at(TK.KEYBINOP):
                key_tok = self._cur()
                self.pos += 1
                elems.append(SymbolLit("\\" + key_tok.value.rstrip(":"), self._span_of(key_tok)))
                val = self._parse_array_element()
                elems.append(val)
            else:
                e = self._parse_array_element()
                elems.append(e)
                if self._at(TK.COLON):
                    self.pos += 1
                    v = self._parse_array_element()
                    elems.append(v)
            if not self._eat(TK.COMMA):
                break
        self._expect(TK.RBRACK, "']'")
        return DynList(elems=elems, span=self._span_from(start))

    def _parse_array_element(self) -> Expr:
        """Parse one array element. Like `_parse_exprseq_value` but warns when
        a `;`-separated sequence is used inside an array literal — sclang
        evaluates each in order and keeps only the last value, so
        `[1, 2; 3, 4]` actually yields `[1, 3, 4]`, which is almost always a
        typo for `[1, 2, 3, 4]`."""
        first = self._parse_expr()
        if self._at(TK.SEMI):
            nxt = self._peek(1)
            if nxt.kind in (TK.RBRACK, TK.COMMA):
                # trailing `;` before separator — accept silently
                self.pos += 1
                return first
            semi_tok = self._cur()
            self._error(
                semi_tok,
                "';' inside an array literal: only the LAST value is kept "
                "(did you mean ',' between elements?)",
                severity="warning",
                code="array-semi",
            )
            self.pos += 1
            last = self._parse_expr()
            while self._at(TK.SEMI):
                nxt2 = self._peek(1)
                if nxt2.kind in (TK.RBRACK, TK.COMMA):
                    self.pos += 1
                    break
                self.pos += 1
                last = self._parse_expr()
            return last
        return first

    def _parse_lit_list_or_hash(self) -> Expr:
        start = self._cur()
        self.pos += 1  # #
        if self._at(TK.LBRACK):
            self.pos += 1
            elems: list[Expr] = []
            while not self._at(TK.RBRACK, TK.EOF):
                e = self._parse_expr()
                elems.append(e)
                if not self._eat(TK.COMMA):
                    break
            self._expect(TK.RBRACK, "']'")
            return LitList(elems=elems, classname=None, span=self._span_from(start))
        if self._at(TK.CLASSNAME):
            cn = self._cur()
            self.pos += 1
            self._expect(TK.LBRACK, "'['")
            elems = []
            while not self._at(TK.RBRACK, TK.EOF):
                e = self._parse_expr()
                elems.append(e)
                if not self._eat(TK.COMMA):
                    break
            self._expect(TK.RBRACK, "']'")
            return LitList(elems=elems, classname=cn.value, span=self._span_from(start))
        # `#name = ...` multi-assign — already handled in _parse_assign
        self._error(start, "expected '[' or class name after '#'")
        raise _ParseError()

    def _parse_classname_primary(self) -> Expr:
        start = self._cur()
        cn_tok = self._cur()
        self.pos += 1
        cn = ClassName(cn_tok.value, self._span_of(cn_tok))
        # `Class[...]` -> typed array literal
        if self._at(TK.LBRACK):
            self.pos += 1
            elems: list[Expr] = []
            while not self._at(TK.RBRACK, TK.EOF):
                e = self._parse_expr()
                elems.append(e)
                if not self._eat(TK.COMMA):
                    break
            self._expect(TK.RBRACK, "']'")
            return DynList(elems=elems, classname=cn_tok.value, span=self._span_from(start))
        # `Class(args)` -> Class.new(args)
        if self._at(TK.LPAREN):
            self.pos += 1
            args, keyargs, has_splat = self._parse_call_args_until(TK.RPAREN)
            self._expect(TK.RPAREN, "')'")
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=cn, selector="new",
                selector_span=self._span_of(cn_tok),
                args=args, keyargs=keyargs, trailing_blocks=blocks,
                span=self._span_from(start),
                implicit_receiver=False,
                has_splat=has_splat,
            )
        # `Class { block }` -> Class.new with block arg
        if self._at(TK.LCURLY) or self._at(TK.HASHCURLY):
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=cn, selector="new",
                selector_span=self._span_of(cn_tok),
                args=[], keyargs=[], trailing_blocks=blocks,
                span=self._span_from(start),
                implicit_receiver=False,
            )
        return cn

    def _parse_name_primary(self) -> Expr:
        start = self._cur()
        nt = self._cur()
        self.pos += 1
        name = nt.value
        # `name(args)` -> implicit-receiver call. But a `(` at col 0 on a
        # later line is the start of a new top-level block.
        if self._at(TK.LPAREN) and not self._is_new_toplevel_unit(nt.end_line):
            self.pos += 1
            args, keyargs, has_splat = self._parse_call_args_until(TK.RPAREN)
            self._expect(TK.RPAREN, "')'")
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=None, selector=name,
                selector_span=self._span_of(nt),
                args=args, keyargs=keyargs, trailing_blocks=blocks,
                span=self._span_from(start),
                implicit_receiver=True,
                has_splat=has_splat,
            )
        # `name { block } { block }` -> implicit-receiver call with block args
        if (self._at(TK.LCURLY) or self._at(TK.HASHCURLY)) and not self._is_new_toplevel_unit(nt.end_line):
            blocks = self._parse_trailing_blocks()
            return MethodCall(
                receiver=None, selector=name,
                selector_span=self._span_of(nt),
                args=[], keyargs=[], trailing_blocks=blocks,
                span=self._span_from(start),
                implicit_receiver=True,
            )
        if name in PSEUDOVAR_NAMES:
            return PseudoVar(name=name, span=self._span_of(nt))
        return Name(name=name, span=self._span_of(nt))

    # --- call arg parsing ----------------------------------------------------

    def _parse_call_args_until(
        self, ender: TK
    ) -> tuple[list[Expr], list[KeyArg], bool]:
        args: list[Expr] = []
        keyargs: list[KeyArg] = []
        has_splat = False
        if self._at(ender):
            return args, keyargs, has_splat
        while True:
            if self._at(TK.KEYBINOP):
                kt = self._cur()
                self.pos += 1
                val = self._parse_exprseq_value()
                keyargs.append(KeyArg(
                    name=kt.value.rstrip(":"),
                    name_span=self._span_of(kt),
                    value=val,
                ))
            elif self._at(TK.BINOP) and self._cur().value == "*":
                # `*list` splat
                self.pos += 1
                has_splat = True
                args.append(self._parse_exprseq_value())
            else:
                args.append(self._parse_exprseq_value())
            if not self._eat(TK.COMMA):
                break
            if self._at(ender):
                break
        return args, keyargs, has_splat

    def _parse_exprseq_value(self) -> Expr:
        """Parse an `exprseq`: one or more `;`-separated exprs. Returns the
        last expression. Allows trailing `;`."""
        last = self._parse_expr()
        while self._at(TK.SEMI):
            # Don't consume the SEMI if it's clearly the end of a stmt at our
            # caller's level; we need to look one ahead. We're called from arg
            # parsing where comma or close-bracket follow, so SEMI is internal.
            # peek what's after
            nxt = self._peek(1)
            if nxt.kind in (TK.RPAREN, TK.RBRACK, TK.COMMA):
                # trailing semi
                self.pos += 1
                break
            self.pos += 1  # consume ;
            last = self._parse_expr()
        return last

    def _parse_arglist_or_range(self) -> tuple[list[Expr], bool]:
        """Parse what's inside `[ ... ]`. Returns (args, is_range)."""
        args: list[Expr] = []
        is_range = False
        if self._at(TK.RBRACK):
            return args, is_range
        # support leading DOTDOT: `[..end]`
        if self._at(TK.DOTDOT):
            is_range = True
            self.pos += 1
            args.append(self._parse_expr())
            return args, is_range
        first = self._parse_expr()
        args.append(first)
        if self._at(TK.DOTDOT):
            is_range = True
            self.pos += 1
            if not self._at(TK.RBRACK):
                args.append(self._parse_expr())
            return args, is_range
        while self._eat(TK.COMMA):
            if self._at(TK.RBRACK):
                break
            e = self._parse_expr()
            args.append(e)
            if self._at(TK.DOTDOT):
                is_range = True
                self.pos += 1
                if not self._at(TK.RBRACK):
                    args.append(self._parse_expr())
                return args, is_range
        return args, is_range

    def _build_indexed_range(self, recv: Expr, args: list[Expr]) -> IndexCall:
        # We collapse range index into a regular IndexCall — sufficient for
        # linter purposes.
        end_l = self.tokens[self.pos - 1].end_line
        end_c = self.tokens[self.pos - 1].end_col
        return IndexCall(
            receiver=recv, args=args,
            span=Span(recv.span.start_line, recv.span.start_col, end_l, end_c),
        )


def parse(source: str, filename: str = "<input>") -> tuple[Program, list[Diagnostic]]:
    p = Parser(source, filename)
    prog = p.parse()
    return prog, p.diagnostics
