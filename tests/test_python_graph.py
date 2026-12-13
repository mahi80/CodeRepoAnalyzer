from conftest import edge, node


def test_symbols_and_structure(py_repo):
    g = py_repo.g
    for q in ("shop.pricing.apply_tax", "shop.services.OrderService.place_order", "shop.models.Order",
              "shop.models.Order.lines", "shop.pricing.TAX_RATE", "shop.api.router"):
        node(py_repo, q)
    assert g.nodes[node(py_repo, "shop.services.OrderService.place_order")].kind == "method"
    assert edge(py_repo, "shop/pricing.py", "shop.pricing.apply_tax", "contains")
    assert not g.meta["failed_count"]


def test_direct_and_imported_calls_are_resolved(py_repo):
    assert edge(py_repo, "shop.pricing.order_total", "shop.pricing.apply_tax", "calls").conf == 1.0
    assert edge(py_repo, "shop.reports.monthly_report", "shop.pricing.order_total", "calls").conf == 1.0
    # `from . import notify` then notify.send_receipt(...)
    assert edge(py_repo, "shop.services.OrderService.place_order", "shop.notify.send_receipt", "calls").conf == 1.0


def test_method_call_through_typed_attribute(py_repo):
    # self.repo = repo  (repo: OrderRepository)  ->  self.repo.save(order)
    e = edge(py_repo, "shop.services.OrderService.place_order", "shop.repo.OrderRepository.save", "calls")
    assert e is not None and e.conf == 1.0
    assert edge(py_repo, "shop.services.OrderService.place_order", "shop.services.OrderService.repo", "uses")


def test_annotated_parameter_and_chained_attribute(py_repo):
    # svc: OrderService  ->  svc.repo.find(...)
    assert edge(py_repo, "shop.api.read_order", "shop.repo.OrderRepository.find", "calls").conf == 1.0
    assert edge(py_repo, "shop.api.create_order", "shop.services.OrderService.place_order", "calls").conf == 1.0


def test_local_typed_by_return_annotation_and_loop_element(py_repo):
    # orders = repo.list_for_customer(...) -> list[Order];  for o in orders: order_total(o)
    assert edge(py_repo, "shop.reports.monthly_report", "shop.repo.OrderRepository.list_for_customer", "calls")
    # ln iterates order.lines: list[OrderLine]; ln.qty resolves to the field
    assert edge(py_repo, "shop.pricing.line_total", "shop.models.OrderLine.qty", "uses")


def test_inheritance_super_and_overrides(py_repo):
    assert edge(py_repo, "shop.services.AuditedOrderService", "shop.services.OrderService", "inherits")
    assert edge(py_repo, "shop.services.AuditedOrderService.place_order",
                "shop.services.OrderService.place_order", "overrides")
    assert edge(py_repo, "shop.services.AuditedOrderService.place_order",
                "shop.services.OrderService.place_order", "calls")          # super().place_order()


def test_constructor_call_links_class_and_init(py_repo):
    assert edge(py_repo, "shop.api.get_service", "shop.services.OrderService", "calls")
    assert edge(py_repo, "shop.api.get_service", "shop.services.OrderService.__init__", "calls")


def test_function_passed_as_value_is_a_use(py_repo):
    assert edge(py_repo, "shop.api.create_order", "shop.api.get_service", "uses")      # Depends(get_service)


def test_entry_points(py_repo):
    g = py_repo.g
    create = g.nodes[node(py_repo, "shop.api.create_order")]
    assert create.entry == "http" and create.meta["route"] == {"method": "POST", "path": "/orders"}
    read = g.nodes[node(py_repo, "shop.api.read_order")]
    assert read.meta["route"] == {"method": "GET", "path": "/orders/{order_id}"}
    assert g.nodes[node(py_repo, "shop.cli.main")].entry == "main"
    assert g.nodes[g.files["shop/cli.py"]].entry == "script"


def test_data_models(py_repo):
    g = py_repo.g
    assert g.nodes[node(py_repo, "shop.models.Order")].model == "dataclass"
    assert g.nodes[node(py_repo, "shop.models.OrderIn")].model == "pydantic"
    assert [f[0] for f in g.nodes[node(py_repo, "shop.models.Order")].meta["fields"]] == ["id", "customer_id", "lines", "status"]
    assert g.nodes[node(py_repo, "shop.repo.OrderRepository")].model is None


def test_external_io_is_classified(py_repo):
    g = py_repo.g
    assert g.nodes[g.by_qual["ext:sqlite3"]].meta["io"] == "db"
    assert g.nodes[g.by_qual["ext:requests"]].meta["io"] == "http"
    assert edge(py_repo, "shop.notify.send_receipt", "ext:requests", "calls")
    assert "ext:sys" not in g.by_qual                       # plain stdlib is not noise in the graph


def test_tests_fixtures_and_http_links(py_repo):
    g = py_repo.g
    t = g.nodes[node(py_repo, "tests.test_services.test_place_order")]
    assert t.is_test and t.in_test
    assert not g.nodes[node(py_repo, "tests.conftest.service")].is_test
    assert edge(py_repo, "tests.test_services.test_place_order", "tests.conftest.service", "uses")
    # receiver type unknown -> linked by unique method name, at reduced confidence
    e = edge(py_repo, "tests.test_services.test_place_order", "shop.services.OrderService.place_order", "calls")
    assert e is not None and e.conf == 0.5
    # client.get("/orders/1") -> the GET /orders/{order_id} handler, not the DELETE one
    assert edge(py_repo, "tests.test_api.test_read_order", "shop.api.read_order", "calls").detail.startswith("http GET")
    assert edge(py_repo, "tests.test_api.test_read_order", "shop.api.cancel", "calls") is None
    assert edge(py_repo, "tests.test_api.test_create_order", "shop.api.create_order", "calls")


def test_syntax_error_does_not_break_the_index(tmp_path):
    from coderepoanalyzer.build import open_repo
    (tmp_path / "ok.py").write_text("def f():\n    return 1\n")
    (tmp_path / "bad.py").write_text("def broken(:\n")
    repo = open_repo(str(tmp_path), jobs=1)
    assert "ok.f" in repo.g.by_qual
    assert repo.g.meta["failed_count"] == 1 and "bad.py" in repo.g.files


def test_index_is_reused_until_a_file_changes(tmp_path):
    from coderepoanalyzer.build import open_repo
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    assert open_repo(str(tmp_path), jobs=1).rebuilt
    assert not open_repo(str(tmp_path), jobs=1).rebuilt
    (tmp_path / "a.py").write_text("def f():\n    return 2\n\ndef g():\n    return f()\n")
    repo = open_repo(str(tmp_path), jobs=1)
    assert repo.rebuilt and "a.g" in repo.g.by_qual


def test_stdlib_name_is_not_shadowed_by_repo_module(tmp_path):
    from coderepoanalyzer.build import open_repo
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "logging.py").write_text("def setup():\n    pass\n")
    (tmp_path / "app" / "main.py").write_text("import logging\n\ndef run():\n    logging.getLogger('x')\n")
    repo = open_repo(str(tmp_path), jobs=1)
    g = repo.g
    main = g.files["app/main.py"]
    assert all(g.nodes[e.dst].file != "app/logging.py" for e in g.out[main] if e.kind == "imports")


def test_http_route_matching_rules():
    from coderepoanalyzer.tags import _match, _segs

    def fit(route, url):
        segs = _segs(url)
        if url.startswith("*") and segs and segs[0] == "*":
            segs = segs[1:]
        return _match(_segs(route), segs)

    assert fit("/users", "*/users/") is not None                     # f"{PREFIX}/users/"
    assert fit("/users/{user_id}", "*/users/") is None               # must not bind the prefix to "users"
    assert fit("/items/{id}", "*/users/") is None
    assert fit("/users/{user_id}", "*/users/*") > fit("/users", "*/users/*") if fit("/users", "*/users/*") else True
    assert fit("/users/me", "/api/v1/users/me") > fit("/users/{user_id}", "/api/v1/users/me")
    assert fit("/owners/{ownerId}/edit", "/owners/{ownerId}/edit") is not None
    assert fit("/", "/owners") is None and fit("/", "/") == 0
    assert fit("/{slug}", "/api/v1/owners") is None                  # a bare parameter needs the full URL
    assert fit("/users", "http://testserver/users?limit=5") is not None


def _repo(tmp_path, files):
    from coderepoanalyzer.build import open_repo
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return open_repo(str(tmp_path), jobs=1)


def test_syntax_newer_than_the_running_python_is_repaired(tmp_path):
    repo = _repo(tmp_path, {"m.py": (
        "def load(x):\n"
        "    try:\n"
        "        return int(x)\n"
        "    except ValueError, TypeError:\n"          # PEP 758, Python 3.14+
        "        return fallback(x)\n"
        "\n"
        "def fallback(x):\n"
        "    return 0\n"
        "\n"
        "def weird():\n"
        "    this is not python at all\n"
        "    return fallback(1)\n")})
    g = repo.g
    assert not g.meta["failed_count"]
    assert edge(repo, "m.load", "m.fallback", "calls") and edge(repo, "m.weird", "m.fallback", "calls")
    assert g.nodes[node(repo, "m.fallback")].line == 7          # line numbers survive the repair


def test_type_alias_carries_dependency_injection(tmp_path):
    repo = _repo(tmp_path, {
        "deps.py": ("from typing import Annotated\nfrom fastapi import Depends\n\n"
                    "class Session:\n    def commit(self):\n        pass\n\n"
                    "def get_db() -> Session:\n    return Session()\n\n"
                    "SessionDep = Annotated[Session, Depends(get_db)]\n"),
        "routes.py": ("from deps import SessionDep\n\n"
                      "def handler(session: SessionDep):\n    session.commit()\n"),
    })
    assert edge(repo, "routes.handler", "deps.SessionDep", "uses")
    assert edge(repo, "deps.SessionDep", "deps.get_db", "uses")                # the alias owns its initializer
    assert edge(repo, "routes.handler", "deps.Session.commit", "calls").conf == 1.0
    from coderepoanalyzer.impact import radius
    hit = radius(repo.g, [node(repo, "deps.get_db")])
    assert node(repo, "routes.handler") in hit and hit[node(repo, "routes.handler")].dist == 2


def test_sqlmodel_tables_schemas_and_orm_fields(tmp_path):
    repo = _repo(tmp_path, {"models.py": (
        "from django.db import models\nfrom sqlmodel import SQLModel\nfrom wagtail.models import Page\n\n"
        "class UserBase(SQLModel):\n    email: str\n\n"
        "class User(UserBase, table=True):\n    id: int\n\n"
        "class Owner(models.Model):\n    name = models.CharField(max_length=30)\n\n"
        "class BlogPage(Page):\n    intro = models.TextField()\n\n"
        "class Helper:\n    count = 0\n")})
    g = repo.g
    kinds = {q: g.nodes[node(repo, "models." + q)].model for q in ("UserBase", "User", "Owner", "BlogPage", "Helper")}
    assert kinds == {"UserBase": "schema", "User": "orm", "Owner": "orm", "BlogPage": "orm", "Helper": None}


def test_django_urlconf_routes(tmp_path):
    repo = _repo(tmp_path, {
        "shop/__init__.py": "",
        "shop/views.py": ("from django.views import View\n\n"
                          "def owner_detail(request, pk):\n    return None\n\n"
                          "class OwnerList(View):\n    def get(self, request):\n        return None\n"),
        "shop/urls.py": ("from django.urls import path\nfrom . import views\n\n"
                         "urlpatterns = [\n"
                         "    path('owners/<int:pk>/', views.owner_detail, name='owner'),\n"
                         "    path('owners/', views.OwnerList.as_view()),\n]\n"),
        "shop/tests.py": ("def test_owner(client):\n    assert client.get('/owners/5/').status_code == 200\n"),
    })
    g = repo.g
    detail = g.nodes[node(repo, "shop.views.owner_detail")]
    assert detail.entry == "http" and detail.meta["route"]["path"] == "/owners/<int:pk>"
    assert g.nodes[node(repo, "shop.views.OwnerList")].entry == "http"
    assert edge(repo, "shop.tests.test_owner", "shop.views.owner_detail", "calls")
    assert edge(repo, "shop.tests.test_owner", "shop.views.OwnerList", "calls") is None
