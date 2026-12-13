"""cra chat against local stand-ins for the three model APIs: the wire format sent, the tool loop, the guards."""
import io
import json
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
def clean_env(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_VERSION", "OPENAI_API_KEY", "OPENAI_BASE_URL",
              "AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION",
              "AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "CRA_CHAT_PROVIDER", "CRA_CHAT_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(chat.time, "sleep", lambda s: None)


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
    assert names == ["repo_map", "find_symbol", "explain_symbol", "blast_radius", "diff_impact", "read_file"]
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
    assert "no model access found" in err and "ANTHROPIC_API_KEY" in err and "never stored" in err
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
    assert [s["name"] for s in tools.specs][-1] == "read_file"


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
