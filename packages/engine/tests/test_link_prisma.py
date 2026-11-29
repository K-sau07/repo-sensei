"""Prisma models and query sites (3.27): a made-up bookshop of our own, its schema (``@@map``,
``@map``, relations with and without ``@relation``, a view), and the clients its code reads and
writes through: an exported instance, a default-exported object holding one, a function returning
one, a class extending ``PrismaClient`` injected into a service, an annotated parameter,
interactive transactions (directly and through a helper of its own), a parameter a transaction's
client is passed to, and raw SQL (Prisma's tagged template and a helper that forwards its query);
and what is not a client (an object of the same shape, a React ref)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from sensei_core.models import EdgeType, NodeKind
from sensei_engine.graph.project import Definition, Project, is_config
from sensei_engine.link.prisma import scan_schema
from sensei_engine.link.stage import LinkBuild, LinkRequest, extract_request, resolve_links
from sensei_engine.parse.parser import parse_file
from sensei_engine.symbols.extract import extract_symbols

LANGUAGES = {".ts": "typescript", ".tsx": "tsx", ".prisma": "prisma"}

SCHEMA = """\
generator client {
  provider = "prisma-client"
  output   = "../src/generated/prisma"
}

model Author {
  id        String   @id @map("author_id") // the key
  name      String
  books     Book[]
  bio       Bio?

  @@map("authors")
}

model Book {
  id        String   @id @map("book_id")
  title     String
  authorId  String   @map("author_id")
  author    Author   @relation(fields: [authorId], references: [id])
  reviews   Review[]
  createdAt DateTime @default(now()) @map("created_at")

  @@map("books")
}

model Review {
  id     String @id
  bookId String @map("book_id")
  stars  Int
  book   Book   @relation(fields: [bookId], references: [id])
}

model Bio {
  id       String @id
  authorId String @unique
  author   Author @relation(fields: [authorId], references: [id])
}

view BookCount {
  authorId String @unique
  total    Int
}
"""

SHOP = {
    "tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./src/*"]}}}',
    "prisma/schema.prisma": SCHEMA,
    "src/lib/db.ts": """\
import { PrismaClient } from '@/generated/prisma/client';

const shared = globalThis as unknown as { prisma?: PrismaClient };

export const db = shared.prisma ?? new PrismaClient();
""",
    "src/lib/store.ts": """\
import { PrismaClient } from '@prisma/client';

function getClient() {
  const base = new PrismaClient();
  return base.$extends({});
}

const client = getClient();

function transaction(work: any) {
  return client.$transaction(work);
}

async function rawQuery(sql: string, params: unknown[]) {
  const query = sql.trim();
  return client.$queryRawUnsafe(query, ...params);
}

export default { client, transaction, rawQuery };
""",
    "src/queries/books.ts": """\
import { PrismaClient } from '@prisma/client';
import { db } from '@/lib/db';
import store from '@/lib/store';

export async function listBooks() {
  return db.book.findMany();
}

export async function addBook(title: string, authorId: string) {
  return store.client.book.create({ data: { title, authorId } });
}

export function countBooks(client: PrismaClient) {
  return client.book.count();
}

async function purgeReviews(tx: any, bookId: string) {
  await tx.review.deleteMany({ where: { bookId } });
}

export async function removeBook(bookId: string) {
  return db.$transaction(async (tx) => {
    await purgeReviews(tx, bookId);
    return tx.book.delete({ where: { id: bookId } });
  });
}

export async function renameAuthor(id: string, name: string) {
  const { transaction } = store;
  return transaction(async (tx) => tx.author.update({ where: { id }, data: { name } }));
}

export async function topAuthors() {
  const { rawQuery } = store;
  return rawQuery(
    `select a.name, count(*) from authors a join books b on b.author_id = a.author_id ${''}
     group by a.name`,
    [],
  );
}

export async function lowRated() {
  return db.$queryRaw`SELECT id FROM "Review" WHERE stars < 2`;
}

export async function magazines() {
  return db.magazine.findMany();
}
""",
    "src/services/db.service.ts": """\
import { PrismaClient } from '@prisma/client';

export class DbService extends PrismaClient {}
""",
    "src/services/books.service.ts": """\
import { DbService } from './db.service';

export class BookService {
  constructor(private readonly db: DbService) {}

  bios() {
    return this.db.bio.findFirst();
  }
}
""",
    "src/ui/Shelf.tsx": """\
import { useRef } from 'react';

const shelf = { book: { delete: (id: string) => id } };

export function Shelf() {
  const chart = useRef<any>(null);
  shelf.book.delete('x');
  chart.current.update();
  return <div />;
}
""",
}


def _build(root: Path, files: Mapping[str, str]) -> LinkBuild:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    paths = sorted(files)
    definitions: dict[str, tuple[Definition, ...]] = {}
    for path in paths:
        language = LANGUAGES.get(Path(path).suffix)
        if language in (None, "prisma"):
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
    linked = {
        path: extract_request(LinkRequest(str(root), path, language, prisma=True))
        for path in paths
        if (language := LANGUAGES.get(Path(path).suffix)) is not None
    }
    return resolve_links(project, linked)


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> LinkBuild:
    return _build(tmp_path_factory.mktemp("shop"), SHOP)


def _data(build: LinkBuild) -> set[tuple[str, str, str]]:
    """(function name, READS/WRITES, table) for every data edge from a definition."""
    return {
        (
            e.src.rsplit("/", 1)[-1].rsplit("#", 1)[-1].removesuffix("().").removesuffix("."),
            e.type.value,
            e.dst,
        )
        for e in build.edges
        if e.type in (EdgeType.READS, EdgeType.WRITES) and not e.src.startswith("sql_statement")
    }


def test_schema_tables_and_columns() -> None:
    schema = scan_schema("prisma/schema.prisma", SCHEMA.encode())
    by_name = {m.name: m for m in schema.models}
    assert by_name["Book"].table == "books"
    assert by_name["Review"].table == "Review"
    assert by_name["BookCount"].view
    assert by_name["BookCount"].accessor == "bookCount"
    columns = {f.name: f.column for f in by_name["Book"].fields}
    assert columns == {
        "id": "book_id",
        "title": "title",
        "authorId": "author_id",
        "createdAt": "created_at",
    }
    assert {f.name: f.foreign for f in by_name["Book"].fields}["authorId"] == ("Author", "id")


def test_schema_nodes(shop: LinkBuild) -> None:
    nodes = {n.key: n for n in shop.nodes}
    assert nodes["table books"].kind is NodeKind.TABLE
    assert "column authors.bio" not in nodes  # a relation without @relation is no column
    assert "column authors.author_id" in nodes
    author_id = nodes["column books.author_id"]
    assert author_id.attrs["references"] == "table authors"
    assert author_id.attrs["references_column"] == "author_id"
    maps = {(e.src, e.dst) for e in shop.edges if e.type is EdgeType.MAPS_TO}
    assert ("orm_model prisma prisma/schema.prisma#Book", "table books") in maps


def test_clients_followed_through_the_code(shop: LinkBuild) -> None:
    data = _data(shop)
    assert ("listBooks", "reads", "table books") in data  # an exported instance
    assert ("addBook", "writes", "table books") in data  # a default export's property
    assert ("countBooks", "reads", "table books") in data  # an annotated parameter
    assert ("bios", "reads", "table bio") in data  # a class extending PrismaClient


def test_transactions(shop: LinkBuild) -> None:
    data = _data(shop)
    assert ("removeBook", "writes", "table books") in data  # $transaction's callback
    assert ("purgeReviews", "writes", "table review") in data  # handed the transaction
    assert ("renameAuthor", "writes", "table authors") in data  # through a helper


def test_raw_sql(shop: LinkBuild) -> None:
    data = _data(shop)
    assert ("topAuthors", "reads", "table authors") in data  # through a forwarding helper
    assert ("topAuthors", "reads", "table books") in data
    assert ("lowRated", "reads", "table review") in data  # Prisma's tagged template


def test_what_is_not_a_client(shop: LinkBuild) -> None:
    sources = {name for name, _, _ in _data(shop)}
    assert "Shelf" not in sources
    assert "magazines" not in sources  # no model of that name
    report = shop.details["prisma"]
    assert report["unknown_model"] == 1
    assert report["not_client"] == 2


def test_no_schema_no_bindings(tmp_path: Path) -> None:
    (tmp_path / "a.ts").write_text("export const x = db.book.findMany();\n")
    found = extract_request(LinkRequest(str(tmp_path), "a.ts", "typescript"))
    assert found.prisma is None
