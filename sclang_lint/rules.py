"""Lint rules.

Walks the AST built by `parser.py`, tracks variable scopes, and produces
diagnostics. Class-library metadata is consumed via `symbols.ClassLibrary` for
the medium-difficulty rules (unknown class, unknown method, etc).
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field

from .ast import (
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
from .parser import Diagnostic
from .symbols import ClassLibrary


@dataclass
class _Symbol:
    name: str
    decl_span: Span
    kind: str            # "arg" | "local" | "instvar" | "classvar" | "const"
    used: bool = False
    initialized: bool = False  # has a default or has been written to
    written: bool = False
    inferred_class: str | None = None  # best-effort inferred runtime class


@dataclass
class _Scope:
    parent: "_Scope | None"
    symbols: dict[str, _Symbol] = field(default_factory=dict)
    # The AST node this scope corresponds to ("block", "method").
    kind: str = "block"

    def lookup_local(self, name: str) -> _Symbol | None:
        return self.symbols.get(name)

    def lookup(self, name: str) -> _Symbol | None:
        s = self.symbols.get(name)
        if s is not None:
            return s
        if self.parent is not None:
            return self.parent.lookup(name)
        return None


class _Linter:
    def __init__(
        self,
        program: Program,
        diagnostics: list[Diagnostic],
        library: ClassLibrary,
        check_methods: bool = True,
    ) -> None:
        self.program = program
        self.diags = diagnostics
        self.lib = library
        self.check_methods = check_methods
        self._scope: _Scope | None = None
        # Stack of (class_name, is_class_method) for `this`/`super` inside methods
        self._method_class_stack: list[tuple[str, bool]] = []
        # Environment variables assigned *anywhere* in this file. Collected in
        # a pre-pass so forward references (`~foo` defined below the read)
        # don't false-positive.
        self._envir_assigned: set[str] = set()
        # If True, the file uses dynamic environment manipulation (envirPut,
        # currentEnvironment, topEnvironment, ...) and the envir-var rule is
        # disabled for that file — we can't track assignments made through
        # computed symbols.
        self._envir_dynamic: bool = False

    # --- diagnostic helper ----------------------------------------------------

    def _diag(
        self, span: Span, msg: str, code: str, severity: str = "warning"
    ) -> None:
        self.diags.append(
            Diagnostic(
                line=span.start_line,
                col=span.start_col,
                end_line=span.end_line,
                end_col=span.end_col,
                message=msg,
                severity=severity,
                code=code,
            )
        )

    def _did_you_mean(self, name: str, pool) -> str:
        """Return a ' (did you mean 'X'?)' suffix, or an empty string if no
        close match was found. `pool` is any iterable of candidate names."""
        # 0.6 is difflib's default and catches the common typo patterns
        # (SImOsc → SinOsc, bsu → bus, postlm → postln). It occasionally
        # suggests something unrelated, but a best-effort hint is better
        # than no hint.
        matches = difflib.get_close_matches(name, list(pool), n=1, cutoff=0.6)
        if not matches:
            return ""
        return f" (did you mean '{matches[0]}'?)"

    # --- scope helpers --------------------------------------------------------

    def _push(self, kind: str = "block") -> _Scope:
        self._scope = _Scope(parent=self._scope, kind=kind)
        return self._scope

    def _pop(self) -> None:
        assert self._scope is not None
        scope = self._scope
        self._scope = scope.parent
        args = [sym for sym in scope.symbols.values() if sym.kind == "arg"]
        last_read = max((i for i, sym in enumerate(args) if sym.used), default=0)
        # sclang has no name for an unused argument (`_x` lexes as a primitive),
        # so an argument before the last read one keeps its position.
        placeholders = {sym.name for sym in args[:last_read]}
        # report unused locals/args declared at this scope
        for sym in scope.symbols.values():
            if sym.used:
                continue
            if sym.kind == "arg":
                if sym.name in placeholders:
                    continue
                self._diag(
                    sym.decl_span,
                    f"unused argument '{sym.name}'",
                    code="unused-arg",
                    severity="warning",
                )
            elif sym.kind == "local":
                self._diag(
                    sym.decl_span,
                    f"unused local variable '{sym.name}'",
                    code="unused-var",
                    severity="warning",
                )

    def _declare(self, name: str, span: Span, kind: str, initialized: bool) -> None:
        assert self._scope is not None
        existing = self._scope.lookup_local(name)
        if existing is not None:
            # Different kinds (e.g. instvar shadowing a classvar) are tolerated
            # by sclang; only flag duplicates within the same kind.
            if existing.kind == kind:
                self._diag(
                    span,
                    f"duplicate {existing.kind} declaration of '{name}'",
                    code="duplicate-decl",
                    severity="error",
                )
                return
            # Different kind: replace so subsequent reads resolve to the new one
            self._scope.symbols[name] = _Symbol(
                name=name, decl_span=span, kind=kind, initialized=initialized
            )
            return
        # shadow check: same name in any outer (block) scope
        outer = self._scope.parent
        while outer is not None:
            sym = outer.lookup_local(name)
            if sym is not None and sym.kind in ("arg", "local"):
                self._diag(
                    span,
                    f"'{name}' shadows outer {sym.kind} declared at "
                    f"{sym.decl_span.start_line + 1}:{sym.decl_span.start_col + 1}",
                    code="shadowed",
                    severity="warning",
                )
                break
            outer = outer.parent
        self._scope.symbols[name] = _Symbol(
            name=name, decl_span=span, kind=kind, initialized=initialized
        )

    def _read(self, name: str, span: Span) -> _Symbol | None:
        assert self._scope is not None
        sym = self._scope.lookup(name)
        if sym is None:
            return None
        sym.used = True
        if not sym.initialized and not sym.written:
            self._diag(
                span,
                f"'{name}' may be read before being assigned",
                code="read-before-write",
                severity="warning",
            )
        return sym

    def _write(self, name: str, span: Span) -> _Symbol | None:
        assert self._scope is not None
        sym = self._scope.lookup(name)
        if sym is None:
            self._report_undefined_write(name, span)
            return None
        # Assignment counts as a reference — a variable that's declared and
        # written to shouldn't be reported as unused. (Dead-store detection,
        # i.e. "assigned but never read", is a separate concern we don't do.)
        sym.used = True
        sym.written = True
        sym.initialized = True
        return sym

    def _report_undefined_write(self, name: str, span: Span) -> None:
        if name in PSEUDOVAR_NAMES:
            return
        # Inside a class method, a bare name can be an instvar / classvar /
        # implicit-receiver setter; we can't tell without full resolution.
        if self._method_class_stack:
            return
        # sclang pre-declares a..z as Interpreter instance vars.
        if len(name) == 1 and "a" <= name <= "z":
            return
        if self.lib.has_class(name):
            return
        pool: set[str] = set()
        s = self._scope
        while s is not None:
            pool.update(s.symbols.keys())
            s = s.parent
        pool.update(self._envir_assigned)
        suggestion = self._did_you_mean(name, pool)
        self._diag(
            span,
            f"assignment to undefined variable '{name}'" + suggestion,
            code="undefined-var",
            severity="warning",
        )

    # --- entry point ----------------------------------------------------------

    def run(self) -> None:
        self._collect_envir_assignments()
        for c in self.program.classes:
            self._lint_class(c)
        for ce in self.program.extensions:
            self._lint_class_ext(ce)
        if self.program.interpreter is not None:
            self._lint_interpreter(self.program.interpreter)

    _DYNAMIC_ENVIR_PSEUDOVARS = {"currentEnvironment", "topEnvironment"}
    _DYNAMIC_ENVIR_METHODS = {"envirPut", "envirGet", "use", "push", "pop"}

    def _collect_envir_assignments(self) -> None:
        """Pre-walk the whole program and record every `~name = ...` left-hand
        side, so the `undefined-envir-var` rule can catch reads of envir
        vars that were never assigned anywhere in the file.

        Also detects dynamic environment manipulation (envirPut, push/pop,
        references to currentEnvironment/topEnvironment); if any is found,
        the envir-var rule is disabled for the whole file because we can't
        track assignments made through computed symbols."""

        def walk(node: object) -> None:
            if node is None:
                return
            if isinstance(node, EnvirSet):
                self._envir_assigned.add(node.name)
            elif isinstance(node, PseudoVar):
                if node.name in self._DYNAMIC_ENVIR_PSEUDOVARS:
                    self._envir_dynamic = True
            elif isinstance(node, MethodCall):
                if node.selector in self._DYNAMIC_ENVIR_METHODS:
                    self._envir_dynamic = True
            if hasattr(node, "__dict__"):
                for v in vars(node).values():
                    if isinstance(v, list):
                        for item in v:
                            walk(item)
                    elif isinstance(v, tuple):
                        for item in v:
                            walk(item)
                    else:
                        walk(v)

        for c in self.program.classes:
            for m in c.methods:
                for stmt in m.body:
                    walk(stmt)
        for ce in self.program.extensions:
            for m in ce.methods:
                for stmt in m.body:
                    walk(stmt)
        if self.program.interpreter is not None:
            for stmt in self.program.interpreter.body:
                walk(stmt)

    # --- class / method walks -------------------------------------------------

    def _lint_class(self, c: ClassDef) -> None:
        if c.parent is not None and not self.lib.has_class(c.parent):
            if self.lib.classes:  # only complain if we actually loaded a library
                self._diag(
                    c.parent_span or c.span,
                    f"unknown parent class '{c.parent}'",
                    code="unknown-class",
                    severity="warning",
                )
        # collect class-level symbol names so methods can resolve them
        class_scope = self._push(kind="class")
        for vg in c.classvar_groups:
            self._declare_var_group(vg)
        for m in c.methods:
            self._lint_method(m, class_name=c.name)
        # don't report unused on class-level "var" — the linter has no view of
        # external accessors; just discard the class scope without warning
        self._scope = class_scope.parent

    def _lint_class_ext(self, ce: ClassExt) -> None:
        if not self.lib.has_class(ce.name) and self.lib.classes:
            self._diag(
                ce.name_span,
                f"extending unknown class '{ce.name}'",
                code="unknown-class",
                severity="warning",
            )
        for m in ce.methods:
            self._lint_method(m, class_name=ce.name)

    def _lint_method(self, m: MethodDef, class_name: str) -> None:
        self._push(kind="method")
        self._method_class_stack.append((class_name, m.is_class))
        try:
            if m.args is not None:
                self._declare_args(m.args)
            for vg in m.var_groups:
                self._declare_var_group(vg)
            self._lint_body_with_return_check(m.body)
        finally:
            self._method_class_stack.pop()
        self._pop()

    def _lint_body_with_return_check(self, body: list[Expr]) -> None:
        """Walk a block/method body. Warns on any statement that follows a
        `^return` — unreachable code."""
        returned_at: int | None = None
        for i, stmt in enumerate(body):
            if returned_at is not None:
                self._diag(
                    stmt.span if hasattr(stmt, "span") else body[returned_at].span,
                    "unreachable code after '^' return",
                    code="unreachable",
                    severity="warning",
                )
                # Report once per block, then keep linting so other rules
                # still see the rest of the body.
                returned_at = None
            self._lint_expr(stmt)
            if isinstance(stmt, Return):
                returned_at = i

    def _lint_interpreter(self, code: InterpreterCode) -> None:
        self._push(kind="block")
        if code.args is not None:
            self._declare_args(code.args)
        for vg in code.var_groups:
            self._declare_var_group(vg)
        self._lint_body_with_return_check(code.body)
        self._pop()

    def _lint_block(self, b: Block) -> None:
        self._push(kind="block")
        if b.args is not None:
            self._declare_args(b.args)
        for vg in b.var_groups:
            self._declare_var_group(vg)
        self._lint_body_with_return_check(b.body)
        self._pop()

    def _declare_args(self, args: ArgList) -> None:
        for a in args.args:
            self._declare(a.name, a.name_span, kind="arg", initialized=True)
            if a.default is not None:
                self._lint_expr(a.default)

    def _declare_var_group(self, vg: VarDeclGroup) -> None:
        for d in vg.decls:
            kind = {
                "var": "local" if self._scope and self._scope.kind != "class" else "instvar",
                "classvar": "classvar",
                "const": "const",
            }.get(vg.kind, "local")
            self._declare(d.name, d.name_span, kind=kind, initialized=d.default is not None)
            if d.default is not None:
                # Only locals get static type tracking — instance vars can be
                # reassigned across methods and we don't have flow analysis
                # that would keep the type sound.
                if kind == "local":
                    inferred = self._infer_class_of(d.default)
                    if inferred is not None and self._scope is not None:
                        sym = self._scope.lookup_local(d.name)
                        if sym is not None:
                            sym.inferred_class = inferred
                self._lint_expr(d.default)

    def _infer_class_of(self, e: Expr | None) -> str | None:
        """Best-effort static class for an expression. Conservative — returns
        None unless we're sure."""
        if e is None:
            return None
        guess = self._guess_receiver_class(e)
        if guess is not None:
            return guess
        # `Class.new(...)` / `Class(args)` -> instance of Class
        if isinstance(e, MethodCall) and e.selector == "new" and isinstance(e.receiver, ClassName):
            return e.receiver.name
        return None

    # --- expression walk ------------------------------------------------------

    def _lint_expr(self, e: Expr | None) -> None:
        if e is None:
            return
        t = type(e)
        if t in (IntLit, FloatLit, StringLit, SymbolLit, CharLit, NilLit, BoolLit, CurryArg):
            return
        if t is Name:
            self._lint_name(e)  # type: ignore[arg-type]
            return
        if t is ClassName:
            self._lint_classname(e)  # type: ignore[arg-type]
            return
        if t is PseudoVar:
            return
        if t is EnvirGet:
            self._lint_envir_get(e)  # type: ignore[arg-type]
            return
        if t is EnvirSet:
            self._lint_expr(e.value)  # type: ignore[attr-defined]
            return
        if t is Assign:
            self._lint_assign(e)  # type: ignore[arg-type]
            return
        if t is MultiAssign:
            self._lint_expr(e.value)  # type: ignore[attr-defined]
            for n, sp in e.names:  # type: ignore[attr-defined]
                self._write(n, sp)
            if e.rest is not None:  # type: ignore[attr-defined]
                self._write(e.rest[0], e.rest[1])  # type: ignore[attr-defined]
            return
        if t is MethodCall:
            self._lint_method_call(e)  # type: ignore[arg-type]
            return
        if t is Setter:
            self._lint_setter(e)  # type: ignore[arg-type]
            return
        if t is IndexCall:
            self._lint_expr(e.receiver)  # type: ignore[attr-defined]
            for a in e.args:  # type: ignore[attr-defined]
                self._lint_expr(a)
            return
        if t is IndexAssign:
            self._lint_expr(e.receiver)  # type: ignore[attr-defined]
            for a in e.args:  # type: ignore[attr-defined]
                self._lint_expr(a)
            self._lint_expr(e.value)  # type: ignore[attr-defined]
            return
        if t is BinOp:
            self._lint_expr(e.lhs)  # type: ignore[attr-defined]
            self._lint_expr(e.rhs)  # type: ignore[attr-defined]
            self._lint_expr(e.adverb)  # type: ignore[attr-defined]
            return
        if t is Return:
            self._lint_expr(e.value)  # type: ignore[attr-defined]
            return
        if t is DynList or t is LitList:
            for x in e.elems:  # type: ignore[attr-defined]
                self._lint_expr(x)
            return
        if t is DynDict:
            self._check_dict_duplicate_keys(e)  # type: ignore[arg-type]
            for k, v in e.pairs:  # type: ignore[attr-defined]
                self._lint_expr(k)
                self._lint_expr(v)
            return
        if t is Paren:
            self._lint_expr(e.inner)  # type: ignore[attr-defined]
            return
        if t is Ref:
            self._lint_expr(e.inner)  # type: ignore[attr-defined]
            return
        if t is Block:
            self._lint_block(e)  # type: ignore[arg-type]
            return

    # --- specific node handlers ----------------------------------------------

    def _lint_envir_get(self, e: EnvirGet) -> None:
        # Inside a class method, `~foo` reads from whichever environment is
        # active at call time — usually provided by the caller — so we can't
        # meaningfully check it from the defining file.
        if self._method_class_stack:
            return
        # If the file does dynamic env manipulation we can't track statically,
        # suppress the check entirely for that file.
        if self._envir_dynamic:
            return
        if e.name in self._envir_assigned:
            return
        suggestion = self._did_you_mean(e.name, self._envir_assigned)
        # Replace the plain-name suggestion with a ~-prefixed one.
        if suggestion:
            suggestion = suggestion.replace("'", "'~", 1).replace(
                "'~~", "'~", 1
            )
        self._diag(
            e.name_span,
            f"environment variable '~{e.name}' is read but never assigned "
            f"anywhere in this file (reads of undefined envir vars return nil)"
            + suggestion,
            code="undefined-envir-var",
            severity="warning",
        )

    def _lint_name(self, e: Name) -> None:
        if e.name in PSEUDOVAR_NAMES:
            return
        sym = self._scope.lookup(e.name) if self._scope else None
        if sym is not None:
            sym.used = True
            if not sym.initialized and not sym.written and sym.kind in ("local",):
                self._diag(
                    e.span,
                    f"'{e.name}' may be read before being assigned",
                    code="read-before-write",
                    severity="warning",
                )
            return
        # Name not found in any visible scope.
        if self._method_class_stack:
            # Inside a class method, a bare name can still be an instance
            # var, classvar, or — most commonly — an implicit-receiver method
            # call (`foo` meaning `this.foo`). Too noisy to warn here without
            # full receiver resolution.
            return
        # Interpreter / top-level context. sclang pre-declares `a`..`z` as
        # Interpreter instance vars; everything else has to be a local/arg.
        if len(e.name) == 1 and "a" <= e.name <= "z":
            return
        # If the class library contains a class with this exact name, it's
        # a ClassName token that my lexer miscategorised — don't warn.
        # (Shouldn't happen in practice because classnames are uppercase.)
        if self.lib.has_class(e.name):
            return
        # Gather visible-scope names plus class/envir pools for a suggestion.
        pool: set[str] = set()
        s = self._scope
        while s is not None:
            pool.update(s.symbols.keys())
            s = s.parent
        pool.update(self._envir_assigned)
        suggestion = self._did_you_mean(e.name, pool)
        self._diag(
            e.span,
            f"undefined variable '{e.name}'" + suggestion,
            code="undefined-var",
            severity="warning",
        )

    def _lint_classname(self, e: ClassName) -> None:
        if not self.lib.classes:
            return
        if not self.lib.has_class(e.name):
            suggestion = self._did_you_mean(e.name, self.lib.classes.keys())
            self._diag(
                e.span,
                f"unknown class '{e.name}'" + suggestion,
                code="unknown-class",
                severity="warning",
            )

    def _lint_assign(self, e: Assign) -> None:
        self._lint_expr(e.value)
        sym = self._write(e.name, e.name_span)
        if sym is not None and sym.kind == "local":
            inferred = self._infer_class_of(e.value)
            if inferred is not None:
                sym.inferred_class = inferred
            else:
                sym.inferred_class = None

    def _lint_setter(self, e: Setter) -> None:
        self._lint_expr(e.receiver)
        self._lint_expr(e.value)
        # Could check that recv has a setter `name_` defined; deferred.

    def _check_dict_duplicate_keys(self, d: DynDict) -> None:
        """`(freq: 440, freq: 880)` — later entries silently override earlier
        ones, which is almost always a typo. We can only check literal keys
        (Symbol, String, Integer, etc.)."""
        seen: dict[str, Span] = {}
        for key, _val in d.pairs:
            key_str: str | None = None
            if isinstance(key, SymbolLit):
                key_str = key.value
            elif isinstance(key, StringLit):
                key_str = key.value
            elif isinstance(key, IntLit):
                key_str = key.value
            elif isinstance(key, FloatLit):
                key_str = key.value
            if key_str is None:
                continue
            prev = seen.get(key_str)
            if prev is not None:
                self._diag(
                    key.span,
                    f"duplicate key {key_str} in dict/event literal — "
                    f"the earlier value at "
                    f"{prev.start_line + 1}:{prev.start_col + 1} is overwritten",
                    code="duplicate-dict-key",
                    severity="warning",
                )
            else:
                seen[key_str] = key.span

    # Classes whose `*new` takes a flat, alternating (key, value, key, value, ...)
    # positional argument list. Value is how many leading positional args to
    # skip before the pairs begin — `Pbind(\k, v, \k, v)` has offset 0,
    # `Pmono(name, \k, v, \k, v)` and `Pbindf(pattern, \k, v)` have offset 1.
    # An odd remainder means the trailing key has no value.
    _PAIR_LIST_CLASSES: dict[str, int] = {
        "Pbind": 0,
        "Pmono": 1,
        "PmonoArtic": 1,
        "Pbindf": 1,
    }

    def _check_pair_list_call(self, e: MethodCall) -> None:
        if not isinstance(e.receiver, ClassName):
            return
        offset = self._PAIR_LIST_CLASSES.get(e.receiver.name)
        if offset is None:
            return
        if e.selector != "new":
            return
        if e.keyargs:
            return  # caller is using kwargs, not positional pairs
        if e.has_splat:
            return  # `Pbind(*pairs)` — real arity unknown at lint time
        pair_args = len(e.args) - offset
        if pair_args <= 0:
            return
        if pair_args % 2 == 1:
            last = e.args[-1]
            self._diag(
                last.span if hasattr(last, "span") else e.selector_span,
                f"{e.receiver.name}.new takes alternating (key, value) pairs "
                f"but was given an odd number of pair arguments "
                f"({pair_args}) — the trailing key has no value",
                code="pair-list-odd",
                severity="warning",
            )

    def _check_assignment_in_condition(self, e: MethodCall) -> None:
        # `if(cond, {...}, {...})` — we only check `if` because `while`,
        # `case`, etc. wrap their condition in a block, and binops like `&&`
        # are orthogonal.
        if e.selector != "if":
            return
        cond: Expr | None = None
        if e.receiver is not None:
            # receiver-form `cond.if({...}, {...})` — the condition is the
            # receiver; the args are the branch functions.
            cond = e.receiver
        elif e.args:
            # implicit-receiver form `if(cond, {...}, {...})`.
            cond = e.args[0]
        if cond is None:
            return
        while isinstance(cond, Paren):
            cond = cond.inner
        if isinstance(cond, (Assign, EnvirSet, Setter, IndexAssign)):
            self._diag(
                cond.span,
                "assignment used as condition in 'if' — did you mean '==' instead of '='?",
                code="assign-in-condition",
                severity="warning",
            )

    def _lint_method_call(self, e: MethodCall) -> None:
        self._check_assignment_in_condition(e)
        self._check_pair_list_call(e)
        # Walk children first
        if e.receiver is not None:
            self._lint_expr(e.receiver)
        for a in e.args:
            self._lint_expr(a)
        for k in e.keyargs:
            self._lint_expr(k.value)
        for b in e.trailing_blocks:
            self._lint_block(b)

        if not self.check_methods or not self.lib.classes:
            return

        # `if` is a compiler-inlined control structure: `cond.if({...}, {...})`
        # is dispatched specially regardless of the receiver's type, and the
        # class-library definitions are unreliable for it (`Boolean:if` is an
        # abstract 0-arg stub, while `True:if`/`False:if` carry the real 2-arg
        # signature). Running arity / arg-type checks against those produces
        # bogus warnings, so skip method checks for it entirely.
        if e.selector == "if":
            return

        # Implicit-receiver call `name(...)` — could be a local function value,
        # an instance var that's a function, or a method on `this`.
        if e.implicit_receiver:
            if self._scope and self._scope.lookup(e.selector) is not None:
                # local var holding a function value — fine
                return
            # treat as `this.<selector>` if we're inside a method
            if self._method_class_stack:
                cls, is_class = self._method_class_stack[-1]
                if self._dispatch_known(cls, e.selector, is_class_recv=is_class):
                    return
                # Falls through to "unknown method" warning below.
                self._warn_unknown_method(e.selector, e.selector_span, cls, is_class)
                return
            # top-level: any class implementing it?
            if not self.lib.any_class_implements(e.selector):
                self._diag(
                    e.selector_span,
                    f"no class implements method '{e.selector}'",
                    code="unknown-method",
                    severity="warning",
                )
            return

        # Receiver-bearing call. We can do precise checks only when the
        # receiver class is statically known.
        recv = e.receiver
        if isinstance(recv, ClassName) and self.lib.has_class(recv.name):
            self._check_class_method(recv.name, e)
            return
        if isinstance(recv, PseudoVar) and self._method_class_stack:
            cls, is_class = self._method_class_stack[-1]
            if recv.name == "this":
                if not self.lib.has_class(cls):
                    return
                if not self._dispatch_known(cls, e.selector, is_class_recv=is_class):
                    self._warn_unknown_method(e.selector, e.selector_span, cls, is_class)
                else:
                    if is_class:
                        self._check_class_method(cls, e)
                    else:
                        self._check_instance_method(cls, e)
                return
            if recv.name == "super":
                ci = self.lib.classes.get(cls)
                if ci is not None and ci.parent is not None:
                    parent = ci.parent
                    if not self._dispatch_known(parent, e.selector, is_class_recv=is_class):
                        self._warn_unknown_method(
                            e.selector, e.selector_span, parent, is_class
                        )
                    else:
                        if is_class:
                            self._check_class_method(parent, e)
                        else:
                            self._check_instance_method(parent, e)
                return

        # Receiver is a literal, a typed local, or a known factory call chain
        guess = self._guess_receiver_class(recv)
        if guess is not None:
            if not self._dispatch_known(guess, e.selector, is_class_recv=False):
                self._warn_unknown_method(e.selector, e.selector_span, guess, False)
            else:
                self._check_instance_method(guess, e)
            return

        # Generic receiver: skip the global "no class implements" check.
        # Sclang's `doesNotUnderstand` and Event/Dictionary key access make it
        # too noisy; we keep the check only when the receiver's class is
        # statically known.

    def _guess_receiver_class(self, e: Expr | None) -> str | None:
        if e is None:
            return None
        if isinstance(e, IntLit):
            return "Integer"
        if isinstance(e, FloatLit):
            return "Float"
        if isinstance(e, StringLit):
            return "String"
        if isinstance(e, SymbolLit):
            return "Symbol"
        if isinstance(e, CharLit):
            return "Char"
        if isinstance(e, NilLit):
            return "Nil"
        if isinstance(e, BoolLit):
            return "Boolean"
        if isinstance(e, DynList) or isinstance(e, LitList):
            return "Array"
        if isinstance(e, DynDict):
            return "Event"
        if isinstance(e, Block):
            return "Function"
        if isinstance(e, Name) and self._scope is not None:
            sym = self._scope.lookup(e.name)
            if sym is not None and sym.inferred_class is not None:
                return sym.inferred_class
        if isinstance(e, MethodCall):
            # Conservative factory-method assumption: a class method on `X`
            # (`X.new`, `X.default`, `X.local`, `X.read`, ...) usually returns
            # an instance of `X`. This is the dominant sclang convention and
            # catches chains like `Server.default.someMethod`.
            if isinstance(e.receiver, ClassName) and not self.lib.is_namespace(e.receiver.name):
                return e.receiver.name
        if isinstance(e, Paren):
            return self._guess_receiver_class(e.inner)
        return None

    def _dispatch_known(self, class_name: str, method: str, is_class_recv: bool) -> bool:
        if is_class_recv:
            return self.lib.class_implements_class(class_name, method)
        return self.lib.class_implements_instance(class_name, method)

    def _warn_unknown_method(
        self, method: str, span: Span, class_name: str, is_class_recv: bool
    ) -> None:
        # Don't warn if SOME class implements it — receiver type may be wrong
        # but it's a real selector, so this is too noisy for a default.
        if self.lib.any_class_implements(method):
            return
        # If the class overrides `doesNotUnderstand`, calls are dispatched
        # dynamically — anything goes.
        if self.lib.class_uses_dnu(class_name, is_class_side=is_class_recv):
            return
        side = "class" if is_class_recv else "instance"
        # Suggest similar methods that DO exist on this class's MRO.
        pool: set[str] = set()
        for cls in self.lib._mro(class_name):  # type: ignore[attr-defined]
            if is_class_recv:
                pool.update(cls.class_methods.keys())
            pool.update(cls.inst_methods.keys())
        suggestion = self._did_you_mean(method, pool)
        self._diag(
            span,
            f"no method '{method}' on {side} of {class_name}" + suggestion,
            code="unknown-method",
            severity="warning",
        )

    def _check_instance_method(self, class_name: str, call: MethodCall) -> None:
        """Arity / keyword / getter-with-arg checks for an instance-side call
        whose receiver class is statically known. Caller must have already
        verified the method exists on the class."""
        resolved = self.lib.resolve_instance_method(class_name, call.selector)
        if resolved is None:
            return
        mi, defining_class = resolved
        # Object has lots of generic stub methods (`value`, `do`, `set`,
        # `performList`, etc.) that real classes override with different
        # arities. If the only definition our MRO walk found is on Object and
        # the actual receiver isn't Object itself, we don't have a reliable
        # signature to check against — skip arity/keyword checks. The
        # getter-vs-setter check still runs because it's more specific (it
        # also requires the presence of a matching `_` setter).
        suppress_arity = (defining_class == "Object" and class_name != "Object")
        if not suppress_arity:
            self._check_method_arity(call, mi, class_name, is_class_method=False)
            self._check_arg_types(class_name, call, mi)
        self._check_getter_call_with_arg(call, class_name, is_class_recv=False)

    def _check_class_method(self, class_name: str, call: MethodCall) -> None:
        mi = self.lib.get_class_method(class_name, call.selector)
        if mi is None:
            if call.selector in self.lib._object_method_names:  # type: ignore[attr-defined]
                return
            if self.lib.class_uses_dnu(class_name, is_class_side=True):
                return
            if not self.lib.any_class_implements(call.selector):
                self._diag(
                    call.selector_span,
                    f"no class method '{call.selector}' on {class_name}",
                    code="unknown-method",
                    severity="warning",
                )
            return
        self._check_method_arity(call, mi, class_name, is_class_method=True)
        self._check_arg_types(class_name, call, mi)

    # UGen constructors (`.ar`, `.kr`, `.ir`, `.new`) only ever take values
    # that can end up in the ugen graph: numbers, other UGens, Refs, arrays
    # thereof, or things that are already multichannel-expanded. Strings,
    # symbols, chars, and function literals are never valid as inputs. This
    # is a conservative "negative type" check — we only flag the cases we're
    # certain about.
    # Only one type slot is enforced: a parameter whose declared default is a
    # number cannot legitimately receive a String/Symbol/Char/Function literal.
    # Reverse checks (number literal passed to a symbol/string/bool param)
    # were dropped because sclang has common idioms where the same parameter
    # accepts multiple types — e.g. `Condition(test = false)` happily takes a
    # predicate function, `Env.asr(..., curve = 1)` accepts `\sin`, etc. The
    # strict "numeric means numeric" rule fires on the real bugs
    # (`SinOsc.ar("asd")`, `Synth.set("freq", 440)`, etc.) with zero false
    # positives on the stock class library.
    _FORBIDDEN_BY_PARAM_TYPE: dict[str, dict[type, str]] = {
        "number": {
            StringLit: "String",
            SymbolLit: "Symbol",
            CharLit: "Char",
            Block: "Function",
        },
    }

    _INFERRED_CLASS_TO_LITERAL_KIND: dict[str, str] = {
        "String": "String",
        "Symbol": "Symbol",
        "Char": "Char",
        "Function": "Function",
        "Integer": "Integer",
        "Float": "Float",
        "Boolean": "Boolean",
    }

    # Parameters whose declared default is numeric but which are idiomatically
    # polymorphic in sclang (accept numbers OR symbols). Checked as a plain
    # name match.
    _POLYMORPHIC_PARAM_NAMES = {
        "curve",   # Env curves: `-4.0`, `\sin`, `\lin`, `\exp`
    }

    def _check_arg_types(self, class_name: str, call: MethodCall, mi) -> None:
        """Enforce parameter-type expectations for a method whose `mi` we
        looked up in the class library. The argTypes entries come from the
        declared defaults in the class definition — `freq = 440` → number,
        `warp = \\lin` → symbol, etc. The check is bidirectional and covers
        class methods and instance methods equally."""
        if mi is None or not mi.arg_types:
            return
        if mi.arg_names and mi.arg_names[0] == "this":
            param_names = mi.arg_names[1:]
            param_types = mi.arg_types[1:]
        else:
            param_names = mi.arg_names
            param_types = mi.arg_types
        name_to_type = dict(zip(param_names, param_types))
        for idx, arg in enumerate(call.args):
            ptype = param_types[idx] if idx < len(param_types) else "any"
            pname = param_names[idx] if idx < len(param_names) else None
            self._check_one_arg_type(class_name, call, arg, ptype, pname, None, idx)
        for ka in call.keyargs:
            ptype = name_to_type.get(ka.name, "any")
            self._check_one_arg_type(
                class_name, call, ka.value, ptype, ka.name, ka.name, None
            )

    def _check_one_arg_type(
        self,
        class_name: str,
        call: MethodCall,
        arg: Expr,
        param_type: str,
        param_name: str | None,
        keyword: str | None,
        pos: int | None,
    ) -> None:
        forbidden = self._FORBIDDEN_BY_PARAM_TYPE.get(param_type)
        if not forbidden:
            return
        if param_name in self._POLYMORPHIC_PARAM_NAMES:
            return
        bad = forbidden.get(type(arg))
        if bad is None and isinstance(arg, Name) and self._scope is not None:
            sym = self._scope.lookup(arg.name)
            if sym is not None and sym.inferred_class:
                kind = self._INFERRED_CLASS_TO_LITERAL_KIND.get(sym.inferred_class)
                if kind is not None:
                    # Check the inferred class against the same forbidden map
                    # by synthesizing a dummy literal type lookup.
                    for lit_type, lit_kind in (
                        (IntLit, "Integer"),
                        (FloatLit, "Float"),
                        (StringLit, "String"),
                        (SymbolLit, "Symbol"),
                        (CharLit, "Char"),
                        (Block, "Function"),
                    ):
                        if lit_kind == kind and lit_type in forbidden:
                            bad = forbidden[lit_type]
                            break
        if bad is None:
            return
        where = f"keyword '{keyword}'" if keyword is not None else f"positional arg {pos}"
        param_label = f" (parameter '{param_name}')" if param_name else ""
        self._diag(
            arg.span if hasattr(arg, "span") else call.selector_span,
            f"{class_name}.{call.selector}: {where}{param_label} is a "
            f"{bad} literal, but the parameter is declared as {param_type}",
            code="bad-arg-type",
            severity="warning",
        )

    def _check_getter_call_with_arg(
        self,
        call: MethodCall,
        class_name: str,
        is_class_recv: bool,
    ) -> None:
        """Catch `thing.value(x)` where the user almost certainly meant
        `thing.value = x`. Fires when the receiver class has a known 0-arg
        instance method `name` AND a 1-arg setter `name_`, and the call
        passes exactly one positional arg with no keywords or block."""
        if is_class_recv:
            return
        if len(call.args) != 1 or call.keyargs or call.trailing_blocks:
            return
        getter = self.lib.get_instance_method(class_name, call.selector)
        if getter is None:
            return
        getter_params = getter.arg_names[1:] if getter.arg_names and getter.arg_names[0] == "this" else getter.arg_names
        if len(getter_params) != 0:
            return
        setter_name = call.selector + "_"
        setter = self.lib.get_instance_method(class_name, setter_name)
        if setter is None:
            return
        self._diag(
            call.selector_span,
            f"'{call.selector}' is a getter on {class_name}; "
            f"did you mean '{call.selector} = ...' (or '{setter_name}(...)')?",
            code="getter-called-with-arg",
            severity="warning",
        )

    def _check_method_arity(
        self,
        call: MethodCall,
        mi,
        class_name: str,
        is_class_method: bool,
    ) -> None:
        # Empty argNames means the dump couldn't introspect the signature
        # (common for primitive-backed or auto-generated accessor methods,
        # e.g. setters produced from `var <>foo;`). We have no reliable
        # parameter info so we skip arity + keyword checks entirely.
        if not mi.arg_names:
            return
        if call.has_splat:
            return
        # First arg is `this`; user-supplied positional args correspond to the
        # remaining parameters.
        params = mi.arg_names[1:] if mi.arg_names[0] == "this" else mi.arg_names
        n_positional = len(call.args)
        max_pos = len(params)
        if mi.var_args:
            # last formal parameter is a vararg — accept anything >= max_pos - 1
            return
        if n_positional > max_pos:
            self._diag(
                call.selector_span,
                f"too many positional arguments to '{call.selector}': "
                f"got {n_positional}, expected at most {max_pos}",
                code="bad-arity",
                severity="warning",
            )
        param_set = set(params)
        for k in call.keyargs:
            if k.name not in param_set:
                self._diag(
                    k.name_span,
                    f"unknown keyword argument '{k.name}' to "
                    f"'{class_name}.{call.selector}' "
                    f"(known: {', '.join(params) or '<none>'})",
                    code="unknown-keyword",
                    severity="warning",
                )


def lint(
    program: Program,
    diagnostics: list[Diagnostic],
    library: ClassLibrary | None = None,
) -> list[Diagnostic]:
    lib = library or ClassLibrary()
    linter = _Linter(program, diagnostics, lib)
    linter.run()
    return diagnostics
