"""Connect CodeRepoAnalyzer to Hermes Agent (https://hermesagent.com).

Two things make the analyzer part of a Hermes session:

* an entry under ``mcp_servers`` in Hermes's config.yaml, so Hermes starts ``cra mcp`` and offers
  its tools to the model (they show up as mcp__cra__repo_map, mcp__cra__blast_radius, ...)
* a skill that teaches the loop: map, blast radius, test first, change, check the diff

``cra hermes install`` does both. config.yaml is edited as text, so comments and every other
setting stay exactly as they were, and the previous file is kept next to it as config.yaml.bak-cra.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile

SERVER_NAME = "cra"
SKILL_NAME = "coderepoanalyzer"
SKILL_DIR = ("skills", "software-development", SKILL_NAME)
BACKUP_SUFFIX = ".bak-cra"
INSTALL_DOCS = "https://hermesagent.com/docs/getting-started/installation"

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_TOP_KEY = re.compile(r"^mcp_servers[ \t]*:(.*)$")
_EMPTY_VALUES = ("", "{}", "null", "Null", "NULL", "~")


# ---------------------------------------------------------------------- locations
def hermes_home(explicit=None) -> str:
    """Where Hermes keeps config and skills: --home, then $HERMES_HOME, then the platform default."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(os.path.expandvars(env)))
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "hermes")
    return os.path.join(os.path.expanduser("~"), ".hermes")


def skill_text() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills", SKILL_NAME, "SKILL.md")
    with open(path, encoding="utf8") as fh:
        return fh.read()


# Hermes starts the server inside the repository being worked on. The command must therefore never
# let Python look for modules in the current directory, or a file in that repository could be
# imported in place of this package or of a standard module.
_SHIM = "import sys; sys.path[:1] == [''] and sys.path.pop(0); from coderepoanalyzer.cli import main; sys.exit(main())"
_LAUNCHERS = ("cra.exe", "cra") if os.name == "nt" else ("cra",)


def launcher_path():
    """The installed `cra` launcher that belongs to this Python, or None. A launcher is the safest
    way to start the server: it imports from its own environment, not from where it is run."""
    folders = []
    argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if os.path.basename(argv0).lower() in ("cra", "cra.exe"):
        folders.append(os.path.dirname(argv0))             # the launcher that is running right now
    if sys.executable:
        folders.append(os.path.dirname(os.path.abspath(sys.executable)))
    for scheme in (None, "%s_user" % os.name):
        try:
            folders.append(sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts"))
        except (KeyError, ValueError):
            pass
    for folder in folders:
        for name in _LAUNCHERS:
            path = os.path.join(folder, name) if folder else None
            if path and os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def server_command(python=None) -> list:
    """How to start the tool server: the launcher if there is one, else this Python in a mode that
    keeps the current directory off its import path."""
    if python is None:
        path = launcher_path()
        if path:
            return [path, "mcp"]
        python = sys.executable or "python3"
        if sys.version_info >= (3, 11):
            return [python, "-P", "-m", "coderepoanalyzer", "mcp"]
        return [python, "-c", _SHIM, "mcp"]
    return [python, "-c", _SHIM, "mcp"]                    # another Python: its version is not known here


def server_entry(repo=None, python=None) -> dict:
    """The entry for Hermes's config.yaml."""
    cmd = server_command(python)
    if repo:
        cmd += ["--repo", os.path.abspath(os.path.expanduser(repo))]
    return {"command": cmd[0], "args": cmd[1:], "enabled": True}


# ---------------------------------------------------------------------- config.yaml as text
def entry_lines(name, entry, indent="  ") -> list:
    inner = indent * 2
    return [
        "%s%s:" % (indent, name),
        "%scommand: %s" % (inner, json.dumps(entry["command"])),          # a JSON string is a valid YAML string
        "%sargs: [%s]" % (inner, ", ".join(json.dumps(a) for a in entry["args"])),
        "%senabled: true" % inner,
    ]


def snippet(name, entry) -> str:
    return "\n".join(["mcp_servers:"] + entry_lines(name, entry)) + "\n"


def _is_filler(line) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _indent_of(line) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def _locate(lines, name):
    """Find the mcp_servers block. Returns a dict describing it, or {"manual": reason}."""
    tops = [i for i, ln in enumerate(lines) if _TOP_KEY.match(ln)]
    if not tops:
        return {"key": None}
    if len(tops) > 1:
        return {"manual": "mcp_servers appears more than once"}
    i = tops[0]
    rest = _TOP_KEY.match(lines[i]).group(1).strip()
    comment = ""
    if rest.startswith("#"):
        rest, comment = "", rest
    elif " #" in rest:
        rest, comment = rest.split(" #", 1)[0].strip(), "#" + rest.split(" #", 1)[1]
    if rest not in _EMPTY_VALUES:
        return {"manual": "mcp_servers is written on one line"}
    end = i + 1
    while end < len(lines) and (_is_filler(lines[end]) or lines[end][:1] in (" ", "\t")):
        end += 1
    children = [k for k in range(i + 1, end) if not _is_filler(lines[k])]
    if rest and children:
        return {"manual": "mcp_servers has both an inline value and nested lines"}
    indent = "  "
    if children:
        indent = _indent_of(lines[children[0]])
        first = lines[children[0]].strip()
        if "\t" in indent or first.startswith(("- ", "{", "[", "&", "*", "!")) or first == "-":
            return {"manual": "mcp_servers is not a plain block of named servers"}
    info = {"key": i, "end": end, "indent": indent, "inline": rest, "comment": comment, "entry": None}
    pattern = re.compile(r"^(?:%s|\"%s\"|'%s')[ \t]*:" % (re.escape(name), re.escape(name), re.escape(name)))
    for k in children:
        if _indent_of(lines[k]) == indent and pattern.match(lines[k].strip()):
            stop = k + 1
            while stop < end and (_is_filler(lines[stop]) or len(_indent_of(lines[stop])) > len(indent)):
                stop += 1
            while stop > k + 1 and _is_filler(lines[stop - 1]):       # leave trailing comments to what follows
                stop -= 1
            info["entry"] = (k, stop)
            break
    return info


def _join(lines, newline) -> str:
    return newline.join(lines) + newline


def _is_ours(lines) -> bool:
    """Does this config entry start this package (as a module, or through the cra command)?"""
    return any("coderepoanalyzer" in ln or re.search(r"command\s*:\s*[\"']?(?:.*[/\\])?cra(?:\.exe)?[\"']?\s*$", ln)
               for ln in lines)


def merge_config(text, name, entry, force=False):
    """(new_text, status). status: added | unchanged | updated | differs | manual:<reason>.

    ``differs``: an entry with this name exists and says something else; it is replaced only with force.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    at = _locate(lines, name)
    if "manual" in at:
        return text, "manual:" + at["manual"]
    if at["key"] is None:
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        lines += ["mcp_servers:"] + entry_lines(name, entry)
        return _join(lines, newline), "added"
    block = entry_lines(name, entry, at["indent"])
    if at["entry"] is not None:
        k, stop = at["entry"]
        if [ln.rstrip() for ln in lines[k:stop]] == block:
            return text, "unchanged"
        if not force:
            return text, "differs"
        lines[k:stop] = block
        return _join(lines, newline), "updated"
    if at["inline"]:                                   # "mcp_servers: {}" becomes a block
        lines[at["key"]] = "mcp_servers:" + ("  " + at["comment"] if at["comment"] else "")
    lines[at["key"] + 1:at["key"] + 1] = block
    return _join(lines, newline), "added"


def remove_entry(text, name):
    """(new_text, status). status: removed | absent | foreign | manual:<reason>.

    ``foreign``: an entry with this name exists but does not start this package, so it is left alone.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    at = _locate(lines, name)
    if "manual" in at:
        return text, "manual:" + at["manual"]
    if at["key"] is None or at["entry"] is None:
        return text, "absent"
    k, stop = at["entry"]
    if not _is_ours(lines[k:stop]):
        return text, "foreign"
    del lines[k:stop]
    if not any(not _is_filler(lines[j]) for j in range(at["key"] + 1, at["end"] - (stop - k))):
        lines[at["key"]] = "mcp_servers: {}" + ("  " + at["comment"] if at["comment"] else "")
    return _join(lines, newline), "removed"


def _verified(old_text, new_text, name, entry) -> bool:
    """With PyYAML at hand, prove the edit did exactly one thing. Without it, trust the careful text edit."""
    try:
        import yaml
    except ImportError:
        return True
    try:
        old = yaml.safe_load(old_text) if old_text.strip() else {}
        new = yaml.safe_load(new_text)
    except yaml.YAMLError:
        return False
    old = {} if old is None else old
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    old_servers, new_servers = old.get("mcp_servers") or {}, new.get("mcp_servers") or {}
    if not isinstance(old_servers, dict) or not isinstance(new_servers, dict):
        return False
    if entry is None:
        if name in new_servers:
            return False
    elif new_servers.get(name) != entry:
        return False
    others = lambda d: {k: v for k, v in d.items() if k != name}                    # noqa: E731
    rest = lambda d: {k: v for k, v in d.items() if k != "mcp_servers"}              # noqa: E731
    return others(old_servers) == others(new_servers) and rest(old) == rest(new)


def _write(path, text, backup=None):
    """Replace ``path`` in one step, keeping its permissions; optionally keep the old content as a backup."""
    if backup and os.path.exists(path):
        shutil.copy2(path, backup)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cra-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf8", newline="") as fh:
            fh.write(text)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read(path) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf8", newline="") as fh:
        return fh.read()


# ---------------------------------------------------------------------- commands
def _paths(home):
    skill_dir = os.path.join(home, *SKILL_DIR)
    return os.path.join(home, "config.yaml"), skill_dir, os.path.join(skill_dir, "SKILL.md")


def install(home=None, name=SERVER_NAME, repo=None, force=False, dry_run=False, python=None) -> dict:
    if not _NAME.match(name):
        raise ValueError("server name must be letters, digits, - or _ (got %r)" % name)
    home = hermes_home(home)
    config_path, _, skill_path = _paths(home)
    entry = server_entry(repo=repo, python=python)
    report = {"home": home, "home_exists": os.path.isdir(home), "name": name, "entry": entry,
              "snippet": snippet(name, entry), "config_path": config_path, "skill_path": skill_path,
              "dry_run": dry_run, "config": None, "skill": None, "backup": None}
    if not report["home_exists"]:
        return report
    wanted = skill_text()
    current = _read(skill_path) if os.path.exists(skill_path) else None
    report["skill"] = "unchanged" if current == wanted else ("installed" if current is None else "updated")
    old = _read(config_path)
    new, status = merge_config(old, name, entry, force=force)
    if status in ("added", "updated") and not _verified(old, new, name, entry):
        new, status = old, "manual:the edited file did not read back as expected"
    report["config"] = status
    if dry_run:
        return report
    if report["skill"] != "unchanged":
        if current is not None:
            _write(skill_path + ".bak", current)           # a skill edited by hand or by Hermes is not lost
        _write(skill_path, wanted)
    if status in ("added", "updated"):
        backup = config_path + BACKUP_SUFFIX if os.path.exists(config_path) else None
        _write(config_path, new, backup=backup)
        report["backup"] = backup
    return report


def uninstall(home=None, name=SERVER_NAME, dry_run=False) -> dict:
    home = hermes_home(home)
    config_path, skill_dir, skill_path = _paths(home)
    report = {"home": home, "home_exists": os.path.isdir(home), "name": name, "config_path": config_path,
              "skill_path": skill_path, "dry_run": dry_run, "config": None, "skill": None, "backup": None}
    if not report["home_exists"]:
        return report
    report["skill"] = "removed" if os.path.exists(skill_path) else "absent"
    old = _read(config_path)
    new, status = remove_entry(old, name)
    if status == "removed" and not _verified(old, new, name, None):
        new, status = old, "manual:the edited file did not read back as expected"
    report["config"] = status
    if dry_run:
        return report
    if report["skill"] == "removed":
        os.unlink(skill_path)
        for extra in (skill_path + ".bak",):
            if os.path.exists(extra):
                os.unlink(extra)
        try:
            os.rmdir(skill_dir)                          # only if nothing else was put there
        except OSError:
            pass
    if status == "removed":
        _write(config_path, new, backup=config_path + BACKUP_SUFFIX)
        report["backup"] = config_path + BACKUP_SUFFIX
    return report


def status(home=None, name=SERVER_NAME) -> dict:
    home = hermes_home(home)
    config_path, _, skill_path = _paths(home)
    report = {"home": home, "home_exists": os.path.isdir(home), "name": name, "config_path": config_path,
              "skill_path": skill_path, "skill": "absent", "config": "absent", "entry_text": None}
    if not report["home_exists"]:
        return report
    if os.path.exists(skill_path):
        report["skill"] = "current" if _read(skill_path) == skill_text() else "differs"
    lines = _read(config_path).splitlines()
    at = _locate(lines, name)
    if "manual" in at:
        report["config"] = "manual:" + at["manual"]
    elif at.get("entry"):
        k, stop = at["entry"]
        report["config"] = "present"
        report["entry_text"] = "\n".join(lines[k:stop])
    return report


# ---------------------------------------------------------------------- what the person reads
def manual_command(name, entry) -> str:
    return "hermes mcp add %s -- %s" % (name, " ".join(_shell(a) for a in [entry["command"]] + entry["args"]))


def _shell(arg) -> str:
    return arg if re.match(r"^[A-Za-z0-9_@%+=:,./\\-]+$", arg) else '"%s"' % arg.replace('"', '\\"')


def render_install(r) -> str:
    out = ["Hermes home: %s" % r["home"]]
    if not r["home_exists"]:
        out += ["  not found. Install Hermes Agent first (%s)," % INSTALL_DOCS,
                "  or point at its data folder with --home (or the HERMES_HOME variable).", "",
                "For reference, this is the entry Hermes needs in config.yaml:", "", r["snippet"]]
        return "\n".join(out)
    doing = "would be " if r["dry_run"] else ""
    skill_word = {"installed": doing + "installed", "updated": doing + "updated (old copy kept as SKILL.md.bak)",
                  "unchanged": "already up to date"}[r["skill"]]
    out.append("skill:  %s  -> %s" % (skill_word, r["skill_path"]))
    cfg = r["config"]
    if cfg in ("added", "updated"):
        line = "config: mcp_servers.%s %s%s  -> %s" % (r["name"], doing, cfg, r["config_path"])
        if r["backup"]:
            line += "\n        previous file kept as %s" % os.path.basename(r["backup"])
        out.append(line)
    elif cfg == "unchanged":
        out.append("config: mcp_servers.%s already registered  -> %s" % (r["name"], r["config_path"]))
    elif cfg == "differs":
        out += ["config: mcp_servers.%s already exists with different settings and was left alone." % r["name"],
                "        Run again with --force to replace it, or use --name to register under another name."]
    else:
        out += ["config: not changed (%s)." % cfg.split(":", 1)[1],
                "        Add the server yourself with:", "", "  " + manual_command(r["name"], r["entry"]), "",
                "        or put this in %s:" % r["config_path"], "", r["snippet"].rstrip()]
    if r["dry_run"]:
        out += ["", "Nothing was written (--dry-run). The entry:", "", r["snippet"].rstrip()]
    elif cfg in ("added", "updated", "unchanged"):
        out += ["", "Next:",
                "  hermes mcp test %s        check that Hermes reaches the server and sees its tools" % r["name"],
                "  cd <your repo> && hermes   then ask, for example: \"map this repo\" or",
                "                             \"what breaks if I change OrderService.place_order?\"",
                "  /reload mcp                in a session that was already open"]
    return "\n".join(out)


def render_uninstall(r) -> str:
    out = ["Hermes home: %s" % r["home"]]
    if not r["home_exists"]:
        return "\n".join(out + ["  not found; nothing to remove."])
    doing = "would be " if r["dry_run"] else ""
    out.append("skill:  %s" % ({"removed": doing + "removed", "absent": "was not installed"}[r["skill"]]))
    cfg = r["config"]
    if cfg == "removed":
        kept = "" if r["dry_run"] else " (previous file kept as %s)" % os.path.basename(r["config_path"] + BACKUP_SUFFIX)
        out.append("config: mcp_servers.%s %sremoved%s" % (r["name"], doing, kept))
    elif cfg == "absent":
        out.append("config: mcp_servers.%s was not registered" % r["name"])
    elif cfg == "foreign":
        out.append("config: mcp_servers.%s does not start coderepoanalyzer, so it was left alone" % r["name"])
    else:
        out += ["config: not changed (%s)." % cfg.split(":", 1)[1], "        Remove it with: hermes mcp remove %s" % r["name"]]
    return "\n".join(out)


def render_status(r) -> str:
    out = ["Hermes home: %s%s" % (r["home"], "" if r["home_exists"] else "  (not found)")]
    if not r["home_exists"]:
        return "\n".join(out)
    out.append("skill:  %s" % {"current": "installed, up to date", "differs": "installed, differs from this version "
                               "(cra hermes install updates it)", "absent": "not installed"}[r["skill"]])
    if r["config"] == "present":
        out += ["config: mcp_servers.%s is registered:" % r["name"], r["entry_text"]]
    elif r["config"] == "absent":
        out.append("config: mcp_servers.%s is not registered (cra hermes install adds it)" % r["name"])
    else:
        out.append("config: could not be read as a plain block (%s)" % r["config"].split(":", 1)[1])
    return "\n".join(out)
