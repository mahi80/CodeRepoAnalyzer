import os
import shutil
import subprocess

import pytest

from coderepoanalyzer.build import open_repo

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def copy_fixture(name, tmp_path):
    dst = tmp_path / name
    shutil.copytree(os.path.join(FIXTURES, name), dst)
    return str(dst)


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-C", repo, "-c", "commit.gpgsign=false"] + list(args), check=True,
                          capture_output=True, text=True, env=env).stdout


def edit(repo, rel, old, new):
    path = os.path.join(repo, rel)
    with open(path) as fh:
        text = fh.read()
    assert old in text, (rel, old)
    with open(path, "w") as fh:
        fh.write(text.replace(old, new))


@pytest.fixture
def py_repo(tmp_path):
    return open_repo(copy_fixture("py_shop", tmp_path), jobs=1)


@pytest.fixture
def java_repo(tmp_path):
    pytest.importorskip("tree_sitter_java")
    return open_repo(copy_fixture("java_shop", tmp_path), jobs=1)


@pytest.fixture
def git_repo(tmp_path):
    """The Python fixture as a git repo with a small, deliberate history."""
    root = copy_fixture("py_shop", tmp_path)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    edit(root, "shop/pricing.py", "TAX_RATE = 0.2", "TAX_RATE = 0.25")
    edit(root, "shop/services.py", "total = order_total(order)", "total = round(order_total(order), 2)")
    git(root, "commit", "-q", "-am", "tax change with rounding in the service")
    edit(root, "shop/pricing.py", "return round(amount, 2)", "return round(amount, 1)")
    edit(root, "shop/reports.py", "total = 0.0", "total = 0.00")
    git(root, "commit", "-q", "-am", "report rounding")
    edit(root, "shop/repo.py", "return order\n\n    def find", "return order  # stored\n\n    def find")
    edit(root, "shop/services.py", "saved = self.repo.save(order)", "saved = self.repo.save(order)  # persist")
    edit(root, "shop/pricing.py", "return line.qty * line.unit_price", "return float(line.qty) * line.unit_price")
    git(root, "commit", "-q", "-am", "touch repo, service and pricing")
    return root


def node(repo, qualname):
    g = repo.g
    assert qualname in g.by_qual, "missing %s; have e.g. %s" % (qualname, sorted(g.by_qual)[:40])
    return g.by_qual[qualname]


def edge(repo, src, dst, kind=None):
    g = repo.g
    s, d = node(repo, src), node(repo, dst)
    for e in g.out[s]:
        if e.dst == d and (kind is None or e.kind == kind):
            return e
    return None
