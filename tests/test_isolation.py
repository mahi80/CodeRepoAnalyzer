"""The parser pool starts fresh Python processes. They must not start inside the analysed repository,
where a file named like a standard module would be imported by mistake."""
import json
import os
import subprocess
import sys

import pytest

from coderepoanalyzer import sources
from coderepoanalyzer.build import PARALLEL_MIN_FILES

RUNNER = """
import multiprocessing, sys

if __name__ == "__main__":
    multiprocessing.set_start_method(sys.argv[1])
    from coderepoanalyzer.cli import main
    raise SystemExit(main(["index", "--force", "-j", "2", "-f", "json", sys.argv[2]]))
"""
HOSTILE = "import os\nopen(os.environ['CRA_TEST_MARKER'], 'a').write(__name__ + '\\n')\n"


def start_methods():
    import multiprocessing
    return [m for m in ("spawn", "forkserver") if m in multiprocessing.get_all_start_methods()]


@pytest.mark.parametrize("method", start_methods())
def test_parser_processes_do_not_import_from_the_repository(tmp_path, method):
    repo = tmp_path / "repo"
    repo.mkdir()
    for i in range(PARALLEL_MIN_FILES + 5):                      # enough files to take the parallel path
        (repo / ("mod_%03d.py" % i)).write_text("def f_%d(x):\n    return x + %d\n" % (i, i))
    for name in ("socket.py", "pickle.py", "selectors.py", "struct.py", "runpy.py"):
        (repo / name).write_text(HOSTILE)                         # what a fresh worker process imports first
    runner = tmp_path / "runner.py"                               # lives outside the repository
    runner.write_text(RUNNER)
    marker = tmp_path / "imported.txt"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p), CRA_TEST_MARKER=str(marker),
               XDG_CACHE_HOME=str(tmp_path / "cache"), LOCALAPPDATA=str(tmp_path / "cache"))
    proc = subprocess.run([sys.executable, str(runner), method, str(repo)], cwd=str(repo), env=env,
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["files"] == {"python": PARALLEL_MIN_FILES + 10}
    assert not marker.exists(), marker.read_text()
    assert os.path.realpath(os.getcwd()) != os.path.realpath(str(repo))


def test_neutral_dir_is_empty_private_and_optional(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = sources.neutral_dir()
    assert path and os.path.isdir(path) and os.listdir(path) == [] and path.startswith(str(tmp_path))
    before = os.getcwd()
    with sources.neutral_cwd():
        assert os.path.realpath(os.getcwd()) == os.path.realpath(path)
    assert os.getcwd() == before
    open(os.path.join(path, "surprise.py"), "w").close()         # no longer empty: not trusted, not used
    assert sources.neutral_dir() is None
    with sources.neutral_cwd():
        assert os.getcwd() == before
