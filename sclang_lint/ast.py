"""AST node definitions for sclang.

These cover what the linter needs — they aren't a faithful 1:1 of the bison
parse tree. Several of sclang's surface forms collapse to the same node here
(e.g. `Class(args)` and `Class.new(args)` both become a MethodCall with
selector `new`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Union


@dataclass
class Span:
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    start_offset: int = 0
    end_offset: int = 0


# --- Declarations ---------------------------------------------------------


@dataclass
class VarDecl:
    name: str
    name_span: Span
    default: Optional["Expr"] = None
    rw: str = ""  # "", "<", ">", "<>"


@dataclass
class ArgDecl:
    name: str
    name_span: Span
    default: Optional["Expr"] = None
    is_vararg: bool = False  # ... rest


@dataclass
class VarDeclGroup:
    """A single `var x, y = 1;` statement."""

    decls: list[VarDecl]
    kind: str  # "var" | "classvar" | "const"
    span: Span


@dataclass
class ArgList:
    args: list[ArgDecl]
    span: Span


@dataclass
class Block:
    """A function literal { ... } or method body."""

    args: ArgList | None
    var_groups: list[VarDeclGroup]
    body: list["Expr"]
    span: Span
    is_closed: bool = False  # #{}


@dataclass
class MethodDef:
    name: str
    name_span: Span
    is_class: bool
    args: ArgList | None
    var_groups: list[VarDeclGroup]
    body: list["Expr"]
    primitive: str | None  # _PrimitiveName if any
    span: Span


@dataclass
class ClassDef:
    name: str
    name_span: Span
    parent: str | None
    parent_span: Span | None
    indexed_type: str | None
    classvar_groups: list[VarDeclGroup]
    methods: list[MethodDef]
    span: Span


@dataclass
class ClassExt:
    name: str
    name_span: Span
    methods: list[MethodDef]
    span: Span


# --- Expressions ----------------------------------------------------------


@dataclass
class IntLit:
    value: str
    span: Span


@dataclass
class FloatLit:
    value: str
    span: Span


@dataclass
class StringLit:
    value: str
    span: Span


@dataclass
class SymbolLit:
    value: str
    span: Span


@dataclass
class CharLit:
    value: str
    span: Span


@dataclass
class NilLit:
    span: Span


@dataclass
class BoolLit:
    value: bool
    span: Span


@dataclass
class Name:
    """A bare identifier reference (lowercase). Could be a local, classvar,
    instance var, or implicit-receiver function call."""

    name: str
    span: Span


@dataclass
class ClassName:
    name: str
    span: Span


@dataclass
class PseudoVar:
    """this, super, thisProcess, thisThread, thisMethod, thisFunction,
    thisFunctionDef, currentEnvironment, topEnvironment."""

    name: str
    span: Span


@dataclass
class CurryArg:
    span: Span


@dataclass
class EnvirGet:
    name: str
    name_span: Span
    span: Span


@dataclass
class EnvirSet:
    name: str
    name_span: Span
    value: "Expr"
    span: Span


@dataclass
class Assign:
    name: str
    name_span: Span
    value: "Expr"
    span: Span


@dataclass
class MultiAssign:
    names: list[tuple[str, Span]]
    rest: tuple[str, Span] | None
    value: "Expr"
    span: Span


@dataclass
class KeyArg:
    name: str
    name_span: Span
    value: "Expr"


@dataclass
class MethodCall:
    """Any call of the form `receiver.selector(args, key: val) { block }` or
    the implicit-receiver form `selector(args)`. For implicit receiver,
    `receiver` is None."""

    receiver: Optional["Expr"]
    selector: str
    selector_span: Span
    args: list["Expr"]
    keyargs: list[KeyArg]
    trailing_blocks: list["Block"]
    span: Span
    # how it was written; affects rules (esp. `name(...)` vs `recv.name(...)`)
    implicit_receiver: bool = False
    # True if any positional arg was splatted (`*arr`). Arity / pair-list
    # checks become meaningless in that case.
    has_splat: bool = False


@dataclass
class Setter:
    """`recv.name = value`  ->  recv.name_(value)"""

    receiver: "Expr"
    name: str
    name_span: Span
    value: "Expr"
    span: Span


@dataclass
class IndexCall:
    """recv[args] or recv.[args]"""

    receiver: "Expr"
    args: list["Expr"]
    span: Span


@dataclass
class IndexAssign:
    receiver: "Expr"
    args: list["Expr"]
    value: "Expr"
    span: Span


@dataclass
class BinOp:
    op: str
    op_span: Span
    lhs: "Expr"
    rhs: "Expr"
    adverb: Optional["Expr"]
    span: Span


@dataclass
class Return:
    value: Optional["Expr"]
    span: Span


@dataclass
class DynList:
    elems: list["Expr"]
    span: Span
    classname: str | None = None  # for `Set[1, 2, 3]`


@dataclass
class LitList:
    """#[...] or #ClassName[...]"""

    elems: list["Expr"]
    span: Span
    classname: str | None = None


@dataclass
class DynDict:
    """( key: val, ... )"""

    pairs: list[tuple["Expr", "Expr"]]
    span: Span


@dataclass
class Paren:
    inner: "Expr"
    span: Span


@dataclass
class Ref:
    """`expr"""

    inner: "Expr"
    span: Span


@dataclass
class Series:
    """exprseq DOTDOT [exprseq] or [exprseq] DOTDOT exprseq, with optional step."""

    start: Optional["Expr"]
    second: Optional["Expr"]
    end: Optional["Expr"]
    span: Span


Expr = Union[
    IntLit,
    FloatLit,
    StringLit,
    SymbolLit,
    CharLit,
    NilLit,
    BoolLit,
    Name,
    ClassName,
    PseudoVar,
    CurryArg,
    EnvirGet,
    EnvirSet,
    Assign,
    MultiAssign,
    MethodCall,
    Setter,
    IndexCall,
    IndexAssign,
    BinOp,
    Return,
    DynList,
    LitList,
    DynDict,
    Paren,
    Ref,
    Series,
    Block,
]


# --- Top level ------------------------------------------------------------


@dataclass
class InterpreterCode:
    """Top-level code (.scd files): a single implicit block."""

    var_groups: list[VarDeclGroup]
    args: ArgList | None
    body: list[Expr]
    span: Span


@dataclass
class Program:
    classes: list[ClassDef] = field(default_factory=list)
    extensions: list[ClassExt] = field(default_factory=list)
    interpreter: InterpreterCode | None = None


PSEUDOVAR_NAMES = {
    "this",
    "super",
    "thisProcess",
    "thisThread",
    "thisMethod",
    "thisFunction",
    "thisFunctionDef",
    "currentEnvironment",
    "topEnvironment",
}
