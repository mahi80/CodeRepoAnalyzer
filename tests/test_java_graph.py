import pytest

from conftest import edge, node

pytest.importorskip("tree_sitter_java")

P = "com.acme.shop."


def test_types_members_and_signatures(java_repo):
    g = java_repo.g
    for q in ("model.Order", "model.OrderLine", "repo.OrderRepository", "pricing.TaxedPriceCalculator.applyTax(double)",
              "service.OrderService.<init>(OrderRepository,PriceCalculator,Notifier)", "model.OrderLine.qty"):
        node(java_repo, P + q)
    assert g.nodes[node(java_repo, P + "model.OrderLine")].kind == "record"
    assert g.nodes[node(java_repo, P + "repo.OrderRepository")].kind == "interface"
    assert not g.meta["failed_count"]


def test_calls_through_declared_field_types(java_repo):
    e = edge(java_repo, P + "web.OrderController.create(Order)", P + "service.OrderService.placeOrder(Order)", "calls")
    assert e is not None and e.conf == 1.0
    assert edge(java_repo, P + "service.OrderService.placeOrder(Order)", P + "service.Notifier.sendReceipt(Order,double)", "calls")
    # calculator is declared as the interface: the call lands on the interface method
    assert edge(java_repo, P + "service.OrderService.placeOrder(Order)", P + "pricing.PriceCalculator.total(Order)", "calls")


def test_interface_implementation_is_an_override(java_repo):
    assert edge(java_repo, P + "pricing.TaxedPriceCalculator", P + "pricing.PriceCalculator", "implements")
    assert edge(java_repo, P + "pricing.TaxedPriceCalculator.total(Order)", P + "pricing.PriceCalculator.total(Order)", "overrides")


def test_enhanced_for_and_record_accessors(java_repo):
    # for (OrderLine line : order.getLines()) lineTotal(line);  line.qty() is the record component
    assert edge(java_repo, P + "pricing.TaxedPriceCalculator.total(Order)", P + "model.Order.getLines()", "calls")
    assert edge(java_repo, P + "pricing.TaxedPriceCalculator.lineTotal(OrderLine)", P + "model.OrderLine.qty", "uses")


def test_var_optional_and_generated_setter(java_repo):
    # var order = orders.findById(id).orElseThrow(); order.setStatus("cancelled")  (no explicit setter)
    e = edge(java_repo, P + "service.OrderService.cancel(Long)", P + "model.Order.status", "uses")
    assert e is not None and 0.5 < e.conf < 1.0


def test_inherited_repository_methods_count_as_database_io(java_repo):
    g = java_repo.g
    assert edge(java_repo, P + "service.OrderService.placeOrder(Order)", P + "repo.OrderRepository", "calls")
    ext = g.nodes[g.by_qual["ext:org.springframework.data.jpa.repository"]]
    assert ext.meta["io"] == "db"
    assert g.nodes[g.by_qual["ext:org.springframework.web.client"]].meta["io"] == "http"
    assert "ext:java.util" not in g.by_qual


def test_spring_entry_points_roles_and_models(java_repo):
    g = java_repo.g
    create = g.nodes[node(java_repo, P + "web.OrderController.create(Order)")]
    assert create.entry == "http" and create.meta["route"] == {"method": "POST", "path": "/orders"}
    get = g.nodes[node(java_repo, P + "web.OrderController.get(Long)")]
    assert get.meta["route"] == {"method": "GET", "path": "/orders/{id}"}
    assert g.nodes[node(java_repo, P + "ShopApplication.main(String[])")].entry == "main"
    assert g.nodes[node(java_repo, P + "model.Order")].model == "entity"
    assert g.nodes[node(java_repo, P + "model.OrderLine")].model == "record"
    assert "role:repository" in g.nodes[node(java_repo, P + "repo.OrderRepository")].tags
    assert "role:controller" in g.nodes[node(java_repo, P + "web.OrderController")].tags


def test_junit_tests_and_mockmvc_routes(java_repo):
    g = java_repo.g
    t = g.nodes[node(java_repo, P + "web.OrderControllerTest.getReturnsOrder()")]
    assert t.is_test and t.in_test
    assert edge(java_repo, P + "web.OrderControllerTest.getReturnsOrder()", P + "web.OrderController.get(Long)", "calls")
    assert edge(java_repo, P + "web.OrderControllerTest.getReturnsOrder()", P + "web.OrderController.cancel(Long)", "calls") is None
    assert edge(java_repo, P + "web.OrderControllerTest.createReturnsOk()", P + "web.OrderController.create(Order)", "calls")
    # @WebMvcTest(OrderController.class)
    assert edge(java_repo, P + "web.OrderControllerTest", P + "web.OrderController", "type")


def test_duplicate_class_names_and_overloads_do_not_break_views(tmp_path):
    """Two source trees with the same package and class (as in multi-flavour builds)."""
    from coderepoanalyzer import render
    from coderepoanalyzer.build import open_repo
    from coderepoanalyzer.impact import analyze, expand_seeds
    from coderepoanalyzer.overview import build_map, explain
    src = ("package com.acme;\npublic class Util {\n"
           "  public static int twice(int x) { return x * 2; }\n"
           "  public static long twice(long x) { return x * 2; }\n"
           "  public static int use() { return twice(1); }\n}\n")
    for flavour in ("jre", "android"):
        d = tmp_path / flavour / "src" / "com" / "acme"
        d.mkdir(parents=True)
        (d / "Util.java").write_text(src)
    repo = open_repo(str(tmp_path), jobs=1)
    g = repo.g
    utils = [n for n in g.nodes if n.kind == "class" and n.name == "Util"]
    assert len(utils) == 2 and len({n.qualname for n in utils}) == 2
    # each copy resolves calls inside its own tree
    for u in utils:
        use = next(c for c in g.children(u.id) if g.nodes[c].name == "use")
        targets = {g.nodes[e.dst].file for e in g.out[use] if e.kind == "calls"}
        assert targets == {u.file}
    names = {g.display(n.id) for n in g.nodes if n.name == "twice"}
    assert names == {"Util.twice(int)", "Util.twice(long)"}
    render.render_map(build_map(repo))
    for n in g.nodes:
        if n.kind != "external":
            render.render_explain(explain(repo, n.id))
            render.render_impact(analyze(g, expand_seeds(g, [n.id]), repo.signals, remove=True))
