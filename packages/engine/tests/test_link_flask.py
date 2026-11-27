"""Flask routes to endpoints (3.28): apps, blueprints and their prefixes across modules,
Flask-RESTful resources (inherited verbs, an ``Api`` subclass's registering method, a URL helper
that may add a prefix), class-based views, an app factory's local app; and objects that aren't
Flask's left alone."""

from __future__ import annotations

import textwrap
from collections.abc import Mapping

import pytest

from sensei_core.models import EdgeType, NodeKind
from sensei_engine.graph.project import Definition, Project, is_config
from sensei_engine.graph.python.imports import PyFacts, extract
from sensei_engine.link.fastapi import STATIC_CONFIDENCE
from sensei_engine.link.flask import FileFlask, FlaskRoutes, flask_routes, rule_path, scan
from sensei_engine.link.http_calls import HttpCall
from sensei_engine.link.stage import endpoints_of
from sensei_engine.link.urls import link_calls
from sensei_engine.parse.parser import parse_file
from sensei_engine.symbols.extract import extract_symbols

REPO = {
    "pyproject.toml": '[project]\nname = "library"\n',
    "library/__init__.py": """
        from flask import Flask

        from library.api import api
        from library.views import pages, reading


        def create_app():
            app = Flask(__name__)
            app.register_blueprint(pages)
            app.register_blueprint(reading, url_prefix="/reading")
            api.init_app(app)
            return app
    """,
    "library/paths.py": """
        API = "/api"


        def scoped(rule):
            if MULTI_TENANT:
                return "/<tenant>{}".format(rule)
            return rule


        def versioned(rule):
            return f"/v2{rule}"
    """,
    "library/resources.py": """
        from flask_restful import Resource


        class BaseResource(Resource):
            def options(self):
                pass


        class BookList(BaseResource):
            def get(self):
                pass

            def post(self):
                pass


        class Book(BaseResource):
            def get(self, book_id):
                pass

            def delete(self, book_id):
                pass


        class ArchivedBookList(BookList):
            def post(self):
                pass


        class Export(BaseResource):
            def get(self, book_id, fmt):
                pass
    """,
    "library/api.py": """
        from flask_restful import Api

        from library.paths import API, scoped, versioned
        from library.resources import ArchivedBookList, Book, BookList, Export


        class LibraryApi(Api):
            def add_scoped(self, resource, *urls, **kwargs):
                urls = [scoped(url) for url in urls]
                return self.add_resource(resource, *urls, **kwargs)


        api = LibraryApi()

        api.add_scoped(BookList, f"{API}/books", endpoint="books")
        api.add_scoped(Book, API + "/books/<int:book_id>", "/api/b/<book_id>")
        api.add_resource(ArchivedBookList, versioned("/books/archive"))
        api.add_scoped(Export, "/api/books/<book_id>/export.<fmt>")
    """,
    "library/views.py": """
        from flask import Blueprint
        from flask.views import MethodView

        from library.paths import scoped

        pages = Blueprint("pages", __name__)
        reading = Blueprint("reading", __name__, url_prefix="/ignored")
        shelves = Blueprint("shelves", __name__, url_prefix="/shelves")
        reading.register_blueprint(shelves)
        drafts = Blueprint("drafts", __name__, url_prefix="/drafts")


        @pages.route(scoped("/authors/<int:author_id>"), methods=["GET", "POST"])
        def author(author_id):
            pass


        @pages.route("/<path:anything>")
        def spa(anything):
            pass


        @reading.post("/progress")
        def save_progress():
            pass


        @shelves.route("/<shelf_id>")
        def shelf(shelf_id):
            pass


        @drafts.route("/<draft_id>", methods=["PUT"])
        def draft(draft_id):
            pass


        def list_loans():
            pass


        class LoanView(MethodView):
            def get(self, loan_id):
                pass

            def patch(self, loan_id):
                pass


        pages.add_url_rule("/loans", view_func=list_loans)
        pages.add_url_rule("/loans/<loan_id>", view_func=LoanView.as_view("loan"))
    """,
    "library/other.py": """
        from library.local import Registry

        registry = Registry()


        @registry.route("/not-flask")
        def not_flask():
            pass


        class Store:
            def add_resource(self, *args):
                pass


        store = Store()
        store.add_resource(not_flask, "/not-flask-either")
    """,
    "library/local.py": """
        class Registry:
            def route(self, rule):
                return lambda f: f
    """,
}


def _project(files: Mapping[str, str]) -> tuple[Project, dict[str, PyFacts], dict[str, FileFlask]]:
    definitions: dict[str, list[Definition]] = {}
    facts: dict[str, PyFacts] = {}
    found: dict[str, FileFlask] = {}
    for path, content in files.items():
        if not path.endswith(".py"):
            continue
        parsed = parse_file(path, content.encode())
        definitions[path] = [
            Definition(
                s.symbol_key, s.name, s.qualified_name, s.kind.value, s.start_line, s.end_line
            )
            for s in extract_symbols(parsed, "python")
        ]
        facts[path] = extract(parsed)
        scanned = scan(parsed, definitions[path])
        if scanned is not None:
            found[path] = scanned
    configs = {path: content for path, content in files.items() if is_config(path)}
    return Project(frozenset(files), configs, definitions), facts, found


@pytest.fixture(scope="module")
def routes() -> FlaskRoutes:
    project, facts, files = _project(
        {path: textwrap.dedent(text).lstrip() for path, text in REPO.items()}
    )
    return flask_routes(project, files, facts)


def test_rule_paths() -> None:
    assert rule_path("/books/<int:book_id>/") == "/books/{}"
    assert rule_path("/files/<path:rest>") == "/files/{*}"
    assert rule_path("/q/<re('[a-z]+'):slug>") == "/q/{}"
    assert rule_path("/books/<book_id>/export.<fmt>") == "/books/{}/{}"


def test_routes_across_apps_blueprints_and_resources(routes: FlaskRoutes) -> None:
    handled = {e.src: e for e in routes.edges if e.type is EdgeType.HANDLED_BY}
    table = {
        node.key.removeprefix("api_endpoint "): (
            handled[node.key].dst.removeprefix("py library/"),
            node.attrs.get("root_path", ""),
            handled[node.key].confidence,
        )
        for node in routes.nodes
    }
    sure, unsure = 0.9, STATIC_CONFIDENCE
    assert table == {
        # Flask-RESTful through LibraryApi.add_scoped: scoped() may add /<tenant> (root_path)
        "GET /api/books": ("resources.py/BookList#get().", "/{}", sure),
        "POST /api/books": ("resources.py/BookList#post().", "/{}", sure),
        "OPTIONS /api/books": ("resources.py/BaseResource#options().", "/{}", sure),  # inherited
        "GET /api/books/{}": ("resources.py/Book#get().", "/{}", sure),
        "DELETE /api/books/{}": ("resources.py/Book#delete().", "/{}", sure),
        "OPTIONS /api/books/{}": ("resources.py/BaseResource#options().", "/{}", sure),
        "GET /api/b/{}": ("resources.py/Book#get().", "/{}", sure),  # a second url
        "DELETE /api/b/{}": ("resources.py/Book#delete().", "/{}", sure),
        "OPTIONS /api/b/{}": ("resources.py/BaseResource#options().", "/{}", sure),
        "GET /api/books/{}/{}": ("resources.py/Export#get().", "/{}", sure),
        "OPTIONS /api/books/{}/{}": ("resources.py/BaseResource#options().", "/{}", sure),
        # add_resource itself; versioned() always wraps; get from BookList, post its own
        "GET /v2/books/archive": ("resources.py/BookList#get().", "", sure),
        "POST /v2/books/archive": ("resources.py/ArchivedBookList#post().", "", sure),
        "OPTIONS /v2/books/archive": ("resources.py/BaseResource#options().", "", sure),
        # Blueprints: the app factory registers them
        "GET /authors/{}": ("views.py/author().", "/{}", sure),
        "POST /authors/{}": ("views.py/author().", "/{}", sure),
        "POST /reading/progress": ("views.py/save_progress().", "", sure),  # url_prefix= wins
        "GET /reading/shelves/{}": ("views.py/shelf().", "", sure),  # nested
        "GET /loans": ("views.py/list_loans().", "", sure),  # add_url_rule, a function
        "GET /loans/{}": ("views.py/LoanView#get().", "", sure),  # a MethodView
        "PATCH /loans/{}": ("views.py/LoanView#patch().", "", sure),
        "PUT /drafts/{}": ("views.py/draft().", "", unsure),  # nothing registers drafts
    }
    assert routes.report.catch_all == 1  # /<path:anything>: pages, not an API
    assert routes.report.forwarded == 3
    assert all(n.kind is NodeKind.API_ENDPOINT for n in routes.nodes)
    assert {n.attrs["framework"] for n in routes.nodes} == {"flask"}


def test_client_calls_match_with_and_without_a_helpers_prefix(routes: FlaskRoutes) -> None:
    calls = [
        HttpCall("c1", "POST", "api/books"),
        HttpCall("c2", "GET", "/acme/api/books/{}"),
        HttpCall("c3", "GET", "/api/books/{}/export.csv"),
        HttpCall("c4", "GET", "/not-flask"),
    ]
    linked = link_calls(calls, endpoints_of(routes))
    assert {(e.src, e.dst.removeprefix("api_endpoint ")) for e in linked.edges} == {
        ("c1", "POST /api/books"),
        ("c2", "GET /api/books/{}"),
        ("c3", "GET /api/books/{}/{}"),
    }


def test_taken_keys_stay_with_their_framework() -> None:
    project, facts, files = _project(
        {path: textwrap.dedent(text).lstrip() for path, text in REPO.items()}
    )
    found = flask_routes(project, files, facts, taken=frozenset({"api_endpoint GET /loans"}))
    assert "api_endpoint GET /loans" not in {n.key for n in found.nodes}
    assert found.report.duplicates == 1
