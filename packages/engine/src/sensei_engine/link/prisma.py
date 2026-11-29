"""Prisma models, their tables and the code that reads and writes them (3.27), for JavaScript and
TypeScript: what :mod:`sensei_engine.link.orm` is for Python and :mod:`sensei_engine.link.jpa`
for Java, in the same shapes.

**The schema** (:func:`scan_schema`, any ``*.prisma`` file, a split schema's too): each ``model``
(and ``view``) is a table, named by its ``@@map("...")``, else the model's name; its columns are
its scalar fields, named by their ``@map("...")``; a field whose type is another model (or a
list) is a relation, not a column, and its ``@relation(fields: [a], references: [b])`` makes
column ``a`` a foreign key to the other model's ``b`` (``attrs.references``).

**Query sites** (:func:`scan_code` in the parse pool, :func:`link` over the project): a call
``<client>.<model>.<op>(...)`` where ``<model>`` is a model's accessor, as Prisma's client names
it (the model's name, its first letter lower-cased: ``BookReview`` → ``bookReview``), and
``<op>`` one of Prisma's: :data:`READ_OPS` read the model's table, :data:`WRITE_OPS` write it.
``<client>`` must be a Prisma client, as the code says, followed through the files:

- ``new PrismaClient(...)`` (a ``PrismaClient`` imported from anywhere: a generated client's
  ``output`` is a path of the repository's own), or of a class that extends it (NestJS's
  ``PrismaService``), and what the client's ``$extends(...)`` (or the read-replicas extension's
  ``$primary()``/``$replica()``) returns;
- a variable, property, export or function result holding one: ``export const db = g.prisma ??
  new PrismaClient()``, ``export default { client }`` then ``import store from ...;
  store.client.book.findMany()``, ``function getClient() { return new PrismaClient() }``;
- a parameter annotated as one (``PrismaClient``, ``Prisma.TransactionClient``, a class
  extending it), and a constructor's parameter property (``constructor(private db:
  PrismaService)``, then ``this.db``);
- the parameter of an interactive transaction's callback (``client.$transaction(async (tx) =>
  ...)``), also through a function of the repository's own that hands its argument to
  ``$transaction``;
- a parameter of a function some call passes a client to (``purge(tx, id)``, in any file).

**Raw SQL**: a string literal (a template's ``${...}`` read as nothing) that reads as SQL and is
the query of Prisma's ``$queryRaw``/``$executeRaw``/``$queryRawUnsafe``/``$executeRawUnsafe``
(a tagged template too), directly or through functions of the repository's own whose parameter
goes into one (a ``rawQuery(sql, params)`` helper), is a ``SqlStatement`` whose tables
(:mod:`sensei_engine.link.sql`) the function around it reads and writes. A statement sqlglot
can't read (the holes a template leaves) still names the schema's tables after its ``FROM``,
``JOIN``, ``INTO`` and ``UPDATE``.

What it writes, in the ``LINKS`` layer: ``OrmModel`` (``framework`` ``prisma``, at its schema
block), ``Table`` and ``Column`` nodes, ``OrmModel -MAPS_TO-> Table`` (``contract``), and
``READS``/``WRITES`` from the function around each query site to its table (``attrs.model``,
``attrs.via``: the operation): ``import_resolved`` (0.9), the client followed as the code
binds it; raw SQL's at 0.9 for a table the schema declares, ``name_unique``'s 0.4 for one it
doesn't (as orm.py). Tables other linkers declare (migrations') are the same nodes.

Not followed: a model named at run time (``client[name].findMany``), a client handed over by a
framework's context (tRPC's ``ctx.db``) rather than the code, Prisma's ``$runCommandRaw``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from tree_sitter import Node

from sensei_core.models import EdgeType, NodeKind, Provenance
from sensei_engine.graph.confidence import confidence_of
from sensei_engine.graph.project import Definition, Project
from sensei_engine.graph.writer import GraphEdge, GraphNode
from sensei_engine.imports.ecma.config import ProjectConfig
from sensei_engine.imports.ecma.resolve import ModuleResolver, ResolutionKind
from sensei_engine.link.sql import looks_like_sql, tables
from sensei_engine.parse.parser import ParseResult

READ_OPS = frozenset({
    "findMany", "findUnique", "findUniqueOrThrow", "findFirst", "findFirstOrThrow", "count",
    "aggregate", "groupBy",
})  # fmt: skip
WRITE_OPS = frozenset({
    "create", "createMany", "createManyAndReturn", "update", "updateMany",
    "updateManyAndReturn", "upsert", "delete", "deleteMany",
})  # fmt: skip
RAW_METHODS = frozenset({"$queryRaw", "$executeRaw", "$queryRawUnsafe", "$executeRawUnsafe"})
TRANSACTION = "$transaction"
CLIENT_RETURNING = frozenset({"$extends", "$primary", "$replica"})  # a client's own methods
CLIENT_TYPES = frozenset({"PrismaClient", "Prisma.TransactionClient", "TransactionClient"})
SCALARS = frozenset({
    "String", "Boolean", "Int", "BigInt", "Float", "Decimal", "DateTime", "Json", "Bytes",
    "Unsupported",
})  # fmt: skip
# Methods of a string: their result is the string it was (a query rewritten, trimmed).
STRING_METHODS = frozenset({
    "replace", "replaceAll", "trim", "trimStart", "trimEnd", "concat", "toString", "normalize",
})  # fmt: skip
KNOWN_TABLE_CONFIDENCE = 0.9  # raw SQL naming a table the schema (or a migration) declares
MAX_DEPTH = 24  # bindings followed through one another
MAX_VALUES = 16  # what one binding may be
MAX_EXPR_DEPTH = 40
MAX_SQL = 20_000
MAX_SQL_ATTR = 2000
MAX_NAME = 80

_BLOCK_RE = re.compile(r"^[ \t]*(model|view)[ \t]+([A-Za-z_]\w*)\s*\{", re.MULTILINE)
_MAP_RE = re.compile(r"""@map\(\s*(?:name\s*:\s*)?"([^"]+)"\s*[,)]""")
_TABLE_MAP_RE = re.compile(r"""@@map\(\s*(?:name\s*:\s*)?"([^"]+)"\s*[,)]""")
_FIELD_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s+([A-Za-z_][\w.]*)(\[\])?(\?)?(.*)$")
_RELATION_RE = re.compile(
    r"@relation\((?=[^)]*fields\s*:\s*\[([^\]]*)\])(?=[^)]*references\s*:\s*\[([^\]]*)\])"
)
_SQL_NAME_RE = re.compile(
    r"""\b(from|join|into|update)\s+((?:"[^"]+"|`[^`]+`|[A-Za-z_][\w$]*)"""
    r"""(?:\.(?:"[^"]+"|`[^`]+`|[A-Za-z_][\w$]*))?)""",
    re.IGNORECASE,
)
_FUNCTIONS = frozenset({
    "function_declaration", "function_expression", "arrow_function", "method_definition",
    "function", "generator_function_declaration", "generator_function",
})  # fmt: skip
_WRAPPERS = frozenset({
    "parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
    "type_assertion", "await_expression",
})  # fmt: skip
_SCOPE_KINDS = frozenset({"function", "method", "component", "hook"})
_DECLARATIONS = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration",
})  # fmt: skip


# ---------------------------------------------------------------- the schema


@dataclass(frozen=True, slots=True)
class PrismaField:
    name: str
    column: str
    line: int
    type: str
    optional: bool
    pk: bool
    foreign: tuple[str, str] | None = None  # (the model it references, that model's field)


@dataclass(frozen=True, slots=True)
class PrismaModel:
    name: str
    table: str
    path: str
    start_line: int
    end_line: int
    fields: tuple[PrismaField, ...] = ()
    view: bool = False

    @property
    def accessor(self) -> str:
        """The client's property for the model (``BookReview`` → ``bookReview``)."""
        return self.name[:1].lower() + self.name[1:]


@dataclass(frozen=True, slots=True)
class PrismaSchema:
    """One ``*.prisma`` file's models (picklable: they leave the pool)."""

    path: str
    models: tuple[PrismaModel, ...] = ()


def _uncommented(line: str) -> str:
    """A schema line without its ``//`` comment (none starts inside a string)."""
    quoted = False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif not quoted and line.startswith("//", i):
            return line[:i]
    return line


def scan_schema(path: str, data: bytes) -> PrismaSchema:
    """A schema file's models and views (see the module)."""
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    models: list[PrismaModel] = []
    for found in _BLOCK_RE.finditer(text):
        start = text.count("\n", 0, found.start()) + 1
        end = start
        body: list[tuple[int, str]] = []
        for number in range(start, len(lines)):
            line = _uncommented(lines[number])
            if line.strip().startswith("}"):
                end = number + 1
                break
            body.append((number + 1, line))
        else:
            end = len(lines)
        table = found[2]
        raw_fields: list[tuple[int, str, str, bool, bool, str]] = []
        for number, line in body:
            mapped = _TABLE_MAP_RE.search(line)
            if mapped is not None:
                table = mapped[1]
                continue
            if line.strip().startswith("@@"):
                continue
            matched = _FIELD_RE.match(line)
            if matched is not None:
                name, kind, many, optional, rest = matched.groups()
                raw_fields.append((number, name, kind, bool(many), bool(optional), rest))
        models.append(PrismaModel(found[2], table, path, start, end, (), view=found[1] == "view"))
        models[-1] = replace(models[-1], fields=tuple(_fields(raw_fields)))
    return PrismaSchema(path, tuple(models))


def _fields(raw: Sequence[tuple[int, str, str, bool, bool, str]]) -> Iterator[PrismaField]:
    """A model's scalar fields, each foreign key a relation field names marked on it."""
    foreign: dict[str, tuple[str, str]] = {}
    for _, _, kind, _, _, rest in raw:
        relation = _RELATION_RE.search(rest)
        if relation is None:
            continue
        mine = [s.strip() for s in relation[1].split(",") if s.strip()]
        theirs = [s.strip() for s in relation[2].split(",") if s.strip()]
        for a, b in zip(mine, theirs, strict=False):
            foreign[a] = (kind, b)
    for number, name, kind, many, optional, rest in raw:
        if "@relation" in rest or (many and kind not in SCALARS):
            continue
        mapped = _MAP_RE.search(rest)
        yield PrismaField(
            name,
            mapped[1] if mapped else name,
            number,
            kind,
            optional,
            "@id" in rest,
            foreign.get(name),
        )


# ---------------------------------------------------------------- bindings


@dataclass(frozen=True, slots=True)
class Ref:
    """What a name or an expression is bound to, as written (resolved by :class:`_Resolver`):

    ``import`` (``a``: the source, ``b``: the name, ``*`` the module), ``top`` (``a``: a name of
    the file's own), ``param`` (``a``: the function, ``index``), ``fn``/``class`` (``a``: its
    id), ``this`` (``a``: its class), ``call``/``derived``/``instance`` (``parts[0]``: what is
    called, the string it came from, the type), ``member`` (``parts[0]``, ``a``: the property),
    ``object`` (``keys`` and ``parts``), ``any`` (``parts``: any of them), ``unknown``."""

    kind: str
    a: str = ""
    b: str = ""
    index: int = -1
    parts: tuple[Ref, ...] = ()
    keys: tuple[str, ...] = ()


UNKNOWN = Ref("unknown")
CLIENT = Ref("client")


def _member(base: Ref, prop: str) -> Ref:
    return UNKNOWN if base.kind == "unknown" else Ref("member", a=prop, parts=(base,))


def _any(refs: Iterable[Ref]) -> Ref:
    kept = tuple(dict.fromkeys(r for r in refs if r.kind != "unknown"))
    if not kept:
        return UNKNOWN
    return kept[0] if len(kept) == 1 else Ref("any", parts=kept)


@dataclass(frozen=True, slots=True)
class Function:
    params: tuple[str, ...]
    types: tuple[Ref | None, ...]  # each parameter's annotation
    returns: tuple[Ref, ...]
    callback: tuple[Ref, int] | None  # (what it is an argument of, which one)


@dataclass(frozen=True, slots=True)
class Class:
    extends: Ref | None
    fields: dict[str, Ref] = field(default_factory=dict[str, Ref])


@dataclass(frozen=True, slots=True)
class Site:
    src: str  # the definition around it
    receiver: Ref  # the client, as written
    model: str  # the accessor
    op: str
    line: int


@dataclass(frozen=True, slots=True)
class Pass:
    callee: Ref
    index: int
    arg: Ref
    line: int


@dataclass(frozen=True, slots=True)
class RawSql:
    src: str
    callee: Ref
    index: int
    sql: str
    line: int


@dataclass(frozen=True, slots=True)
class PrismaCode:
    """One JavaScript or TypeScript file's bindings for the query sites (picklable)."""

    path: str
    imports: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    tops: dict[str, Ref] = field(default_factory=dict[str, Ref])
    exports: dict[str, Ref] = field(default_factory=dict[str, Ref])  # "=": module.exports
    stars: tuple[str, ...] = ()  # export * from "<source>"
    functions: dict[str, Function] = field(default_factory=dict[str, Function])
    classes: dict[str, Class] = field(default_factory=dict[str, Class])
    sites: tuple[Site, ...] = ()
    passes: tuple[Pass, ...] = ()
    raw: tuple[RawSql, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.sites or self.passes or self.raw or self.exports or self.functions)


class _Scope:
    def __init__(self, parent: _Scope | None, fid: str = "", cid: str = "") -> None:
        self.parent = parent
        self.names: dict[str, Ref] = {}
        self.fid = fid or (parent.fid if parent else "")
        self.cid = cid or (parent.cid if parent else "")


def _text(node: Node | None) -> str:
    raw = node.text if node is not None else None
    return raw.decode("utf-8", "replace") if raw else ""


def _string(node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return "".join(_text(c) for c in node.named_children if c.type == "string_fragment")


def _template(node: Node) -> str | None:
    """A string or template literal's text, a template's holes read as nothing."""
    if node.type == "string":
        return _string(node)
    if node.type != "template_string":
        return None
    parts: list[str] = []
    for child in node.named_children:
        if child.type == "string_fragment":
            parts.append(_text(child))
        elif child.type == "template_substitution":
            parts.append(" ")
        elif child.type == "escape_sequence":
            parts.append(_text(child)[1:])
    return "".join(parts)


class _Scanner:
    def __init__(self, result: ParseResult, definitions: Sequence[Definition]) -> None:
        self.result = result
        self.imports: dict[str, tuple[str, str]] = {}
        self.tops: dict[str, Ref] = {}
        self.exports: dict[str, Ref] = {}
        self.stars: list[str] = []
        self.functions: dict[str, Function] = {}
        self.returns: dict[str, list[Ref]] = defaultdict(list)
        self.classes: dict[str, Class] = {}
        self.sites: list[Site] = []
        self.passes: list[Pass] = []
        self.raw: list[RawSql] = []
        self.top_names: set[str] = set()
        module = next((d for d in definitions if d.kind == "module"), None)
        self.module_key = module.symbol_key if module else f"{result.language} {result.path}/"
        functions = [d for d in definitions if d.kind in _SCOPE_KINDS]
        constants = [
            d
            for d in definitions
            if d.kind == "variable"
            and not any(f.start_line <= d.start_line <= d.end_line <= f.end_line for f in functions)
        ]
        self.scopes = sorted(
            (d.start_line, -d.end_line, d.kind != "variable", d.symbol_key)
            for d in (*functions, *constants)
        )

    def caller(self, line: int) -> str:
        found = self.module_key
        for start, end, _, key in self.scopes:
            if start > line:
                break
            if line <= -end:
                found = key
        return found

    # names

    def lookup(self, name: str, scope: _Scope) -> Ref:
        at: _Scope | None = scope
        while at is not None:
            if name in at.names:
                return at.names[name]
            at = at.parent
        if name in self.imports:
            return Ref("import", *self.imports[name])
        if name in self.top_names:
            return Ref("top", name)
        return UNKNOWN

    def type_ref(self, node: Node | None, scope: _Scope) -> Ref | None:
        """A type annotation's type, as a binding (``PrismaClient``, ``Prisma.X``, a class)."""
        while node is not None and node.type in ("type_annotation", "generic_type"):
            node = node.named_children[0] if node.named_children else None
        if node is None:
            return None
        if node.type == "type_identifier":
            return self.lookup(_text(node), scope)
        if node.type == "nested_type_identifier":
            parts = _text(node).replace(" ", "").split(".")
            ref = self.lookup(parts[0], scope)
            for part in parts[1:]:
                ref = _member(ref, part)
            return ref
        return None

    # expressions

    def ref(self, node: Node | None, scope: _Scope, depth: int = 0) -> Ref:  # noqa: PLR0911, PLR0912 - one per syntax
        if node is None or depth > MAX_EXPR_DEPTH:
            return UNKNOWN
        kind = node.type
        if kind in _WRAPPERS:
            inner = next((c for c in node.named_children if c.type != "comment"), None)
            return self.ref(inner, scope, depth + 1)
        if kind == "identifier":
            return self.lookup(_text(node), scope)
        if kind == "this":
            return Ref("this", a=scope.cid) if scope.cid else UNKNOWN
        if kind == "member_expression":
            prop = node.child_by_field_name("property")
            base = self.ref(node.child_by_field_name("object"), scope, depth + 1)
            return _member(base, _text(prop))
        if kind == "subscript_expression":
            index = _string(node.child_by_field_name("index"))
            base = self.ref(node.child_by_field_name("object"), scope, depth + 1)
            return _member(base, index) if index is not None else UNKNOWN
        if kind == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "member_expression":
                prop = _text(function.child_by_field_name("property"))
                if prop in STRING_METHODS:
                    base = self.ref(function.child_by_field_name("object"), scope, depth + 1)
                    return Ref("derived", parts=(base,)) if base.kind != "unknown" else UNKNOWN
            if function is not None and _text(function) == "require":
                source = self.first_string(node)
                return Ref("import", source, "*") if source is not None else UNKNOWN
            callee = self.ref(function, scope, depth + 1)
            return UNKNOWN if callee.kind == "unknown" else Ref("call", parts=(callee,))
        if kind == "new_expression":
            made = self.ref(node.child_by_field_name("constructor"), scope, depth + 1)
            return UNKNOWN if made.kind == "unknown" else Ref("instance", parts=(made,))
        if kind == "binary_expression":
            operator = _text(node.child_by_field_name("operator"))
            left = self.ref(node.child_by_field_name("left"), scope, depth + 1)
            right = self.ref(node.child_by_field_name("right"), scope, depth + 1)
            if operator in ("||", "??"):
                return _any((left, right))
            return right if operator == "&&" else UNKNOWN
        if kind == "ternary_expression":
            return _any(
                self.ref(node.child_by_field_name(side), scope, depth + 1)
                for side in ("consequence", "alternative")
            )
        if kind == "object":
            return self.object(node, scope, depth)
        if kind in _FUNCTIONS:
            return Ref("fn", a=str(node.start_byte))
        if kind == "class":
            return Ref("class", a=str(node.start_byte))
        return UNKNOWN

    def object(self, node: Node, scope: _Scope, depth: int) -> Ref:
        keys: list[str] = []
        parts: list[Ref] = []
        for item in node.named_children:
            if item.type == "pair":
                key = item.child_by_field_name("key")
                name = _string(key) if key is not None and key.type == "string" else None
                keys.append(name if name is not None else _text(key))
                parts.append(self.ref(item.child_by_field_name("value"), scope, depth + 1))
            elif item.type == "shorthand_property_identifier":
                keys.append(_text(item))
                parts.append(self.lookup(_text(item), scope))
            elif item.type == "method_definition":
                keys.append(_text(item.child_by_field_name("name")))
                parts.append(Ref("fn", a=str(item.start_byte)))
        return Ref("object", parts=tuple(parts), keys=tuple(keys))

    @staticmethod
    def first_string(call: Node) -> str | None:
        arguments = call.child_by_field_name("arguments")
        first = arguments.named_children[0] if arguments and arguments.named_children else None
        return _string(first)

    # declarations

    def bind(self, pattern: Node | None, value: Ref, scope: _Scope, *, top: bool) -> None:
        """``const <pattern> = <value>``: each name the pattern binds, and to what."""
        if pattern is None:
            return
        if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
            name = _text(pattern)
            if top:
                self.tops[name] = value
            else:
                scope.names[name] = value
            return
        if pattern.type == "object_pattern":
            for item in pattern.named_children:
                if item.type == "shorthand_property_identifier_pattern":
                    self.bind(item, _member(value, _text(item)), scope, top=top)
                elif item.type == "pair_pattern":
                    key = _text(item.child_by_field_name("key"))
                    self.bind(
                        item.child_by_field_name("value"), _member(value, key), scope, top=top
                    )
                elif item.type == "object_assignment_pattern":
                    left = item.child_by_field_name("left")
                    self.bind(left, _member(value, _text(left)), scope, top=top)

    def declare(self, node: Node, scope: _Scope, *, top: bool) -> None:
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            value = self.ref(declarator.child_by_field_name("value"), scope)
            typed = self.type_ref(declarator.child_by_field_name("type"), scope)
            if typed is not None:
                value = _any((value, Ref("instance", parts=(typed,))))
            self.bind(declarator.child_by_field_name("name"), value, scope, top=top)

    def collect_tops(self, root: Node) -> None:
        for statement in root.named_children:
            node = statement
            if statement.type == "export_statement":
                node = statement.child_by_field_name("declaration") or statement
            if node.type in _DECLARATIONS:
                self.top_names.add(_text(node.child_by_field_name("name")))
            elif node.type in ("lexical_declaration", "variable_declaration"):
                for declarator in node.named_children:
                    pattern = declarator.child_by_field_name("name")
                    for ident in _pattern_names(pattern):
                        self.top_names.add(ident)
            elif statement.type == "import_statement":
                self.import_statement(statement)

    def import_statement(self, statement: Node) -> None:
        source = _string(statement.child_by_field_name("source"))
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        if source is None or clause is None:
            return
        for part in clause.named_children:
            if part.type == "identifier":
                self.imports[_text(part)] = (source, "default")
            elif part.type == "namespace_import":
                ident = next((c for c in part.named_children if c.type == "identifier"), None)
                if ident is not None:
                    self.imports[_text(ident)] = (source, "*")
            elif part.type == "named_imports":
                for spec in part.named_children:
                    if spec.type == "import_specifier":
                        name = spec.child_by_field_name("name")
                        alias = spec.child_by_field_name("alias")
                        self.imports[_text(alias or name)] = (source, _text(name))

    def export_statement(self, statement: Node, scope: _Scope) -> None:
        default = any(c.type == "default" for c in statement.children)
        declaration = statement.child_by_field_name("declaration")
        value = statement.child_by_field_name("value")
        source = _string(statement.child_by_field_name("source"))
        if declaration is not None:
            if declaration.type in ("lexical_declaration", "variable_declaration"):
                for declarator in declaration.named_children:
                    for name in _pattern_names(declarator.child_by_field_name("name")):
                        self.exports[name] = Ref("top", name)
            else:
                name = _text(declaration.child_by_field_name("name"))
                ref = Ref("top", name) if name else self.ref(declaration, scope)
                self.exports["default" if default else name] = ref
            return
        if default and value is not None:
            self.exports["default"] = self.ref(value, scope)
            return
        clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
        if clause is None:
            if source is not None:
                self.stars.append(source)  # export * from "..."
            return
        for spec in clause.named_children:
            if spec.type != "export_specifier":
                continue
            name = _text(spec.child_by_field_name("name"))
            alias = spec.child_by_field_name("alias")
            exported = _text(alias) if alias is not None else name
            self.exports[exported] = (
                Ref("import", source, name) if source is not None else self.lookup(name, scope)
            )

    def module_exports(self, node: Node, scope: _Scope) -> None:
        """``module.exports = x``, ``module.exports.a = x``, ``exports.a = x``."""
        left = node.child_by_field_name("left")
        target = _text(left).replace(" ", "")
        value = self.ref(node.child_by_field_name("right"), scope)
        if target == "module.exports":
            self.exports["="] = value
        elif target.startswith(("module.exports.", "exports.")) and target.count(".") <= 2:
            self.exports[target.rsplit(".", 1)[-1]] = value

    # functions and classes

    def function(self, node: Node, scope: _Scope) -> _Scope:
        fid = str(node.start_byte)
        inner = _Scope(scope, fid=fid)
        params: list[str] = []
        types: list[Ref | None] = []
        single = node.child_by_field_name("parameter")
        listed = node.child_by_field_name("parameters")
        found = [single] if single is not None else list(listed.named_children if listed else ())
        for i, param in enumerate(p for p in found if p.type != "comment"):
            pattern = param.child_by_field_name("pattern") if param.type != "identifier" else param
            name = _text(pattern) if pattern is not None and pattern.type == "identifier" else ""
            params.append(name)
            types.append(self.type_ref(param.child_by_field_name("type"), scope))
            if name:
                inner.names[name] = Ref("param", a=fid, index=i)
            if param.child_by_field_name("pattern") is not None and any(
                c.type == "accessibility_modifier" for c in param.children
            ) and scope.cid and name:  # fmt: skip
                typed = types[-1]
                held = self.classes.get(scope.cid)
                if held is not None and typed is not None:
                    held.fields[name] = Ref("instance", parts=(typed,))
        body = node.child_by_field_name("body")
        if body is not None and body.type != "statement_block":
            self.returns[fid].append(self.ref(body, inner))
        if body is not None and body.type == "statement_block":
            self.hoist(body, inner)
        callback = None
        parent = node.parent
        if parent is not None and parent.type == "arguments":
            call = parent.parent
            if call is not None and call.type == "call_expression":
                args = [c for c in parent.named_children if c.type != "comment"]
                index = next(i for i, c in enumerate(args) if c.id == node.id)
                callback = (self.ref(call.child_by_field_name("function"), scope), index)
        self.functions[fid] = Function(tuple(params), tuple(types), (), callback)
        return inner

    def hoist(self, body: Node, scope: _Scope) -> None:
        for statement in body.named_children:
            if statement.type in ("function_declaration", "generator_function_declaration"):
                name = _text(statement.child_by_field_name("name"))
                scope.names[name] = Ref("fn", a=str(statement.start_byte))

    def klass(self, node: Node, scope: _Scope) -> _Scope:
        cid = str(node.start_byte)
        extends: Ref | None = None
        for child in node.named_children:
            if child.type == "class_heritage":
                for clause in child.named_children:
                    target = clause.named_children[0] if clause.named_children else clause
                    if clause.type in ("extends_clause", "expression", "identifier"):
                        extends = self.ref(target, scope)
        self.classes[cid] = Class(extends)
        body = node.child_by_field_name("body")
        for member in body.named_children if body is not None else ():
            if member.type in ("public_field_definition", "field_definition"):
                name = _text(member.child_by_field_name("name"))
                value = self.ref(member.child_by_field_name("value"), scope)
                typed = self.type_ref(member.child_by_field_name("type"), scope)
                if typed is not None:
                    value = _any((value, Ref("instance", parts=(typed,))))
                if name and value.kind != "unknown":
                    self.classes[cid].fields[name] = value
        return _Scope(scope, cid=cid)

    # calls

    def call(self, node: Node, scope: _Scope) -> None:
        function = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        if function is None or arguments is None:
            return
        callee = self.ref(function, scope)
        at = node.start_point.row + 1
        if function.type == "member_expression":
            op = _text(function.child_by_field_name("property"))
            model = function.child_by_field_name("object")
            if (op in READ_OPS or op in WRITE_OPS) and model is not None and (
                model.type == "member_expression"
            ):  # fmt: skip
                receiver = self.ref(model.child_by_field_name("object"), scope)
                accessor = _text(model.child_by_field_name("property"))
                if receiver.kind != "unknown":
                    self.sites.append(Site(self.caller(at), receiver, accessor, op, at))
        if arguments.type == "template_string":  # a tagged template: db.$queryRaw`...`
            sql = _template(arguments)
            if sql is not None and looks_like_sql(sql) and callee.kind != "unknown":
                self.raw.append(RawSql(self.caller(at), callee, 0, sql[:MAX_SQL], at))
            return
        args = [c for c in arguments.named_children if c.type != "comment"]
        for index, arg in enumerate(args):
            sql = _template(arg)
            if sql is not None:
                if looks_like_sql(sql) and callee.kind != "unknown":
                    self.raw.append(RawSql(self.caller(at), callee, index, sql[:MAX_SQL], at))
                continue
            if arg.type in _FUNCTIONS or callee.kind == "unknown":
                continue
            value = self.ref(arg, scope)
            if value.kind in ("param", "top", "import", "member", "derived", "this", "call", "any"):
                self.passes.append(Pass(callee, index, value, at))

    # the walk

    def run(self) -> PrismaCode:  # noqa: PLR0912 - one per syntax
        tree = self.result.tree
        if tree is None:
            return PrismaCode(self.result.path)
        root = tree.root_node
        self.collect_tops(root)
        program = _Scope(None)
        stack: list[tuple[Node, _Scope]] = [(root, program)]
        while stack:
            node, scope = stack.pop()
            inner = scope
            kind = node.type
            top = scope is program
            if kind in _FUNCTIONS:
                inner = self.function(node, scope)
                if kind in ("function_declaration", "generator_function_declaration") and top:
                    self.tops[_text(node.child_by_field_name("name"))] = Ref(
                        "fn", a=str(node.start_byte)
                    )
            elif kind in ("class_declaration", "class"):
                inner = self.klass(node, scope)
                if kind == "class_declaration" and top:
                    self.tops[_text(node.child_by_field_name("name"))] = Ref(
                        "class", a=str(node.start_byte)
                    )
            elif kind in ("lexical_declaration", "variable_declaration"):
                self.declare(node, scope, top=top)
            elif kind == "export_statement" and top:
                self.export_statement(node, scope)
            elif kind == "assignment_expression" and top:
                self.module_exports(node, scope)
            elif kind == "return_statement" and scope.fid:
                value = next((c for c in node.named_children if c.type != "comment"), None)
                if value is not None:
                    self.returns[scope.fid].append(self.ref(value, scope))
            elif kind == "call_expression":
                self.call(node, scope)
            # Children whose scope is the declaration's (an export's declaration is the
            # program's): visited in source order.
            children = node.named_children
            if kind == "export_statement" or (kind == "expression_statement" and top):
                inner = scope
            stack.extend((child, inner) for child in reversed(children))
        functions = {
            fid: replace(f, returns=tuple(self.returns.get(fid, ()))[:MAX_VALUES])
            for fid, f in self.functions.items()
        }
        return PrismaCode(
            self.result.path,
            self.imports,
            self.tops,
            self.exports,
            tuple(self.stars),
            functions,
            self.classes,
            tuple(self.sites),
            tuple(self.passes),
            tuple(self.raw),
        )


def _pattern_names(pattern: Node | None) -> list[str]:
    if pattern is None:
        return []
    if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
        return [_text(pattern)]
    found: list[str] = []
    for child in pattern.named_children:
        if child.type == "pair_pattern":
            found += _pattern_names(child.child_by_field_name("value"))
        elif child.type == "object_assignment_pattern":
            found += _pattern_names(child.child_by_field_name("left"))
        elif child.type in ("shorthand_property_identifier_pattern", "identifier"):
            found.append(_text(child))
    return found


def scan_code(result: ParseResult, definitions: Sequence[Definition]) -> PrismaCode:
    """One parsed JavaScript or TypeScript file's bindings, query sites and raw SQL."""
    if result.tree is None or not result.ok:
        return PrismaCode(result.path)
    return _Scanner(result, definitions).run()


# ---------------------------------------------------------------- resolving


Value = tuple[str, Ref]  # (the file it is in, what it is there)


class _Resolver:
    """What bindings are, over the files (see the module)."""

    def __init__(self, project: Project, files: Mapping[str, PrismaCode]) -> None:
        self.files = files
        configs = project.configs

        def read(path: str) -> bytes | None:
            text = configs.get(path)
            return text.encode() if text is not None else None

        self.resolver = ModuleResolver(project.paths, ProjectConfig.load(project.paths, read))
        self.modules: dict[tuple[str, str], str | None] = {}
        self.memo: dict[Value, tuple[Value, ...]] = {}
        self.active: set[Value] = set()
        self.params: dict[tuple[str, str, int], bool] = {}
        self.params_active: set[tuple[str, str, int]] = set()
        self.forwarders: dict[tuple[str, str, int, str], bool] = {}
        self.callers: dict[tuple[str, str], list[tuple[str, Pass]]] | None = None
        self.cuts = 0  # answers a cycle (or the depth) cut short: not kept

    def module(self, path: str, source: str) -> str | None:
        key = (path, source)
        if key not in self.modules:
            found = self.resolver.resolve(path, source)
            self.modules[key] = found.path if found.kind is ResolutionKind.FILE else None
        return self.modules[key]

    def values(self, path: str, ref: Ref, depth: int = 0) -> tuple[Value, ...]:
        key = (path, ref)
        if key in self.memo:
            return self.memo[key]
        if key in self.active or depth > MAX_DEPTH:
            self.cuts += 1
            return ()
        self.active.add(key)
        cuts = self.cuts
        try:
            found = tuple(dict.fromkeys(self._values(path, ref, depth + 1)))[:MAX_VALUES]
        finally:
            self.active.discard(key)
        if self.cuts == cuts:
            self.memo[key] = found  # only what no cycle cut short
        return found

    def _values(self, path: str, ref: Ref, depth: int) -> Iterator[Value]:  # noqa: PLR0912 - one per kind
        f = self.files.get(path)
        kind = ref.kind
        if kind == "top":
            held = f.tops.get(ref.a) if f is not None else None
            if held is not None:
                yield from self.values(path, held, depth)
        elif kind == "import":
            yield from self.imported(path, ref.a, ref.b, depth)
        elif kind == "member":
            for where, base in self.values(path, ref.parts[0], depth):
                yield from self.member(where, base, ref.a, depth)
        elif kind == "call":
            for where, callee in self.values(path, ref.parts[0], depth):
                if callee.kind == "fn":
                    g = self.files.get(where)
                    function = g.functions.get(callee.a) if g is not None else None
                    for returned in function.returns if function is not None else ():
                        yield from self.values(where, returned, depth)
                elif callee.kind == "client_method" and callee.a in CLIENT_RETURNING:
                    yield where, CLIENT
        elif kind == "any":
            for part in ref.parts:
                yield from self.values(path, part, depth)
        elif kind == "instance":
            for where, made in self.values(path, ref.parts[0], depth):
                if self.client_type(where, made, depth):
                    yield where, CLIENT
                elif made.kind == "class":
                    yield where, Ref("instance_of", a=made.a)
        elif kind == "param":
            if self.client_param(path, ref.a, ref.index):
                yield path, CLIENT
            else:
                yield path, ref
        elif kind == "derived":
            return
        else:  # client, fn, class, object, this, external, unknown
            yield path, ref

    def imported(self, path: str, source: str, name: str, depth: int) -> Iterator[Value]:
        if name in CLIENT_TYPES or name == "Prisma":
            yield path, Ref("external", a=source, b=name)  # Prisma's own, wherever generated
            return
        target = self.module(path, source)
        g = self.files.get(target) if target is not None else None
        if target is None or g is None:
            yield path, Ref("external", a=source, b=name)
            return
        if name == "*":
            if "=" in g.exports:
                yield from self.values(target, g.exports["="], depth)
            else:
                yield target, Ref("module")
            return
        yield from self.exported(target, name, depth)

    def exported(self, path: str, name: str, depth: int) -> Iterator[Value]:
        g = self.files.get(path)
        if g is None:
            return
        held = g.exports.get(name)
        if held is None and name == "default":
            held = g.exports.get("=")
        if held is not None:
            yield from self.values(path, held, depth)
            return
        if "=" in g.exports:
            yield from self.values(path, _member(g.exports["="], name), depth)
            return
        for source in g.stars:
            target = self.module(path, source)
            if target is not None and depth < MAX_DEPTH:
                yield from self.exported(target, name, depth + 1)

    def member(self, path: str, base: Ref, prop: str, depth: int) -> Iterator[Value]:
        if base.kind == "object":
            for key, part in zip(base.keys, base.parts, strict=False):
                if key == prop:
                    yield from self.values(path, part, depth)
        elif base.kind == "module":
            yield from self.exported(path, prop, depth)
        elif base.kind == "client":
            yield path, Ref("client_method" if prop.startswith("$") else "model", a=prop)
        elif base.kind in ("this", "instance_of"):
            g = self.files.get(path)
            held = g.classes.get(base.a) if g is not None else None
            if held is not None and prop in held.fields:
                yield from self.values(path, held.fields[prop], depth)
        elif base.kind == "external":
            yield path, Ref("external", a=base.a, b=f"{base.b}.{prop}")

    def client_type(self, path: str, made: Ref, depth: int) -> bool:
        """Whether an instance of ``made`` is a client (Prisma's type, a class extending it)."""
        if made.kind == "external":
            return made.b in CLIENT_TYPES
        if made.kind != "class":
            return False
        g = self.files.get(path)
        held = g.classes.get(made.a) if g is not None else None
        if held is None or held.extends is None or depth > MAX_DEPTH:
            return False
        return any(
            self.client_type(where, above, depth + 1)
            for where, above in self.values(path, held.extends, depth)
        )

    def is_client(self, path: str, ref: Ref) -> bool:
        return any(value.kind == "client" for _, value in self.values(path, ref))

    def callee_is(self, path: str, callee: Ref, method: str, index: int) -> bool:
        """Whether calling ``callee`` with an argument at ``index`` hands it to the client's
        ``method``'s first argument (itself, or a function of the repository's own that does)."""
        if index == 0 and callee.kind == "member" and callee.a == method and method in RAW_METHODS:
            return True  # Prisma's raw methods, by their own names
        for where, value in self.values(path, callee):
            if value.kind == "client_method" and value.a == method and index == 0:
                return True
            if value.kind == "fn" and self.forwards(where, value.a, index, method):
                return True
        return False

    def forwards(self, path: str, fid: str, index: int, method: str) -> bool:
        """Whether the function hands its parameter ``index`` to ``method`` (see above)."""
        key = (path, fid, index, method)
        if key in self.forwarders:
            return self.forwarders[key]
        self.forwarders[key] = False  # a cycle forwards nothing (and is found once)
        param = Ref("param", a=fid, index=index)
        g = self.files.get(path)
        found = any(
            (p.arg == param or (p.arg.kind == "derived" and p.arg.parts == (param,)))
            and self.callee_is(path, p.callee, method, p.index)
            for p in (g.passes if g is not None else ())
        )
        self.forwarders[key] = found
        return found

    def client_param(self, path: str, fid: str, index: int) -> bool:
        key = (path, fid, index)
        if key in self.params:
            return self.params[key]
        if key in self.params_active:
            self.cuts += 1
            return False
        self.params_active.add(key)
        cuts = self.cuts
        try:
            found = self._client_param(path, fid, index)
        finally:
            self.params_active.discard(key)
        if self.callers is not None and (found or self.cuts == cuts):
            self.params[key] = found
        return found

    def _client_param(self, path: str, fid: str, index: int) -> bool:
        g = self.files.get(path)
        function = g.functions.get(fid) if g is not None else None
        if function is None:
            return False
        typed = function.types[index] if index < len(function.types) else None
        if typed is not None and self.is_client(path, Ref("instance", parts=(typed,))):
            return True
        if function.callback is not None and index == 0:
            callee, position = function.callback
            if self.callee_is(path, callee, TRANSACTION, position):
                return True
        for where, given in (self.callers or {}).get((path, fid), ()):
            if given.index == index and self.is_client(where, given.arg):
                return True
        return False

    def index_callers(self) -> None:
        """Which calls pass what to each function of the repository (the parameters' clients
        are known only after: until then they come from annotations and transactions)."""
        callers: dict[tuple[str, str], list[tuple[str, Pass]]] = defaultdict(list)
        for path, f in sorted(self.files.items()):
            for given in f.passes:
                for where, value in self.values(path, given.callee):
                    if value.kind == "fn":
                        callers[(where, value.a)].append((path, given))
        self.callers = dict(callers)
        self.memo.clear()
        self.params.clear()


# ---------------------------------------------------------------- the graph


@dataclass(slots=True)
class PrismaReport:
    schemas: int = 0
    models: int = 0
    tables: int = 0  # table nodes added
    columns: int = 0
    sites: int = 0  # <x>.<model>.<op>() calls read
    linked: int = 0  # ... whose receiver is a client and whose model is the schema's
    not_client: int = 0  # ... whose receiver isn't known to be a client
    unknown_model: int = 0  # ... a client's property no model has
    statements: int = 0  # raw SQL the client runs
    sql_errors: int = 0


@dataclass(slots=True)
class PrismaGraph:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    report: PrismaReport


class _Linker:
    def __init__(
        self,
        project: Project,
        schemas: Sequence[PrismaSchema],
        code: Mapping[str, PrismaCode],
        known: Sequence[GraphNode],
    ) -> None:
        self.project = project
        self.schemas = schemas
        self.code = code
        self.nodes: dict[str, GraphNode] = {n.key: n for n in known}
        self.edges: list[GraphEdge] = []
        self.report = PrismaReport()
        self.models: dict[str, PrismaModel] = {}  # by accessor

    def table(self, name: str, *, path: str | None, line: int, source: str) -> str:
        key = f"table {name.lower()}"
        existing = self.nodes.get(key)
        if existing is None:
            self.nodes[key] = GraphNode(
                key=key,
                kind=NodeKind.TABLE,
                name=name,
                path=path,
                start_line=line,
                end_line=line,
                lang="sql",
                attrs={"sources": [source]},
                owner=path,
            )
            self.report.tables += 1
        elif source not in existing.attrs.get("sources", []):
            sources = [*existing.attrs.get("sources", []), source]
            self.nodes[key] = replace(existing, attrs={**existing.attrs, "sources": sources})
        return key

    def run(self) -> PrismaGraph:
        names = {m.name for schema in self.schemas for m in schema.models}
        for schema in self.schemas:
            self.report.schemas += 1
            for model in schema.models:
                # A field typed by another model is a relation, @relation or not: no column.
                kept = tuple(f for f in model.fields if f.type not in names)
                self.model(replace(model, fields=kept))
        if not self.models:
            return PrismaGraph(list(self.nodes.values()), self.edges, self.report)
        self.foreign_keys()
        resolver = _Resolver(self.project, self.code)
        resolver.index_callers()
        for path, f in sorted(self.code.items()):
            for site in f.sites:
                self.site(resolver, path, site)
            for raw in f.raw:
                self.raw(resolver, path, raw)
        return PrismaGraph(list(self.nodes.values()), self.edges, self.report)

    def model(self, model: PrismaModel) -> None:
        self.models.setdefault(model.accessor, model)
        key = f"orm_model prisma {model.path}#{model.name}"
        self.nodes[key] = GraphNode(
            key=key,
            kind=NodeKind.ORM_MODEL,
            name=model.name,
            path=model.path,
            start_line=model.start_line,
            end_line=model.end_line,
            lang="prisma",
            attrs={
                "framework": "prisma",
                "table": model.table,
                **({"view": True} if model.view else {}),
            },
            owner=model.path,
        )
        self.report.models += 1
        table = self.table(model.table, path=model.path, line=model.start_line, source="model")
        self.edges.append(
            GraphEdge(
                key,
                table,
                EdgeType.MAPS_TO,
                Provenance.CONTRACT,
                evidence_path=model.path,
                evidence_line=model.start_line,
                attrs={"named": "explicit" if model.table != model.name else "model name"},
                owner=model.path,
            )
        )
        for f in model.fields:
            column = f"column {model.table.lower()}.{f.column}"
            if column in self.nodes:
                continue
            attrs: dict[str, Any] = {"table": table, "type": f.type, "nullable": f.optional}
            if f.pk:
                attrs["pk"] = True
            self.nodes[column] = GraphNode(
                key=column,
                kind=NodeKind.COLUMN,
                name=f.column,
                path=model.path,
                start_line=f.line,
                end_line=f.line,
                qualified_name=f"{model.table}.{f.column}",
                lang="sql",
                attrs=attrs,
                owner=model.path,
            )
            self.report.columns += 1

    def foreign_keys(self) -> None:
        by_name = {m.name: m for m in self.models.values()}
        for model in self.models.values():
            for f in model.fields:
                other = by_name.get(f.foreign[0]) if f.foreign else None
                key = f"column {model.table.lower()}.{f.column}"
                if other is None or f.foreign is None or key not in self.nodes:
                    continue
                target = next((g.column for g in other.fields if g.name == f.foreign[1]), None)
                node = self.nodes[key]
                self.nodes[key] = replace(
                    node,
                    attrs={
                        **node.attrs,
                        "references": f"table {other.table.lower()}",
                        "references_column": target or f.foreign[1],
                    },
                )

    def site(self, resolver: _Resolver, path: str, site: Site) -> None:
        self.report.sites += 1
        if not resolver.is_client(path, site.receiver):
            self.report.not_client += 1
            return
        model = self.models.get(site.model)
        if model is None:
            self.report.unknown_model += 1
            return
        self.report.linked += 1
        self.edges.append(
            GraphEdge(
                site.src,
                f"table {model.table.lower()}",
                EdgeType.WRITES if site.op in WRITE_OPS else EdgeType.READS,
                Provenance.IMPORT_RESOLVED,
                confidence=confidence_of(Provenance.IMPORT_RESOLVED),
                evidence_path=path,
                evidence_line=site.line,
                attrs={"model": f"orm_model prisma {model.path}#{model.name}", "via": site.op},
                owner=path,
            )
        )

    def raw(self, resolver: _Resolver, path: str, raw: RawSql) -> None:
        if not any(resolver.callee_is(path, raw.callee, m, raw.index) for m in RAW_METHODS):
            return
        parsed = tables(raw.sql)
        reads, writes = list(parsed.reads), list(parsed.writes)
        if parsed.error:
            self.report.sql_errors += 1
            reads, writes = self.named_tables(raw.sql)
        key = f"sql_statement {path}:{raw.line}"
        self.nodes.setdefault(
            key,
            GraphNode(
                key=key,
                kind=NodeKind.SQL_STATEMENT,
                name=" ".join(raw.sql.split())[:MAX_NAME],
                path=path,
                start_line=raw.line,
                end_line=raw.line,
                lang="sql",
                attrs={
                    "kind": parsed.kind,
                    "sql": raw.sql[:MAX_SQL_ATTR],
                    "via": "prisma",
                    "function": raw.src,
                    **({"error": parsed.error} if parsed.error else {}),
                },
                owner=path,
            ),
        )
        self.report.statements += 1
        for names, kind in ((reads, EdgeType.READS), (writes, EdgeType.WRITES)):
            for name in names:
                table, declared = self.sql_table(name, raw.line)
                confidence = (
                    KNOWN_TABLE_CONFIDENCE if declared else confidence_of(Provenance.NAME_UNIQUE)
                )
                for src in (key, raw.src):
                    self.edges.append(
                        GraphEdge(
                            src,
                            table,
                            kind,
                            Provenance.NAME_UNIQUE,
                            confidence=confidence,
                            evidence_path=path,
                            evidence_line=raw.line,
                            attrs={"sql": key},
                            owner=path,
                        )
                    )

    def declared(self) -> dict[str, str]:
        return {
            n.name.lower(): k
            for k, n in self.nodes.items()
            if n.kind is NodeKind.TABLE and set(n.attrs.get("sources", [])) - {"sql"}
        }

    def named_tables(self, sql: str) -> tuple[list[str], list[str]]:
        """The declared tables a statement sqlglot couldn't read names (see the module)."""
        declared = self.declared()
        reads: list[str] = []
        writes: list[str] = []
        for keyword, name in _SQL_NAME_RE.findall(sql):
            bare = name.rsplit(".", 1)[-1].strip('"`').lower()
            if bare not in declared:
                continue
            target = writes if keyword.lower() in ("into", "update") else reads
            if bare not in target:
                target.append(bare)
        if re.match(r"\s*delete\b", sql, re.IGNORECASE):
            writes += [r for r in reads if r not in writes]
            reads = []
        return reads, writes

    def sql_table(self, name: str, line: int) -> tuple[str, bool]:
        for candidate in (name, name.rsplit(".", 1)[-1]):
            node = self.nodes.get(f"table {candidate.lower()}")
            if node is not None:
                declared = bool(set(node.attrs.get("sources", [])) - {"sql"})
                return self.table(node.name, path=node.path, line=line, source="sql"), declared
        return self.table(name, path=None, line=0, source="sql"), False


def link(
    project: Project,
    schemas: Iterable[PrismaSchema],
    code: Mapping[str, PrismaCode],
    known: Sequence[GraphNode] = (),
) -> PrismaGraph:
    """The snapshot's Prisma graph (see the module); ``known``: the data layer's nodes so far
    (orm.py's and jpa.py's: a table both name is one node). With no model, only ``known``."""
    return _Linker(
        project,
        [s for s in schemas if s.models],
        {p: c for p, c in code.items() if not c.empty},
        known,
    ).run()
