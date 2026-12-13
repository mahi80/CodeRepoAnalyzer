import json

import pytest

from coderepoanalyzer.cli import main
from conftest import copy_fixture


@pytest.fixture
def root(tmp_path):
    return copy_fixture("py_shop", tmp_path)


def run(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_index_then_map_text(root, capsys):
    code, out, err = run(capsys, "index", root)
    assert code == 0 and "files: python 14" in out and "indexed 14 files" in err
    code, out, err = run(capsys, "map", root)
    assert code == 0 and "indexed" not in err                     # index reused
    for expected in ("POST    /orders", "create_order", "database  sqlite3", "HTTP out  requests",
                     "Order      dataclass", "OrderIn    pydantic"):
        assert expected in out, expected


def test_map_json_and_markdown(root, capsys):
    code, out, _ = run(capsys, "map", "-C", root, "-f", "json")
    data = json.loads(out)
    assert {r["path"] for r in data["entries"]["http"]} == {"/orders", "/orders/{order_id}"}
    assert set(data["outputs"]) == {"db", "http"}
    assert data["tests"]["functions"] == 5
    code, out, _ = run(capsys, "map", "-C", root, "-f", "md")
    assert out.startswith("# REPO MAP") and "| METHOD | PATH | HANDLER | WHERE |" in out


def test_explain_function_class_and_file(root, capsys):
    code, out, _ = run(capsys, "explain", "OrderService.place_order", "-C", root)
    assert code == 0
    for expected in ("returns: Order", "db via", "http via", "OrderRepository.save", "create_order", "test_place_order"):
        assert expected in out, expected
    code, out, _ = run(capsys, "explain", "Order", "-C", root, "-f", "json")
    data = json.loads(out)
    assert data["kind"] == "class" and [f[0] for f in data["fields"]] == ["id", "customer_id", "lines", "status"]
    code, out, _ = run(capsys, "explain", "shop/reports.py", "-C", root)
    assert "monthly_report" in out and "shop/cli.py" in out       # declared symbol, imported by


def test_impact_text_remove_and_markdown(root, capsys):
    code, out, _ = run(capsys, "impact", "apply_tax", "-C", root)
    assert code == 0 and "BLAST RADIUS (CHANGE)  apply_tax" in out
    assert "POST /orders" in out and "test_order_total" in out and "monthly_report" in out
    code, out, _ = run(capsys, "impact", "monthly_report", "--remove", "-C", root)
    assert "BLAST RADIUS (REMOVE)" in out and "legacy_round" in out and "breaks immediately" in out.lower()
    code, out, _ = run(capsys, "impact", "shop/pricing.py", "-C", root, "-f", "md")
    assert out.startswith("# BLAST RADIUS") and "| SCORE | SYMBOL |" in out


def test_ambiguous_and_unknown_symbols_exit_with_help(root, capsys):
    with pytest.raises(SystemExit) as e:
        main(["impact", "place_order", "-C", root])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "ambiguous" in err and "shop.services.AuditedOrderService.place_order" in err
    with pytest.raises(SystemExit):
        main(["explain", "aply_tax_typo", "-C", root])
    with pytest.raises(SystemExit):
        main(["impact", "-C", root])                               # nothing to analyse


def test_find(root, capsys):
    code, out, _ = run(capsys, "find", "order", "-C", root)
    assert code == 0 and "shop.pricing.order_total" in out and "shop.models.Order" in out


def test_empty_directory_is_reported(tmp_path):
    with pytest.raises(SystemExit) as e:
        main(["map", str(tmp_path)])
    assert e.value.code == 2


def test_java_files_are_skipped_gracefully_without_the_parser(tmp_path, monkeypatch, capsys):
    """Python-only installs must keep working: a missing Java parser is a warning, not a crash."""
    from coderepoanalyzer.extract import java_extract
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    (tmp_path / "B.java").write_text("class B { void m() {} }\n")

    def boom():
        raise ImportError("No module named 'tree_sitter'")

    monkeypatch.setattr(java_extract, "_parser", boom)
    code, out, err = run(capsys, "map", str(tmp_path))
    assert code == 0 and "python 1" in out and "java 1" in out
    assert "Java files were skipped" in out and "could not be parsed" in out


@pytest.mark.parametrize("fixture", ["py_shop", "java_shop"])
def test_every_symbol_can_be_explained_and_analysed(fixture, tmp_path):
    """No node of either fixture may crash a view, in any output format."""
    from coderepoanalyzer import render
    from coderepoanalyzer.build import open_repo
    from coderepoanalyzer.impact import analyze, expand_seeds
    from coderepoanalyzer.overview import build_map, explain
    if fixture == "java_shop":
        pytest.importorskip("tree_sitter_java")
    repo = open_repo(copy_fixture(fixture, tmp_path), jobs=1)
    g = repo.g
    data = build_map(repo)
    assert render.render_map(data) and render.render_map(data, md=True) and json.dumps(data, default=str)
    for n in g.nodes:
        if n.kind == "external":
            continue
        e = explain(repo, n.id)
        assert render.render_explain(e) and render.render_explain(e, md=True) and json.dumps(e, default=str)
        for remove in (False, True):
            r = analyze(g, expand_seeds(g, [n.id]), repo.signals, remove=remove)
            assert render.render_impact(r, show_all=True) and render.render_impact(r, md=True) and json.dumps(r)
