"""cra chat against local stand-ins for the three model APIs: the wire format sent, the tool loop, the guards."""
import io
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from coderepoanalyzer import chat
from coderepoanalyzer.cli import main
from conftest import copy_fixture


class Fake:
    """A scripted model endpoint. Records every request; answers with the next scripted reply."""

    def __init__(self, replies):
        self.replies, self.seen = list(replies), []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                status, reply = fake.replies.pop(0)
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def root(tmp_path):
    return copy_fixture("py_shop", tmp_path)


@pytest.fixture
def fake():
    made = []

    def make(replies):
        made.append(Fake(replies))
        return made[-1]
    yield make
    for f in made:
        f.close()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path_factory):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_VERSION", "OPENAI_API_KEY", "OPENAI_BASE_URL",
              "AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION",
              "AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "CRA_CHAT_PROVIDER", "CRA_CHAT_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(chat.time, "sleep", lambda s: None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))      # never the real saved key
    monkeypatch.setenv("APPDATA", os.environ["XDG_CONFIG_HOME"])


def test_anthropic_tool_round_trip(root, fake, monkeypatch, capsys):
    thinking = {"type": "thinking", "thinking": "", "signature": "sig-abc"}
    use = {"type": "tool_use", "id": "toolu_1", "name": "blast_radius", "input": {"symbols": ["apply_tax"]}}
    f = fake([(200, {"content": [thinking, {"type": "text", "text": "Checking."}, use], "stop_reason": "tool_use"}),
              (200, {"content": [{"type": "text", "text": "order_total must be tested."}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-123")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "-q", "what breaks if I change apply_tax?"]) == 0
    out, err = capsys.readouterr()
    assert "Checking." in out and "order_total must be tested." in out and "blast_radius(symbols=" in err
    first, second = f.seen
    assert first["path"] == "/v1/messages" and first["headers"]["x-api-key"] == "sk-test-123"
    assert first["headers"]["anthropic-version"] == chat.ANTHROPIC_VERSION
    body = first["body"]
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] > 0 and "read-only" in body["system"]
    assert not {"temperature", "top_p", "top_k"} & set(body)
    names = [t["name"] for t in body["tools"]]
    assert names == ["repo_map", "find_symbol", "explain_symbol", "blast_radius", "diff_impact", "read_file", "search_text"]
    assert all(set(t) == {"name", "description", "input_schema"} for t in body["tools"])
    assert body["messages"] == [{"role": "user", "content": "what breaks if I change apply_tax?"}]
    msgs = second["body"]["messages"]
    assert msgs[1] == {"role": "assistant", "content": [thinking, {"type": "text", "text": "Checking."}, use]}   # echoed unchanged
    result = msgs[2]["content"]
    assert msgs[2]["role"] == "user" and [r["type"] for r in result] == ["tool_result"]
    assert result[0]["tool_use_id"] == "toolu_1" and result[0]["is_error"] is False and "## Must test" in result[0]["content"]
    assert "sk-test-123" not in out + err


def test_openai_compatible_round_trip_and_bad_arguments(root, fake, monkeypatch, capsys):
    call = {"id": "call_1", "type": "function", "function": {"name": "find_symbol", "arguments": "{\"query\": \"apply_tax\"}"}}
    bad = {"id": "call_2", "type": "function", "function": {"name": "repo_map", "arguments": "{not json"}}
    f = fake([(200, {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call, bad]}, "finish_reason": "tool_calls"}]}),
              (200, {"choices": [{"message": {"role": "assistant", "content": "It is in shop/pricing.py."}, "finish_reason": "stop"}]})])
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    assert main(["chat", "-C", root, "--base-url", f.url + "/v1", "--model", "my-model", "-q", "where is apply_tax?"]) == 0
    assert "It is in shop/pricing.py." in capsys.readouterr().out
    first, second = f.seen
    assert first["path"] == "/v1/chat/completions" and first["headers"]["authorization"] == "Bearer sk-openai"
    body = first["body"]
    assert body["model"] == "my-model" and body["messages"][0]["role"] == "system"
    assert body["tools"][0] == {"type": "function", "function": {"name": "repo_map", "description": body["tools"][0]["function"]["description"],
                                                                 "parameters": body["tools"][0]["function"]["parameters"]}}
    msgs = second["body"]["messages"]
    assert msgs[2]["tool_calls"] == [call, bad]
    assert msgs[3]["role"] == "tool" and msgs[3]["tool_call_id"] == "call_1" and "shop.pricing.apply_tax" in msgs[3]["content"]
    assert msgs[4]["tool_call_id"] == "call_2" and msgs[4]["content"].startswith("ERROR: the arguments were not valid JSON")


def test_local_endpoint_needs_no_key_but_needs_a_model(root, fake, monkeypatch, capsys):
    f = fake([(200, {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]})])
    monkeypatch.setenv("OPENAI_BASE_URL", f.url + "/v1")
    with pytest.raises(SystemExit):
        main(["chat", "-C", root, "-q", "hi"])
    assert "needs a model name" in capsys.readouterr().err
    assert main(["chat", "-C", root, "-q", "hi", "--model", "llama"]) == 0
    assert "authorization" not in f.seen[0]["headers"]


def test_bedrock_converse_with_an_api_key(root, fake, monkeypatch, capsys):
    use = {"toolUse": {"toolUseId": "tu_1", "name": "explain_symbol", "input": {"symbol": "plase_order"}}}
    f = fake([(200, {"output": {"message": {"role": "assistant", "content": [{"text": "Looking."}, use]}}, "stopReason": "tool_use"}),
              (200, {"output": {"message": {"role": "assistant", "content": [{"text": "No such symbol."}]}}, "stopReason": "end_turn"})])
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-key")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", f.url)
    assert main(["chat", "-C", root, "--model", "us.anthropic.claude-sonnet-5-5:0", "-q", "explain plase_order"]) == 0
    assert "No such symbol." in capsys.readouterr().out
    first, second = f.seen
    assert first["path"] == "/model/us.anthropic.claude-sonnet-5-5%3A0/converse"
    assert first["headers"]["authorization"] == "Bearer bedrock-key"
    body = first["body"]
    assert body["messages"] == [{"role": "user", "content": [{"text": "explain plase_order"}]}]
    assert body["system"][0]["text"].startswith("You are a code analyst") and body["inferenceConfig"]["maxTokens"] > 0
    spec = body["toolConfig"]["tools"][0]["toolSpec"]
    assert spec["name"] == "repo_map" and spec["inputSchema"]["json"]["type"] == "object"
    result = second["body"]["messages"][2]["content"][0]["toolResult"]
    assert result["toolUseId"] == "tu_1" and result["status"] == "error" and "no symbol or file matches" in result["content"][0]["text"]


def test_provider_choice_and_setup_help(root, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        main(["chat", "-C", root, "-q", "hi"])
    err = capsys.readouterr().err
    assert "no model access found" in err and "ANTHROPIC_API_KEY" in err and "cra chat --login" in err
    assert chat.pick_provider(env={"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "b"}) == "anthropic"
    assert chat.pick_provider(env={"OPENAI_BASE_URL": "http://x/v1"}) == "openai"
    assert chat.pick_provider(env={"AWS_PROFILE": "dev"}) == "bedrock"
    assert chat.pick_provider("openai", env={"ANTHROPIC_API_KEY": "a"}) == "openai"
    with pytest.raises(chat.ChatError):
        chat.pick_provider(env={"CRA_CHAT_PROVIDER": "skynet"})


def test_errors_are_readable_retried_and_never_show_the_key(root, fake, monkeypatch, capsys):
    f = fake([(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}}),
              (200, {"content": [{"type": "text", "text": "fine"}], "stop_reason": "end_turn"}),
              (401, {"error": {"type": "authentication_error", "message": "invalid x-api-key"}})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-zzz")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "-q", "hi"]) == 0 and len(f.seen) == 2          # the overload was retried
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["chat", "-C", root, "-q", "hi"])
    err = capsys.readouterr().err
    assert "answered 401: invalid x-api-key" in err and "sk-secret-zzz" not in err
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    with pytest.raises(SystemExit):
        main(["chat", "-C", root, "-q", "hi"])
    assert "cannot reach 127.0.0.1:9" in capsys.readouterr().err


def test_tool_rounds_are_limited_and_truncation_is_reported(root, fake, monkeypatch, capsys):
    loop = (200, {"content": [{"type": "tool_use", "id": "t", "name": "find_symbol", "input": {"query": "Order"}}], "stop_reason": "tool_use"})
    f = fake([loop] * 3 + [(200, {"content": [{"type": "text", "text": "partial"}], "stop_reason": "max_tokens"})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "-q", "loop", "--max-steps", "3"]) == 0
    assert "stopped after 3 tool rounds" in capsys.readouterr().out
    assert main(["chat", "-C", root, "-q", "long"]) == 0
    assert "partial" in capsys.readouterr().out.replace("\n", " ") and True


def test_read_file_stays_inside_the_repo_and_away_from_secrets(root, tmp_path):
    (tmp_path / "outside.txt").write_text("private")
    for name in (".env", ".env.local", "server.pem", "id_rsa", "credentials.json"):
        open("%s/%s" % (root, name), "w").write("TOKEN=abc")
    text, failed = chat.read_file(root, {"path": "shop/pricing.py", "start_line": 1, "end_line": 5})
    assert not failed and text.startswith("shop/pricing.py\n    1  ") and "[lines 1-5 of" in text
    for path in ("../outside.txt", str(tmp_path / "outside.txt"), ".env", ".env.local", "server.pem", "id_rsa",
                 "credentials.json", ".git/config"):
        text, failed = chat.read_file(root, {"path": path})
        assert failed and "abc" not in text and "private" not in text, path
    assert chat.read_file(root, {"path": "nope.py"})[1] and chat.read_file(root, {})[1]
    big = "\n".join("x = %d" % i for i in range(2000))
    open(root + "/big.py", "w").write(big)
    text, _ = chat.read_file(root, {"path": "big.py", "end_line": 5000})
    assert "[lines 1-%d of 2000]" % chat.READ_LINES in text


def test_tools_are_bound_to_the_chat_repository(root, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "a.py").write_text("def secret_plan():\n    pass\n")
    tools = chat.Tools(root, jobs=1)
    text, failed = tools.call("find_symbol", {"query": "secret_plan", "repo": str(other)})
    assert "no symbol matches" in text                                       # the repo argument is ignored
    assert tools.call("rm_rf", {})[1] and tools.call("repo_map", [])[1]
    assert [s["name"] for s in tools.specs][-2:] == ["read_file", "search_text"]


def test_interactive_session_reset_and_recovery(root, fake, monkeypatch):
    f = fake([(200, {"content": [{"type": "text", "text": "first answer"}], "stop_reason": "end_turn"}),
              (500, {"error": {"message": "boom"}}), (500, {"error": {"message": "boom"}}), (500, {"error": {"message": "boom"}}),
              (200, {"content": [{"type": "text", "text": "after reset"}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    typed = iter(["one", "two", "/reset", "three", "/exit"])
    out, err = io.StringIO(), io.StringIO()
    assert chat.run(root, question=None, out=out, err=err, read=lambda prompt: next(typed)) == 0
    assert "first answer" in out.getvalue() and "after reset" in out.getvalue()
    assert "answered 500: boom" in err.getvalue() and "Read-only" in err.getvalue()
    assert f.seen[1]["body"]["messages"][-1] == {"role": "user", "content": "two"}
    assert f.seen[-1]["body"]["messages"] == [{"role": "user", "content": "three"}]   # failed turn dropped, then reset


# ---------------------------------------------------------------------- --write: edits and test runs, each approved
def writer(root, answers):
    shown, asked = [], []
    replies = iter(answers)

    def confirm(question):
        asked.append(question)
        return next(replies)
    return chat.Tools(root, jobs=1, write=True, confirm=confirm, show=shown.append), shown, asked


def read(root, rel):
    with open("%s/%s" % (root, rel), newline="") as fh:
        return fh.read()


def test_read_only_chat_has_no_write_tools(root):
    tools = chat.Tools(root, jobs=1)
    assert not {"edit_file", "write_file", "run_tests"} & {s["name"] for s in tools.specs}
    text, failed = tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 9"})
    assert failed and "unknown tool" in text and "TAX_RATE = 0.2" in read(root, "shop/pricing.py")


def test_edit_is_shown_then_applied_only_on_yes(root):
    tools, shown, asked = writer(root, ["n", "use 0.3 instead", "y"])
    args = {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 0.25"}
    text, failed = tools.call("edit_file", args)
    assert failed and "declined" in text and "TAX_RATE = 0.2\n" in read(root, "shop/pricing.py")
    assert "-TAX_RATE = 0.2" in shown[0] and "+TAX_RATE = 0.25" in shown[0] and "apply this edit to shop/pricing.py?" in asked[0]
    text, failed = tools.call("edit_file", args)
    assert failed and text.endswith("said: use 0.3 instead")                  # the person's words reach the model
    text, failed = tools.call("edit_file", args)
    assert not failed and text == "applied to shop/pricing.py" and "TAX_RATE = 0.25\n" in read(root, "shop/pricing.py")
    # the analyzer sees the edit straight away
    out, failed = tools.call("diff_impact", {})
    assert "needs a git repository" in out or "TAX_RATE" in out


def test_edit_must_match_exactly_once_and_keeps_line_endings(root):
    tools, shown, asked = writer(root, ["y"])
    assert "was not found" in tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "nope()", "new_text": "x"})[0]
    assert "appears" in tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "return", "new_text": "x"})[0]
    assert "same" in tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE", "new_text": "TAX_RATE"})[0] \
        or "appears" in tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE", "new_text": "TAX_RATE"})[0]
    assert "no such file" in tools.call("edit_file", {"path": "shop/new.py", "old_text": "a", "new_text": "b"})[0]
    assert not asked                                                          # nothing reached the person
    with open(root + "/win.py", "w", newline="") as fh:
        fh.write("a = 1\r\nb = 2\r\n")
    text, failed = tools.call("edit_file", {"path": "win.py", "old_text": "a = 1\nb = 2", "new_text": "a = 1\nb = 3"})
    assert not failed and read(root, "win.py") == "a = 1\r\nb = 3\r\n"


def test_all_approves_later_edits_but_never_commands(root):
    tools, shown, asked = writer(root, ["a", "n"])
    assert not tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 0.3"})[1]
    text, failed = tools.call("write_file", {"path": "tests/test_new.py", "content": "def test_x():\n    assert True\n"})
    assert not failed and text == "created tests/test_new.py" and len(asked) == 1
    text, failed = tools.call("run_tests", {"command": "pytest -q tests/test_new.py"})
    assert failed and "declined" in text and len(asked) == 2                  # a test run is always asked


def test_writes_stay_inside_the_repo_and_away_from_secrets(root, tmp_path):
    tools, shown, asked = writer(root, ["y"] * 20)
    open(root + "/.env", "w").write("TOKEN=abc\n")
    for path in ("../evil.py", str(tmp_path / "evil.py"), ".env", ".git/hooks/pre-commit", "deploy.pem", ".cra/x.py", "."):
        for name, extra in (("write_file", {"content": "x"}), ("edit_file", {"old_text": "TOKEN=abc", "new_text": "x"})):
            text, failed = tools.call(name, dict(extra, path=path))
            assert failed and "refused" in text, (name, path, text)
    assert not asked and not (tmp_path / "evil.py").exists() and read(root, ".env") == "TOKEN=abc\n"
    import os
    if hasattr(os, "symlink"):
        os.symlink(str(tmp_path), root + "/link")
        assert "outside the repository" in tools.call("write_file", {"path": "link/evil.py", "content": "x"})[0]


def test_only_test_runners_can_be_run(root, monkeypatch):
    for bad in ("rm -rf .", "bash -c 'pytest'", "python -c 'import os'", "python setup.py install", "pytest; rm x",
                "pytest | tee out", "pytest > out.txt", "curl http://x", "pytest $(whoami)", ""):
        assert chat.parse_test_command(bad)[0] is None, bad
    for good in ("pytest -q tests/test_pricing.py", "python -m pytest -k tax", "python3 -m unittest discover",
                 "./mvnw -q test -Dtest=OrderServiceTest", "gradle test", "tox -e py312"):
        assert chat.parse_test_command(good)[0], good
    tools, shown, asked = writer(root, ["y"])
    assert "refused" in tools.call("run_tests", {"command": "rm -rf ."})[0] and not asked


def test_test_runs_report_the_result_and_hide_the_model_keys(root, monkeypatch):
    import sys
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-leak")
    import os
    os.mkdir(root + "/chk")
    open(root + "/chk/test_env.py", "w").write(
        "import os\n\ndef test_no_model_key():\n    assert 'ANTHROPIC_API_KEY' not in os.environ\n\ndef test_fails():\n    assert 1 == 2\n")
    tools, shown, asked = writer(root, ["y", "y"])
    cmd = "%s -m pytest -q chk/test_env.py -p no:cacheprovider" % sys.executable.replace("\\", "/")
    monkeypatch.setattr(chat, "parse_test_command", lambda c: (c.split(), None))   # the interpreter path may not be called "python"
    text, failed = tools.call("run_tests", {"command": cmd})
    assert failed and text.startswith("exit code 1") and "1 failed, 1 passed" in text and "sk-must-not-leak" not in text
    assert shown[0].startswith("$ ") and "(exit code 1)" in shown[1] and "run this in" in asked[0]
    text, failed = tools.call("run_tests", {"command": cmd + " -k no_model_key"})
    assert not failed and text.startswith("exit code 0")


def test_without_a_person_nothing_is_written(root):
    tools = chat.Tools(root, jobs=1, write=True, confirm=None)
    text, failed = tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 1"})
    assert failed and "needs the person's approval" in text and "TAX_RATE = 0.2\n" in read(root, "shop/pricing.py")
    assert tools.call("run_tests", {"command": "pytest -q"})[1]


def test_write_mode_end_to_end_through_the_cli(root, fake, monkeypatch, capsys):
    edit_call = {"type": "tool_use", "id": "t1", "name": "edit_file",
                 "input": {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 0.25"}}
    f = fake([(200, {"content": [edit_call], "stop_reason": "tool_use"}),
              (200, {"content": [{"type": "text", "text": "Tax is now 25%."}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    typed = iter(["raise the tax to 25%", "y", "/exit"])
    out, err = io.StringIO(), io.StringIO()
    assert chat.run(root, out=out, err=err, read=lambda prompt: next(typed), write=True) == 0
    assert "Tax is now 25%." in out.getvalue() and "TAX_RATE = 0.25\n" in read(root, "shop/pricing.py")
    assert "Write mode" in err.getvalue() and "+TAX_RATE = 0.25" in err.getvalue()
    body = f.seen[0]["body"]
    assert body["system"].startswith("You are a careful software engineer")
    assert [t["name"] for t in body["tools"]][-3:] == ["edit_file", "write_file", "run_tests"]
    assert f.seen[1]["body"]["messages"][2]["content"][0]["content"] == "applied to shop/pricing.py"
    # one-shot without a terminal: the edit is refused, the file is untouched
    f2 = fake([(200, {"content": [dict(edit_call, input=dict(edit_call["input"], old_text="TAX_RATE = 0.25", new_text="TAX_RATE = 0.5"))], "stop_reason": "tool_use"}),
               (200, {"content": [{"type": "text", "text": "I could not apply it."}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f2.url)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["chat", "-C", root, "--write", "-q", "set tax to 50%"]) == 0
    assert "TAX_RATE = 0.25\n" in read(root, "shop/pricing.py")
    assert f2.seen[1]["body"]["messages"][2]["content"][0]["is_error"] is True


# ---------------------------------------------------------------------- search, undo, plan, save, usage, check
def test_search_text_covers_what_the_graph_does_not(root):
    open(root + "/settings.yml", "w").write("tax:\n  TAX_RATE: 0.2   # mirrored in pricing.py\n")
    open(root + "/.env", "w").write("TAX_RATE_SECRET=1\n")
    open(root + "/blob.bin", "wb").write(b"\0\1TAX_RATE")
    text, failed = chat.search_text(root, {"query": "tax_rate"})
    assert not failed and "settings.yml:2: TAX_RATE: 0.2" in text and "shop/pricing.py:" in text
    assert ".env" not in text and "blob.bin" not in text
    text, _ = chat.search_text(root, {"query": "TAX_RATE", "glob": "*.yml"})
    assert "settings.yml:2" in text and "shop/pricing.py:" not in text
    assert "stopped at 1 matches" in chat.search_text(root, {"query": "order", "limit": 1})[0]
    assert chat.search_text(root, {"query": "zzz-not-here"})[0].startswith("no match")
    assert chat.search_text(root, {})[1]


def test_undo_restores_edits_and_removes_new_files(root):
    tools, shown, asked = writer(root, ["y", "y", "y"])
    before = read(root, "shop/pricing.py")
    tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 0.3"})
    tools.call("edit_file", {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.3", "new_text": "TAX_RATE = 0.4"})
    tools.call("write_file", {"path": "shop/extra.py", "content": "X = 1\n"})
    import os
    assert tools.undo() == ["shop/extra.py"] and not os.path.exists(root + "/shop/extra.py")
    assert tools.undo() == ["shop/pricing.py"] and "TAX_RATE = 0.3" in read(root, "shop/pricing.py")
    assert tools.undo(everything=True) == ["shop/pricing.py"] and read(root, "shop/pricing.py") == before
    assert tools.undo() == []


def test_session_commands_plan_save_usage_undo(root, fake, monkeypatch, tmp_path):
    edit_call = {"type": "tool_use", "id": "t1", "name": "edit_file",
                 "input": {"path": "shop/pricing.py", "old_text": "TAX_RATE = 0.2", "new_text": "TAX_RATE = 0.25"}}
    usage = {"input_tokens": 100, "output_tokens": 20}
    f = fake([(200, {"content": [{"type": "text", "text": "Plan: touch apply_tax."}], "stop_reason": "end_turn", "usage": usage}),
              (200, {"content": [edit_call], "stop_reason": "tool_use", "usage": usage}),
              (200, {"content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn", "usage": usage}),
              (200, {"content": [{"type": "text", "text": "Understood."}], "stop_reason": "end_turn", "usage": usage})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    saved = tmp_path / "plan.md"
    typed = iter(["/plan", "/plan raise the tax", "do it", "y", "/undo", "/usage", "/save %s" % saved, "/bogus", "ok?", "/exit"])
    out, err = io.StringIO(), io.StringIO()
    assert chat.run(root, out=out, err=err, read=lambda prompt: next(typed), write=True) == 0
    log = err.getvalue()
    assert "usage: /plan <the change" in log and "restored: shop/pricing.py" in log and "unknown command" in log
    assert "tokens so far: in 300, out 60" in log and "[tokens: in 100, out 20]" in log
    assert "TAX_RATE = 0.2\n" in read(root, "shop/pricing.py")                 # the undo put it back
    first = f.seen[0]["body"]["messages"][0]["content"]
    assert first.startswith("Do not edit anything yet. I want to make this change: raise the tax") and "blast radius" in first
    assert "I undid your last edit" in json.dumps(f.seen[3]["body"]["messages"])   # the model is told
    text = saved.read_text()
    assert "# cra chat:" in text and "Plan: touch apply_tax." in text and "## do it" in text and "Done." in text


def test_check_reports_a_working_setup_and_a_model_that_ignores_tools(root, fake, monkeypatch, capsys):
    use = {"type": "tool_use", "id": "t", "name": "find_symbol", "input": {"query": "Order"}}
    f = fake([(200, {"content": [use], "stop_reason": "tool_use", "usage": {"input_tokens": 900, "output_tokens": 30}}),
              (200, {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn", "usage": {"input_tokens": 950, "output_tokens": 2}}),
              (200, {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn"}),
              (200, {"content": [], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "--check"]) == 0
    err = capsys.readouterr().err
    assert "ok: the key works" in err and "tokens in 1850, out 32" in err and "claude-sonnet-5-5" in err
    assert main(["chat", "-C", root, "--check"]) == 1
    assert "did not call a tool" in capsys.readouterr().err
    assert main(["chat", "-C", root, "-q", "hi"]) == 0                         # an empty reply is reported, not sent back
    assert "the model returned nothing" in capsys.readouterr().out


# ---------------------------------------------------------------------- --login / --logout
def test_login_saves_a_private_file_and_chat_uses_it(root, fake, monkeypatch, capsys):
    monkeypatch.setattr(chat.getpass, "getpass", lambda prompt: "  sk-saved-key  ")
    assert main(["chat", "--login"]) == 0
    out, err = capsys.readouterr()
    path = chat.credentials_path()
    assert path in out and "cra chat --check" in out and "plain text" in err and "sk-saved-key" not in out + err
    assert json.load(open(path))["env"] == {"ANTHROPIC_API_KEY": "sk-saved-key", "CRA_CHAT_PROVIDER": "anthropic"}
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    f = fake([(200, {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "-q", "hello"]) == 0
    assert f.seen[0]["headers"]["x-api-key"] == "sk-saved-key"
    assert main(["chat", "--logout"]) == 0 and not os.path.exists(path)
    assert "removed" in capsys.readouterr().out
    assert main(["chat", "--logout"]) == 0 and "no saved key" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["chat", "-C", root, "-q", "hello"])                              # back to needing a key


def test_the_environment_always_wins_over_the_saved_key(root, fake, monkeypatch, capsys):
    chat.login(ask_secret=lambda prompt: "sk-saved")
    f = fake([(200, {"choices": [{"message": {"role": "assistant", "content": "from openai"}, "finish_reason": "stop"}]}),
              (200, {"content": [{"type": "text", "text": "from env key"}], "stop_reason": "end_turn"})])
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")                      # another provider in the environment
    assert main(["chat", "-C", root, "--base-url", f.url + "/v1", "--model", "m", "-q", "hi"]) == 0
    assert f.seen[0]["headers"]["authorization"] == "Bearer sk-env-openai" and "x-api-key" not in f.seen[0]["headers"]
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-anthropic")                # same provider in the environment
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f.url)
    assert main(["chat", "-C", root, "-q", "hi"]) == 0
    assert f.seen[1]["headers"]["x-api-key"] == "sk-env-anthropic"


def test_login_for_other_providers_and_refusals(monkeypatch, capsys):
    chat.login(provider="openai", model="gpt-x", base_url="http://localhost:11434/v1", ask_secret=lambda p: "k1")
    assert chat.load_credentials() == {"OPENAI_API_KEY": "k1", "CRA_CHAT_PROVIDER": "openai", "CRA_CHAT_MODEL": "gpt-x",
                                       "OPENAI_BASE_URL": "http://localhost:11434/v1"}
    chat.login(provider="bedrock", model="some.model-id", ask_secret=lambda p: "k2")
    assert chat.load_credentials()["AWS_BEARER_TOKEN_BEDROCK"] == "k2" and "OPENAI_API_KEY" not in chat.load_credentials()
    with pytest.raises(chat.ChatError):
        chat.login(ask_secret=lambda p: "   ")
    assert chat.load_credentials()["AWS_BEARER_TOKEN_BEDROCK"] == "k2"         # a refused login leaves the old key
    with pytest.raises(chat.ChatError):
        chat.login(provider="skynet", ask_secret=lambda p: "k")
    open(chat.credentials_path(), "w").write("{not json")
    assert chat.load_credentials() == {}                                       # a damaged file is ignored, not fatal
