"""Frontend HTTP calls to ``HttpClientCall`` nodes (3.9), for JavaScript and TypeScript.

:func:`scan_calls` reads one parsed file, :func:`client_calls` joins the files (imported
constants, axios instances and wrappers) into facts.

**Detected calls:**

- ``fetch(url, {method})``;
- ``axios.get/post/...(url)``, ``axios(config)``, ``axios.request(config)``, and the same on an
  instance from ``axios.create({baseURL})``, whose base path the URL is under;
- ``ky.get(url)``, ``ky(url, {method})``;
- openapi-fetch's ``client.GET("/path")``;
- a client called with a config object: ``client.get({url: "/x"})`` (hey-api's generated SDKs,
  ``(options.client ?? client).post({...})``);
- SWR's ``useSWR("/api/x", fetcher)``;
- calls to a **wrapper**: a function whose parameter goes into a detected call's URL
  (``function get(path) { return fetch(BASE + path) }``), followed up to
  :data:`MAX_WRAPPER_DEPTH` wrappers deep.

React Query's ``useQuery({queryFn})``/``useMutation({mutationFn})`` need nothing of their own: the
call inside the function is found where it is, in the component or hook around it.

**URLs** (``url_template``): string literals, template literals (a value that isn't a constant
becomes ``{}``), ``+`` concatenation, ``a ?? b``/``a || b`` (the first that's known), constants
of the file or imported from another (resolved as 3.3 resolves imports), properties of a
constant object, ``import.meta.env.X``/``process.env.X`` (the value in the project's ``.env``
files, else an ``{env:X}`` segment), and calls to a **URL helper**, a function of the file or
imported that returns a URL (``getURL("API_KEY")``, ``getBaseUrl()``), evaluated with the call's
arguments (:mod:`sensei_engine.link.url_helpers`). A URL with nothing literal in it is
``dynamic``.

**Not calls:** a ``.get("/x")`` on what is plainly not an HTTP client (a ``Map``,
``URLSearchParams``, ``headers``, ``localStorage``), and anything in a server file (one
importing ``express``, ``koa``, ``fastify`` or ``hono``, whose ``app.get("/x")`` is a route).

**Operations:** a call in a generated SDK's method (a ``*.gen.ts`` file, as hey-api and
openapi-typescript-codegen write them) names its operation in the method's options type:
``loginAccessToken(options: Options<loginLoginAccessTokenData>)`` is the operation
``loginLoginAccessToken``, the generator's form of the operationId ``login-login_access_token``
(3.10 links it to the endpoint with that operationId).

Facts: an ``HttpClientCall`` node per call (``http_client_call <METHOD> <url_template>
<path>:<line>``; attrs ``method``, ``url_raw``, ``url_template``, ``base_ref``, ``dynamic``,
``client``, ``operation_id`` for a generated one) and ``ISSUES_REQUEST`` from the innermost
definition around it (``contract``: the call is in its body), plus an :class:`HttpCall` per call
for 3.10.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import accumulate
from posixpath import dirname

from tree_sitter import Node

from sensei_core.models import EdgeType, NodeKind, Provenance
from sensei_engine.graph.project import Definition, Project
from sensei_engine.graph.writer import GraphEdge, GraphNode
from sensei_engine.imports.ecma.config import ProjectConfig
from sensei_engine.imports.ecma.resolve import ModuleResolver, ResolutionKind
from sensei_engine.link import url_helpers
from sensei_engine.link.pytree import ancestors, walk
from sensei_engine.link.url_helpers import (
    Call,
    Choice,
    Concat,
    Either,
    Expr,
    Flag,
    Helper,
    HelperCall,
    KeyValue,
    Lookup,
    ObjectLiteral,
    Param,
    PerKey,
    Text,
    Undefined,
)
from sensei_engine.parse.parser import ParseResult

ECMA_LANGUAGES = ("javascript", "jsx", "typescript", "tsx")
HTTP_VERBS = ("get", "post", "put", "patch", "delete", "head", "options")
MAX_WRAPPER_DEPTH = 3
MAX_RESOLVE_DEPTH = 8  # imports of imports, helpers calling helpers
MAX_URL = 500
ENV_FILES = (".env", ".env.development", ".env.local", ".env.example", ".env.sample")
HOLE = "{}"

_NOT_CLIENTS = re.compile(
    r"(?:^|\.)(?:params|searchParams|query|headers|formData|form|map|cache|store|storage|"
    r"localStorage|sessionStorage|cookies?|router|app|server|express|weakMap|set|url)$",
    re.IGNORECASE,
)
_SERVER_PACKAGES = frozenset({"express", "koa", "fastify", "hono", "@hono/node-server"})
_FUNCTIONS = frozenset({
    "function_declaration", "function_expression", "arrow_function", "method_definition",
    "function", "generator_function_declaration",
})  # fmt: skip


@dataclass(frozen=True, slots=True)
class _ExprContext:
    """Where a helper's expression is read: ``caller``, a call's argument (the parameters are
    then the calling function's, not known at the call); ``extended``, the helper's local
    variables extended per key (:func:`_extended`); ``key``, inside one's extension, its loop
    variable."""

    caller: bool = False
    extended: Mapping[str, tuple[int, Node, str]] = field(
        default_factory=dict[str, tuple[int, Node, str]]
    )
    key: str | None = None


_PLAIN = _ExprContext()
_CALLER = _ExprContext(caller=True)
_PARAM_TOKEN = "\x00p{}\x00"  # noqa: S105 - a wrapper's parameter inside a URL template
_MARK = "\x00p"
_MARK_RE = re.compile(r"\x00p(\d+)\x00")
_PLACEHOLDER_RE = re.compile(r"\{(?:import|helper):[^}]*\}")
_HELPER_RE = re.compile(r"\{helper:(\d+)\}")


def _mark_text(expr: Expr | None) -> str:
    """The text a helper call's argument holds as written: where a parameter's mark is."""
    match expr:
        case Text(value):
            return value
        case Concat(parts):
            return "".join(_mark_text(p) for p in parts)
        case Either(first, second):
            return _mark_text(first) + _mark_text(second)
        case ObjectLiteral(items):
            return "".join(_mark_text(v) for _, v in items)
        case _:
            return ""


def _through_helpers(url: str, f: FileCalls) -> str:
    """``url`` with each ``{helper:N}`` handed a parameter as that parameter's mark, after a
    base not worked out (``getApiUrl(url)`` may put ``/api`` or a server's path before it,
    by its environment): the URL's base is unknown."""

    def one(found: re.Match[str]) -> str:
        for arg in f.helper_calls[int(found[1])].args:
            mark = _MARK_RE.search(_mark_text(arg))
            if mark is not None:
                return HOLE + mark[0]
        return found[0]

    return _HELPER_RE.sub(one, url)


def _shapes(url: str) -> bool:
    """Whether a URL adds a path of its own to what it is handed (``/api{param}``, not
    ``{param}`` or ``{param}?{}``)."""
    path = re.split(r"[?#]", url, maxsplit=1)[0]
    return bool(re.search(r"[A-Za-z0-9]", re.sub(r"\x00p\d+\x00|\{[^}]*\}", "", path)))


def _issuer(chain: Sequence[tuple[str, bool]], caller: str) -> str:
    """Who issues a request made through wrappers: the innermost of them that adds to its
    URL's path, where its address is made (``useApi``, not the ``request`` helper under it, nor
    the hook passing a path down to it); the call site's definition when none does."""
    shaping = [key for key, shapes in chain if shapes]
    return shaping[-1] if shaping else caller


def _unmarked(url: str) -> str:
    """A URL with any parameter's mark left in it a hole."""
    return _MARK_RE.sub(HOLE, url)


@dataclass(frozen=True, slots=True)
class HttpCall:
    """A call for 3.10 to link to an endpoint (:mod:`sensei_engine.link.urls`)."""

    key: str  # its node key
    method: str
    url: str  # the URL template: "/api/items/{}", "{env:VITE_API_URL}/items", "https://x/y"
    base: str = ""  # the base path resolved for it (an axios instance's baseURL), if any
    dynamic: bool = False  # the URL couldn't be worked out (a variable)
    operation_id: str | None = None  # a generated client's operation
    evidence_path: str | None = None
    evidence_line: int | None = None
    owner: str | None = None


@dataclass(frozen=True, slots=True)
class CallSite:
    line: int
    caller: str  # the innermost definition's key (the module's at top level)
    method: str
    url: str | None  # the template, with {} holes and {env:X}; None: nothing known
    url_raw: str
    client: str  # fetch, axios, ky, swr, openapi-fetch, config
    instance: str | None = None  # the axios instance's name, as written (its base applies)
    wrapper_args: tuple[str | None, ...] = ()  # (a call to a wrapper) its URL-ish arguments
    wrapper: str | None = None  # (a call to a wrapper) the wrapper's name, as written
    operation: str | None = None  # a generated SDK's operation (see the module)


@dataclass(frozen=True, slots=True)
class Wrapper:
    """A function passing a parameter into a call's URL: calls to it are calls."""

    name: str
    key: str
    param: int  # which parameter is the URL's
    template: str  # the call's URL, the parameter's place marked with {param}
    method: str
    client: str
    instance: str | None = None
    method_param: int | None = None  # which parameter is the method's (``request(m, url)``)
    path: str = ""  # where its call is
    line: int = 0
    # Its call as an ordinary one, kept if its parameter turns out not to reach the URL (one
    # handed to a helper only).
    site: CallSite | None = None
    # The wrappers a call through it goes through, outermost first, each with whether it adds
    # to the URL's path (``useApi.get`` adds ``/api``; ``request(m, url)`` adds nothing).
    chain: tuple[tuple[str, bool], ...] = ()


@dataclass(frozen=True, slots=True)
class PendingWrapper:
    """A function passing a parameter on to another wrapper (``get(p) -> request("GET", p)``):
    a wrapper itself once that one is known."""

    name: str
    key: str
    inner: str  # the wrapper it calls, as written
    args: tuple[str | None, ...]  # that call's URL-ish arguments, parameters marked
    line: int = 0  # that call's
    site: CallSite | None = None  # that call, kept if the parameter doesn't reach the URL


@dataclass(slots=True)
class FileCalls:
    path: str
    imports: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    constants: dict[str, str] = field(default_factory=dict[str, str])  # NAME -> URL template
    objects: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    instances: dict[str, str] = field(default_factory=dict[str, str])  # api -> its baseURL
    calls: list[CallSite] = field(default_factory=list[CallSite])
    wrappers: dict[str, Wrapper] = field(default_factory=dict[str, Wrapper])
    pending: list[PendingWrapper] = field(default_factory=list[PendingWrapper])
    helpers: dict[str, Helper] = field(default_factory=dict[str, Helper])  # URL helpers
    helper_calls: list[HelperCall] = field(default_factory=list[HelperCall])  # {helper:N}'s
    default: str | None = None  # the name ``export default`` exports, when it names one
    # What it exports from other files (a barrel's ``export * from "./x"``: name None; ``export
    # { a as b } from "./y"``: ("./y", "b", "a")).
    reexports: list[tuple[str, str | None, str | None]] = field(
        default_factory=list[tuple[str, str | None, str | None]]
    )
    server: bool = False

    @property
    def empty(self) -> bool:
        return not (
            self.calls
            or self.constants
            or self.objects
            or self.instances
            or self.wrappers
            or self.helpers
            or self.reexports  # a barrel: what it re-exports is looked up through it
        )


def _text(node: Node | None) -> str:
    raw = node.text if node is not None else None
    return raw.decode("utf-8", "replace") if raw else ""


def _unwrap(node: Node) -> Node:
    """Through parentheses, ``as`` and ``!``."""
    while (
        node.type
        in (
            "parenthesized_expression",
            "as_expression",
            "non_null_expression",
            "satisfies_expression",
            "type_assertion",
        )
        and node.named_children
    ):
        node = node.named_children[0]
    return node


def _string(node: Node) -> str | None:
    if node.type != "string":
        return None
    return "".join(
        _text(c) if c.type == "string_fragment" else _escape(_text(c)) for c in node.named_children
    )


def _escape(text: str) -> str:
    return text[1:] if text.startswith("\\") and len(text) == 2 else text


def _object(node: Node) -> dict[str, Node]:
    """An object literal's plain properties (``{url: x, "method": y}``)."""
    found: dict[str, Node] = {}
    if node.type != "object":
        return found
    for pair in node.named_children:
        if pair.type == "pair":
            key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
            if key is not None and value is not None:
                name = _string(key) if key.type == "string" else _text(key)
                if name:
                    found[name] = value
        elif pair.type == "shorthand_property_identifier":
            found[_text(pair)] = pair
    return found


_SCOPE_KINDS = frozenset({"function", "method", "component", "hook"})


class _Scanner:
    def __init__(
        self, result: ParseResult, definitions: Sequence[Definition], env: Mapping[str, str]
    ) -> None:
        self.result = result
        self.env = env
        self.out = FileCalls(result.path)
        self._module_objects: dict[str, Node] = {}  # the module's object constants, as written
        # Names a destructuring binds to a call's result's properties (``const { get } =
        # useApi()``: ``get`` is ``useApi.get``), each with the range of the function it's in.
        self._bindings: list[tuple[int, int, str, str]] = []
        module = next((d for d in definitions if d.kind == "module"), None)
        self.module_key = module.symbol_key if module else f"{result.language} {result.path}/"
        functions = sorted(
            (d for d in definitions if d.kind in _SCOPE_KINDS), key=lambda d: d.start_line
        )
        # A module's const is a scope too (``export const create = createAsyncThunk(...)``,
        # ``const Api = {...}``), not a function's local one; outer first on the same line, so
        # the innermost wins. A const is a function's when one starting at or before it ends at
        # or after it: the furthest end of those starting by then says (one pass, not each
        # const against each function).
        starts = [f.start_line for f in functions]
        reach = list(accumulate((f.end_line for f in functions), max))
        constants = [
            d
            for d in definitions
            if d.kind == "variable"
            and not ((at := bisect_right(starts, d.start_line)) and reach[at - 1] >= d.end_line)
        ]
        self._scopes = sorted(
            (d.start_line, -d.end_line, d.kind != "variable", d.symbol_key)
            for d in (*functions, *constants)
        )

    def caller(self, line: int) -> str:
        found = self.module_key
        for start, end, _, key in self._scopes:
            if start > line:
                break
            if line <= -end:
                found = key
        return found

    def run(self) -> FileCalls:
        tree = self.result.tree
        if tree is None or not self.result.ok:
            return self.out
        root = tree.root_node
        for node in root.named_children:
            self.top_level(node)
        if self.out.server:
            return self.out
        for node in walk(root):
            if node.type == "variable_declarator":
                self.binding(node)
                self.local_helper(node)
            elif node.type == "call_expression":
                self.call(node)
        return self.out

    def local_helper(self, node: Node) -> None:
        """A function's own ``const getUrl = (url) => `/api${url}``` as a URL helper (the
        module's are read with the module; a name the module has keeps its meaning)."""
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is None or value is None or name.type != "identifier":
            return
        value = _unwrap(value)
        inside = any(a.type in _FUNCTIONS for a in ancestors(node))
        if inside and value.type in _FUNCTIONS and _text(name) not in self.out.helpers:
            self.helper(value, _text(name))

    def binding(self, node: Node) -> None:
        """``const { get, post: send } = useApi()``: ``get`` is ``useApi.get``, ``send``
        ``useApi.post`` (a call's own properties, by syntax, not by their names)."""
        pattern, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if pattern is None or value is None or pattern.type != "object_pattern":
            return
        value = _unwrap(value)
        if value.type == "await_expression" and value.named_children:
            value = _unwrap(value.named_children[0])
        callee = _callee(value) if value.type == "call_expression" else None
        if callee is None or callee.type != "identifier":
            return
        owner = _text(callee)
        scope = next((a for a in ancestors(node) if a.type in _FUNCTIONS), None)
        start, end = (scope.start_byte, scope.end_byte) if scope is not None else (0, 1 << 62)
        for part in pattern.named_children:
            if part.type == "shorthand_property_identifier_pattern":
                local = prop = _text(part)
            elif part.type == "pair_pattern":
                key, target = part.child_by_field_name("key"), part.child_by_field_name("value")
                if key is None or target is None or target.type != "identifier":
                    continue
                prop, local = _text(key), _text(target)
            else:
                continue
            self._bindings.append((start, end, local, f"{owner}.{prop}"))

    def bound(self, node: Node, name: str) -> str:
        """What ``name`` means where ``node`` is: a destructured property (:meth:`binding`) of
        the innermost function binding it, else itself."""
        at = node.start_byte
        found = [
            (s, target) for s, e, local, target in self._bindings if local == name and s <= at <= e
        ]
        return max(found)[1] if found else name

    # module level

    def top_level(self, node: Node) -> None:
        if node.type == "import_statement":
            self.import_statement(node)
            return
        if node.type == "export_statement":
            self.reexport(node)
            inner = node.child_by_field_name("declaration")
            if inner is not None:
                self.top_level(inner)
            if any(c.type == "default" for c in node.children):
                # `export default name;`, `export default function name() {}`
                value = node.child_by_field_name("value")
                named = inner.child_by_field_name("name") if inner is not None else value
                if named is not None and named.type == "identifier":
                    self.out.default = _text(named)
            return
        if node.type == "function_declaration":
            name = node.child_by_field_name("name")
            if name is not None:
                self.helper(node, _text(name))
            return
        if node.type in ("lexical_declaration", "variable_declaration"):
            for declarator in node.named_children:
                if declarator.type == "variable_declarator":
                    self.declarator(declarator)

    def reexport(self, node: Node) -> None:
        """``export * from "./x"``, ``export { a as b } from "./y"``: names from another file."""
        source = node.child_by_field_name("source")
        module = _string(source) if source is not None else None
        if not module:
            return
        if any(c.type == "*" for c in node.children):
            self.out.reexports.append((module, None, None))
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        for spec in clause.named_children if clause is not None else ():
            name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
            if spec.type == "export_specifier" and name is not None:
                self.out.reexports.append((module, _text(alias or name), _text(name)))

    def import_statement(self, node: Node) -> None:
        source = node.child_by_field_name("source")
        module = _string(source) if source is not None else None
        if not module:
            return
        if module in _SERVER_PACKAGES:
            self.out.server = True
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        for part in clause.named_children if clause is not None else ():
            if part.type == "identifier":
                self.out.imports[_text(part)] = (module, "default")
            elif part.type == "named_imports":
                for spec in part.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name, alias = (
                        spec.child_by_field_name("name"),
                        spec.child_by_field_name("alias"),
                    )
                    self.out.imports[_text(alias or name)] = (module, _text(name))
            elif part.type == "namespace_import":
                ident = next((c for c in part.named_children if c.type == "identifier"), None)
                if ident is not None:
                    self.out.imports[_text(ident)] = (module, "*")

    def declarator(self, node: Node) -> None:
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is None or value is None or name.type != "identifier":
            return
        value = _unwrap(value)
        if value.type == "object":
            self._module_objects[_text(name)] = value
            props = {k: self.url(v) for k, v in _object(value).items()}
            self.out.objects[_text(name)] = {k: v for k, v in props.items() if v is not None}
            return
        if value.type in ("arrow_function", "function_expression", "function"):
            self.helper(value, _text(name))
            return
        if value.type == "call_expression":
            function = value.child_by_field_name("function")
            if function is not None and _text(function).endswith(".create"):
                args, _ = self.arguments(value)
                config = _object(_unwrap(args[0])) if args else {}
                base = config.get("baseURL") or config.get("prefixUrl") or config.get("baseUrl")
                self.out.instances[_text(name)] = (self.url(base) or "") if base else ""
                return
        # Any string: ``const apiUrl = "api/authors"`` is a URL once a client is called with it,
        # and a call on what may not be a client still needs one that looks like a URL.
        url = self.url(value)
        if url is not None:
            self.out.constants[_text(name)] = url

    # URLs

    def url(self, node: Node | None, params: Sequence[str] = (), depth: int = 0) -> str | None:
        """The template a URL expression gives (see the module); ``params``: the enclosing
        function's parameter names, marked for wrappers."""
        if node is None or depth > 8:
            return None
        node = _unwrap(node)
        if node.type == "string":
            return _string(node)
        if node.type == "member_expression":
            return self.member(node)
        if node.type == "call_expression":
            return self.helper_call(node, params, depth)
        readers = {
            "template_string": self.template,
            "binary_expression": self.binary,
            "identifier": self.identifier,
            "shorthand_property_identifier": self.identifier,
            "ternary_expression": self.ternary,
        }
        reader = readers.get(node.type)
        return reader(node, params, depth) if reader is not None else None

    def template(self, node: Node, params: Sequence[str], depth: int) -> str:
        parts: list[str] = []
        for child in node.named_children:
            if child.type == "string_fragment":
                parts.append(_text(child))
            elif child.type == "escape_sequence":
                parts.append(_escape(_text(child)))
            elif child.type == "template_substitution":
                inner = child.named_children[0] if child.named_children else None
                value = self.url(inner, params, depth + 1)
                parts.append(HOLE if value is None else value)
        return "".join(parts)

    def ternary(self, node: Node, params: Sequence[str], depth: int) -> str | None:
        """``a ? b : c`` in a URL: the path both branches share once their query strings are
        cut (`${qs ? `?${qs}` : ""}` is none, ``qs ? `${base}?${qs}` : base`` is ``base``);
        else not known."""
        then = self.url(node.child_by_field_name("consequence"), params, depth + 1)
        otherwise = self.url(node.child_by_field_name("alternative"), params, depth + 1)
        if then is None or otherwise is None:
            return None
        cut = [re.split(r"[?#]", branch, maxsplit=1)[0] for branch in (then, otherwise)]
        return cut[0] if cut[0] == cut[1] else None

    def binary(self, node: Node, params: Sequence[str], depth: int) -> str | None:
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        operator = node.child_by_field_name("operator")
        op = _text(operator)
        if op in ("??", "||"):
            return self.url(left, params, depth + 1) or self.url(right, params, depth + 1)
        if op != "+":
            return None
        a, b = self.url(left, params, depth + 1), self.url(right, params, depth + 1)
        if a is None and b is None:
            return None
        return (a if a is not None else HOLE) + (b if b is not None else HOLE)

    def identifier(self, node: Node, params: Sequence[str], depth: int) -> str | None:
        name = _text(node)
        if name in params:
            return _PARAM_TOKEN.replace("{}", str(list(params).index(name)))
        local = self.local(node, name)
        if local is not None:
            return self.url(local, params, depth + 1)
        if name in self.out.constants:
            return self.out.constants[name]
        if name in self.out.imports:
            return "{import:" + name + "}"  # resolved when the files are joined
        return None

    @staticmethod
    def local(node: Node, name: str) -> Node | None:
        """The value of a ``const``/``let`` named ``name`` declared in a block around ``node``
        (before it), innermost first."""
        line = node.start_point.row
        for block in ancestors(node):
            if block.type not in ("statement_block", "program"):
                continue
            if block.type == "program":
                return None  # module level: the constants
            for statement in block.named_children:
                if statement.start_point.row >= line:
                    break
                if statement.type not in ("lexical_declaration", "variable_declaration"):
                    continue
                for declarator in statement.named_children:
                    if (
                        declarator.type == "variable_declarator"
                        and _text(declarator.child_by_field_name("name")) == name
                    ):
                        return declarator.child_by_field_name("value")
        return None

    def member(self, node: Node) -> str | None:
        text = _text(node)
        env = re.fullmatch(r"(?:import\.meta\.env|process\.env)\.([A-Za-z_][A-Za-z0-9_]*)", text)
        if env is not None:
            value = self.env.get(env[1])
            return value if value is not None else "{env:" + env[1] + "}"
        head, _, prop = text.rpartition(".")
        if head in self.out.objects and prop in self.out.objects[head]:
            return self.out.objects[head][prop]
        if head in self.out.imports and "." not in head:
            return "{import:" + text + "}"
        return None

    # URL helpers (see :mod:`sensei_engine.link.url_helpers`)

    def helper(self, node: Node, name: str) -> None:
        """``node``, a function named ``name``, as a URL helper when it returns a URL from one
        ``return`` (or an arrow's expression): its value over its parameters, each local
        variable it extends per key of an object parameter followed, any other reassignment of
        one making it no helper."""
        params, defaults = self.helper_params(node)
        body = node.child_by_field_name("body")
        if body is None:
            return
        if body.type != "statement_block":
            value: Node | None = body
        else:
            returns = [n for n in _own(body) if n.type == "return_statement"]
            if len(returns) != 1 or not returns[0].named_children:
                return
            value = returns[0].named_children[0]
        extended = _extended(body, params)
        if extended is None:
            return
        found = self.expr(value, params, context=_ExprContext(extended=extended))
        if found is not None and (url_helpers.urlish(found) or url_helpers.passes_through(found)):
            self.out.helpers[name] = Helper(name, found, defaults)

    def helper_params(self, node: Node) -> tuple[list[str], tuple[Expr | None, ...]]:
        """A function's parameter names, and their defaults (``= false``, ``= {}``)."""
        names: list[str] = []
        defaults: list[Expr | None] = []
        params = node.child_by_field_name("parameters")
        if params is None:
            single = node.child_by_field_name("parameter")
            return ([_text(single)], (None,)) if single is not None else ([], ())
        for param in params.named_children:
            if param.type == "comment":
                continue
            pattern = param.child_by_field_name("pattern") or param.child_by_field_name("left")
            default = param.child_by_field_name("value") or param.child_by_field_name("right")
            ident = param if param.type == "identifier" else pattern
            names.append(_text(ident) if ident is not None and ident.type == "identifier" else "")
            defaults.append(self.expr(default, ()) if default is not None else None)
        return names, tuple(defaults)

    def helper_call(self, node: Node, params: Sequence[str], depth: int) -> str | None:
        """A call in a URL: a ``{helper:N}`` placeholder the join evaluates (a hole when the
        function turns out to be no URL helper)."""
        function = _callee(node)
        if function is None or function.type not in ("identifier", "member_expression"):
            return None
        if depth > 8:
            return None
        args, _ = self.arguments(node)
        values = tuple(self.expr(a, params, context=_CALLER) for a in args[:6])
        self.out.helper_calls.append(HelperCall(_text(function), values))
        return "{helper:" + str(len(self.out.helper_calls) - 1) + "}"

    def expr(  # noqa: PLR0911, PLR0912 - one case per kind of expression
        self,
        node: Node | None,
        params: Sequence[str],
        depth: int = 0,
        context: _ExprContext | None = None,
    ) -> Expr | None:
        """``node`` as a helper's expression over ``params`` (see
        :mod:`~sensei_engine.link.url_helpers`), in ``context`` (:class:`_ExprContext`)."""
        if node is None or depth > 8:
            return None
        node = _unwrap(node)
        context = context or _PLAIN

        def again(inner: Node | None) -> Expr | None:
            return self.expr(inner, params, depth + 1, context)

        kind = node.type
        if kind == "string":
            text = _string(node)
            return Text(text) if text is not None else None
        if kind in ("true", "false"):
            return Flag(kind == "true")
        if kind == "undefined":
            return Undefined()
        if kind == "template_string":
            parts: list[Expr | None] = []
            for child in node.named_children:
                if child.type == "string_fragment":
                    parts.append(Text(_text(child)))
                elif child.type == "escape_sequence":
                    parts.append(Text(_escape(_text(child))))
                elif child.type == "template_substitution":
                    parts.append(again(child.named_children[0] if child.named_children else None))
            return Concat(tuple(parts))
        if kind == "binary_expression":
            op = _text(node.child_by_field_name("operator"))
            left = again(node.child_by_field_name("left"))
            right = again(node.child_by_field_name("right"))
            if op in ("??", "||"):
                return Either(left, right)
            if op == "+" and (left is not None or right is not None):
                return Concat((left, right))
            return None
        if kind == "ternary_expression":
            condition = _unwrap_opt(node.child_by_field_name("condition"))
            then = again(node.child_by_field_name("consequence"))
            otherwise = again(node.child_by_field_name("alternative"))
            if then is not None and otherwise is not None:
                # The path both share once their query strings are cut (`${qs ? `?${qs}` : ""}`,
                # ``qs ? `${base}?${qs}` : base``): a query string is never a path segment.
                path, other = _no_query(then), _no_query(otherwise)
                if path == other:
                    return path
            name = _text(condition) if condition is not None else ""
            if condition is not None and condition.type == "identifier" and name in params:
                if context.caller:
                    return None  # the calling function's parameter: not known at the call
                return Choice(list(params).index(name), then, otherwise)
            return then if then == otherwise else None
        if kind == "object":
            return ObjectLiteral(tuple((k, again(v)) for k, v in _object(node).items()))
        if kind == "identifier":
            return self.expr_name(node, params, depth, context)
        if kind == "member_expression":
            value = self.member(node)
            return Text(value) if value is not None else None
        if kind == "subscript_expression":
            return self.expr_subscript(node, params, context.key)
        if kind == "call_expression":
            function = _callee(node)
            if function is None or function.type not in ("identifier", "member_expression"):
                return None
            args, _ = self.arguments(node)
            return Call(_text(function), tuple(again(a) for a in args[:6]))
        return None

    def expr_name(  # noqa: PLR0911 - one return per kind of name
        self, node: Node, params: Sequence[str], depth: int, context: _ExprContext
    ) -> Expr | None:
        name = _text(node)
        if name == "undefined":
            return Undefined()
        if name in params:
            index = list(params).index(name)
            # The calling function's parameter, handed to a helper: marked, so the function is
            # seen to pass it on (a wrapper); it is a hole wherever it isn't filled.
            return Text(_PARAM_TOKEN.replace("{}", str(index))) if context.caller else Param(index)
        local = self.local(node, name)
        if local is not None:
            value = self.expr(local, params, depth + 1, context)
            if name in context.extended:
                param, each, loop = context.extended[name]
                inner = _ExprContext(key=loop)
                return PerKey(value, param, self.expr(each, params, depth + 1, inner))
            return value
        if name in self.out.constants:
            return Text(self.out.constants[name])
        if name in self.out.imports:
            return Text("{import:" + name + "}")
        return None

    def expr_subscript(self, node: Node, params: Sequence[str], key: str | None) -> Expr | None:
        """``URLs[key]`` (a constant object by a parameter), ``params[k]`` (inside an
        extension, the value of the key it is at), ``URLs["X"]``."""
        table = _unwrap_opt(node.child_by_field_name("object"))
        index = _unwrap_opt(node.child_by_field_name("index"))
        if table is None or index is None or table.type != "identifier":
            return None
        name = _text(table)
        if index.type == "identifier" and key is not None and _text(index) == key:
            return KeyValue()
        known = name in self.out.objects or name in self.out.imports
        if index.type == "identifier" and _text(index) in params and known:
            return Lookup(name, list(params).index(_text(index)))
        literal = _string(index) if index.type == "string" else None
        if literal is not None and name in self.out.objects:
            value = self.out.objects[name].get(literal)
            return Text(value) if value is not None else None
        return None

    # calls

    def arguments(self, call: Node) -> tuple[list[Node], dict[str, Node]]:
        args = call.child_by_field_name("arguments")
        if args is None:
            return [], {}
        positional = [a for a in args.named_children if a.type != "comment"]
        return positional, {}

    def function_params(self, node: Node) -> tuple[list[str], Node | None]:
        """The parameter names of the function around ``node``, and that function: the nearest
        one with a name, through unnamed ones (``useX(path) { useMutation({mutationFn: (d) =>
        post(path, d)}) }`` passes ``path`` on), whose own parameters then shadow its; the
        innermost when none has a name."""
        first: tuple[list[str], Node] | None = None
        shadowed: set[str] = set()
        for parent in ancestors(node):
            if parent.type not in _FUNCTIONS:
                continue
            names = _param_names(parent)
            if first is None:
                first = (names, parent)
            if self.function_name(parent):
                return [n if n not in shadowed else "" for n in names], parent
            shadowed.update(names)
        return first if first is not None else ([], None)

    def call(self, node: Node) -> None:
        function = _callee(node)
        if function is None:
            return
        if function.type == "identifier":
            self.plain_call(node, _text(function))
        elif function.type == "member_expression":
            target = function.child_by_field_name("object")
            prop = function.child_by_field_name("property")
            if target is not None and prop is not None:
                self.member_call(node, _text(_unwrap(target)), _text(prop))

    def plain_call(self, node: Node, name: str) -> None:
        args, _ = self.arguments(node)
        params, around = self.function_params(node)
        if name == "fetch":
            self.found(node, args, params, around, client="fetch", options=1)
        elif name in ("axios", "ky") and self.imported_from(name, name):
            self.found(node, args, params, around, client=name, options=1, config_first=True)
        elif name in ("useSWR", "useSWRImmutable"):
            self.found(node, args[:1], params, around, client="swr", options=-1)
        else:
            self.maybe_wrapper_call(node, name, args)

    def member_call(self, node: Node, receiver: str, verb: str) -> None:
        args, _ = self.arguments(node)
        params, around = self.function_params(node)
        if verb == "fetch" and receiver in ("window", "globalThis", "self"):
            self.found(node, args, params, around, client="fetch", options=1)
            return
        if verb.lower() not in HTTP_VERBS and verb != "request":
            if verb[:1].islower():
                self.maybe_wrapper_call(node, f"{receiver}.{verb}", args)
            return
        if _NOT_CLIENTS.search(receiver.rsplit("??", maxsplit=1)[-1].strip(" ()")):
            return
        client = "openapi-fetch" if verb.isupper() else self.client_of(receiver)
        known = receiver in self.out.instances or receiver in self.out.imports
        self.found(
            node,
            args,
            params,
            around,
            client=client,
            method=None if verb == "request" else verb.upper(),
            options=1,
            config_first=True,
            instance=receiver if known else None,
            strict=client == "config",
        )

    def imported_from(self, name: str, package: str) -> bool:
        source = self.out.imports.get(name)
        return source is not None and source[0] == package

    def client_of(self, receiver: str) -> str:
        if receiver == "axios" or receiver in self.out.instances:
            return "axios"
        if receiver == "ky":
            return "ky"
        return "config"

    def found(
        self,
        node: Node,
        args: Sequence[Node],
        params: Sequence[str],
        around: Node | None,
        *,
        client: str,
        options: int,
        method: str | None = "GET",
        config_first: bool = False,
        instance: str | None = None,
        strict: bool = False,
    ) -> None:
        """A detected call: its URL from the first argument (or the config object), its method
        from the options (or ``method``)."""
        if not args:
            return
        first = _unwrap(args[0])
        config: dict[str, Node] = {}
        if config_first and first.type == "object":
            config = _object(first)
            url_node = config.get("url")
        else:
            url_node = first
            if 0 < options < len(args):
                config = self.config_object(args[options])
        if url_node is None:
            return
        url = self.url(url_node, params)
        method_node = config.get("method")
        method_param: int | None = None
        if method_node is not None:
            value = self.url(method_node, params)
            marked = _MARK_RE.fullmatch(value or "")
            if marked:
                method_param = int(marked[1])
            else:
                method = value.upper() if value else None
        line = node.start_point.row + 1
        site = CallSite(
            line=line,
            caller=self.caller(line),
            method=method or "GET",
            url=url,
            url_raw=_text(url_node)[:MAX_URL],
            client=client,
            instance=instance,
            operation=self.operation(around),
        )
        if url is not None and self.marked(url) and around is not None:
            if self.function_name(around):
                # Its own call too while it isn't known that the parameter reaches the URL (a
                # helper may put it in the query string, or drop it).
                later = None if _MARK in url else site
                self.wrapper(
                    node, around, url, method or "GET", client, instance,
                    method_param=method_param, site=later,
                )  # fmt: skip
                return
            # An unnamed function's parameter (``createAsyncThunk(t, async (id) => ...)``,
            # ``queryFn: (id) => ...``): nothing can call it by name, so it's a call here,
            # the parameter a hole.
            site = replace(site, url=_MARK_RE.sub(HOLE, url))
            url = site.url
        if strict and (url is None or not _looks_like_url(url)):
            return  # a .get({...}) on something unknown, without a URL in it: not a call
        if client == "config" and url is not None and not _looks_like_url(url):
            return
        self.out.calls.append(site)

    def config_object(self, node: Node) -> dict[str, Node]:
        """A call's options: an object literal, or a ``const`` holding one (of the function
        around the call, or of the module): ``fetch(url, options)``."""
        node = _unwrap(node)
        if node.type == "identifier":
            name = _text(node)
            local = self.local(node, name)
            found = _unwrap(local) if local is not None else self._module_objects.get(name)
            return _object(found) if found is not None and found.type == "object" else {}
        return _object(node)

    def operation(self, around: Node | None) -> str | None:
        """The operation a generated SDK's method is for: its options type's ``<op>Data``."""
        if around is None or not _GENERATED_RE.search(self.result.path):
            return None
        params = around.child_by_field_name("parameters")
        first = next(
            (p for p in (params.named_children if params else []) if p.type != "comment"), None
        )
        annotation = first.child_by_field_name("type") if first is not None else None
        found = _OPERATION_RE.search(_text(annotation)) if annotation is not None else None
        return found[1] if found else None

    def function_name(self, around: Node) -> str:
        """A function's name: its own, the variable it's assigned to, or, a property of an
        object a function returns or a module's const holds, ``owner.property``
        (``useApi() { return { get: (url) => ... } }`` is ``useApi.get``). A function handed
        first to a call that gives a function back (``useCallback(fn, deps)``) is named as the
        call would be."""
        name_node = around.child_by_field_name("name")
        if name_node is not None:
            return _text(name_node)
        node, parent = around, around.parent
        while (
            parent is not None
            and parent.type == "arguments"
            and parent.named_children
            and parent.named_children[0] == node
            and parent.parent is not None
            and parent.parent.type == "call_expression"
        ):
            node, parent = parent.parent, parent.parent.parent
        if parent is None:
            return ""
        if parent.type == "variable_declarator":
            return _text(parent.child_by_field_name("name"))
        if parent.type == "pair" and parent.parent is not None:
            key = parent.child_by_field_name("key")
            owner = self.object_owner(parent.parent)
            if key is not None and owner:
                prop = _string(key) if key.type == "string" else _text(key)
                return f"{owner}.{prop}" if prop else ""
        return ""

    def object_owner(self, obj: Node) -> str:
        """What an object literal belongs to, for its functions' names: the module's const it
        is (``const Api = {...}``) or the named function returning it."""
        parent = obj.parent
        while parent is not None and parent.type == "parenthesized_expression":
            parent = parent.parent
        if parent is None:
            return ""
        if parent.type == "variable_declarator":
            declaration = parent.parent
            top = declaration.parent if declaration is not None else None
            if top is not None and top.type == "export_statement":
                top = top.parent
            if top is None or top.type != "program":
                return ""
            return _text(parent.child_by_field_name("name"))
        if parent.type == "return_statement" or parent.type in _FUNCTIONS:
            function = next((a for a in ancestors(obj) if a.type in _FUNCTIONS), None)
            return self.function_name(function) if function is not None else ""
        return ""

    def wrapper(  # noqa: PLR0917 - the call's parts, as found
        self,
        at: Node,
        around: Node,
        url: str,
        method: str,
        client: str,
        instance: str | None,
        *,
        method_param: int | None = None,
        site: CallSite | None = None,
    ) -> None:
        name = self.function_name(around)
        param = self.mark_of(url)
        if not name or param is None:
            return
        if name in self.out.wrappers:
            # A second request of the same function: no wrapper of one URL, a call of its own.
            self.out.calls.append(site or self.own_call(at, url, method, client, instance))
            return
        line = at.start_point.row + 1
        self.out.wrappers[name] = Wrapper(
            name=name,
            key=self.caller(around.start_point.row + 1),
            param=param,
            template=url,
            method=method,
            client=client,
            instance=instance,
            method_param=method_param,
            path=self.result.path,
            line=line,
            site=site,
        )

    def own_call(
        self, at: Node, url: str, method: str, client: str, instance: str | None
    ) -> CallSite:
        line = at.start_point.row + 1
        return CallSite(
            line=line,
            caller=self.caller(line),
            method=method,
            url=_MARK_RE.sub(HOLE, url),
            url_raw=_text(at)[:MAX_URL],
            client=client,
            instance=instance,
        )

    def marked(self, url: str) -> bool:
        """Whether a parameter of the function around is in ``url``: written in it, or handed
        to a URL helper it calls (``request(buildPath(path, params))``)."""
        return self.mark_of(url) is not None

    def mark_of(self, url: str) -> int | None:
        """The first parameter in ``url`` (see :meth:`marked`)."""
        found = _MARK_RE.search(url)
        if found is not None:
            return int(found[1])
        for index in _HELPER_RE.findall(url):
            for arg in self.out.helper_calls[int(index)].args:
                found = _MARK_RE.search(_mark_text(arg))
                if found is not None:
                    return int(found[1])
        return None

    def maybe_wrapper_call(self, node: Node, name: str, args: Sequence[Node]) -> None:
        """A call that may be to a wrapper (known once every file is read)."""
        if not args:
            return
        name = self.bound(node, name)
        params, around = self.function_params(node)
        values = tuple(self.url(a, params) for a in args[:4])
        line = node.start_point.row + 1
        marked = any(v is not None and self.marked(v) for v in values)
        site = CallSite(
            line=line,
            caller=self.caller(line),
            method="GET",
            url=None,
            url_raw=_text(args[0])[:MAX_URL],
            client="wrapper",
            wrapper=name,
            wrapper_args=values,
        )
        if marked and around is not None and self.function_name(around):
            key = self.caller(around.start_point.row + 1)
            self.out.pending.append(
                PendingWrapper(self.function_name(around), key, name, values, line, site)
            )
            return
        if not any(v is not None and _looks_like_url(v) for v in values):
            return
        self.out.calls.append(site)


# A generated client's file, and the operation in its options type (``Options<xData, ...>``).
_GENERATED_RE = re.compile(r"\.gen\.[cm]?[jt]sx?$")
_OPERATION_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*?)Data\b")


def _callee(call: Node) -> Node | None:
    """What a call calls, through parentheses and casts, and through the ``await`` tree-sitter's
    TypeScript puts around it when the call has type arguments (``await api.get<T>(url)``)."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    function = _unwrap(function)
    if function.type == "await_expression" and function.named_children:
        function = _unwrap(function.named_children[0])
    return function


def _no_query(expr: Expr) -> Expr:
    """``expr`` up to its query string or fragment (``${base}?${qs}`` → ``base``), its empty
    texts left out, one part as itself."""
    if isinstance(expr, Text):
        return Text(re.split(r"[?#]", expr.value, maxsplit=1)[0])
    if not isinstance(expr, Concat):
        return expr
    parts: list[Expr | None] = []
    for part in expr.parts:
        if isinstance(part, Text) and re.search(r"[?#]", part.value):
            parts.append(Text(re.split(r"[?#]", part.value, maxsplit=1)[0]))
            break
        parts.append(part)
    kept = tuple(p for p in parts if p != Text(""))
    if not kept:
        return Text("")
    return kept[0] if len(kept) == 1 and kept[0] is not None else Concat(kept)


def _unwrap_opt(node: Node | None) -> Node | None:
    return _unwrap(node) if node is not None else None


def _own(node: Node) -> Iterable[Node]:
    """The nodes under ``node``, not those of the functions in it."""
    stack = list(node.named_children)
    while stack:
        here = stack.pop()
        yield here
        if here.type not in _FUNCTIONS:
            stack.extend(here.named_children)


def _extended(body: Node, params: Sequence[str]) -> dict[str, tuple[int, Node, str]] | None:
    """A helper's local variables extended per key of an object parameter: ``name ->
    (parameter, what each key adds, the loop variable)`` (``for (const k of Object.keys(p))
    url += ...``). None: a local variable is assigned some other way (no helper)."""
    found: dict[str, tuple[int, Node, str]] = {}
    for node in _own(body):
        if node.type not in ("assignment_expression", "augmented_assignment_expression"):
            continue
        target = node.child_by_field_name("left")
        loop = next((a for a in ancestors(node) if a.type == "for_in_statement"), None)
        if (
            node.type != "augmented_assignment_expression"
            or _text(node.child_by_field_name("operator")) != "+="
            or target is None
            or target.type != "identifier"
            or loop is None
        ):
            return None
        right = _unwrap_opt(loop.child_by_field_name("right"))
        variable = loop.child_by_field_name("left")
        keys = right.child_by_field_name("function") if right is not None else None
        args = right.child_by_field_name("arguments") if right is not None else None
        over = args.named_children if args is not None else []
        if (
            right is None
            or right.type != "call_expression"
            or _text(keys) != "Object.keys"
            or len(over) != 1
            or _text(over[0]) not in params
            or variable is None
            or variable.type != "identifier"
        ):
            return None
        each = node.child_by_field_name("right")
        if each is None:
            return None
        found[_text(target)] = (list(params).index(_text(over[0])), each, _text(variable))
    return found


def _param_names(function: Node) -> list[str]:
    params = function.child_by_field_name("parameters")
    names: list[str] = []
    if params is not None:
        for p in params.named_children:
            ident = (
                p
                if p.type == "identifier"
                else next((c for c in p.named_children if c.type == "identifier"), None)
            )
            names.append(_text(ident) if ident is not None else "")
    else:
        single = function.child_by_field_name("parameter")
        if single is not None:
            names.append(_text(single))
    return names


def _looks_like_url(text: str) -> bool:
    return text.startswith(("/", "http://", "https://", "{env:", "{import:", "{helper:", "//")) or (
        text.startswith(HOLE + "/")
    )


def env_values(project: Project, files: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The values ``.env`` files give, by the folder they're in (``files``: path to text)."""
    found: dict[str, dict[str, str]] = {}
    for path, text in sorted(files.items()):
        folder, name = dirname(path), path.rsplit("/", 1)[-1]
        if name not in ENV_FILES:
            continue
        values = found.setdefault(folder, {})
        for raw in text.splitlines():
            matched = re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*$", raw)
            if matched and matched[1] not in values:
                values[matched[1]] = matched[2].strip("'\"")
    del project
    return found


def env_for(path: str, envs: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """The env values a file sees: its folder's and every folder's above it (nearest first)."""
    merged: dict[str, str] = {}
    folder = dirname(path)
    while True:
        for key, value in (envs.get(folder) or {}).items():
            merged.setdefault(key, value)
        if not folder:
            return merged
        folder = dirname(folder)


def scan_calls(
    result: ParseResult, definitions: Sequence[Definition], env: Mapping[str, str] | None = None
) -> FileCalls:
    """The HTTP calls (and URL constants, instances, wrappers) in one parsed file."""
    if result.language not in ECMA_LANGUAGES:
        return FileCalls(result.path)
    return _Scanner(result, definitions, env or {}).run()


# ---------------------------------------------------------------- joining the files


MAX_REEXPORTS = 4  # barrels followed, one through another


def _defines(f: FileCalls, name: str) -> bool:
    """Whether a file defines what a request may be made through as ``name``."""
    held = (f.wrappers, f.helpers, f.constants, f.objects, f.instances)
    return any(name in names for names in held) or any(
        key.startswith(f"{name}.") for key in f.wrappers
    )


class _Joiner:
    def __init__(self, project: Project, files: Mapping[str, FileCalls]) -> None:
        self.project = project
        self.files = files
        self.used: set[tuple[str, str]] = set()  # the wrappers called, by file and name
        configs = project.configs

        def read(path: str) -> bytes | None:
            text = configs.get(path)
            return text.encode() if text is not None else None

        # 3.3's resolution: tsconfig paths and baseUrl (extends followed), packages, index files.
        self.resolver = ModuleResolver(project.paths, ProjectConfig.load(project.paths, read))

    def module(self, path: str, source: str) -> str | None:
        """The file of the repository an import's source names."""
        found = self.resolver.resolve(path, source)
        return found.path if found.kind is ResolutionKind.FILE else None

    def imported(self, path: str, name: str, depth: int = 0) -> tuple[FileCalls, str] | None:
        """The file and name an imported ``name`` comes from, through the files re-exporting
        it (a barrel's ``export * from "./useUpdateQuery"``)."""
        f = self.files.get(path)
        if f is None or depth > MAX_REEXPORTS:
            return None
        source = f.imports.get(name)
        if source is None:
            return None
        target = self.module(path, source[0])
        other = self.files.get(target) if target else None
        if other is None or target is None:
            return None
        if source[1] == "default" and other.default is not None:
            return other, other.default  # the name its file exports as the default
        if source[1] == "*" or _defines(other, source[1]) or not other.reexports:
            return other, source[1]
        return self.reexported(target, source[1]) or (other, source[1])

    def reexported(self, path: str, name: str, depth: int = 0) -> tuple[FileCalls, str] | None:
        """The file defining ``name`` that ``path`` exports, itself or re-exported."""
        f = self.files.get(path)
        if f is None or depth > MAX_REEXPORTS:
            return None
        if _defines(f, name):
            return f, name
        for source, exported, original in f.reexports:
            if exported is not None and exported != name:
                continue
            target = self.module(path, source)
            found = (
                self.reexported(target, original or name, depth + 1) if target is not None else None
            )
            if found is not None:
                return found
        return None

    def resolve(self, path: str, url: str | None, depth: int = 0) -> str | None:
        """``url`` with its ``{helper:N}`` parts evaluated (:mod:`~sensei_engine.link.
        url_helpers`) and its ``{import:X}`` parts filled in from the files they come from."""
        if url is None:
            return None
        if depth > MAX_RESOLVE_DEPTH:
            return _PLACEHOLDER_RE.sub(HOLE, url)
        if "{helper:" in url:
            f = self.files.get(path)

            def evaluate(index: int) -> str | None:
                if f is None or index >= len(f.helper_calls):
                    return None
                return url_helpers.call(self, path, f.helper_calls[index], depth)

            url = url_helpers.fill(url, evaluate)
        if "{import:" not in url:
            return url

        def fill(found: re.Match[str]) -> str:
            name = found[1]
            head, _, prop = name.partition(".")
            source = self.imported(path, head)
            if source is None:
                return HOLE
            other, original = source
            if prop:
                value = other.objects.get(original, {}).get(prop)
            else:
                value = other.constants.get(original)
            resolved = self.resolve(other.path, value, depth + 1)
            return resolved if resolved is not None else HOLE

        return re.sub(r"\{import:([^}]+)\}", fill, url)

    # what URL helpers read (url_helpers.Scope)

    def text(self, path: str, value: str, depth: int) -> str | None:
        return self.resolve(path, value, depth)

    def table(self, path: str, name: str) -> tuple[str, Mapping[str, str]] | None:
        f = self.files.get(path)
        if f is None:
            return None
        if name in f.objects:
            return path, f.objects[name]
        source = self.imported(path, name)
        if source is None or source[1] not in source[0].objects:
            return None
        return source[0].path, source[0].objects[source[1]]

    def helper(self, path: str, name: str) -> tuple[str, Helper] | None:
        f = self.files.get(path)
        if f is None:
            return None
        if name in f.helpers:
            return path, f.helpers[name]
        head, _, prop = name.partition(".")
        source = self.imported(path, head)
        if source is None:
            return None
        other, original = source
        wanted = prop if original == "*" and prop else original
        found = other.helpers.get(wanted)
        return (other.path, found) if found is not None else None

    def base(self, path: str, instance: str | None) -> str | None:
        """The baseURL of the axios instance ``instance`` names in ``path`` (None: not one)."""
        if instance is None:
            return None
        f = self.files[path]
        if instance in f.instances:
            return self.resolve(path, f.instances[instance]) or ""
        source = self.imported(path, instance)
        if source is not None and source[1] in source[0].instances:
            return self.resolve(source[0].path, source[0].instances[source[1]]) or ""
        return None

    def wrapper(self, path: str, name: str) -> tuple[FileCalls, Wrapper] | None:
        f = self.files[path]
        if name in f.wrappers:
            return f, f.wrappers[name]
        head, _, prop = name.partition(".")
        source = self.imported(path, head)
        if source is None:
            return None
        other, original = source
        if prop and original != "*" and f"{original}.{prop}" in other.wrappers:
            return other, other.wrappers[f"{original}.{prop}"]  # useApi.get, of useApi
        wanted = prop if original == "*" and prop else original
        found = other.wrappers.get(wanted)
        return (other, found) if found is not None else None

    def template(self, path: str, wrapper: Wrapper) -> str:
        """A wrapper's URL as its file resolves it, ``{param}`` where its URL parameter goes
        (any other parameter of its a hole)."""
        resolved = self.resolve(path, wrapper.template) or ""
        return _MARK_RE.sub(lambda m: "{param}" if int(m[1]) == wrapper.param else HOLE, resolved)


def _verb(value: str | None) -> str | None:
    """A method a call site gives a wrapper (``request("POST", ...)``), if it is one."""
    return value.upper() if value and value.lower() in HTTP_VERBS else None


@dataclass(slots=True)
class ClientCall:
    key: str
    path: str
    line: int
    caller: str
    method: str
    url_raw: str
    url_template: str | None
    base: str
    client: str
    via: tuple[str, ...] = ()  # the wrappers it went through
    operation: str | None = None
    issuer: str | None = None  # who issues it, when not the call site's definition (_issuer)

    @property
    def dynamic(self) -> bool:
        if self.url_template is None:
            return True
        literal = re.sub(r"\{[^}]*\}", "", self.url_template).strip("/")
        return not literal


@dataclass(slots=True)
class CallReport:
    calls: int = 0
    dynamic: int = 0
    through_wrappers: int = 0
    by_client: dict[str, int] = field(default_factory=dict[str, int])


@dataclass(slots=True)
class CallGraph:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    calls: list[HttpCall]
    report: CallReport


def _expand(joiner: _Joiner, path: str, site: CallSite) -> ClientCall | None:
    """A call site as a call: a wrapper call through its wrapper, the URL resolved."""
    via: tuple[str, ...] = ()
    issuer = site.caller
    url, method, client, instance, where = site.url, site.method, site.client, site.instance, path
    if site.wrapper is not None:
        found = joiner.wrapper(path, site.wrapper)
        if found is None:
            return None
        other, wrapper = found
        args = site.wrapper_args
        value = args[wrapper.param] if wrapper.param < len(args) else None
        filled = joiner.resolve(path, value)
        filled = _unmarked(filled) if filled is not None else HOLE
        url = joiner.template(other.path, wrapper).replace("{param}", filled)
        method, client, instance, where = (
            wrapper.method,
            wrapper.client,
            wrapper.instance,
            other.path,
        )
        mp = wrapper.method_param
        if mp is not None:
            method = (_verb(args[mp]) if mp < len(args) else None) or method
        via = tuple(key for key, _ in wrapper.chain) or (wrapper.key,)
        issuer = _issuer(wrapper.chain, site.caller)
        joiner.used.add((other.path, wrapper.name))
    else:
        url = joiner.resolve(path, url)
        url = _unmarked(url) if url is not None else None
    base = joiner.base(where, instance)
    if base is not None:
        client = "axios"  # an instance from axios.create()
    template = url[:MAX_URL] if url is not None else None
    return ClientCall(
        key=f"http_client_call {method} {template or '?'} {path}:{site.line}",
        path=path,
        line=site.line,
        caller=site.caller,
        method=method,
        url_raw=site.url_raw,
        url_template=template,
        base=base or "",
        client=client,
        via=via,
        operation=site.operation,
        issuer=issuer,
    )


def _settle_wrappers(files: Mapping[str, FileCalls], joiner: _Joiner) -> None:
    """A wrapper whose parameter only went to a URL helper is one if the helper puts it in the
    URL (``buildPath(path, qs)``); else its call is an ordinary call (``withQuery("/x", qs)``)."""
    for path, f in files.items():
        for name, wrapper in list(f.wrappers.items()):
            if wrapper.site is None:
                shaped = _shapes(joiner.resolve(path, wrapper.template) or "")
                f.wrappers[name] = replace(wrapper, chain=((wrapper.key, shaped),))
                continue
            resolved = joiner.resolve(path, wrapper.template) or ""
            if not _MARK_RE.search(resolved):
                resolved = joiner.resolve(path, _through_helpers(wrapper.template, f)) or ""
            found = _MARK_RE.search(resolved)
            if found is None:
                del f.wrappers[name]
                f.calls.append(wrapper.site)
            else:
                f.wrappers[name] = replace(
                    wrapper,
                    template=resolved,
                    param=int(found[1]),
                    chain=((wrapper.key, _shapes(resolved)),),
                )


def _flatten_wrappers(files: Mapping[str, FileCalls], joiner: _Joiner) -> None:
    """Pending wrappers become wrappers once the wrapper they call is one, up to
    MAX_WRAPPER_DEPTH levels (a fixpoint)."""
    for _ in range(MAX_WRAPPER_DEPTH):
        changed = False
        for path, f in files.items():
            for pending in list(f.pending):
                inner = joiner.wrapper(path, pending.inner)
                if inner is None:
                    continue
                other, wrapper = inner
                args = pending.args
                arg = args[wrapper.param] if wrapper.param < len(args) else None
                # Its argument as its file resolves it: a URL helper it hands its parameter
                # to is evaluated with the parameter marked (``buildPath(path, params)``).
                resolved = joiner.resolve(path, arg)
                unknown = False
                if arg is not None and not _MARK_RE.search(resolved or ""):
                    # A helper it can't evaluate, handed the parameter (``getApiUrl(url)``):
                    # the parameter goes on, whatever the helper adds to it unknown (but it
                    # does make the address: where the request is made).
                    resolved = joiner.resolve(path, _through_helpers(arg, f))
                    unknown = _MARK_RE.search(resolved or "") is not None
                arg = resolved
                found = _MARK_RE.search(arg or "")
                if arg is None or found is None:
                    f.pending.remove(pending)  # its URL parameter isn't one of ours: a call
                    if pending.site is not None and arg is not None:
                        f.calls.append(pending.site)
                    continue
                method, method_param = wrapper.method, None
                mp = wrapper.method_param
                if mp is not None and mp < len(args):
                    given = _MARK_RE.fullmatch(args[mp] or "")
                    if given:
                        method_param = int(given[1])
                    else:
                        method = _verb(args[mp]) or method
                f.wrappers[pending.name] = Wrapper(
                    name=pending.name,
                    key=pending.key,
                    param=int(found[1]),
                    template=joiner.template(other.path, wrapper).replace("{param}", arg),
                    method=method,
                    client=wrapper.client,
                    instance=wrapper.instance,
                    method_param=method_param,
                    path=path,
                    line=pending.line,
                    chain=((pending.key, unknown or _shapes(arg)), *wrapper.chain),
                )
                joiner.used.add((other.path, wrapper.name))
                f.pending.remove(pending)
                changed = True
        if not changed:
            return


def _uncalled(files: Mapping[str, FileCalls], joiner: _Joiner) -> list[ClientCall]:
    """The requests of wrappers no call site hands a URL: a function whose parameter fills a
    whole segment of its URL (``deleteBook(id)`` calling ``/books/${id}``) is called with
    values, not URLs, so its own request is the call, the parameter a hole. One whose
    parameter is the URL or its path after a base (``fetch(BASE + path)``) issues nothing of
    its own."""
    found: list[ClientCall] = []
    for path, f in sorted(files.items()):
        for wrapper in f.wrappers.values():
            if (path, wrapper.name) in joiner.used or not wrapper.line:
                continue
            template = joiner.template(path, wrapper)
            head, _, _ = template.partition("{param}")
            if not head.endswith("/") or not head.strip("/") or "{param}" not in template:
                continue
            url = template.replace("{param}", HOLE)[:MAX_URL]
            base = joiner.base(path, wrapper.instance)
            found.append(
                ClientCall(
                    key=f"http_client_call {wrapper.method} {url} {path}:{wrapper.line}",
                    path=path,
                    line=wrapper.line,
                    caller=wrapper.key,
                    method=wrapper.method,
                    url_raw=url,
                    url_template=url,
                    base=base or "",
                    client="axios" if base is not None else wrapper.client,
                    issuer=_issuer(wrapper.chain, wrapper.key),
                )
            )
    return found


def client_calls(project: Project, files: Mapping[str, FileCalls]) -> CallGraph:
    """The repository's frontend HTTP calls as facts (see the module)."""
    kept = {
        path: f for path, f in files.items() if not f.server and not (f.empty and not f.pending)
    }
    joiner = _Joiner(project, kept)
    _settle_wrappers(kept, joiner)
    _flatten_wrappers(kept, joiner)
    report = CallReport()
    nodes: dict[str, GraphNode] = {}
    edges: list[GraphEdge] = []
    calls: list[HttpCall] = []
    found: list[ClientCall] = [
        call
        for path, f in sorted(kept.items())
        for site in f.calls
        if (call := _expand(joiner, path, site)) is not None
    ]
    found += _uncalled(kept, joiner)
    for call in found:
        path = call.path
        report.calls += 1
        report.by_client[call.client] = report.by_client.get(call.client, 0) + 1
        report.dynamic += call.dynamic
        report.through_wrappers += bool(call.via)
        nodes[call.key] = GraphNode(
            key=call.key,
            kind=NodeKind.HTTP_CLIENT_CALL,
            name=f"{call.method} {call.url_template or call.url_raw}"[:200],
            path=path,
            start_line=call.line,
            end_line=call.line,
            lang=project_lang(path),
            attrs={
                "method": call.method,
                "url_raw": call.url_raw,
                "url_template": call.url_template,
                "base_ref": call.base or None,
                "dynamic": call.dynamic,
                "client": call.client,
                **({"via": list(call.via)} if call.via else {}),
                **({"operation_id": call.operation} if call.operation else {}),
            },
            owner=path,
        )
        edges.append(
            GraphEdge(
                call.issuer or call.caller,
                call.key,
                EdgeType.ISSUES_REQUEST,
                Provenance.CONTRACT,
                evidence_path=path,
                evidence_line=call.line,
                owner=path,
            )
        )
        calls.append(
            HttpCall(
                key=call.key,
                method=call.method,
                url=call.url_template or "",
                base=call.base,
                dynamic=call.dynamic,
                operation_id=call.operation,
                evidence_path=path,
                evidence_line=call.line,
                owner=path,
            )
        )
    return CallGraph(list(nodes.values()), edges, calls, report)


def project_lang(path: str) -> str:
    suffix = path.rsplit(".", 1)[-1]
    return {"ts": "ts", "tsx": "tsx", "js": "js", "jsx": "jsx", "mjs": "js", "cjs": "js"}.get(
        suffix, "js"
    )


def scan_all(
    results: Iterable[tuple[ParseResult, Sequence[Definition]]],
    envs: Mapping[str, Mapping[str, str]],
) -> dict[str, FileCalls]:
    """:func:`scan_calls` over many files, each with the env values its folder sees."""
    return {
        result.path: scan_calls(result, definitions, env_for(result.path, envs))
        for result, definitions in results
    }
