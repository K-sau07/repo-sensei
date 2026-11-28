"""Flask routes to ``ApiEndpoint`` nodes and ``HANDLED_BY`` edges to their handlers (3.28), for
Flask and the extensions that route the same way (Flask-RESTful, Flask-RESTX, flask-smorest,
APIFlask, Quart).

Static, from each file's syntax (:func:`scan`) joined over the project through the import tables
(3.2) (:func:`flask_routes`). An object is Flask's by what its constructor resolves to: a class
the framework's modules export (``Flask``, ``Blueprint``, ``Api``, ``Namespace``), or one of the
repository's classes that inherits from one (``class ApiExt(Api)``). A variable bound in a
function (an app factory's ``app = Flask(__name__)``) is seen from that function.

**Routes**:

- ``@app.route(rule, methods=[...])`` (``GET`` when none) and Flask 2's ``@bp.get(rule)``,
  ``.post``, ... on an app or a blueprint; ``add_url_rule(rule, endpoint, view_func,
  methods=)`` with a function or a class's ``as_view(...)``;
- Flask-RESTful's ``api.add_resource(Resource, *urls)`` and ``@api.resource(url)``; RESTX's
  ``@ns.route(url)`` on a class;
- a method of an ``Api`` subclass that hands its arguments on to ``self.add_resource`` (a
  resource and its urls, each passed through a URL helper or not): each call of it is the
  registration it makes.

A view class handles a request with the method named after its verb (``get``, ``post``, ...: how
``MethodView`` and ``Resource`` dispatch), its own or one it inherits from the repository's
classes: an endpoint for each, ``HANDLED_BY`` that method.

**Paths**: a rule is a string, a module constant (here or imported), an f-string or a ``+`` of
those. A **URL helper** (a function of one rule that returns it, or it with constant text around:
``"/<org_slug>{}".format(rule)``, ``f"/v1{rule}"``, ``"/api" + rule``) is applied as written:
one that always wraps its rule wraps it; one that may also return it unchanged (a setting decides)
gives the rule as the endpoint's path and the prefix as its ``root_path``, which 3.10 matches
calls with and without. A helper the module can't read leaves the rule as written
(``attrs.unresolved_prefix``). ``Blueprint(url_prefix=)``, ``register_blueprint(bp,
url_prefix=)`` (it overrides the blueprint's own, as in Flask; a blueprint inside another
nests), ``Api(prefix=)``, ``Api(blueprint)`` and ``Namespace(path=)``/``add_namespace(ns,
path=)`` prefix what they hold. ``<id>``, ``<int:id>`` become ``{}``, ``<path:rest>`` the
catch-all ``{*}``; a route that is only a catch-all (``/<path:path>``, a single-page app's
fallback) serves pages, not an API, and is left out (counted).

**Confidence** of ``HANDLED_BY``: ``import_resolved`` (0.9) for a route on an app, on a blueprint
some app registers, or on an ``Api`` attached to one (``Api(app)``, ``init_app``); 0.5 for one
nothing registers, or whose path isn't all constants. An endpoint's key is ``api_endpoint <METHOD>
<path_norm>`` as FastAPI's (:func:`sensei_engine.link.fastapi.normalize_path`); a key another
framework has already is left to it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tree_sitter import Node

from sensei_core.models import EdgeType, NodeKind, Provenance
from sensei_engine.graph.confidence import confidence_of
from sensei_engine.graph.project import Definition, Project
from sensei_engine.graph.python.imports import PyFacts, Resolver
from sensei_engine.graph.writer import GraphEdge, GraphNode
from sensei_engine.link.fastapi import STATIC_CONFIDENCE, normalize_path
from sensei_engine.link.pytree import ancestors, call_args, line, string_value, walk
from sensei_engine.parse.parser import ParseResult

# The modules whose classes route (their top-level package), and what each class is.
FLASK_MODULES = frozenset({
    "flask", "flask_restful", "flask_restx", "flask_restplus", "flask_smorest", "apiflask",
    "quart",
})  # fmt: skip
Kind = Literal["app", "blueprint", "api", "namespace", "view"]
KINDS: dict[str, Kind] = {
    "Flask": "app", "APIFlask": "app", "Quart": "app",
    "Blueprint": "blueprint", "APIBlueprint": "blueprint",
    "Api": "api", "Namespace": "namespace",
    "Resource": "view", "MethodView": "view", "View": "view", "MethodResource": "view",
}  # fmt: skip
VIEW_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
SHORTCUTS = ("get", "post", "put", "patch", "delete")  # @bp.get(rule) (Flask 2)
ROUTING_VERBS = frozenset({"route", "add_url_rule", "add_resource", "resource", *SHORTCUTS})
REGISTERING = frozenset({"register_blueprint", "init_app", "add_namespace"})
MAX_DEPTH = 8  # bases, registrations and constants followed
MAX_ROUTES = 5000

_RULE_PARAM_RE = re.compile(r"<(?:([A-Za-z_]\w*)(?:\([^>]*\))?:)?[A-Za-z_]\w*>")


def rule_path(rule: str) -> str:
    """A Flask rule as an endpoint's path: ``<id>``/``<int:id>`` → ``{}``, ``<path:rest>`` →
    ``{*}``, a segment only part of which is a parameter (``results.<filetype>``) a parameter
    (a call's ``results.json`` matches it), then
    :func:`~sensei_engine.link.fastapi.normalize_path`."""

    def param(found: re.Match[str]) -> str:
        return "{p:path}" if found[1] == "path" else "{p}"

    segments = [
        s if s in ("{p}", "{p:path}") or "{p" not in s else "{p}"
        for s in _RULE_PARAM_RE.sub(param, rule).split("/")
    ]
    return normalize_path("/".join(segments))


def join(prefix: str, rule: str) -> str:
    """A prefix and a rule as Flask joins them (one slash between)."""
    if not prefix:
        return rule
    if not rule:
        return prefix
    return prefix.rstrip("/") + "/" + rule.lstrip("/")


# ---------------------------------------------------------------- what one file says


@dataclass(frozen=True, slots=True)
class Arg:
    """An argument as the routes read it: a plain string's value; else its pieces (an f-string's
    or a ``+``'s: ``("lit", "/x")``/``("name", "API")``) or a name; and the helpers around it,
    outermost first (``org_scoped_rule("/x")``)."""

    text: str
    value: str | None = None
    pieces: tuple[tuple[str, str], ...] = ()
    helpers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ObjectDecl:
    """``x = Flask(...)``, ``Blueprint(...)``, ``Api(...)``, ``ApiExt()``: any call of a
    capitalized name (what it constructs is worked out over the project)."""

    called: str  # as written
    target: str | None  # Api(app) / Api(blueprint): the first argument, as written
    prefix: Arg | None  # url_prefix= / prefix= / path=
    name: str | None  # the first argument when a string (a Namespace's default path)
    line: int


@dataclass(frozen=True, slots=True)
class RouteDecl:
    owner: str  # the object as written: "app", "bp", "api", "views.bp"
    scope: str  # the function it is in ("" at the top: see ObjectDecl's scopes)
    verb: str  # "route", "get", "add_url_rule", "add_resource", "resource", or a forwarder's
    args: tuple[Arg, ...]  # positional
    methods: tuple[str, ...] | None  # methods=[...] (None: not given, or not a literal)
    view: str | None  # the decorated function's key, or the decorated class's name
    view_class: bool  # ... it is a class
    view_expr: str | None  # add_url_rule's view_func, as written
    line: int
    conditional: bool  # inside an if, a try or a loop


@dataclass(frozen=True, slots=True)
class RegisterDecl:
    """``parent.register_blueprint(child, url_prefix=)``, ``api.init_app(app)``,
    ``api.add_namespace(ns, path=)``."""

    parent: str
    scope: str
    verb: str
    child: str
    prefix: Arg | None
    line: int
    conditional: bool


@dataclass(frozen=True, slots=True)
class Forward:
    """A method of a class that registers what it's given: ``self.add_resource(resource, *urls)``
    (``urls`` the call's positional arguments from ``urls_at`` on; each through ``helper``)."""

    resource_at: int  # index among the call's positional arguments
    urls_at: int
    star: bool  # *urls: every argument from there (else the one)
    helper: str | None


@dataclass(frozen=True, slots=True)
class ClassDecl:
    bases: tuple[str, ...]  # as written
    methods: dict[str, str]  # a verb's method: its key
    forwards: dict[str, Forward]
    line: int


@dataclass(frozen=True, slots=True)
class HelperDecl:
    """A function of one rule: whether it may return it as it is, and the text it may put around
    it, ``(before, after)`` per other return."""

    identity: bool
    wraps: tuple[tuple[str, str], ...]


@dataclass(slots=True)
class FileFlask:
    path: str
    objects: dict[str, ObjectDecl] = field(default_factory=dict[str, ObjectDecl])  # "scope/var"
    routes: list[RouteDecl] = field(default_factory=list[RouteDecl])
    registers: list[RegisterDecl] = field(default_factory=list[RegisterDecl])
    classes: dict[str, ClassDecl] = field(default_factory=dict[str, ClassDecl])  # top level
    helpers: dict[str, HelperDecl] = field(default_factory=dict[str, HelperDecl])
    strings: dict[str, str] = field(default_factory=dict[str, str])  # NAME = "..."

    @property
    def empty(self) -> bool:
        return not (
            self.objects
            or self.routes
            or self.registers
            or self.classes
            or self.helpers
            or self.strings
        )


def _conditional(node: Node) -> bool:
    return any(
        p.type in ("if_statement", "try_statement", "for_statement", "while_statement")
        for p in ancestors(node)
    )


class _Scanner:
    def __init__(self, result: ParseResult, definitions: Sequence[Definition]) -> None:
        self.result = result
        self.out = FileFlask(result.path)
        self.definitions = definitions
        self._callables = sorted(
            (d.start_line, d.end_line, d.name, d.symbol_key)
            for d in definitions
            if d.kind in ("function", "method")
        )

    def text(self, node: Node) -> str:
        return self.result.text(node)

    def handler(self, name: str, at: int) -> str | None:
        """The key of the function ``name`` whose definition spans line ``at`` (innermost)."""
        found = None
        for start, end, defined, key in self._callables:
            if start > at:
                break
            if defined == name and at <= end:
                found = key
        return found

    def scope(self, node: Node) -> str:
        """The functions around ``node``, as ``outer.inner`` ("" at the top of the file)."""
        names = [
            self.text(name)
            for p in ancestors(node)
            if p.type == "function_definition" and (name := p.child_by_field_name("name"))
        ]
        return ".".join(reversed(names))

    def run(self) -> FileFlask:
        tree = self.result.tree
        if tree is None or not self.result.ok:
            return self.out
        for statement in tree.root_node.named_children:
            self.module_statement(statement)
        for node in walk(tree.root_node):
            if node.type == "assignment":
                self.assignment(node)
            elif node.type == "decorated_definition":
                self.decorated(node)
            elif node.type == "call":
                self.call(node)
        return self.out

    # ---------------------------------------------------------- arguments

    def arg(self, node: Node) -> Arg:
        text = self.text(node)
        value = string_value(self.result, node)
        if value is not None:
            return Arg(text, value)
        if node.type == "call":
            function = node.child_by_field_name("function")
            positional, _ = call_args(node)
            if (
                function is not None
                and function.type in ("identifier", "attribute")
                and len(positional) == 1
            ):
                inner = self.arg(positional[0])
                helpers = (self.text(function), *inner.helpers)
                return Arg(inner.text, inner.value, inner.pieces, helpers)
            return Arg(text)
        pieces = self.pieces(node)
        return Arg(text, None, pieces or ())

    def pieces(  # noqa: PLR0911 - one case per kind of expression
        self, node: Node
    ) -> tuple[tuple[str, str], ...] | None:
        """An f-string's, a ``+``'s or a name's parts (None: something else in it)."""
        if node.type in ("identifier", "attribute"):
            return (("name", self.text(node)),)
        if node.type == "string":
            value = string_value(self.result, node)
            if value is not None:
                return (("lit", value),)
            found: list[tuple[str, str]] = []
            for child in node.named_children:
                if child.type == "string_content":
                    found.append(("lit", self.text(child)))
                elif child.type == "interpolation":
                    expression = child.child_by_field_name("expression")
                    if expression is None or expression.type not in ("identifier", "attribute"):
                        return None
                    if any(
                        c.type in ("format_specifier", "type_conversion") for c in child.children
                    ):
                        return None
                    found.append(("name", self.text(expression)))
            return tuple(found)
        if node.type == "binary_operator":
            operator = node.child_by_field_name("operator")
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if operator is None or self.text(operator) != "+" or left is None or right is None:
                return None
            a, b = self.pieces(left), self.pieces(right)
            return None if a is None or b is None else (*a, *b)
        if node.type == "parenthesized_expression" and node.named_children:
            return self.pieces(node.named_children[0])
        return None

    def methods(self, node: Node | None) -> tuple[str, ...] | None:
        if node is None or node.type not in ("list", "tuple", "set"):
            return None
        values = [string_value(self.result, item) for item in node.named_children]
        if any(v is None for v in values):
            return None
        return tuple(sorted({v.upper() for v in values if v}))

    # ---------------------------------------------------------- the top of the file

    def module_statement(self, statement: Node) -> None:
        inner = statement
        if statement.type == "decorated_definition":
            inner = statement.child_by_field_name("definition") or statement
        if inner.type == "class_definition":
            self.class_decl(inner)
        elif inner.type == "function_definition" and inner is statement:
            self.helper(inner)
        elif statement.type == "expression_statement" and statement.named_children:
            assignment = statement.named_children[0]
            if assignment.type != "assignment":
                return
            left = assignment.child_by_field_name("left")
            right = assignment.child_by_field_name("right")
            if left is None or right is None or left.type != "identifier":
                return
            value = string_value(self.result, right)
            if value is not None:
                self.out.strings[self.text(left)] = value

    def assignment(self, node: Node) -> None:
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if left is None or right is None or left.type != "identifier" or right.type != "call":
            return
        if any(p.type == "class_definition" for p in ancestors(node)):
            return
        function = right.child_by_field_name("function")
        if function is None or function.type not in ("identifier", "attribute"):
            return
        called = self.text(function)
        if not called.rsplit(".", 1)[-1][:1].isupper():
            return
        positional, keywords = call_args(right)
        first = positional[0] if positional else keywords.get("app")
        prefix = next(
            (keywords[k] for k in ("url_prefix", "prefix", "path") if k in keywords), None
        )
        name = string_value(self.result, positional[0]) if positional else None
        self.out.objects[f"{self.scope(node)}/{self.text(left)}"] = ObjectDecl(
            called=called,
            target=self.text(first) if first is not None and first.type == "identifier" else None,
            prefix=self.arg(prefix) if prefix is not None else None,
            name=name,
            line=line(node),
        )

    def class_decl(self, node: Node) -> None:
        name, body = node.child_by_field_name("name"), node.child_by_field_name("body")
        if name is None or body is None:
            return
        superclasses = node.child_by_field_name("superclasses")
        bases = tuple(
            self.text(b)
            for b in (superclasses.named_children if superclasses is not None else ())
            if b.type in ("identifier", "attribute")
        )
        methods: dict[str, str] = {}
        forwards: dict[str, Forward] = {}
        for statement in body.named_children:
            function = statement
            if statement.type == "decorated_definition":
                function = statement.child_by_field_name("definition") or statement
            if function.type != "function_definition":
                continue
            method_name = function.child_by_field_name("name")
            if method_name is None:
                continue
            defined = self.text(method_name)
            key = self.handler(defined, line(function))
            if defined in VIEW_METHODS and key is not None:
                methods[defined] = key
            forward = self.forward(function)
            if forward is not None:
                forwards[defined] = forward
        self.out.classes[self.text(name)] = ClassDecl(bases, methods, forwards, line(node))

    def forward(self, function: Node) -> Forward | None:  # noqa: PLR0912 - one case per shape
        """``def m(self, resource, *urls): ... self.add_resource(resource, *urls)`` (see
        :class:`Forward`), the urls perhaps each through a helper first."""
        parameters = function.child_by_field_name("parameters")
        body = function.child_by_field_name("body")
        if parameters is None or body is None:
            return None
        params: list[tuple[str, bool]] = []  # (name, *args)
        for param in parameters.named_children:
            if param.type == "identifier":
                params.append((self.text(param), False))
            elif param.type == "list_splat_pattern" and param.named_children:
                params.append((self.text(param.named_children[0]), True))
            elif param.type in ("default_parameter", "typed_parameter", "typed_default_parameter"):
                inner = param.child_by_field_name("name") or (
                    param.named_children[0] if param.named_children else None
                )
                if inner is not None and inner.type == "identifier":
                    params.append((self.text(inner), False))
        params = params[1:]  # self
        index = {name: i for i, (name, _) in enumerate(params)}
        assigned: dict[str, Node] = {}
        for node in walk(body):
            if node.type == "assignment":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
                if left is not None and right is not None and left.type == "identifier":
                    assigned.setdefault(self.text(left), right)
            if node.type != "call":
                continue
            callee = node.child_by_field_name("function")
            if callee is None or self.text(callee) not in (
                "self.add_resource",
                "super().add_resource",
            ):
                continue
            positional, _ = call_args(node)
            if len(positional) < 2 or self.text(positional[0]) not in index:
                return None
            resource = index[self.text(positional[0])]
            urls = positional[1]
            star = urls.type == "list_splat"
            name_node = urls.named_children[0] if star and urls.named_children else urls
            name = self.text(name_node)
            helper = None
            source = assigned.get(name)
            if source is not None:
                found = self.mapped(source, index)
                if found is None:
                    return None
                name, helper = found
            if name not in index or params[index[name]][1] != star:
                return None
            return Forward(resource, index[name], star, helper)
        return None

    def mapped(  # noqa: PLR0911 - one return per shape that is not a mapping
        self, node: Node, params: Mapping[str, int]
    ) -> tuple[str, str] | None:
        """``[h(u) for u in urls]`` (a list, tuple or generator), ``list(map(h, urls))``: the
        parameter and the helper."""
        if node.type == "call":
            function = node.child_by_field_name("function")
            positional, _ = call_args(node)
            called = self.text(function) if function is not None else ""
            if called in ("list", "tuple") and len(positional) == 1:
                return self.mapped(positional[0], params)
            if called == "map" and len(positional) == 2:
                helper, over = positional
                if helper.type in ("identifier", "attribute") and self.text(over) in params:
                    return self.text(over), self.text(helper)
            return None
        if node.type not in ("list_comprehension", "generator_expression"):
            return None
        body = node.child_by_field_name("body")
        clauses = [c for c in node.named_children if c.type == "for_in_clause"]
        if body is None or len(clauses) != 1 or body.type != "call":
            return None
        variable = clauses[0].child_by_field_name("left")
        over = clauses[0].child_by_field_name("right")
        function = body.child_by_field_name("function")
        positional, keywords = call_args(body)
        if (
            variable is None
            or over is None
            or function is None
            or function.type not in ("identifier", "attribute")
            or len(positional) != 1
            or keywords
            or self.text(positional[0]) != self.text(variable)
            or self.text(over) not in params
        ):
            return None
        return self.text(over), self.text(function)

    def helper(self, function: Node) -> None:
        """A module-level function of one rule (see :class:`HelperDecl`)."""
        name = function.child_by_field_name("name")
        parameters = function.child_by_field_name("parameters")
        body = function.child_by_field_name("body")
        if name is None or parameters is None or body is None:
            return
        required = [
            p for p in parameters.named_children if p.type in ("identifier", "typed_parameter")
        ]
        if len(required) != 1:
            return
        param_node = required[0]
        if param_node.type == "typed_parameter":
            param_node = param_node.named_children[0] if param_node.named_children else param_node
        param = self.text(param_node)
        identity = False
        wraps: list[tuple[str, str]] = []
        returns = 0
        stack = list(body.named_children)
        while stack:
            node = stack.pop()
            if node.type in ("function_definition", "lambda", "class_definition"):
                continue
            if node.type != "return_statement":
                stack.extend(node.named_children)
                continue
            returns += 1
            value = node.named_children[0] if node.named_children else None
            if value is None:
                return
            if value.type == "identifier" and self.text(value) == param:
                identity = True
                continue
            wrap = self.wrap(value, param)
            if wrap is None:
                return  # a return the module can't read: not a helper it applies
            wraps.append(wrap)
        if returns and (identity or wraps):
            self.out.helpers[self.text(name)] = HelperDecl(identity, tuple(dict.fromkeys(wraps)))

    def wrap(  # noqa: PLR0911 - one case per kind of expression
        self, node: Node, param: str
    ) -> tuple[str, str] | None:
        """The text a return puts around the rule: ``"x{}".format(rule)``, ``f"x{rule}"``,
        ``"x" + rule``, ``"x%s" % rule``."""
        if node.type == "call":
            function = node.child_by_field_name("function")
            positional, keywords = call_args(node)
            if (
                function is None
                or function.type != "attribute"
                or self.text(function.child_by_field_name("attribute") or function) != "format"
                or len(positional) != 1
                or keywords
                or self.text(positional[0]) != param
            ):
                return None
            template = string_value(self.result, function.child_by_field_name("object"))
            if template is None:
                return None
            parts = re.split(r"\{0?\}", template)
            if len(parts) != 2 or "{" in "".join(parts):
                return None
            return parts[0], parts[1]
        if node.type == "binary_operator":
            operator = node.child_by_field_name("operator")
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if operator is not None and self.text(operator) == "%" and left and right:
                template = string_value(self.result, left)
                if template is None or self.text(right) != param:
                    return None
                parts = template.split("%s")
                return (parts[0], parts[1]) if len(parts) == 2 else None
        pieces = self.pieces(node)
        if pieces is None:
            return None
        names = [i for i, (kind, _) in enumerate(pieces) if kind == "name"]
        if len(names) != 1 or pieces[names[0]][1] != param:
            return None
        at = names[0]
        return "".join(v for _, v in pieces[:at]), "".join(v for _, v in pieces[at + 1 :])

    # ---------------------------------------------------------- routes and registrations

    def decorated(self, node: Node) -> None:
        definition = node.child_by_field_name("definition")
        if definition is None or definition.type not in ("function_definition", "class_definition"):
            return
        name_node = definition.child_by_field_name("name")
        if name_node is None:
            return
        is_class = definition.type == "class_definition"
        if is_class:
            view: str | None = self.text(name_node)
        else:
            view = self.handler(self.text(name_node), line(definition))
        for decorator in node.named_children:
            if decorator.type != "decorator":
                continue
            call = decorator.named_children[0] if decorator.named_children else None
            if call is None or call.type != "call":
                continue
            function = call.child_by_field_name("function")
            if function is None or function.type != "attribute":
                continue
            target = function.child_by_field_name("object")
            verb = self.text(function.child_by_field_name("attribute") or function)
            if target is None or verb not in ("route", "resource", *SHORTCUTS):
                continue
            positional, keywords = call_args(call)
            if not positional:
                continue
            self.out.routes.append(
                RouteDecl(
                    owner=self.text(target),
                    scope=self.scope(node),
                    verb=verb,
                    args=tuple(self.arg(p) for p in positional),
                    methods=self.methods(keywords.get("methods")),
                    view=view,
                    view_class=is_class,
                    view_expr=None,
                    line=line(call),
                    conditional=_conditional(node),
                )
            )

    def call(self, node: Node) -> None:  # noqa: PLR0911, PLR0912 - one case per method called
        function = node.child_by_field_name("function")
        if function is None or function.type != "attribute":
            return
        target = function.child_by_field_name("object")
        method = function.child_by_field_name("attribute")
        if target is None or method is None or target.type not in ("identifier", "attribute"):
            return
        verb = self.text(method)
        if any(p.type == "decorator" for p in ancestors(node)):
            return  # read with what it decorates
        positional, keywords = call_args(node)
        if verb in REGISTERING:
            child = positional[0] if positional else keywords.get("app") or keywords.get("ns")
            if child is None or child.type not in ("identifier", "attribute"):
                return
            prefix = keywords.get("url_prefix") if verb == "register_blueprint" else None
            if verb == "add_namespace":
                prefix = keywords.get("path") or (positional[1] if len(positional) > 1 else None)
            self.out.registers.append(
                RegisterDecl(
                    parent=self.text(target),
                    scope=self.scope(node),
                    verb=verb,
                    child=self.text(child),
                    prefix=self.arg(prefix)
                    if prefix is not None and prefix.type != "none"
                    else None,
                    line=line(node),
                    conditional=_conditional(node),
                )
            )
            return
        if self.text(target) in ("self", "cls") or len(positional) < 1:
            return
        if verb == "add_url_rule":
            view = positional[2] if len(positional) > 2 else keywords.get("view_func")
            view_expr = None
            if view is not None and view.type == "call":
                callee = view.child_by_field_name("function")
                view_expr = self.text(callee) if callee is not None else None
            elif view is not None and view.type in ("identifier", "attribute"):
                view_expr = self.text(view)
            if view_expr is None:
                return
        elif verb == "add_resource" or verb not in ROUTING_VERBS:
            # A resource and its urls (add_resource, or a method that may hand them on to it).
            if len(positional) < 2 or positional[0].type not in ("identifier", "attribute"):
                return
            args = [self.arg(p) for p in positional[1:]]
            if not any(a.value is not None or a.pieces for a in args):
                return
            view_expr = None
        else:
            return
        self.out.routes.append(
            RouteDecl(
                owner=self.text(target),
                scope=self.scope(node),
                verb=verb,
                args=tuple(self.arg(p) for p in positional),
                methods=self.methods(keywords.get("methods")),
                view=None,
                view_class=False,
                view_expr=view_expr,
                line=line(node),
                conditional=_conditional(node),
            )
        )


def scan(result: ParseResult, definitions: Sequence[Definition]) -> FileFlask | None:
    """The routing facts in one parsed Python file (``definitions``: its symbols); None when it
    has none."""
    if result.language != "python":
        return None
    found = _Scanner(result, definitions).run()
    return None if found.empty else found


# ---------------------------------------------------------------- over the project


@dataclass(frozen=True, slots=True)
class _Url:
    path: str
    root_path: str = ""  # a prefix a helper may add (matched with and without it)
    unresolved: tuple[str, ...] = ()


@dataclass(slots=True)
class Route:
    method: str
    path: str
    handler: str
    evidence_path: str
    evidence_line: int
    reachable: bool
    unresolved: tuple[str, ...] = ()
    root_path: str = ""
    conditional: bool = False


@dataclass(slots=True)
class FlaskReport:
    endpoints: int = 0
    routes: int = 0  # route declarations read on Flask's objects
    forwarded: int = 0  # ... through a method that hands its arguments on
    unreachable: int = 0  # endpoints on an object nothing registers
    no_view: int = 0  # a view the routes name that isn't the repository's (or has no verbs)
    catch_all: int = 0  # routes that are only a catch-all (pages: left out)
    duplicates: int = 0
    unresolved: list[str] = field(default_factory=list[str])  # "path:line expression"


@dataclass(slots=True)
class FlaskRoutes:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    report: FlaskReport


_Found = tuple[str, str, str]  # (what: object/class/helper/string/function/external, file, name)


class _Project:
    def __init__(
        self,
        project: Project,
        files: Mapping[str, FileFlask],
        facts: Mapping[str, PyFacts],
        report: FlaskReport,
    ) -> None:
        self.project = project
        self.files = files
        self.report = report
        self.resolver = Resolver(project, facts)
        self.kinds = {d.symbol_key: d.kind for ds in project.definitions.values() for d in ds}
        self.names = {d.symbol_key: d.name for ds in project.definitions.values() for d in ds}
        self._kind_of: dict[tuple[str, str], Kind | None] = {}

    # ---------------------------------------------------------- names

    def lookup(  # noqa: PLR0911, PLR0912 - one case per kind of name
        self, path: str, scope: str, expr: str, depth: int = 0
    ) -> _Found | None:
        """What ``expr`` (a name or ``a.b``, written in ``path`` inside function ``scope``) is."""
        if depth > MAX_DEPTH:
            return None
        head, _, rest = expr.partition(".")
        f = self.files.get(path)
        if not rest and f is not None:
            scopes = scope.split(".") if scope else []
            for n in range(len(scopes), -1, -1):
                key = f"{'.'.join(scopes[:n])}/{head}"
                if key in f.objects:
                    return "object", path, key
            for what, table in (("class", f.classes), ("helper", f.helpers), ("string", f.strings)):
                if head in table:
                    return what, path, head
        if not rest:
            key = self.project.top_level(path).get(head)
            if key is not None:
                return "function", path, key
        target = self.resolver.table(path).get(head)
        if target is None:
            return None
        if target.external:
            module, _, name = target.key.partition(" py:")[2].partition("/")
            if target.key.startswith("package "):
                module, name = target.key.partition(" py:")[2], ""
            name = ".".join(p for p in (name, rest) if p)
            return ("external", module, name) if name else None
        if target.path is None:
            return None
        if self.kinds.get(target.key) == "module":
            return (
                self.lookup(target.path, "", rest, depth + 1) if rest and "." not in rest else None
            )
        name = self.names.get(target.key)
        if name is None or rest:
            return None
        return self.lookup(target.path, "", name, depth + 1)

    def external_kind(self, found: _Found) -> Kind | None:
        _, module, name = found
        if module.split(".")[0] not in FLASK_MODULES:
            return None
        return KINDS.get(name.rsplit(".", 1)[-1])

    def class_kind(self, path: str, name: str, depth: int = 0) -> Kind | None:
        """What a repository class is for Flask, by its bases (None: nothing of Flask's)."""
        if (path, name) in self._kind_of:
            return self._kind_of[path, name]
        self._kind_of[path, name] = None  # a cycle of bases: nothing
        found: Kind | None = None
        decl = self.files[path].classes.get(name)
        for base in decl.bases if decl is not None and depth <= MAX_DEPTH else ():
            where = self.lookup(path, "", base)
            if where is None:
                continue
            if where[0] == "external":
                found = self.external_kind(where)
            elif where[0] == "class":
                found = self.class_kind(where[1], where[2], depth + 1)
            if found is not None:
                break
        self._kind_of[path, name] = found
        return found

    def mro(self, path: str, name: str) -> Iterator[tuple[str, ClassDecl]]:
        """A class and its bases of the repository, in Python's order (depth first, left to
        right, each once); with the file each is in."""
        seen: set[tuple[str, str]] = set()
        stack = [(path, name)]
        while stack and len(seen) <= 4 * MAX_DEPTH:
            here = stack.pop()
            if here in seen:
                continue
            seen.add(here)
            decl = self.files[here[0]].classes.get(here[1]) if here[0] in self.files else None
            if decl is None:
                continue
            yield here[0], decl
            for base in reversed(decl.bases):
                where = self.lookup(here[0], "", base)
                if where is not None and where[0] == "class":
                    stack.append((where[1], where[2]))

    def verbs(self, path: str, name: str) -> dict[str, str]:
        """A view class's handler for each verb: its own method, or the nearest base's."""
        found: dict[str, str] = {}
        for _, decl in self.mro(path, name):
            for verb, key in decl.methods.items():
                found.setdefault(verb, key)
        return found

    def object_kind(self, path: str, key: str) -> tuple[Kind | None, tuple[str, str] | None]:
        """What an object is, and the repository class that built it (for its forwarders)."""
        decl = self.files[path].objects[key]
        scope = key.rsplit("/", 1)[0]
        where = self.lookup(path, scope, decl.called)
        if where is None:
            return None, None
        if where[0] == "external":
            return self.external_kind(where), None
        if where[0] == "class":
            return self.class_kind(where[1], where[2]), (where[1], where[2])
        return None, None

    # ---------------------------------------------------------- paths

    def constant(self, path: str, expr: str, depth: int = 0) -> str | None:
        where = self.lookup(path, "", expr, depth)
        if where is not None and where[0] == "string":
            return self.files[where[1]].strings[where[2]]
        return None

    def url(self, path: str, arg: Arg) -> _Url:
        if arg.value is not None:
            url = _Url(arg.value)
        elif arg.pieces:
            parts = [
                value if kind == "lit" else self.constant(path, value) for kind, value in arg.pieces
            ]
            if any(p is None for p in parts):
                url = _Url("", unresolved=(arg.text,))
            else:
                url = _Url("".join(p or "" for p in parts))
        else:
            url = _Url("", unresolved=(arg.text,))
        for helper in reversed(arg.helpers):
            url = self.apply(path, helper, url)
        return url

    def apply(self, path: str, helper: str, url: _Url) -> _Url:
        """``helper(url)``, as :class:`HelperDecl` reads it (see the module)."""
        where = self.lookup(path, "", helper)
        decl = self.files[where[1]].helpers[where[2]] if where and where[0] == "helper" else None
        if decl is None:
            return _Url(url.path, url.root_path, (*url.unresolved, helper))
        if decl.identity:
            prefixes = [before for before, after in decl.wraps if not after]
            if len(prefixes) == 1:
                return _Url(url.path, prefixes[0] + url.root_path, url.unresolved)
            return url
        before, after = decl.wraps[0]
        return _Url(before + url.path + after, url.root_path, url.unresolved)

    def prefix(self, path: str, arg: Arg | None) -> _Url:
        return self.url(path, arg) if arg is not None else _Url("")

    def mounts(
        self, path: str, key: str, depth: int = 0
    ) -> list[tuple[_Url, bool]]:  # (the prefix, reachable)
        """Where an object's routes are: the prefixes above them, and whether an app has them."""
        decl = self.files[path].objects[key]
        kind, _ = self.object_kind(path, key)
        if kind == "app":
            return [(_Url(""), True)]
        if depth > MAX_DEPTH:
            return [(self.prefix(path, decl.prefix), False)]
        own = self.prefix(path, decl.prefix)
        if kind == "namespace" and decl.prefix is None and decl.name is not None:
            own = _Url("/" + decl.name)
        me = ("object", path, key)
        found: list[tuple[_Url, bool]] = []
        if kind == "api" and decl.target is not None:  # Api(app), Api(blueprint)
            found += self.under(path, key.rsplit("/", 1)[0], decl.target, own, depth)
        registered = {"blueprint": "register_blueprint", "namespace": "add_namespace"}.get(
            kind or ""
        )
        for file_path, f in self.files.items():
            for reg in f.registers:
                if registered is not None and reg.verb == registered:
                    if self.lookup(file_path, reg.scope, reg.child) != me:
                        continue
                    given = self.prefix(file_path, reg.prefix) if reg.prefix is not None else own
                    found += self.under(file_path, reg.scope, reg.parent, given, depth)
                elif kind == "api" and reg.verb == "init_app":  # api.init_app(app)
                    if self.lookup(file_path, reg.scope, reg.parent) != me:
                        continue
                    found += self.under(file_path, reg.scope, reg.child, own, depth)
        return list(dict.fromkeys(found)) or [(own, False)]

    def under(
        self, path: str, scope: str, parent: str, own: _Url, depth: int
    ) -> list[tuple[_Url, bool]]:
        """``own`` under ``parent`` (an object, or what a factory is given: the app)."""
        where = self.lookup(path, scope, parent)
        if where is None or where[0] != "object":
            return [(own, True)]  # init_app(app), register_blueprint on a factory's argument
        return [
            (_Url(join(above.path, own.path), above.root_path or own.root_path,
                  (*above.unresolved, *own.unresolved)), reachable)
            for above, reachable in self.mounts(where[1], where[2], depth + 1)
        ]  # fmt: skip

    # ---------------------------------------------------------- routes

    def view_verbs(self, path: str, scope: str, expr: str) -> dict[str, str] | None:
        where = self.lookup(path, scope, expr.removesuffix(".as_view"))
        if where is None:
            return None
        if where[0] == "class":
            return self.verbs(where[1], where[2])
        if where[0] == "function" and self.kinds.get(where[2]) == "function":
            return {"": where[2]}
        return None

    def routes(self) -> list[Route]:
        found: list[Route] = []
        mounts: dict[tuple[str, str], list[tuple[_Url, bool]]] = {}
        for path, f in sorted(self.files.items()):
            for decl in f.routes:
                owner = self.lookup(path, decl.scope, decl.owner)
                if owner is None or owner[0] != "object":
                    continue
                kind, built = self.object_kind(owner[1], owner[2])
                read = self.read(path, decl, kind, built)
                if read is None:
                    continue
                self.report.routes += 1
                urls, handlers = read
                if not handlers:
                    self.report.no_view += 1
                    continue
                where = (owner[1], owner[2])
                if where not in mounts:
                    mounts[where] = self.mounts(*where)
                for above, reachable in mounts[where]:
                    for url in urls:
                        full = _Url(
                            join(above.path, url.path) or "/",
                            above.root_path or url.root_path,
                            (*above.unresolved, *url.unresolved),
                        )
                        if full.unresolved:
                            self.report.unresolved.append(
                                f"{path}:{decl.line} {', '.join(full.unresolved)}"
                            )
                        for method, handler in sorted(handlers.items()):
                            found.append(
                                Route(
                                    method,
                                    full.path,
                                    handler,
                                    path,
                                    decl.line,
                                    reachable,
                                    full.unresolved,
                                    full.root_path,
                                    decl.conditional,
                                )
                            )
                if len(found) >= MAX_ROUTES:
                    return found
        return found

    def read(  # noqa: PLR0911 - one return per kind of route
        self, path: str, decl: RouteDecl, kind: Kind | None, built: tuple[str, str] | None
    ) -> tuple[list[_Url], dict[str, str]] | None:
        """A route declaration's urls and its handler for each method (None: not a route of
        Flask's)."""
        if kind is None or kind == "view":
            return None
        verb = decl.verb
        if verb in ("route", *SHORTCUTS) and decl.view is not None and not decl.view_class:
            if kind not in ("app", "blueprint"):
                return None
            methods = (verb.upper(),) if verb in SHORTCUTS else decl.methods or ("GET",)
            return [self.url(path, decl.args[0])], dict.fromkeys(methods, decl.view)
        if verb in ("route", "resource") and decl.view is not None and decl.view_class:
            urls = [self.url(path, a) for a in decl.args]
            return urls, self.by_method(self.verbs(path, decl.view), decl.methods)
        if verb == "add_url_rule" and decl.view_expr is not None:
            if kind not in ("app", "blueprint"):
                return None
            views = self.view_verbs(path, decl.scope, decl.view_expr) or {}
            if "" in views:
                return [self.url(path, decl.args[0])], dict.fromkeys(
                    decl.methods or ("GET",), views[""]
                )
            return [self.url(path, decl.args[0])], self.by_method(views, decl.methods)
        if verb == "add_resource" and kind in ("api", "namespace"):
            resource, urls = decl.args[0].text, [self.url(path, a) for a in decl.args[1:]]
            views = self.view_verbs(path, decl.scope, resource) or {}
            return urls, self.by_method({k: v for k, v in views.items() if k}, None)
        if built is None or verb in ROUTING_VERBS:
            return None
        return self.forwarded(path, decl, built)

    def forwarded(
        self, path: str, decl: RouteDecl, built: tuple[str, str]
    ) -> tuple[list[_Url], dict[str, str]] | None:
        """A call of a method that hands a resource and its urls on to ``add_resource``."""
        for class_path, cls in self.mro(*built):
            forward = cls.forwards.get(decl.verb)
            if forward is None:
                continue
            if forward.resource_at >= len(decl.args) or forward.urls_at >= len(decl.args):
                return None
            resource = decl.args[forward.resource_at].text
            given = decl.args[forward.urls_at :] if forward.star else (decl.args[forward.urls_at],)
            urls = [self.url(path, a) for a in given]
            if forward.helper is not None:
                urls = [self.apply(class_path, forward.helper, u) for u in urls]
            self.report.forwarded += 1
            views = self.view_verbs(path, decl.scope, resource) or {}
            return urls, self.by_method({k: v for k, v in views.items() if k}, None)
        return None

    @staticmethod
    def by_method(verbs: Mapping[str, str], methods: Sequence[str] | None) -> dict[str, str]:
        found = {verb.upper(): key for verb, key in verbs.items() if verb}
        if methods:
            found = {m: k for m, k in found.items() if m in methods}
        return found


def endpoint_facts(
    project: Project, routes: Sequence[Route], report: FlaskReport, taken: frozenset[str]
) -> FlaskRoutes:
    lines = {d.symbol_key: (p, d) for p, ds in project.definitions.items() for d in ds}
    chosen: dict[str, Route] = {}
    # The surest declaration of a method and path wins it (then the first in the repository).
    for route in sorted(
        routes,
        key=lambda r: (not r.reachable, bool(r.unresolved), r.evidence_path, r.evidence_line),
    ):
        norm = rule_path(route.path)
        if norm == "/{*}":
            report.catch_all += 1
            continue
        key = f"api_endpoint {route.method} {norm}"
        if key in taken or key in chosen:
            report.duplicates += 1
            continue
        chosen[key] = route
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    for key, route in sorted(chosen.items()):
        where = lines.get(route.handler)
        path = where[0] if where else route.evidence_path
        sure = route.reachable and not route.unresolved
        attrs: dict[str, Any] = {
            "method": route.method,
            "path_raw": route.path,
            "path_norm": rule_path(route.path),
            "framework": "flask",
            "source": "static",
            "handler": route.handler,
            "reachable": route.reachable,
        }
        if route.root_path:
            attrs["root_path"] = rule_path(route.root_path)
        if route.unresolved:
            attrs["unresolved_prefix"] = list(route.unresolved)
        if route.conditional:
            attrs["conditional"] = True
        if not route.reachable:
            report.unreachable += 1
        nodes.append(
            GraphNode(
                key=key,
                kind=NodeKind.API_ENDPOINT,
                name=f"{route.method} {route.path}",
                path=path,
                start_line=where[1].start_line if where else route.evidence_line,
                end_line=where[1].end_line if where else route.evidence_line,
                lang="python",
                attrs=attrs,
                owner=path,
            )
        )
        edges.append(
            GraphEdge(
                key,
                route.handler,
                EdgeType.HANDLED_BY,
                Provenance.IMPORT_RESOLVED,
                confidence=confidence_of(Provenance.IMPORT_RESOLVED) if sure else STATIC_CONFIDENCE,
                evidence_path=route.evidence_path,
                evidence_line=route.evidence_line,
                attrs={"source": "static"},
                owner=path,
            )
        )
    report.endpoints = len(nodes)
    return FlaskRoutes(nodes, edges, report)


def flask_routes(
    project: Project,
    files: Mapping[str, FileFlask],
    facts: Mapping[str, PyFacts],
    *,
    taken: frozenset[str] = frozenset(),
) -> FlaskRoutes:
    """The Flask apps' endpoints and their handlers (see the module); ``files``: each Python
    file's facts, by path; ``facts``: their imports (3.2); ``taken``: endpoint keys another
    framework has (kept as they are)."""
    report = FlaskReport()
    routes = _Project(project, files, facts, report).routes()
    report.unresolved = report.unresolved[:20]
    return endpoint_facts(project, routes, report, taken)
