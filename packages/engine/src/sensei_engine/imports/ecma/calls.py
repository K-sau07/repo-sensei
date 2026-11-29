"""What a JavaScript or TypeScript file calls, renders and tests, read from its parse in the
pool (plain data: no tree leaves it). :mod:`sensei_engine.imports.ecma.code` resolves it.

- **Calls** (:class:`CallFact`): the called name, what it is called on (nothing for ``f()``, a
  name or dotted names for ``api.items.list()``, ``this``, ``super``, or an expression), whether
  it is a ``new``, its line and the definition it is made in (the innermost one around it: a
  nested function's key, else the module's).
- **JSX elements** (:class:`JsxFact`): ``<Button>``, ``<Layout.Main>``; intrinsic elements
  (``<div>``, ``<my-element>``) are left out.
- **Callbacks in props** (:class:`CallbackFact`): an attribute given a name or a member
  (``onClick={handleClick}``, ``render={this.renderRow}``), not a call or a literal.
- **Members taken as values** (:class:`ReferenceFact`): ``then(api.save)``,
  ``cond ? api.save : api.create``, ``item.save.bind(item)``: not called there, but handed on
  to be.
- **Object shapes**: a top-level object's members that are other names (:class:`MemberAlias`:
  ``const api = { disable }``, ``Store.load = loadStore``), objects given another's members
  (:class:`Mixin`: ``Object.assign(Store, api)``, ``_.extend(Store, api)``), and which class
  members are ``static`` (what ``Cls.m()`` can call).
- **Test blocks** (:class:`TestFact`): ``it("…", fn)`` and ``test("…", fn)`` (also ``.only``,
  ``.skip``), with their lines; a call made inside one belongs to it (``CallFact.test``).
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import ClassVar

from tree_sitter import Node

from sensei_engine.imports.ecma.statements import DEFAULT, literal
from sensei_engine.parse.languages import QueryKind
from sensei_engine.parse.parser import ParseResult
from sensei_engine.symbols.extract import Symbol, SymbolKind

TEST_FUNCTIONS = frozenset({"it", "test"})
_TEST_MODIFIERS = frozenset({"only", "skip", "concurrent", "fails", "todo"})
_DOTTED = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
MAX_TITLE = 200
# What takes a function to call it later or now: f.bind(x), f.call(x), f.apply(x).
_BINDERS = frozenset({"bind", "call", "apply"})
# What copies one object's members onto another (Object.assign, lodash's and jQuery's).
MIXERS = frozenset({"assign", "extend", "merge", "defaults", "mixin"})
_ASSIGNMENTS = frozenset({"assignment_expression", "augmented_assignment_expression"})
# x.count++; <ui.Button> (an element: a JsxFact); typeof x.f in a type.
_NOT_VALUES = frozenset({
    "update_expression", "jsx_opening_element", "jsx_closing_element",
    "jsx_self_closing_element", "type_query",
})  # fmt: skip


@dataclass(frozen=True, slots=True)
class CallFact:
    line: int
    name: str  # the called name: f in f(), list in api.items.list()
    receiver: str | None  # None: a plain call; "this", "super", dotted names, or "" (other)
    caller: str  # the key of the definition it is made in (the module's at the top)
    new: bool = False
    test: int | None = None  # the test block it is made in (an index into the file's tests)


@dataclass(frozen=True, slots=True)
class JsxFact:
    line: int
    name: str  # Button, Layout.Main
    caller: str
    test: int | None = None


@dataclass(frozen=True, slots=True)
class CallbackFact:
    line: int
    attribute: str  # onClick
    value: str  # handleClick, this.renderRow, props.onSave
    caller: str


@dataclass(frozen=True, slots=True)
class ReferenceFact:
    """A member taken as a value rather than called: passed (``then(api.save)``), picked
    (``cond ? api.save : api.create``), bound (``item.save.bind(item)``, ``.call``, ``.apply``:
    ``bound``)."""

    line: int
    value: str  # api.save, this.reload
    caller: str
    bound: bool = False


@dataclass(frozen=True, slots=True)
class MemberAlias:
    """A member of a top-level object (or function) that is another name: ``{ disable }``,
    ``{ save: saveItem }``, ``Store.load = loadStore``."""

    owner: str  # the object's key (the function's for Store.load = ...)
    member: str
    value: str  # the name (or dotted names) it is


@dataclass(frozen=True, slots=True)
class Mixin:
    """``Object.assign(Store, api)``, ``extend(Store, api)`` at the top of the file: ``api``'s
    members are ``Store``'s too."""

    target: str  # the key of the top-level definition given the members
    sources: tuple[str, ...]  # the names (or dotted names) whose members it is given


@dataclass(frozen=True, slots=True)
class TestFact:
    __test__: ClassVar[bool] = False  # not a pytest test class

    line: int
    end_line: int
    title: str
    caller: str  # where the block is (the module's key, or a describe's enclosing definition)


@dataclass(frozen=True, slots=True)
class FileCode:
    calls: tuple[CallFact, ...] = ()
    elements: tuple[JsxFact, ...] = ()
    callbacks: tuple[CallbackFact, ...] = ()
    tests: tuple[TestFact, ...] = ()
    references: tuple[ReferenceFact, ...] = ()
    aliases: tuple[MemberAlias, ...] = ()
    mixins: tuple[Mixin, ...] = ()
    statics: frozenset[str] = frozenset()  # the keys of class members that are static


class _Scopes:
    """The innermost definition around a position (by line and character column)."""

    def __init__(self, result: ParseResult, symbols: Sequence[Symbol]) -> None:
        self._lines = result.source.split(b"\n")
        self.module = next(s.symbol_key for s in symbols if s.kind is SymbolKind.MODULE)
        spans = [s for s in symbols if s.kind is not SymbolKind.MODULE]
        # Smallest last: the innermost one around a position is the last that contains it.
        self._spans = sorted(
            spans,
            key=lambda s: (s.start_line, s.start_col, -s.end_line, -s.end_col),
        )

    def _column(self, row: int, byte_column: int) -> int:
        line = self._lines[row] if row < len(self._lines) else b""
        return len(line[:byte_column].decode("utf-8", "replace"))

    def around(self, node: Node) -> str:
        row, byte_column = node.start_point
        point = (row + 1, self._column(row, byte_column))
        found = self.module
        for span in self._spans:
            if (span.start_line, span.start_col) > point:
                break
            if point < (span.end_line, span.end_col):
                found = span.symbol_key
        return found


def _receiver(result: ParseResult, node: Node | None) -> str | None:
    if node is None:
        return None
    if node.type in ("this", "super"):
        return node.type
    text = result.text(node)
    if node.type in ("identifier", "member_expression") and _DOTTED.match(text):
        return text
    return ""


def _test_title(result: ParseResult, call: Node) -> str | None:
    """The title of ``it("…", fn)``/``test.only("…", fn)``; None if ``call`` isn't one."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "member_expression":
        object_, property_ = (
            function.child_by_field_name("object"),
            function.child_by_field_name("property"),
        )
        if property_ is None or result.text(property_) not in _TEST_MODIFIERS:
            return None
        function = object_
    if function is None or function.type != "identifier":
        return None
    if result.text(function) not in TEST_FUNCTIONS:
        return None
    arguments = call.child_by_field_name("arguments")
    first = arguments.named_children[0] if arguments and arguments.named_children else None
    title = literal(result, first) if first is not None else None
    if title is None or len(arguments.named_children) < 2:  # pyright: ignore[reportOptionalMemberAccess]
        return None
    return title[:MAX_TITLE]


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _callbacks(result: ParseResult, scopes: _Scopes) -> list[CallbackFact]:
    if result.tree is None:
        return []
    found: list[CallbackFact] = []
    for node in _walk(result.tree.root_node):
        if node.type != "jsx_attribute" or len(node.named_children) < 2:
            continue
        name, value = node.named_children[0], node.named_children[-1]
        if value.type != "jsx_expression" or len(value.named_children) != 1:
            continue
        inner = value.named_children[0]
        text = result.text(inner)
        if inner.type in ("identifier", "member_expression") and _DOTTED.match(text):
            found.append(
                CallbackFact(
                    inner.start_point.row + 1, result.text(name), text, scopes.around(node)
                )
            )
    return found


def _is_function_of(node: Node, parent: Node, field: str = "function") -> bool:
    function = parent.child_by_field_name(field)
    return function is not None and function.id == node.id


def _bound(result: ParseResult, node: Node) -> bool:
    """``x.f`` of ``x.f.bind(...)``, ``x.f.call(...)``, ``x.f.apply(...)``."""
    parent = node.parent
    grand = parent.parent if parent is not None else None
    if parent is None or grand is None or grand.type != "call_expression":
        return False
    prop = parent.child_by_field_name("property")
    return (
        _is_function_of(node, parent, "object")
        and _is_function_of(parent, grand)
        and prop is not None
        and result.text(prop) in _BINDERS
    )


def _not_a_value(node: Node, parent: Node) -> bool:
    """Called (``x.f()``, ``new x.C()``, ``await x.f<T>()``), assigned to, counted, or a prop's
    callback (``onClick={this.save}``: a :class:`CallbackFact`)."""
    grand = parent.parent
    target = node.child_by_field_name("object")
    return (
        (parent.type == "call_expression" and _is_function_of(node, parent))
        or (parent.type == "new_expression" and _is_function_of(node, parent, "constructor"))
        or (
            parent.type == "await_expression"  # tree-sitter puts the call around the await
            and grand is not None
            and grand.type == "call_expression"
            and _is_function_of(parent, grand)
        )
        or (parent.type in _ASSIGNMENTS and _is_function_of(node, parent, "left"))
        or parent.type in _NOT_VALUES
        or (
            parent.type == "jsx_expression"
            and grand is not None
            and grand.type == "jsx_attribute"
            and target is not None
            and target.type == "this"
        )
    )


def _taken_as_value(result: ParseResult, node: Node) -> bool | None:
    """How a member expression is used: as a value (False), bound (True), or not as a value
    (None: see :func:`_not_a_value`; ``x.f`` of a longer ``x.f.g``)."""
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "member_expression":
        return True if _bound(result, node) else None
    return None if _not_a_value(node, parent) else False


def _references(
    result: ParseResult, scopes: _Scopes, test_of: Callable[[Node], int | None]
) -> list[ReferenceFact]:
    """The members the file takes as values (:class:`ReferenceFact`), outside test blocks."""
    if result.tree is None:
        return []
    found: list[ReferenceFact] = []
    for node in _walk(result.tree.root_node):
        if node.type != "member_expression":
            continue
        text = result.text(node)
        if not _DOTTED.match(text) or (bound := _taken_as_value(result, node)) is None:
            continue
        if test_of(node) is None:
            found.append(
                ReferenceFact(node.start_point.row + 1, text, scopes.around(node), bound=bound)
            )
    return found


def _object_aliases(result: ParseResult, owner: str, value: Node) -> Iterator[MemberAlias]:
    """``{ disable, save: saveItem, load: api.load }``: the members that are other names."""
    for child in value.named_children:
        if child.type == "shorthand_property_identifier":
            name = result.text(child)
            yield MemberAlias(owner, name, name)
        elif child.type == "pair":
            key, named = child.child_by_field_name("key"), child.child_by_field_name("value")
            if key is None or named is None or key.type != "property_identifier":
                continue
            text = result.text(named)
            if named.type in ("identifier", "member_expression") and _DOTTED.match(text):
                yield MemberAlias(owner, result.text(key), text)


def _shapes(
    result: ParseResult, symbols: Sequence[Symbol]
) -> tuple[list[MemberAlias], list[Mixin]]:
    """What the file's top-level statements say its objects' members are: their aliases
    (``const api = { disable }``, ``export default { save }``, ``Store.load = loadStore``) and
    mixins (``Object.assign(Store, api)``, ``extend(Store, api)``, ``_.extend(Store, api)``)."""
    if result.tree is None:
        return [], []
    module = next(s.symbol_key for s in symbols if s.kind is SymbolKind.MODULE)
    top: dict[str, str] = {}
    for s in symbols:
        if s.container_key == module:
            top.setdefault(s.name, s.symbol_key)
    aliases: list[MemberAlias] = []
    mixins: list[Mixin] = []
    for statement in result.tree.root_node.named_children:
        aliases.extend(_declared_aliases(result, top, statement))
        if statement.type != "expression_statement" or not statement.named_children:
            continue
        expression = statement.named_children[0]
        if expression.type == "assignment_expression":
            alias = _assigned_alias(result, top, expression)
            aliases.extend([alias] if alias is not None else [])
        elif expression.type == "call_expression":
            mixin = _mixin(result, top, expression)
            mixins.extend([mixin] if mixin is not None else [])
    return aliases, mixins


def _declared_aliases(
    result: ParseResult, top: dict[str, str], statement: Node
) -> Iterator[MemberAlias]:
    """The aliases in ``const api = { ... }`` (exported or not) and ``export default { ... }``."""
    declaration = statement
    if statement.type == "export_statement":
        value = statement.child_by_field_name("value")
        if value is not None and value.type == "object" and DEFAULT in top:
            yield from _object_aliases(result, top[DEFAULT], value)
        declaration = statement.child_by_field_name("declaration") or statement
    if declaration.type not in ("lexical_declaration", "variable_declaration"):
        return
    for declarator in declaration.named_children:
        name = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name is None or value is None or value.type != "object":
            continue
        if (owner := top.get(result.text(name))) is not None:
            yield from _object_aliases(result, owner, value)


def _assigned_alias(result: ParseResult, top: dict[str, str], node: Node) -> MemberAlias | None:
    """``Store.load = loadStore``: Store's member load is loadStore."""
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None or left.type != "member_expression":
        return None
    target, member = left.child_by_field_name("object"), left.child_by_field_name("property")
    if target is None or member is None or target.type != "identifier":
        return None
    owner = top.get(result.text(target))
    text = result.text(right)
    if owner is None or right.type not in ("identifier", "member_expression"):
        return None
    return MemberAlias(owner, result.text(member), text) if _DOTTED.match(text) else None


def _mixin(result: ParseResult, top: dict[str, str], node: Node) -> Mixin | None:
    """``Object.assign(Store, api, more)``: Store, given api's and more's members."""
    function = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    if function is None or arguments is None:
        return None
    if function.type == "member_expression":
        function = function.child_by_field_name("property")
    if function is None or result.text(function) not in MIXERS:
        return None
    target, *given = arguments.named_children or [function]
    owner = top.get(result.text(target)) if target.type == "identifier" else None
    sources = tuple(
        text
        for v in given
        if v.type in ("identifier", "member_expression") and _DOTTED.match(text := result.text(v))
    )
    return Mixin(owner, sources) if owner is not None and sources else None


def _is_intrinsic(name: str) -> bool:
    """``div``, ``my-element``, ``svg:rect``: the host's elements, not components."""
    return (name[:1].islower() and "." not in name) or "-" in name or ":" in name


def extract_code(result: ParseResult, symbols: Sequence[Symbol]) -> FileCode:
    """The file's calls, JSX elements, prop callbacks and test blocks (see the module)."""
    if not any(s.kind is SymbolKind.MODULE for s in symbols):
        return FileCode()
    scopes = _Scopes(result, symbols)
    matches = result.captures.get(QueryKind.CALLS, ())
    tests: list[TestFact] = []
    test_spans: list[tuple[int, int, int]] = []  # (start byte, end byte, index)
    for match in matches:
        if match.kind in {"call", "call.method"}:
            title = _test_title(result, match.node)
            if title is not None:
                start, end = match.node.start_point.row + 1, match.node.end_point.row + 1
                test_spans.append((match.node.start_byte, match.node.end_byte, len(tests)))
                tests.append(TestFact(start, end, title, scopes.around(match.node)))
    test_spans.sort()
    starts = [span[0] for span in test_spans]

    def test_of(node: Node) -> int | None:
        """The innermost test block around ``node`` (not the test call itself)."""
        found: int | None = None
        for start, end, index in test_spans[: bisect.bisect_right(starts, node.start_byte)]:
            if start < node.start_byte and node.end_byte <= end:
                found = index
        return found

    calls: list[CallFact] = []
    for match in matches:
        name = match.role("name")
        if name is None:
            continue
        receiver = _receiver(result, match.role("receiver"))
        new = match.kind == "call.new"
        callee = result.text(name)
        if new and name.type == "member_expression":
            receiver, _, callee = callee.rpartition(".")
            receiver = receiver if _DOTTED.match(receiver) else ""
        elif new and name.type != "identifier":
            continue
        calls.append(
            CallFact(
                match.node.start_point.row + 1,
                callee,
                receiver,
                scopes.around(match.node),
                new=new,
                test=test_of(match.node),
            )
        )
    elements: list[JsxFact] = []
    for match in result.captures.get(QueryKind.JSX, ()):
        name = match.role("name")
        if name is None:
            continue
        text = result.text(name)
        if _is_intrinsic(text) or not _DOTTED.match(text):
            continue
        elements.append(
            JsxFact(name.start_point.row + 1, text, scopes.around(match.node), test_of(match.node))
        )
    aliases, mixins = _shapes(result, symbols)
    return FileCode(
        tuple(calls),
        tuple(elements),
        tuple(_callbacks(result, scopes)),
        tuple(tests),
        references=tuple(_references(result, scopes, test_of)),
        aliases=tuple(aliases),
        mixins=tuple(mixins),
        statics=frozenset(s.symbol_key for s in symbols if s.attrs.get("static")),
    )
