import json

from coderepoanalyzer import backtest, gitsig
from coderepoanalyzer.build import build_graph, open_repo
from coderepoanalyzer.cli import main
from coderepoanalyzer.impact import seeds_from_hunks
from coderepoanalyzer.sources import blob_sha, revision_sources, worktree_sources
from conftest import edit, git


def test_churn_and_cochange_from_history(git_repo):
    sig = gitsig.signals(gitsig.history(git_repo))
    assert sig["commits"] == 4
    assert sig["churn"]["shop/pricing.py"][0] == 4            # initial commit + three edits
    assert sig["churn"]["shop/models.py"][0] == 1
    # together in the initial commit, the tax change and the last commit
    assert sig["cochange"][("shop/pricing.py", "shop/services.py")] == 3
    partners = [p for p, _n, _c in gitsig.partners(sig, "shop/services.py", min_support=2, min_conf=0.2)]
    assert "shop/pricing.py" in partners


def test_open_repo_stores_signals(git_repo):
    repo = open_repo(git_repo, jobs=1)
    assert repo.signals["git"] and repo.signals["churn"]["shop/pricing.py"][0] == 4
    again = open_repo(git_repo, jobs=1)
    assert not again.rebuilt and again.signals["churn"] == repo.signals["churn"]
    assert again.signals["cochange"] == repo.signals["cochange"]


def test_revision_sources_match_worktree(git_repo):
    work = {s.path: s.sha for s in worktree_sources(git_repo)}
    srcs, fill = revision_sources(git_repo, "HEAD")
    assert {s.path: s.sha for s in srcs} == work
    fill(srcs)
    assert all(blob_sha(s.text.encode()) == s.sha for s in srcs)
    g = build_graph(srcs, jobs=1)
    assert "shop.pricing.apply_tax" in g.by_qual


def test_old_revision_graph_reflects_old_code(git_repo):
    first = git(git_repo, "rev-list", "--max-parents=0", "HEAD").strip()
    srcs, fill = revision_sources(git_repo, first)
    g = build_graph(srcs, jobs=1, fill=fill)
    assert "shop.pricing.TAX_RATE" in g.by_qual and len(g.files) == 14


def test_diff_hunks_and_seeds(git_repo):
    edit(git_repo, "shop/pricing.py", "return amount * (1 + TAX_RATE)", "return amount * (1.0 + TAX_RATE)")
    (open(git_repo + "/shop/extra.py", "w")).write("def new_thing():\n    return 1\n")
    hunks = gitsig.diff_hunks(git_repo, "HEAD")
    assert hunks["shop/pricing.py"]["status"] == "M" and hunks["shop/extra.py"]["status"] == "A"
    srcs, fill = revision_sources(git_repo, "HEAD")
    g = build_graph(srcs, jobs=1, fill=fill)
    seeds = seeds_from_hunks(g, "shop/pricing.py", hunks["shop/pricing.py"]["old"])
    assert [g.nodes[s].qualname for s in seeds] == ["shop.pricing.apply_tax"]


def test_cli_impact_diff_of_uncommitted_work(git_repo, capsys):
    edit(git_repo, "shop/pricing.py", "return amount * (1 + TAX_RATE)", "return amount * (1.0 + TAX_RATE)")
    assert main(["impact", "--diff", "-C", git_repo, "-f", "json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert [s["qualname"] for s in res["seeds"]] == ["shop.pricing.apply_tax"]
    assert "order_total" in {h["name"] for h in res["hits"]}
    assert res["diff"] == {"base": "HEAD", "target": "working tree"}


def test_cli_impact_diff_between_commits(git_repo, capsys):
    assert main(["impact", "--diff", "HEAD~1..HEAD", "-C", git_repo, "-f", "json"]) == 0
    res = json.loads(capsys.readouterr().out)
    seeds = {s["qualname"] for s in res["seeds"]}
    assert {"shop.pricing.line_total", "shop.repo.OrderRepository.save", "shop.services.OrderService.place_order"} <= seeds


def test_hidden_coupling_from_cochange(git_repo):
    from coderepoanalyzer.impact import analyze
    # two more commits that change db.py together with notify.py although no code links them
    for i in range(3):
        edit(git_repo, "shop/db.py", 'return Database(":memory:")', 'return Database(":memory:")  #')
        edit(git_repo, "shop/notify.py", "return resp.ok", "return resp.ok  #")
        git(git_repo, "commit", "-q", "-am", "coupled %d" % i)
    repo = open_repo(git_repo, jobs=1)
    g = repo.g
    res = analyze(g, [g.by_qual["shop.notify.format_receipt"]], repo.signals)
    assert "shop/db.py" in {c["file"] for c in res["hidden_coupling"]}
    assert "shop/db.py" not in {f for f, _n in res["files"]}


def test_backtest_replays_history_without_hindsight(git_repo):
    res = backtest.run(git_repo, commits=10, jobs=1)
    assert res["commits_used"] == 3 and res["other_files"] == 4
    by_subject = {r["subject"]: r for r in res["commits"]}
    # legacy_round changed in pricing.py; its only caller lives in reports.py
    r = by_subject["report rounding"]
    assert r["root"] == "shop/pricing.py" and (r["graph"], r["others"]) == (1, 1)
    # TAX_RATE -> apply_tax -> order_total -> OrderService.place_order (services.py)
    assert by_subject["tax change with rounding in the service"]["graph"] == 1
    # line_total reaches the service but not the repository: 1 of 2
    r = by_subject["touch repo, service and pricing"]
    assert (r["graph"], r["others"]) == (1, 2) and r["best"] >= r["graph"]
    assert res["recall_graph"] == 0.75
    assert res["recall_graph_plus_git"] >= res["recall_graph"]
    assert res["recall_best_root"] >= res["recall_graph"]
    assert (res["commits_all_caught"], res["commits_some_caught"], res["commits_none_caught"]) == (2, 1, 0)
    assert 0 < res["random_rate"] < 1 and res["lift"] > 1


def test_backtest_needs_multi_file_commits(tmp_path):
    root = str(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "one")
    res = backtest.run(root, commits=5, jobs=1)
    assert res["commits_used"] == 0 and res["recall_graph"] is None
