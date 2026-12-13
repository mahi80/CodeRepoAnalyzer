from coderepoanalyzer import impact
from coderepoanalyzer.impact import analyze, expand_seeds, find_symbols, pick_targets, radius, seeds_from_hunks
from conftest import node


def _run(repo, qualname, **kw):
    return analyze(repo.g, expand_seeds(repo.g, [node(repo, qualname)]), repo.signals, **kw)


def _names(rows):
    return {r["name"] for r in rows}


def test_change_reaches_callers_entry_points_and_tests(py_repo):
    res = _run(py_repo, "shop.pricing.apply_tax")
    hits = {r["name"]: r for r in res["hits"]}
    assert hits["order_total"]["dist"] == 1 and hits["order_total"]["tier"] == "must-test"
    assert hits["OrderService.place_order"]["dist"] == 2
    assert hits["create_order"]["dist"] == 3 and hits["create_order"]["entry"] == "http"
    assert {"create_order", "main"} <= _names(res["entry_points"])
    assert {"test_order_total", "test_place_order", "test_create_order"} <= _names(res["tests"])
    # code that no test reaches is called out, and ranked above equally distant tested code
    assert "monthly_report" in _names(res["untested"])
    assert hits["monthly_report"]["score"] > hits["OrderService.place_order"]["score"]
    assert res["summary"]["symbols"] == len(res["hits"])
    assert all(not r["in_test"] for r in res["hits"])


def test_unrelated_code_is_not_in_the_radius(py_repo):
    res = _run(py_repo, "shop.pricing.apply_tax")
    assert not {"send_receipt", "read_order", "cancel", "OrderService.cancel_order", "Database.execute"} & _names(res["hits"])


def test_confidence_and_distance_drive_the_score(py_repo):
    res = _run(py_repo, "shop.services.OrderService.place_order")
    tests = {r["name"]: r for r in res["tests"]}
    assert tests["test_place_order"]["confidence"] == "inferred"       # linked by method name only
    hits = {r["name"]: r for r in res["hits"]}
    assert hits["create_order"]["confidence"] == "resolved" and hits["create_order"]["tier"] == "must-test"


def test_class_target_includes_its_members(py_repo):
    res = _run(py_repo, "shop.repo.OrderRepository")
    names = _names(res["hits"])
    assert {"OrderService.place_order", "OrderService.cancel_order", "monthly_report", "get_service"} <= names


def test_model_field_change_reaches_readers(py_repo):
    res = analyze(py_repo.g, [node(py_repo, "shop.models.OrderLine.qty")], py_repo.signals)
    assert "line_total" in _names(res["hits"])


def test_depth_and_confidence_limits(py_repo):
    g = py_repo.g
    seeds = [node(py_repo, "shop.pricing.apply_tax")]
    assert all(h.dist == 1 for h in radius(g, seeds, max_depth=1).values())
    strict = {g.display(i) for i in radius(g, seeds, min_conf=0.9)}
    assert "test_place_order" not in strict and "OrderService.place_order" in strict


def test_removal_finds_breakages_dead_code_and_tests(py_repo):
    res = _run(py_repo, "shop.reports.monthly_report", remove=True)
    rm = res["removal"]
    assert "main" in _names(rm["breaks"])
    orphans = _names(rm["orphans"])
    assert {"legacy_round", "OrderRepository.list_for_customer"} <= orphans
    assert "order_total" not in orphans and "OrderRepository" not in orphans      # still used elsewhere


def test_removal_sorts_tests_into_delete_and_update(py_repo):
    rm = _run(py_repo, "shop.pricing.line_total", remove=True)["removal"]
    assert "test_line_total" in _names(rm["tests_delete"])        # exercises only the removed function
    assert "test_order_total" in _names(rm["tests_update"])       # also exercises code that stays
    assert "order_total" in _names(rm["breaks"])


def test_tested_set_follows_fixtures_and_http_calls(py_repo):
    tested = impact.tested_set(py_repo.g)
    assert node(py_repo, "shop.services.OrderService.place_order") in tested
    assert node(py_repo, "shop.api.read_order") in tested
    assert node(py_repo, "shop.reports.monthly_report") not in tested


def test_hunks_map_to_innermost_symbols(py_repo):
    g = py_repo.g
    n = g.nodes[node(py_repo, "shop.pricing.apply_tax")]
    assert seeds_from_hunks(g, "shop/pricing.py", [(n.line + 1, 1)]) == [n.id]
    # the import line belongs to no symbol: the module itself is the seed
    assert seeds_from_hunks(g, "shop/pricing.py", [(1, 1)]) == [g.files["shop/pricing.py"]]
    # a method body line seeds the method, not its class
    m = g.nodes[node(py_repo, "shop.services.OrderService.cancel_order")]
    assert seeds_from_hunks(g, "shop/services.py", [(m.line + 1, 2)]) == [m.id]
    # an insertion between two functions seeds the module
    assert seeds_from_hunks(g, "shop/pricing.py", [(n.end_line, 0)]) == [g.files["shop/pricing.py"]]


def test_symbol_lookup(py_repo):
    g = py_repo.g
    assert find_symbols(g, "shop.pricing.apply_tax") == [node(py_repo, "shop.pricing.apply_tax")]
    assert find_symbols(g, "apply_tax") == [node(py_repo, "shop.pricing.apply_tax")]
    assert find_symbols(g, "shop/pricing.py") == [g.files["shop/pricing.py"]]
    assert find_symbols(g, "pricing.py") == [g.files["shop/pricing.py"]]
    targets, ambiguous = pick_targets(g, find_symbols(g, "place_order"))
    assert not targets and len(ambiguous) == 2
    targets, ambiguous = pick_targets(g, find_symbols(g, "OrderService.place_order"))
    assert targets == [node(py_repo, "shop.services.OrderService.place_order")] and not ambiguous
    assert find_symbols(g, "nope") == [] and find_symbols(g, "tax", fuzzy=True)


def test_java_change_travels_through_interface_dispatch(java_repo):
    P = "com.acme.shop."
    res = _run(java_repo, P + "pricing.TaxedPriceCalculator.applyTax(double)")
    hits = {r["name"]: r for r in res["hits"]}
    assert hits["TaxedPriceCalculator.total"]["dist"] == 1
    assert hits["PriceCalculator.total"]["edge"] == "dispatch"
    assert hits["OrderService.placeOrder"]["dist"] == 3
    assert hits["OrderController.create"]["route"] == {"method": "POST", "path": "/orders"}
    assert {"TaxedPriceCalculatorTest.totalIncludesTax", "OrderControllerTest.createReturnsOk"} <= _names(res["tests"])
    assert "OrderService.cancel" not in hits


def test_java_interface_method_change_reaches_implementations(java_repo):
    P = "com.acme.shop."
    res = _run(java_repo, P + "pricing.PriceCalculator.total(Order)")
    hits = {r["name"]: r for r in res["hits"]}
    assert hits["TaxedPriceCalculator.total"]["edge"] == "overridden-by"
    assert "OrderService.placeOrder" in hits


def test_java_overloads_resolve_to_one_target(java_repo):
    g = java_repo.g
    targets, ambiguous = pick_targets(g, find_symbols(g, "OrderController.cancel"))
    assert len(targets) == 1 and not ambiguous
    # same simple name in two classes is ambiguous until qualified
    targets, ambiguous = pick_targets(g, find_symbols(g, "cancel"))
    assert not targets and len(ambiguous) == 2


def test_model_field_change_reaches_code_that_binds_the_model(py_repo):
    # OrderIn.skus is never read directly by create_order's callers, but create_order takes an OrderIn
    res = analyze(py_repo.g, [node(py_repo, "shop.models.OrderIn.customer_id")], py_repo.signals)
    hits = {r["name"]: r for r in res["hits"]}
    assert hits["OrderIn"]["edge"] == "model-field" and hits["OrderIn"]["confidence"] == "inferred"
    assert "create_order" in hits and "test_create_order" in _names(res["tests"])
    # a plain (non-model) class field does not fan out to every user of the class
    res = analyze(py_repo.g, [node(py_repo, "shop.repo.OrderRepository.db")], py_repo.signals)
    assert "OrderRepository" not in _names(res["hits"]) and "get_service" not in _names(res["hits"])


def test_pure_additions_start_at_reduced_confidence(py_repo):
    g = py_repo.g
    cls = g.nodes[node(py_repo, "shop.repo.OrderRepository")]
    conf = {}
    # a new method inserted at the end of the class body: the class is the seed, but weakly
    seeds = seeds_from_hunks(g, "shop/repo.py", [(cls.end_line - 1, 0)], conf)
    assert g.nodes[seeds[0]].qualname in ("shop.repo.OrderRepository", "shop.repo.OrderRepository.list_for_customer")
    insert_between = [(g.nodes[node(py_repo, "shop.repo.OrderRepository.save")].end_line, 0)]
    conf = {}
    seeds = seeds_from_hunks(g, "shop/repo.py", insert_between, conf)
    assert seeds == [cls.id] and conf[cls.id] == 0.5
    weak = analyze(g, seeds, py_repo.signals, seed_conf=conf)
    strong = analyze(g, seeds, py_repo.signals)
    assert weak["seeds"][0]["added_inside"] and not strong["seeds"][0]["added_inside"]
    assert weak["summary"]["must_test"] < strong["summary"]["must_test"]
    # a modified line inside a method is a full-strength seed
    conf = {}
    m = g.nodes[node(py_repo, "shop.repo.OrderRepository.save")]
    assert seeds_from_hunks(g, "shop/repo.py", [(m.line + 1, 1)], conf) == [m.id] and conf[m.id] == 1.0
