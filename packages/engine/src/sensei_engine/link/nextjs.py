"""Next.js route handlers and API routes to ``ApiEndpoint`` nodes and ``HANDLED_BY`` edges to
their handlers (3.27), for JavaScript and TypeScript: what :mod:`sensei_engine.link.fastapi` and
:mod:`sensei_engine.link.spring` are for Python and Java, in the same shapes.

Next.js routes by the file system, so a route is where its file is:

- **App Router**: a ``route.{js,jsx,ts,tsx}`` file under the app's ``app/`` (or ``src/app/``)
  folder serves the URL its folders spell, once for each HTTP method it exports by name
  (``export async function GET``, ``export const POST = ...``, ``export { handler as PUT }``,
  ``export { DELETE } from "./x"``: Next's own ``GET``, ``HEAD``, ``POST``, ``PUT``, ``PATCH``,
  ``DELETE`` and ``OPTIONS``). A route group's folder (``(admin)``) and a parallel route's slot
  (``@modal``) aren't part of the URL; a private folder (``_lib``) and an intercepting route's
  (``(.)photo``) hold no routes;
- **Pages Router**: a file under ``pages/api/`` (or ``src/pages/api/``) serves its path (an
  ``index`` file its folder's) with its default export, every method: an endpoint for each of
  :data:`ANY_METHODS` (``attrs.any_method``), unless the file compares ``req.method`` with
  methods (``req.method !== "POST"``, ``case "GET":``), whose endpoints it then has. Tests next
  to them (``*.test.ts``, ``__tests__/``) aren't routes.

Folders: ``[id]`` is a parameter (``{}``), ``[...slug]`` and ``[[...slug]]`` the catch-all
``{*}`` (which 3.10 also matches at the folder itself, as the optional one is). The endpoint's key
is ``api_endpoint <METHOD> <path_norm>``, as FastAPI's.

**The app**: a folder holding ``next.config.*`` or a ``package.json`` that depends on ``next``
(the nearest above the file; with no app marked anywhere, the repository's root). A
``basePath`` its ``next.config`` sets to a string literal comes before every route
(``attrs.base_path``); one read from the environment is left out, as the URL then is the bare
route's.

**Handlers**: the function an export names, in the file or imported (one import followed). An
export that wraps one (``export const GET = withAuth(list)``) is handled by the function it wraps
(its first argument naming one); one that wraps an inline function, or is one, by the export's
own definition. ``HANDLED_BY`` from each endpoint to it is ``contract`` (1.0): the file and its
export are the route, as Next builds its router from them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from posixpath import basename, dirname
from typing import Any, cast

from tree_sitter import Node

from sensei_core.models import EdgeType, NodeKind, Provenance
from sensei_engine.graph.confidence import confidence_of
from sensei_engine.graph.project import Definition, Project
from sensei_engine.graph.writer import GraphEdge, GraphNode
from sensei_engine.imports.ecma.config import ProjectConfig
from sensei_engine.imports.ecma.resolve import ModuleResolver, ResolutionKind
from sensei_engine.link.pytree import line, walk
from sensei_engine.parse.parser import ParseResult

APP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
ANY_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")  # a Pages Router handler's
DEFAULT = "default"

_ROUTE_FILE = re.compile(r"^route\.(?:js|jsx|ts|tsx)$")
_PAGES_FILE = re.compile(r"\.(?:js|jsx|ts|tsx)$")
_TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$|(?:^|/)__tests__/")
_NEXT_CONFIG = re.compile(r"^next\.config\.(?:js|cjs|mjs|ts|mts|cts)$")
_GROUP = re.compile(r"^\([^().]*\)$")  # (admin): a route group
_INTERCEPT = re.compile(r"^\(\.{1,3}\)")  # (.)photo, (..)photo, (...)photo
_CATCH_ALL = re.compile(r"^\[\[?\.\.\.[^\]]+\]\]?$")
_PARAM = re.compile(r"^\[[^\]]+\]$")
_BASE_PATH = re.compile(r"""\bbasePath\s*:\s*(['"`])(/[^'"`$]*)\1""")
_FUNCTIONS = frozenset({"function_expression", "arrow_function", "function", "generator_function"})


def candidate(path: str) -> bool:
    """Whether ``path`` may be a route file by its name and folders (the pool scans only these;
    which app it is in is known when the project is)."""
    name = basename(path)
    parts = path.split("/")
    if _ROUTE_FILE.match(name) and "app" in parts[:-1]:
        return True
    return (
        bool(_PAGES_FILE.search(name))
        and "/pages/api/" in f"/{path}"
        and not _TEST_FILE.search(f"/{path}")
    )


# ---------------------------------------------------------------- what one file says


@dataclass(frozen=True, slots=True)
class Export:
    """What one export of a route file is: the name it is exported as (``GET``, ``default``),
    the local name that holds its function (None: an inline one), the name of the definition
    the export itself is (``GET``, ``default``: None when it has none), or the module it is
    re-exported from with the name there."""

    exported: str
    line: int
    local: str | None = None
    own: str | None = None
    source: str | None = None  # export { X } from "<source>"


@dataclass(frozen=True, slots=True)
class FileNext:
    """One candidate route file's facts (picklable: they leave the pool)."""

    path: str
    exports: tuple[Export, ...] = ()
    imports: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    compared_methods: tuple[str, ...] = ()  # the methods ``req.method`` is compared with


def _text(result: ParseResult, node: Node | None) -> str:
    return result.text(node) if node is not None else ""


def _string(result: ParseResult, node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return "".join(_text(result, c) for c in node.named_children if c.type == "string_fragment")


def _unwrapped(node: Node) -> Node:
    """An expression without the parentheses, ``as``/``satisfies`` and ``!`` around it."""
    while node.type in (
        "parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"
    ) and node.named_children:  # fmt: skip
        node = node.named_children[0]
    return node


def _wrapped(result: ParseResult, value: Node) -> tuple[str | None, bool]:
    """What an exported value's function is: a name (``list``, the first argument of
    ``withAuth(list)`` naming one), and whether it is an inline function instead."""
    value = _unwrapped(value)
    if value.type == "identifier":
        return _text(result, value), False
    if value.type in _FUNCTIONS:
        return None, True
    if value.type == "call_expression":
        arguments = value.child_by_field_name("arguments")
        for argument in arguments.named_children if arguments is not None else ():
            found, inline = _wrapped(result, argument)
            if found is not None or inline:
                return found, inline
    return None, False


def _imports(result: ParseResult, root: Node) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        source = _string(result, statement.child_by_field_name("source"))
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        if source is None or clause is None:
            continue
        for part in clause.named_children:
            if part.type == "identifier":
                found[_text(result, part)] = (source, DEFAULT)
            elif part.type == "named_imports":
                for spec in part.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    found[_text(result, alias or name)] = (source, _text(result, name))
    return found


def _exports(result: ParseResult, root: Node) -> Iterator[Export]:
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        at = line(statement)
        default = any(c.type == "default" for c in statement.children)
        declaration = statement.child_by_field_name("declaration")
        value = statement.child_by_field_name("value")
        if declaration is not None and declaration.type in (
            "function_declaration", "generator_function_declaration"
        ):  # fmt: skip
            name = _text(result, declaration.child_by_field_name("name")) or None
            own = name or (DEFAULT if default else None)
            yield Export(DEFAULT if default else name or "", at, local=name, own=own)
        elif declaration is not None and declaration.type in (
            "lexical_declaration", "variable_declaration"
        ):  # fmt: skip
            for declarator in declaration.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name = _text(result, declarator.child_by_field_name("name"))
                given = declarator.child_by_field_name("value")
                local, _ = _wrapped(result, given) if given is not None else (None, False)
                yield Export(name, at, local=local, own=name)
        elif default and value is not None:
            local, inline = _wrapped(result, value)
            yield Export(DEFAULT, at, local=local, own=DEFAULT if inline else None)
        else:
            clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
            source = _string(result, statement.child_by_field_name("source"))
            for spec in clause.named_children if clause is not None else ():
                if spec.type != "export_specifier":
                    continue
                name = _text(result, spec.child_by_field_name("name"))
                alias = spec.child_by_field_name("alias")
                yield Export(_text(result, alias) if alias else name, at, local=name, source=source)


def _compared_methods(result: ParseResult, root: Node) -> tuple[str, ...]:
    """The methods a file compares ``<x>.method`` with (``===``/``!==``, a ``switch``'s cases)."""
    found: set[str] = set()

    def is_method(node: Node | None) -> bool:
        node = _unwrapped(node) if node is not None else None
        return (
            node is not None
            and node.type == "member_expression"
            and _text(result, node.child_by_field_name("property")) == "method"
        )

    for node in walk(root):
        if node.type == "binary_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            for a, b in ((left, right), (right, left)):
                value = _string(result, b)
                if is_method(a) and value is not None:
                    found.add(value.upper())
        elif node.type == "switch_statement" and is_method(node.child_by_field_name("value")):
            body = node.child_by_field_name("body")
            for case in body.named_children if body is not None else ():
                value = _string(result, case.child_by_field_name("value"))
                if case.type == "switch_case" and value is not None:
                    found.add(value.upper())
    return tuple(sorted(found & set(APP_METHODS)))


def scan(result: ParseResult) -> FileNext | None:
    """A candidate route file's exports and imports (None: not a candidate, or no tree)."""
    tree = result.tree
    if tree is None or not candidate(result.path):
        return None
    root = tree.root_node
    pages = not _ROUTE_FILE.match(basename(result.path))
    return FileNext(
        result.path,
        tuple(_exports(result, root)),
        _imports(result, root),
        _compared_methods(result, root) if pages else (),
    )


# ---------------------------------------------------------------- the apps


def _depends_on_next(text: str) -> bool:
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    manifest = cast("dict[str, Any]", data)
    return any(
        isinstance(manifest.get(key), dict) and "next" in manifest[key]
        for key in ("dependencies", "devDependencies", "peerDependencies")
    )


def app_roots(project: Project) -> dict[str, str]:
    """Each Next.js app's folder and the ``basePath`` its config sets ("": none known)."""
    found: dict[str, str] = {}
    for path in sorted(project.paths):
        name = basename(path)
        folder = dirname(path)
        if _NEXT_CONFIG.match(name):
            base = _BASE_PATH.search(project.configs.get(path, ""))
            if base is not None or folder not in found:
                found[folder] = base[2].rstrip("/") if base is not None else ""
        elif name == "package.json" and _depends_on_next(project.configs.get(path, "")):
            found.setdefault(folder, "")
    return found


@dataclass(frozen=True, slots=True)
class RouteFile:
    root: str  # the app's folder
    router: str  # "app" or "pages"
    path: str  # the URL its folders spell, as written ("/api/items/[id]")


def _segments(parts: Sequence[str], *, app: bool) -> list[str] | None:
    """The URL's segments for a route's folders (None: a folder that holds no routes)."""
    kept: list[str] = []
    for part in parts:
        if app and (part.startswith("_") or _INTERCEPT.match(part)):
            return None  # a private folder, an intercepting route
        if app and (_GROUP.match(part) or part.startswith("@")):
            continue
        kept.append(part)
    return kept


def route_file(path: str, roots: Mapping[str, str]) -> RouteFile | None:
    """Which app's route ``path`` is, and the URL it serves (None: not a route file)."""
    marked = roots or {"": ""}
    best: RouteFile | None = None
    for root in sorted(marked, key=len, reverse=True):
        inside = path[len(root) + 1 :] if root else path
        if root and not path.startswith(root + "/"):
            continue
        parts = inside.split("/")
        found: RouteFile | None = None
        for prefix in ((), ("src",)):
            head = len(prefix)
            if tuple(parts[:head]) != prefix:
                continue
            if parts[head : head + 1] == ["app"] and _ROUTE_FILE.match(parts[-1]):
                kept = _segments(parts[head + 1 : -1], app=True)
                if kept is not None:
                    found = RouteFile(root, "app", "/" + "/".join(kept))
            elif parts[head : head + 2] == ["pages", "api"] and candidate(path):
                stem = re.sub(r"\.[^.]+$", "", parts[-1])
                kept = [*parts[head + 1 : -1], *([] if stem == "index" else [stem])]
                found = RouteFile(root, "pages", "/" + "/".join(kept))
            if found is not None:
                break
        if found is not None:
            best = found
            break
    return best


def to_url(path: str) -> str:
    """A route's folders as the URL template endpoints are keyed by: ``[id]`` → ``{}``,
    ``[...slug]``/``[[...slug]]`` → ``{*}``."""
    segments: list[str] = []
    for part in path.split("/"):
        if not part:
            continue
        if _CATCH_ALL.match(part):
            segments.append("{*}")
            break
        segments.append("{}" if _PARAM.match(part) else part)
    return "/" + "/".join(segments)


# ---------------------------------------------------------------- routes


@dataclass(slots=True)
class NextReport:
    apps: dict[str, str] = field(default_factory=dict[str, str])  # folder: basePath
    files: int = 0  # route files read
    endpoints: int = 0
    any_method: int = 0  # Pages Router handlers taking every method
    no_handler: int = 0  # an export whose function wasn't found
    duplicates: int = 0  # a method and path another route (or framework) had


@dataclass(slots=True)
class NextRoutes:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    report: NextReport


@dataclass(frozen=True, slots=True)
class _Route:
    method: str
    path: str  # the URL, base path included, as written
    norm: str
    handler: str | None
    file: str
    line: int
    export: str
    router: str
    root: str
    base_path: str
    any_method: bool


class _Handlers:
    """The definition an export's function is, in its file or imported."""

    def __init__(self, project: Project, files: Mapping[str, FileNext]) -> None:
        self.project = project
        self.files = files
        configs = project.configs

        def read(path: str) -> bytes | None:
            text = configs.get(path)
            return text.encode() if text is not None else None

        self.resolver = ModuleResolver(project.paths, ProjectConfig.load(project.paths, read))
        self.tops: dict[str, dict[str, Definition]] = {}

    def top(self, path: str) -> dict[str, Definition]:
        """A file's top-level definitions, by name (functions over variables)."""
        if path not in self.tops:
            by_name: dict[str, Definition] = {}
            for d in self.project.definitions.get(path, ()):
                if d.qualified_name == d.name and d.kind != "module":
                    held = by_name.get(d.name)
                    if held is None or (held.kind != "function" and d.kind == "function"):
                        by_name[d.name] = d
            self.tops[path] = by_name
        return self.tops[path]

    def module(self, path: str, source: str) -> str | None:
        found = self.resolver.resolve(path, source)
        return found.path if found.kind is ResolutionKind.FILE else None

    def named(self, path: str, name: str, imports: Mapping[str, tuple[str, str]]) -> str | None:
        """The definition ``name`` is in the file at ``path`` (one import followed)."""
        here = self.top(path).get(name)
        if here is not None:
            return here.symbol_key
        source = imports.get(name)
        if source is None:
            return None
        return self.exported(path, *source)

    def exported(self, path: str, source: str, name: str) -> str | None:
        """The definition the module ``source`` (imported in ``path``) exports as ``name``."""
        target = self.module(path, source)
        if target is None:
            return None
        there = self.top(target)
        if name != DEFAULT:
            found = there.get(name)
            return found.symbol_key if found is not None else None
        other = self.files.get(target)
        for export in other.exports if other is not None else ():
            if export.exported == DEFAULT:
                local = export.own or export.local
                found = there.get(local) if local else None
                return found.symbol_key if found is not None else None
        found = there.get(DEFAULT)
        return found.symbol_key if found is not None else None

    def of(self, f: FileNext, export: Export) -> str | None:
        if export.source is not None:
            return self.exported(f.path, export.source, export.local or export.exported)
        if export.local is not None:
            found = self.named(f.path, export.local, f.imports)
            if found is not None:
                return found
        if export.own is not None:
            found = self.top(f.path).get(export.own)
            return found.symbol_key if found is not None else None
        return None


def _routes(project: Project, files: Mapping[str, FileNext], report: NextReport) -> list[_Route]:
    roots = app_roots(project)
    report.apps = {root or ".": base for root, base in sorted(roots.items())}
    handlers = _Handlers(project, files)
    found: list[_Route] = []
    for path, f in sorted(files.items()):
        where = route_file(path, roots)
        if where is None:
            continue
        report.files += 1
        base = roots.get(where.root, "")
        url = (base + where.path).rstrip("/") or "/"
        exports: list[tuple[str, Export, bool]] = []
        if where.router == "app":
            exports = [(e.exported, e, False) for e in f.exports if e.exported in APP_METHODS]
        else:
            default = next((e for e in f.exports if e.exported == DEFAULT), None)
            if default is not None:
                methods = f.compared_methods or ANY_METHODS
                any_method = not f.compared_methods
                report.any_method += any_method
                exports = [(m, default, any_method) for m in methods]
        for method, export, any_method in exports:
            handler = handlers.of(f, export)
            if handler is None:
                report.no_handler += 1
            found.append(
                _Route(
                    method, url, to_url(url), handler, path, export.line, export.exported,
                    where.router, where.root, base, any_method,
                )
            )  # fmt: skip
    return found


def next_routes(
    project: Project, files: Mapping[str, FileNext], *, taken: frozenset[str] = frozenset()
) -> NextRoutes:
    """The apps' endpoints and their handlers (see the module); ``files``: each candidate
    route file's facts, by path; ``taken``: endpoint keys another framework has (kept)."""
    report = NextReport()
    lines = {d.symbol_key: d for ds in project.definitions.values() for d in ds}
    chosen: dict[str, _Route] = {}
    for route in _routes(project, files, report):
        key = f"api_endpoint {route.method} {route.norm}"
        held = chosen.get(key)
        if key in taken or held is not None:
            report.duplicates += 1
            # A route that names the method wins the path over one that takes every method.
            if key in taken or held is None or not held.any_method or route.any_method:
                continue
        chosen[key] = route
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    for key, route in sorted(chosen.items()):
        where = lines.get(route.handler) if route.handler else None
        attrs: dict[str, Any] = {
            "method": route.method,
            "path_raw": route.path,
            "path_norm": route.norm,
            "framework": "nextjs",
            "source": "static",
            "router": route.router,
            "module": route.root,
            "export": route.export,
        }
        if route.handler is not None:
            attrs["handler"] = route.handler
        if route.any_method:
            attrs["any_method"] = True
        if route.base_path:
            attrs["base_path"] = route.base_path
        path = route.file
        nodes.append(
            GraphNode(
                key=key,
                kind=NodeKind.API_ENDPOINT,
                name=f"{route.method} {route.path}",
                path=path,
                start_line=where.start_line if where else route.line,
                end_line=where.end_line if where else route.line,
                lang=_lang(path),
                attrs=attrs,
                owner=path,
            )
        )
        if route.handler is None:
            continue
        edges.append(
            GraphEdge(
                key,
                route.handler,
                EdgeType.HANDLED_BY,
                Provenance.CONTRACT,
                confidence=confidence_of(Provenance.CONTRACT),
                evidence_path=route.file,
                evidence_line=route.line,
                attrs={"source": "static", "export": route.export, "router": route.router},
                owner=path,
            )
        )
    report.endpoints = len(nodes)
    return NextRoutes(nodes, edges, report)


def _lang(path: str) -> str:
    return {"ts": "ts", "tsx": "tsx", "js": "js", "jsx": "jsx"}.get(path.rsplit(".", 1)[-1], "js")
