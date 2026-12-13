# CodeRepoAnalyzer

Understand a big repository quickly, and know what a change will hit before you make it.

`cra` builds a graph of a Python or Java codebase and answers four questions from it:

| Question | Command |
|---|---|
| What are the inputs, outputs, data models and structure of this repo? | `cra map` |
| What does this function, class or file take, return, call and touch? | `cra explain <symbol>` |
| If I change or remove this, what else is affected and which tests do I run? | `cra impact <symbol>` |
| How far can I trust that answer on this repo? | `cra backtest` |

Everything is static analysis: nothing in the repository is executed.

## Install

```bash
pip install git+https://github.com/mahi80/CodeRepoAnalyzer.git
# no git on the machine? the zip works too:
pip install https://github.com/mahi80/CodeRepoAnalyzer/archive/refs/heads/main.zip
```

Python 3.9 or newer. This installs the `cra` command (also available as `python -m coderepoanalyzer`).

Python repositories are parsed with the standard library, so they need no dependency at all.
`tree-sitter` is only used for Java. If it cannot be installed, add `--no-deps` to the command above:
Python analysis works fully and Java files are skipped with a warning.

## Two minutes on a repo you have never seen

```bash
cd some-repo
cra map                          # entry points, external systems, data models, hubs, hotspots
cra explain OrderService.place_order
cra impact OrderService.place_order
cra impact --diff                # blast radius of your uncommitted changes
```

There is no setup step. The index is built on first use, stored in `.cra/` (git-ignored by itself)
and refreshed automatically whenever a file changes.

Add `-f md` to any command for markdown you can paste into a document or an AI assistant, or
`-f json` for scripts. `-C <path>` points at a repo without changing directory.

## What it looks like

Output below is from the small order service in `tests/fixtures/py_shop`.

### `cra map`

```text
INPUTS: ENTRY POINTS
  HTTP routes (3)
    METHOD  PATH                HANDLER       WHERE
    ------  ------------------  ------------  --------------
    POST    /orders             create_order  shop/api.py:15
    DELETE  /orders/{order_id}  cancel        shop/api.py:25
    GET     /orders/{order_id}  read_order    shop/api.py:20
  main() (1)
    ENTRY  WHERE
    -----  -------------
    main   shop/cli.py:8

OUTPUTS: EXTERNAL SYSTEMS THE CODE TALKS TO
  KIND      LIBRARY   USED BY  FILES  E.G.
  --------  --------  -------  -----  --------------
  database  sqlite3   2        1      shop/db.py
  HTTP out  requests  1        1      shop/notify.py

DATA MODELS (3)
  MODEL      KIND       FIELDS                          USED BY  WHERE
  ---------  ---------  ------------------------------  -------  -----------------
  Order      dataclass  id, customer_id, lines, status  13       shop/models.py:13
  OrderLine  dataclass  sku, qty, unit_price            3        shop/models.py:6
  OrderIn    pydantic   customer_id, skus               1        shop/models.py:21
```

It continues with the directory structure, the most depended-on symbols, the most-changed files
from git, and how much of the code a test reaches.

### `cra explain OrderService.place_order`

```text
OrderService.place_order  [method]  shop/services.py:11
  def place_order(self, customer_id: int, skus: list[str]) -> Order
  "Create, price, store and confirm an order."

OUTPUT
  returns: Order
  db via OrderService.place_order -> OrderRepository.save -> Database.execute  [sqlite3]
  http via OrderService.place_order -> send_receipt  [requests]
```

followed by what it calls, what it reads and writes, who calls it, which entry points reach it and
which tests reach it.

### `cra impact apply_tax`

```text
BLAST RADIUS (CHANGE)  apply_tax
  seeds: 1 symbol(s) in 1 file(s); 1 of them reached by a test

SUMMARY
  must-test 2 | review 5 | likely-safe 0  ->  7 symbols in 5 files (max 4 hops)
  entry points affected: 3 | tests to run: 3 | untested hits to cover first: 2

MUST TEST (2)
  SCORE  SYMBOL          KIND      HOPS  CONFIDENCE  FLAGS     VIA                                         WHERE
  -----  --------------  --------  ----  ----------  --------  ------------------------------------------  ------------------
  1.00   order_total     function  1     resolved    -         order_total -> apply_tax                    shop/pricing.py:10
  0.75   monthly_report  function  2     resolved    untested  monthly_report -> order_total -> apply_tax  shop/reports.py:5

TESTS TO RUN (3)
  TEST               HOPS  CONFIDENCE  WHERE
  -----------------  ----  ----------  ------------------------
  test_order_total   2     resolved    tests/test_pricing.py:9
  test_create_order  4     inferred    tests/test_api.py:1
  test_place_order   3     inferred    tests/test_services.py:1
```

`test_create_order` never mentions `apply_tax`: it posts to `/orders`, which the graph links to
the `create_order` handler, which reaches `apply_tax` three calls later.

### `cra impact monthly_report --remove`

```text
REMOVAL: BREAKS IMMEDIATELY (2)
  DEPENDENT    KIND      WHERE
  -----------  --------  -------------
  shop/cli.py  file      shop/cli.py:1
  main         function  shop/cli.py:8

REMOVAL: BECOMES DEAD CODE, SAFE TO DELETE WITH IT (2)
  SYMBOL                             KIND      WHERE
  ---------------------------------  --------  ------------------
  legacy_round                       function  shop/pricing.py:19
  OrderRepository.list_for_customer  method    shop/repo.py:19
```

## Commands

| Command | What it does |
|---|---|
| `cra map [path]` | Overview: entry points, external systems, data models, structure, hubs, git hotspots, test reach |
| `cra explain <symbol>` | One function, class, field or file in detail |
| `cra impact <symbol or file> ...` | Blast radius of changing the targets |
| `cra impact <target> --remove` | Blast radius of deleting them: breakages, dead code, tests to delete or update |
| `cra impact --diff [BASE[..TARGET]]` | Use a git diff as the change. No argument means uncommitted work against `HEAD` |
| `cra find <text>` | Search symbols by name |
| `cra backtest [path]` | Replay git history to measure how well the radius predicts real changes |
| `cra index [path] [--force]` | Build the index explicitly (other commands do it when needed) |

A symbol can be a bare name (`apply_tax`), a member (`OrderService.place_order`), a qualified name
(`shop.services.OrderService.place_order`), a Java signature (`Owner.getPet(String)`) or a file
path. If a name is ambiguous, `cra` lists the candidates.

Useful options for `impact`: `--depth N` (default 6 hops), `--min-confidence X` (default 0.2),
`--all` to list the likely-safe tier, `--limit N` for longer tables.

## Using it for a change, test-first

1. `cra map`, then `cra explain` on the nearest entry point: find the seam where the feature belongs.
2. `cra impact <the symbols you plan to touch>` before writing code.
3. Everything listed under "Untested and affected" gets a characterization test first, so its
   current behaviour is pinned down.
4. Red, green, refactor. Run the "Tests to run" list in the loop and the full suite at the end.
5. `cra impact --diff` on the finished change. Anything that appears there and was not in step 2
   deserves a second look.

## How it works

```text
source files ──> per-file extract ──> resolve across files ──> graph ──> map / explain / impact
                 (Python: ast,         imports, scopes,         SQLite     + git churn and
                  Java: tree-sitter)   declared types,          in .cra/     co-change
                                       inheritance
```

**Nodes**: files, classes, interfaces, records, enums, functions, methods, constructors, fields,
module variables, and one node per external package.

**Edges**: `contains`, `imports`, `calls`, `uses` (a field, variable or function used as a value),
`type` (a class mentioned as a type), `inherits`, `implements`, `overrides`.

**Tags** on nodes: entry points (FastAPI, Flask and Django routes, Spring and JAX-RS mappings,
CLI commands, `main`, scheduled jobs, message listeners, Lambda handlers), data models (dataclasses,
pydantic, SQLModel, Django and SQLAlchemy models, JPA entities, records, DTOs), and tests
(pytest, unittest-style names, JUnit).

### Every link has a confidence

| Level | Value | Meaning |
|---|---|---|
| resolved | 1.0 | Found through imports, scopes and declared types |
| resolved | 0.9 | A type had to be inferred: `x = Foo()`, Java `var`, `Optional<Owner>.get()`, generated accessors |
| inferred | 0.5 to 0.7 | Receiver type unknown but the method name is unique in the repo, or a test URL matched one route |
| ambiguous | 0.25 to 0.4 | One of a few same-named candidates |

What makes the resolved share high in practice:

- Python: absolute and relative imports, re-exports, `self.x` set in `__init__`, parameter and
  return annotations, loop variables over annotated containers, `super()`, properties, type aliases
  such as `SessionDep = Annotated[Session, Depends(get_db)]` (which also carries FastAPI dependency
  injection into the graph).
- Java: declared types of locals, parameters and fields, chained calls through return types,
  overloads by arity, static imports, nested types, interface dispatch through `overrides` edges,
  Spring Data methods inherited from generic repository interfaces.
- Tests: pytest fixtures are linked by parameter name, and HTTP calls in tests
  (`client.get("/orders/1")`, MockMvc `get("/owners/{id}", 1)`) are matched to route handlers.

### Blast radius

From the changed symbols, walk the graph backwards:

| Link followed | Meaning |
|---|---|
| `calls`, `uses`, `type` | the caller, reader or type-user is affected next |
| `overrides`, forwards | a changed implementation is reached by callers of the interface method |
| `inherits`, `implements`, overriders, importers | followed from the changed symbols themselves |
| model field | a changed field of a data model reaches the model's users at 0.6, because validation, binding and serialization read models reflectively |

Each hit keeps its distance and the confidence of its best path, then gets a score:

```text
score = path confidence / hops    x1.5  if no test reaches it statically
                                  x1.25 if its file is a git hotspot
                                  x1.25 if many symbols depend on it
must-test >= 0.60 > review >= 0.25 > likely-safe
```

Alongside the ranked list you get the entry points affected, the tests to run, the affected code
no test reaches, and "hidden coupling": files that git history shows changing together with the
target although no code path links them.

In `--diff` mode the graph is built for the base revision, so the answer is "what existing code
depends on what I changed". Code that was only added inside a class or module starts at
confidence 0.5, since existing users are rarely affected by an addition.

## Backtest: how well does it predict real changes?

`cra backtest` replays history. For each past commit that changed several source files it rebuilds
the graph as it was at the parent commit, takes the largest non-test file change as the root, and
checks how many of the other changed files were inside the root's blast radius. Git co-change
signals use only history before each commit.

Results on two public repositories (cloned in early December 2026, radius depth 4):

| | spring-petclinic (Java, 50 files) | full-stack-fastapi-template (Python, 43 files) |
|---|---|---|
| Usable commits | 30 | 15 |
| Other changed files predicted by the code graph | 24% | 57% |
| With git co-change added | 55% | 57% |
| Baseline: same directory as the root | 25% | 20% |
| Baseline: random files | 6% | 20% |
| Upper bound: best root picked with hindsight | 33% | 69% |
| Changed test files that were on the tests-to-run list | 46% of 44 | 100% of 9 |
| Share of all test files on that list | 18% | 37% |

How to read this:

- The code graph is several times better than chance on both, and on the Python app clearly
  better than "same folder".
- PetClinic's recent history is mostly framework upgrades and cleanups that edit unrelated files
  for the same external reason. No code path connects those, so the graph alone finds little and
  git co-change does most of the work. On feature and bug-fix commits it does well (for example
  "Extracted findPetTypes": 5 of 5).
- Neither signal is enough alone. Treat the radius as a ranked reading list, not a guarantee.

Run it on your own repository before relying on the tool there: `cra backtest --commits 30`.

## Speed

Measured on 2 CPU cores, cold cache.

| Repository | Files | Index time | Peak memory |
|---|---|---|---|
| spring-petclinic | 50 Java | 0.2 s | 27 MB |
| apache/commons-lang | 666 Java | 3 s | 200 MB |
| google/guava | 3,207 Java | 15 s | 890 MB |
| django/django | 2,943 Python | 10 s | 540 MB |
| saleor/saleor | 4,397 Python | 11 s | 600 MB |

Later commands reuse the index: about 2 s on Django or Guava, mostly spent checking file hashes.

## Limits

- Static analysis does not see reflection, dependency-injection wiring by name or XML,
  `getattr` tricks, monkeypatching, Django signals connected at runtime, or code generated at
  build time. Confidence labels show where the graph is guessing.
- Only Python and Java are parsed. Templates, SQL, configuration, front-end code and other
  services are invisible, so a change can break things outside the radius. Git co-change covers
  part of that gap when history exists.
- "Reached by a test" is a static estimate, not coverage.
- Python files are parsed by the Python running the tool. Syntax newer than that interpreter is
  rewritten where possible, otherwise the offending statements are skipped and `cra map` says so.
- Java: lambda parameters and most generic return types are not inferred, Lombok is handled only
  for plain getters and setters, and annotation processors are not modelled.

## Roadmap

1. Resource extractor: Redis keys, Mongo and Cosmos collections, queues and buckets as graph nodes,
   found in SDK calls, configuration and infrastructure code, so the radius crosses shared data.
2. Several repositories in one graph, matched on resource names.
3. Local twin generator: docker-compose with real engines and cloud emulators, built from the
   resource nodes, to confirm a predicted radius by running the tests.
4. MCP server, so a coding agent can ask for the blast radius before it edits.
5. More languages. An extractor plus a resolver is all a language needs; the graph, impact,
   backtest and output layers are shared.

## Development

```bash
git clone https://github.com/mahi80/CodeRepoAnalyzer && cd CodeRepoAnalyzer
pip install -e ".[dev]"
pytest
```

| Path | Role |
|---|---|
| `src/coderepoanalyzer/extract/` | One extractor per language: source file to a JSON-able description |
| `resolve_py.py`, `resolve_java.py` | Cross-file resolution into nodes and edges |
| `tags.py`, `catalog.py` | Tests, HTTP test-to-route links, external I/O categories |
| `impact.py`, `backtest.py` | Blast radius and its evaluation |
| `overview.py`, `render.py`, `cli.py` | Map and explain views, text and markdown output, commands |
| `store.py`, `sources.py`, `gitsig.py` | SQLite index and parse cache, file and git access |
| `tests/fixtures/` | Two small projects (Python, Java) the tests assert against |

`catalog.py` is a plain table that maps libraries to I/O kinds (database, cache, HTTP, queue,
cloud). Extend it for the stack you are looking at.

## Publishing to PyPI

The package name `coderepoanalyzer` was free on PyPI when this was written. The repository ships
a workflow (`.github/workflows/publish.yml`) that uses PyPI trusted publishing, so no token is
stored anywhere:

1. Sign in at pypi.org and open the publishing settings of your account. Add a pending publisher:
   project `coderepoanalyzer`, owner `mahi80`, repository `CodeRepoAnalyzer`, workflow
   `publish.yml`, environment `pypi`.
2. On GitHub, publish a release (tag `v0.1.0`). The workflow runs the tests, builds and uploads.
3. `pip install coderepoanalyzer` works from then on.

By hand instead: `python -m build && twine upload dist/*` with a PyPI API token.
