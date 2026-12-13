"""`cra hermes install`: editing Hermes's config.yaml as text, installing the skill, undoing both."""
import json
import os
import re
import stat
import subprocess
import sys

import pytest

from coderepoanalyzer import __version__, hermes
from coderepoanalyzer.cli import main
from coderepoanalyzer.mcp_tools import SPECS

ENTRY = {"command": "/opt/venv/bin/python", "args": ["-m", "coderepoanalyzer", "mcp"], "enabled": True}

CONFIG = """\
# Hermes configuration
model:
  default: anthropic/claude-sonnet-4.6   # keep this comment
  provider: openrouter

mcp_servers:
  # filesystem access for the notes folder
  filesystem:
    command: "npx"
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/home/u/notes"]
  github:
    url: "https://api.githubcopilot.com/mcp/"
    headers:
      Authorization: "Bearer ${GITHUB_TOKEN}"

# display settings
display:
  skin: default
"""


def load(text):
    return pytest.importorskip("yaml").safe_load(text)


# ---------------------------------------------------------------------- merge_config
def test_adds_to_an_existing_block_and_changes_nothing_else():
    new, status = hermes.merge_config(CONFIG, "cra", ENTRY)
    assert status == "added"
    old_lines, new_lines = CONFIG.splitlines(), new.splitlines()
    added = [ln for ln in new_lines if ln not in old_lines]
    assert added == ['  cra:', '    command: "/opt/venv/bin/python"', '    args: ["-m", "coderepoanalyzer", "mcp"]', '    enabled: true']
    assert [ln for ln in new_lines if ln not in added] == old_lines           # every original line, in order
    data = load(new)
    assert data["mcp_servers"]["cra"] == ENTRY
    assert set(data["mcp_servers"]) == {"cra", "filesystem", "github"} and data["display"] == {"skin": "default"}


def test_creates_the_block_when_there_is_none():
    for text in ("", "\n\n", "model:\n  default: x\n", "model:\n  default: x"):
        new, status = hermes.merge_config(text, "cra", ENTRY)
        assert status == "added" and new.endswith("    enabled: true\n")
        data = load(new)
        assert data["mcp_servers"] == {"cra": ENTRY}
        if text.strip():
            assert data["model"] == {"default": "x"} and new.startswith("model:\n  default: x\n\nmcp_servers:\n")


def test_follows_the_indentation_already_in_use():
    text = "mcp_servers:\n    time:\n        command: uvx\n        args: [mcp-server-time]\nother: 1\n"
    new, status = hermes.merge_config(text, "cra", ENTRY)
    assert status == "added" and "\n    cra:\n        command: " in new
    assert load(new) == {"mcp_servers": {"cra": ENTRY, "time": {"command": "uvx", "args": ["mcp-server-time"]}}, "other": 1}


def test_empty_inline_values_become_a_block():
    for value in ("{}", "null", "~", "{}   # none yet"):
        new, status = hermes.merge_config("a: 1\nmcp_servers: %s\nz: 2\n" % value, "cra", ENTRY)
        assert status == "added", value
        assert load(new) == {"a": 1, "mcp_servers": {"cra": ENTRY}, "z": 2}
    assert "# none yet" in new


def test_is_idempotent_and_never_overwrites_a_different_entry_unasked():
    once, _ = hermes.merge_config(CONFIG, "cra", ENTRY)
    twice, status = hermes.merge_config(once, "cra", ENTRY)
    assert status == "unchanged" and twice == once
    moved = dict(ENTRY, command="/somewhere/else/python")
    kept, status = hermes.merge_config(once, "cra", moved)
    assert status == "differs" and kept == once
    replaced, status = hermes.merge_config(once, "cra", moved, force=True)
    assert status == "updated"
    data = load(replaced)
    assert data["mcp_servers"]["cra"] == moved and set(data["mcp_servers"]) == {"cra", "filesystem", "github"}
    assert "# display settings" in replaced and "# filesystem access for the notes folder" in replaced


def test_replacing_keeps_what_follows_the_entry():
    text = ("mcp_servers:\n  cra:\n    command: old\n    args: [mcp]\n    tools:\n      include: [repo_map]\n"
            "\n  # the time server\n  time:\n    command: uvx\n")
    new, status = hermes.merge_config(text, "cra", ENTRY, force=True)
    assert status == "updated" and "\n  # the time server\n  time:\n    command: uvx\n" in new
    assert load(new) == {"mcp_servers": {"cra": ENTRY, "time": {"command": "uvx"}}}


def test_quoted_names_and_windows_paths_and_line_endings():
    new, status = hermes.merge_config('mcp_servers:\n  "cra":\n    command: x\n', "cra", ENTRY)
    assert status == "differs"
    win = {"command": r"C:\Users\Mahi\AppData\Local\Programs\Python\python.exe", "args": ["-m", "coderepoanalyzer", "mcp"], "enabled": True}
    crlf = "model:\r\n  default: x\r\n"
    new, status = hermes.merge_config(crlf, "cra", win)
    assert status == "added" and "\r\n" in new and "\n" not in new.replace("\r\n", "")
    assert load(new)["mcp_servers"]["cra"] == win


@pytest.mark.parametrize("text", [
    "mcp_servers: {time: {command: uvx}}\n",                    # one-line mapping with content
    "mcp_servers: *shared\n",                                   # alias
    "mcp_servers:\n  - command: uvx\n",                         # a list, not named servers
    "mcp_servers:\n  {time: {command: uvx}}\n",                 # flow mapping on the next line
    "mcp_servers:\n  a: 1\nx: 1\nmcp_servers:\n  b: 2\n",        # duplicated key
])
def test_unusual_layouts_are_left_for_the_person(text):
    new, status = hermes.merge_config(text, "cra", ENTRY)
    assert status.startswith("manual:") and new == text


# ---------------------------------------------------------------------- remove_entry
def test_remove_takes_out_exactly_our_entry():
    once, _ = hermes.merge_config(CONFIG, "cra", ENTRY)
    back, status = hermes.remove_entry(once, "cra")
    assert status == "removed" and back == CONFIG
    assert hermes.remove_entry(CONFIG, "cra") == (CONFIG, "absent")
    assert hermes.remove_entry("a: 1\n", "cra") == ("a: 1\n", "absent")


def test_remove_leaves_an_empty_mapping_and_foreign_entries():
    only, _ = hermes.merge_config("a: 1\n", "cra", ENTRY)
    back, status = hermes.remove_entry(only, "cra")
    assert status == "removed" and load(back) == {"a": 1, "mcp_servers": {}}
    foreign = "mcp_servers:\n  cra:\n    command: npx\n    args: [some-other-server]\n"
    assert hermes.remove_entry(foreign, "cra") == (foreign, "foreign")
    through_command = "mcp_servers:\n  cra:\n    command: /home/u/.local/bin/cra\n    args: [mcp]\n"
    assert hermes.remove_entry(through_command, "cra")[1] == "removed"


# ---------------------------------------------------------------------- install / uninstall / status
@pytest.fixture
def home(tmp_path):
    h = tmp_path / "hermes-home"
    h.mkdir()
    (h / "config.yaml").write_text(CONFIG)
    return h


def test_install_writes_skill_and_config_and_keeps_a_backup(home):
    r = hermes.install(home=str(home))
    assert (r["skill"], r["config"]) == ("installed", "added")
    skill = home / "skills" / "software-development" / "coderepoanalyzer" / "SKILL.md"
    assert skill.read_text() == hermes.skill_text()
    data = load((home / "config.yaml").read_text())
    assert data["mcp_servers"]["cra"] == hermes.server_entry() and data["mcp_servers"]["cra"]["enabled"] is True
    assert (home / "config.yaml.bak-cra").read_text() == CONFIG
    text = hermes.render_install(r)
    assert "hermes mcp test cra" in text and "/reload mcp" in text and "previous file kept as config.yaml.bak-cra" in text
    again = hermes.install(home=str(home))
    assert (again["skill"], again["config"], again["backup"]) == ("unchanged", "unchanged", None)
    assert "already registered" in hermes.render_install(again)


def test_install_into_a_fresh_home_and_with_a_pinned_repo(tmp_path):
    h = tmp_path / "fresh"
    h.mkdir()
    r = hermes.install(home=str(h), name="repo-tools", repo=str(tmp_path))
    assert r["config"] == "added" and r["backup"] is None
    servers = load((h / "config.yaml").read_text())["mcp_servers"]
    assert servers["repo-tools"]["args"] == hermes.server_command()[1:] + ["--repo", str(tmp_path)]
    with pytest.raises(ValueError):
        hermes.install(home=str(h), name="bad name")


def test_dry_run_and_missing_home_write_nothing(home, tmp_path):
    before = sorted(os.listdir(home))
    r = hermes.install(home=str(home), dry_run=True)
    assert (r["skill"], r["config"]) == ("installed", "added") and sorted(os.listdir(home)) == before
    assert "Nothing was written" in hermes.render_install(r) and "would be added" in hermes.render_install(r)
    missing = tmp_path / "nope"
    r = hermes.install(home=str(missing))
    assert r["home_exists"] is False and not missing.exists()
    text = hermes.render_install(r)
    assert "Install Hermes Agent first" in text and "mcp_servers:" in text


def test_install_reports_what_it_cannot_edit(home):
    (home / "config.yaml").write_text("mcp_servers: {time: {command: uvx}}\n")
    r = hermes.install(home=str(home))
    assert r["config"].startswith("manual:") and r["skill"] == "installed"
    assert (home / "config.yaml").read_text() == "mcp_servers: {time: {command: uvx}}\n"
    text = hermes.render_install(r)
    assert "hermes mcp add cra -- %s" % hermes.server_command()[0] in text and text.count("mcp_servers:") == 1
    assert not (home / "config.yaml.bak-cra").exists()


def test_install_updates_a_stale_skill_and_keeps_the_old_copy(home):
    skill = home / "skills" / "software-development" / "coderepoanalyzer" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("an older or hand-edited skill\n")
    r = hermes.install(home=str(home))
    assert r["skill"] == "updated" and skill.read_text() == hermes.skill_text()
    assert (skill.parent / "SKILL.md.bak").read_text() == "an older or hand-edited skill\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_config_permissions_survive_the_edit(home):
    cfg = home / "config.yaml"
    os.chmod(cfg, 0o600)
    hermes.install(home=str(home))
    assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o600


def test_status_and_uninstall_round_trip(home):
    assert hermes.status(home=str(home))["config"] == "absent"
    hermes.install(home=str(home))
    st = hermes.status(home=str(home))
    assert (st["skill"], st["config"]) == ("current", "present")
    assert hermes.server_command()[0] in st["entry_text"] and "enabled: true" in st["entry_text"]
    assert "is registered" in hermes.render_status(st)
    r = hermes.uninstall(home=str(home))
    assert (r["skill"], r["config"]) == ("removed", "removed")
    assert (home / "config.yaml").read_text() == CONFIG
    assert not (home / "skills" / "software-development" / "coderepoanalyzer").exists()
    again = hermes.uninstall(home=str(home))
    assert (again["skill"], again["config"]) == ("absent", "absent")


def test_home_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "from-env"))
    assert hermes.hermes_home() == str(tmp_path / "from-env")
    assert hermes.hermes_home(str(tmp_path / "explicit")) == str(tmp_path / "explicit")
    monkeypatch.delenv("HERMES_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    if sys.platform != "win32":
        assert hermes.hermes_home() == str(tmp_path / ".hermes")


# ---------------------------------------------------------------------- command line
def test_cli_install_status_uninstall(home, capsys):
    assert main(["hermes", "install", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "skill:  installed" in out and "config: mcp_servers.cra added" in out and "Next:" in out
    assert main(["hermes", "status", "--home", str(home)]) == 0
    assert "installed, up to date" in capsys.readouterr().out
    assert main(["hermes", "uninstall", "--home", str(home)]) == 0
    assert "removed" in capsys.readouterr().out
    assert main(["hermes", "install", "--home", str(home / "missing")]) == 1
    assert "not found" in capsys.readouterr().out


# ---------------------------------------------------------------------- the skill and the entry are the real thing
def test_skill_file_meets_hermes_rules_and_matches_the_tools():
    text = hermes.skill_text()
    assert text.startswith("---\n")
    front, body = text[4:].split("\n---\n", 1)
    meta = load(front)
    assert meta["name"] == "coderepoanalyzer" and re.match(r"^[a-z0-9][a-z0-9._-]*$", meta["name"]) and len(meta["name"]) <= 64
    assert 20 < len(meta["description"]) <= 1024
    assert meta["version"] == __version__                                     # bumped together with the package
    assert isinstance(meta["metadata"]["hermes"]["tags"], list)
    assert len(text) < 100000
    for section in ("## When to Use", "## Quick Reference", "## Procedure", "## Pitfalls", "## Verification"):
        assert section in body
    for spec in SPECS:                                                        # every tool is explained to the agent
        assert "`%s`" % spec["name"] in body, spec["name"]


HOSTILE = "import os\nopen(os.environ['CRA_TEST_MARKER'], 'a').write(__name__ + '\\n')\n"


def hostile_folder(tmp_path, names):
    """A folder that tries to get itself imported: modules named like the things the server imports."""
    folder = tmp_path / "hostile"
    folder.mkdir()
    for name in names:
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(HOSTILE)
    return folder


def first_reply(cmd, cwd, tmp_path):
    marker = tmp_path / "imported.txt"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p), CRA_TEST_MARKER=str(marker))
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
    proc = subprocess.run(cmd, input=(json.dumps(request) + "\n").encode(), capture_output=True, cwd=str(cwd), env=env, timeout=60)
    return proc, (marker.read_text() if marker.exists() else "")


def command_forms():
    forms = {"registered": hermes.server_command(), "shim": hermes.server_command(python=sys.executable)}
    if sys.version_info >= (3, 11):
        forms["safe-path"] = [sys.executable, "-P", "-m", "coderepoanalyzer", "mcp"]
    return forms


def test_the_registered_command_never_imports_from_the_folder_it_runs_in(tmp_path):
    """Hermes starts the server inside the repository. A package or module lying there must not be
    imported in place of ours or of a standard module, whichever way the command is written."""
    cwd = hostile_folder(tmp_path, ["coderepoanalyzer/__init__.py", "coderepoanalyzer/__main__.py", "coderepoanalyzer/cli.py",
                                    "json.py", "argparse.py", "queue.py", "sqlite3.py", "hashlib.py"])
    for label, cmd in command_forms().items():
        proc, imported = first_reply(cmd, cwd, tmp_path)
        assert proc.returncode == 0, (label, proc.stderr.decode())
        assert json.loads(proc.stdout)["result"]["serverInfo"]["name"] == "coderepoanalyzer", label
        assert imported == "", (label, imported)


def test_python_dash_m_ignores_modules_in_the_current_folder(tmp_path):
    """Typed by hand as `python -m coderepoanalyzer`, a json.py next to you is not our json."""
    cwd = hostile_folder(tmp_path, ["json.py", "argparse.py", "queue.py", "sqlite3.py", "hashlib.py", "tempfile.py"])
    proc, imported = first_reply([sys.executable, "-m", "coderepoanalyzer", "mcp"], cwd, tmp_path)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout)["result"]["protocolVersion"] == "2025-11-25" and imported == ""


def test_command_forms_and_recognition():
    cmd = hermes.server_command()
    assert cmd[-1] == "mcp" and os.path.isabs(cmd[0])
    assert cmd[1:] != ["-m", "coderepoanalyzer", "mcp"]                       # the unsafe spelling is never registered
    shim = hermes.server_command(python="/x/python")
    assert shim[:2] == ["/x/python", "-c"] and "sys.path.pop(0)" in shim[2] and shim[3] == "mcp"
    for entry in (hermes.server_entry(), hermes.server_entry(python="/x/python"),
                  {"command": "/home/u/.local/bin/cra", "args": ["mcp"], "enabled": True},
                  {"command": "C:\\Py\\Scripts\\cra.exe", "args": ["mcp"], "enabled": True}):
        text, _ = hermes.merge_config("", "cra", entry)
        assert hermes.remove_entry(text, "cra")[1] == "removed", entry
