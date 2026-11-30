"""Next.js routes to endpoints (3.27): a made-up bookshop of our own, its App Router handlers
(functions, wrapped and inline consts, renamed and re-exported exports, a route group, a slot, a
private folder, dynamic and catch-all folders, ``src/app``), its Pages Router API routes (every
method, or those ``req.method`` is compared with), a second app with a literal ``basePath``, and
client calls through ``resolve_links`` to their handlers."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from sensei_core.models import EdgeType, Provenance
from sensei_engine.graph.project import Definition, Project, is_config
from sensei_engine.link import http_calls
from sensei_engine.link.nextjs import ANY_METHODS, app_roots, candidate, route_file, to_url
from sensei_engine.link.stage import (
    FileLinks,
    LinkBuild,
    LinkRequest,
    env_files,
    extract_request,
    links_language,
    resolve_links,
)
from sensei_engine.parse.parser import parse_file
from sensei_engine.symbols.extract import extract_symbols

LANGUAGES = {".js": "javascript", ".ts": "typescript", ".tsx": "tsx", ".mjs": "javascript"}
APP = "web/src/app"

SHOP = {
    "web/package.json": '{"name": "web", "dependencies": {"next": "15.0.0"}}',
    "web/tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./src/*"]}}}',
    f"{APP}/api/books/route.ts": """\
import { withAuth } from '@/lib/auth';

async function createBook(request: Request) {
  return Response.json({}, { status: 201 });
}

export async function GET(request: Request) {
  return Response.json([]);
}

export const POST = withAuth(createBook);
""",
    f"{APP}/api/books/[bookId]/route.ts": """\
const removeBook = async (request: Request) => new Response(null, { status: 204 });

export const PATCH = async (request: Request) => Response.json({});

export { removeBook as DELETE };
""",
    f"{APP}/(store)/api/authors/[...slug]/route.ts": """\
export const GET = withCache(async (request: Request) => Response.json({}));

function withCache(handler: (r: Request) => Promise<Response>) {
  return handler;
}
""",
    f"{APP}/@sidebar/api/shelves/[[...path]]/route.js": """\
export function GET() {
  return Response.json([]);
}
""",
    f"{APP}/api/reviews/route.ts": """\
export { GET, POST } from '@/server/reviews';
""",
    f"{APP}/api/_internal/route.ts": """\
export function GET() {
  return Response.json({});
}
""",
    f"{APP}/api/books/route.test.ts": """\
import { GET } from './route';

export function POST() {}
""",
    "web/src/lib/auth.ts": """\
export function withAuth(handler: (r: Request) => Promise<Response>) {
  return handler;
}
""",
    "web/src/lib/app/route.ts": """\
export function GET() {
  return 1;
}
""",
    "web/src/server/reviews.ts": """\
export async function GET() {
  return Response.json([]);
}

export async function POST() {
  return Response.json({});
}
""",
    "web/src/pages/api/authors/index.ts": """\
export default function authors(req, res) {
  if (req.method !== 'POST') {
    return res.status(405).end();
  }
  res.status(201).json({});
}
""",
    "web/src/pages/api/ping.ts": """\
import { withCors } from '../../lib/cors';

function ping(req, res) {
  res.json({ ok: true });
}

export default withCors(ping);
""",
    "web/src/lib/cors.ts": """\
export function withCors(handler) {
  return handler;
}
""",
    "web/src/components/BookList.tsx": """\
export function BookList({ id }: { id: string }) {
  const load = () => fetch('/api/books');
  const remove = () => fetch(`/api/books/${id}`, { method: 'DELETE' });
  const author = () => fetch(`/api/authors/${id}/books`);
  return <button onClick={() => { load(); remove(); author(); }}>go</button>;
}
""",
    "admin/next.config.js": """\
module.exports = {
  basePath: '/backoffice',
};
""",
    "admin/app/api/health/route.ts": """\
export function GET() {
  return Response.json({ ok: true });
}
""",
}


def _files(root: Path, files: Mapping[str, str]) -> None:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _language(path: str) -> str | None:
    return LANGUAGES.get(Path(path).suffix)


def _build(root: Path, files: Mapping[str, str]) -> tuple[LinkBuild, dict[str, FileLinks]]:
    """The links stage over ``files`` written under ``root``, as the pipeline runs it."""
    _files(root, files)
    paths = sorted(files)
    definitions: dict[str, tuple[Definition, ...]] = {}
    for path in paths:
        language = _language(path)
        if language is None:
            continue
        parsed = parse_file(path, files[path].encode(), language=language)
        definitions[path] = tuple(
            Definition(
                s.symbol_key, s.name, s.qualified_name, s.kind.value, s.start_line, s.end_line
            )
            for s in extract_symbols(parsed, language)
        )
    project = Project(
        frozenset(paths), {p: t for p, t in files.items() if is_config(p)}, definitions
    )
    envs = http_calls.env_values(project, {p: files[p] for p in env_files(paths)})
    linked = {
        path: extract_request(
            LinkRequest(str(root), path, language, http_calls.env_for(path, envs))
        )
        for path in paths
        if (language := _language(path)) is not None and links_language(language)
    }
    return resolve_links(project, linked), linked


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> LinkBuild:
    return _build(tmp_path_factory.mktemp("shop"), SHOP)[0]


def _endpoints(build: LinkBuild) -> dict[str, str]:
    """Endpoint key: its handler's key."""
    handled = {e.src: e.dst for e in build.edges if e.type is EdgeType.HANDLED_BY}
    return {n.key: handled.get(n.key, "") for n in build.nodes if n.kind.value == "api_endpoint"}


def _key(path: str, name: str, *, function: bool = True) -> str:
    return f"ts {path}/{name}{'().' if function else '.'}"


def test_app_router_exports_are_endpoints(shop: LinkBuild) -> None:
    endpoints = _endpoints(shop)
    books = f"{APP}/api/books/route.ts"
    one = f"{APP}/api/books/[bookId]/route.ts"
    assert endpoints["api_endpoint GET /api/books"] == _key(books, "GET")
    # A wrapped handler is the function it wraps; an inline arrow const its own definition.
    assert endpoints["api_endpoint POST /api/books"] == _key(books, "createBook")
    assert endpoints["api_endpoint PATCH /api/books/{}"] == _key(one, "PATCH")
    assert endpoints["api_endpoint DELETE /api/books/{}"] == _key(one, "removeBook")


def test_groups_slots_and_catch_alls(shop: LinkBuild) -> None:
    endpoints = _endpoints(shop)
    authors = f"{APP}/(store)/api/authors/[...slug]/route.ts"
    assert endpoints["api_endpoint GET /api/authors/{*}"] == _key(authors, "GET", function=False)
    assert "api_endpoint GET /api/shelves/{*}" in endpoints  # the slot's folder isn't the URL's


def test_reexported_handlers_are_followed(shop: LinkBuild) -> None:
    endpoints = _endpoints(shop)
    assert endpoints["api_endpoint GET /api/reviews"] == _key("web/src/server/reviews.ts", "GET")
    assert endpoints["api_endpoint POST /api/reviews"] == _key("web/src/server/reviews.ts", "POST")


def test_what_is_not_a_route(shop: LinkBuild) -> None:
    paths = {n.path for n in shop.nodes if n.kind.value == "api_endpoint"}
    assert f"{APP}/api/_internal/route.ts" not in paths  # a private folder
    assert f"{APP}/api/books/route.test.ts" not in paths
    assert "web/src/lib/app/route.ts" not in paths  # not the app's app/ folder


def test_pages_router_methods(shop: LinkBuild) -> None:
    endpoints = _endpoints(shop)
    authors = "web/src/pages/api/authors/index.ts"
    assert endpoints["api_endpoint POST /api/authors"] == _key(authors, "authors")
    assert "api_endpoint GET /api/authors" not in endpoints  # it answers only POST
    ping = _key("web/src/pages/api/ping.ts", "ping")
    for method in ANY_METHODS:
        assert endpoints[f"api_endpoint {method} /api/ping"] == ping
    node = next(n for n in shop.nodes if n.key == "api_endpoint GET /api/ping")
    assert node.attrs["any_method"] is True
    assert node.attrs["router"] == "pages"


def test_base_path_of_another_app(shop: LinkBuild) -> None:
    endpoints = _endpoints(shop)
    assert endpoints["api_endpoint GET /backoffice/api/health"] == _key(
        "admin/app/api/health/route.ts", "GET"
    )
    node = next(n for n in shop.nodes if n.key == "api_endpoint GET /backoffice/api/health")
    assert node.attrs["base_path"] == "/backoffice"
    assert node.attrs["framework"] == "nextjs"


def test_handled_by_is_contract(shop: LinkBuild) -> None:
    edges = [e for e in shop.edges if e.type is EdgeType.HANDLED_BY]
    assert edges
    assert all(e.provenance is Provenance.CONTRACT and e.confidence == 1.0 for e in edges)


def test_client_calls_reach_their_handlers(shop: LinkBuild) -> None:
    targets = {(e.src.split(" ")[1], e.dst) for e in shop.edges if e.type is EdgeType.TARGETS}
    assert ("GET", "api_endpoint GET /api/books") in targets
    assert ("DELETE", "api_endpoint DELETE /api/books/{}") in targets
    assert ("GET", "api_endpoint GET /api/authors/{*}") in targets


def test_route_files_by_convention() -> None:
    roots = {"": ""}
    assert route_file("app/api/x/route.js", roots).path == "/api/x"  # type: ignore[union-attr]
    assert route_file("app/route.ts", roots).path == "/"  # type: ignore[union-attr]
    assert route_file("app/(.)photo/route.ts", roots) is None  # an intercepting route
    assert route_file("pages/api/[id].ts", roots).path == "/api/[id]"  # type: ignore[union-attr]
    assert route_file("pages/about.tsx", roots) is None
    assert not candidate("src/pages/api/__tests__/x.ts")
    assert to_url("/api/[a]/b/[[...rest]]") == "/api/{}/b/{*}"


def test_app_roots_read_the_base_path() -> None:
    project = Project(
        frozenset({"a/next.config.mjs", "b/next.config.js", "c/package.json"}),
        {
            "a/next.config.mjs": "export default { basePath: '/docs/' }",
            "b/next.config.js": "module.exports = { basePath: process.env.BASE }",
            "c/package.json": '{"devDependencies": {"next": "14"}}',
        },
    )
    assert app_roots(project) == {"a": "/docs", "b": "", "c": ""}
