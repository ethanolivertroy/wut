"""Offline checks against the compiled CLI; use only fake, isolated credentials."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


BINARY = Path(os.environ.get(
    "WUT_TEST_BINARY", os.environ.get(
        "WUT_BIN", str(Path(__file__).resolve().parents[1] / "blood/wut")
    )
)).resolve()


class ProviderCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="wut-cli-test-")
        self.addCleanup(self.temporary.cleanup)
        self.environment = {
            "HOME": self.temporary.name,
            "XDG_CONFIG_HOME": self.temporary.name,
            "XDG_CACHE_HOME": self.temporary.name,
            "WUT_NO_UPDATE_CHECK": "1",
            # A regression must not turn a missing-key test into a live request.
            "HTTP_PROXY": "http://127.0.0.1:0",
            "HTTPS_PROXY": "http://127.0.0.1:0",
        }

    def run_cli(self, *args):
        return subprocess.run(
            [str(BINARY), *args], env=self.environment,
            capture_output=True, text=True, timeout=5,
        )

    def test_interactive_cursor_multiline_paste_and_restore(self):
        from test_credential_setup import Terminal

        self.environment["TINFOIL_API_KEY"] = "fixture"
        requests = self.proxy([self.sse({"content": "**Hello** there"})])
        terminal = Terminal(["-m", "tinfoil:gpt-oss-120b"], self.environment)
        self.addCleanup(terminal.close)
        terminal.read_until(b"[?2004h")
        terminal.send("abD\x1b[D\x1b[200~é\nc\x1b[201~\r".encode())
        terminal.read_until(b"Hello")
        terminal.read_until(b"[?2004h", after=terminal.transcript.index(b"Hello"))
        terminal.send(b"\x04")
        code, transcript, restored = terminal.finish()
        self.assertEqual(code, 0, transcript)
        self.assertEqual(restored, terminal.before)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][2]["messages"][-1]["content"], "abé\ncD")

    def test_models_does_not_require_credentials_or_a_valid_config(self):
        path = Path(self.temporary.name) / "invalid.json"
        path.write_text("invalid config")
        self.environment["WUT_CONFIG"] = str(path)
        result = self.run_cli("--models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("groq:openai/gpt-oss-20b", result.stdout)
        self.assertIn("GROQ_API_KEY", result.stdout)
        self.assertIn("CEREBRAS_API_KEY", result.stdout)
        self.assertIn("deepseek/deepseek-v4.1-flash-1017-fast", result.stdout)
        self.assertIn("deepseek/deepseek-v4.1-flash-1017-ultrafast", result.stdout)
        self.assertIn("AI_GATEWAY_API_KEY", result.stdout)
        self.assertIn("tinfoil:gpt-oss-120b", result.stdout)
        self.assertIn("tinfoil:gemma4-31b", result.stdout)
        self.assertIn("TINFOIL_API_KEY", result.stdout)
        self.assertIn("opencode:deepseek-v4.1-flash-fast", result.stdout)
        self.assertIn("OPENCODE_API_KEY", result.stdout)
        self.assertIn("opencode-go:deepseek-v4.1-flash-fast\tOpenCode Go\tOPENCODE_GO_API_KEY", result.stdout)
        self.assertNotIn("opencode-go:deepseek-v4.1-flash-ultra-fast", result.stdout)
        self.assertNotIn("gemma-4-31b", result.stdout)

    def proxy(self, responses):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers["Authorization"], body))
                response = responses.pop(0) if responses else (500, {}, "")
                if response is None:
                    self.close_connection = True
                    return
                status, headers, content = response
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(content.encode())))
                self.end_headers()
                self.wfile.write(content.encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def close():
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

        self.addCleanup(close)
        self.environment["TINFOIL_PROXY_PORT"] = str(server.server_port)
        return requests

    @staticmethod
    def sse(*deltas):
        content = "".join(
            "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"
            for delta in deltas
        ) + "data: [DONE]\n\n"
        return 200, {"Content-Type": "text/event-stream"}, content

    def test_triage_retries_rate_limit_then_removes_unneeded_tools(self):
        requests = self.proxy([
            (429, {"Retry-After-Ms": "1"}, "{}"),
            (200, {}, json.dumps({"answers": {
                "needs_workspace_files": {"type": "noul", "noul": 0.1},
            }})),
            self.sse({"content": "Answer"}),
        ])
        self.environment.update({
            "TINFOIL_API_KEY": "fixture",
            "TYPESAFE_API_KEY": "triage",
            "TYPESAFE_BASE_URL": "http://127.0.0.1:" + self.environment["TINFOIL_PROXY_PORT"],
        })
        result = self.run_cli("-m", "tinfoil:gpt-oss-120b", "what is git?")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([r[0] for r in requests], [
            "/v1/systemone", "/v1/systemone", "/v1/chat/completions",
        ])
        self.assertEqual(requests[0][1], "Bearer triage")
        self.assertFalse(requests[-1][2].get("tools"))

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_failed_answer_output_does_not_commit_session(self):
        self.proxy([self.sse({"content": "Cannot write this"})])
        self.environment["TINFOIL_API_KEY"] = "fixture"
        with open("/dev/full", "wb") as full:
            result = subprocess.run(
                [str(BINARY), "-m", "tinfoil:gpt-oss-120b", "hello"],
                stdout=full, stderr=subprocess.PIPE, env=self.environment, timeout=5,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no saved session", self.run_cli("-c", "hello").stderr)

    def test_tinfoil_streams_and_uses_tools_without_environment_http_proxy(self):
        requests = self.proxy([
            self.sse({"reasoning": "private thinking"}, {"tool_calls": [{
                "index": 0, "id": "listing", "function": {"name": "ls", "arguments": "{}"},
            }]}),
            self.sse({"reasoning": "private final reasoning"}, {"content": "Local proxy "}, {"content": "answer."}),
            self.sse({"content": "Continued answer."}),
        ])
        # Other providers' keys must not reach the proxy.
        self.environment.update({
            "TINFOIL_API_KEY": "fake-tinfoil-secret",
            "CEREBRAS_API_KEY": "fake-cerebras-secret",
        })
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "list the files")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Local proxy answer.", result.stdout)
        self.assertNotIn("private thinking", result.stdout + result.stderr)
        self.assertEqual(len(requests), 2)
        for path, authorization, body in requests:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(authorization, "Bearer fake-tinfoil-secret")
            self.assertEqual(body["model"], "gpt-oss-120b")
            self.assertEqual(body["reasoning_effort"], "low")
            self.assertTrue(body["stream"])
            self.assertIn("tools", body)
            self.assertNotIn("include_reasoning", body)
        assistant, tool = requests[1][2]["messages"][-2:]
        self.assertEqual(assistant["reasoning"], "private thinking")
        self.assertEqual(tool["role"], "tool")
        self.assertEqual(tool["tool_call_id"], "listing")
        result = self.run_cli("-c", "what next?")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Continued answer.", result.stdout)
        self.assertNotIn("private final reasoning", result.stdout + result.stderr)
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[2][2]["model"], "gpt-oss-120b")
        self.assertEqual(requests[2][1], "Bearer fake-tinfoil-secret")
        self.assertEqual(requests[2][2]["messages"][-2]["reasoning"], "private final reasoning")

    def test_tool_reads_are_confined_and_disable_later_search(self):
        def call(index, name, **args):
            return {"index": index, "id": str(index), "function": {
                "name": name, "arguments": json.dumps(args),
            }}

        requests = self.proxy([
            self.sse({"tool_calls": [
                call(0, "read", path="note.txt"),
                call(1, "grep", pattern="n[e]+dle", glob="*.txt"),
                call(2, "find", pattern="*.txt"),
                call(3, "read", path="link.txt"),
                call(4, "read", path=".env"),
                call(5, "web_search", query="should be blocked"),
            ]}),
            self.sse({"content": "Done."}),
        ])
        self.environment.update(TINFOIL_API_KEY="fixture", EXA_API_KEY="fake")
        root = Path(self.temporary.name)
        workspace = root / "example"
        workspace.mkdir()
        (workspace / "note.txt").write_text("needle")
        (workspace / ".env").write_text("private-fixture")
        (root / "outside").write_text("private-fixture")
        (workspace / "link.txt").symlink_to(root / "outside")
        result = subprocess.run(
            [str(BINARY), "-m", "tinfoil:gpt-oss-120b", "check this project"],
            cwd=workspace, env=self.environment, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 2)
        results = [m["content"] for m in requests[1][2]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(results), 6)
        self.assertIn("needle", results[0])
        self.assertIn("note.txt:1:needle", results[1])
        self.assertIn("note.txt", results[2])
        self.assertNotIn("private-fixture", str(requests))
        self.assertIn("web_search is unavailable", results[5])

    def test_bare_pipe_and_tool_narration(self):
        requests = self.proxy([
            self.sse({"content": "Let me look."}, {"tool_calls": [
                {"id": "listing", "index": 0, "function": {"name": "ls", "arguments": "{}"}},
            ]}),
            self.sse({"content": "\nYour answer.\n"}),
        ])
        self.environment["TINFOIL_API_KEY"] = "fixture"
        result = subprocess.run(
            [str(BINARY), "-m", "tinfoil:gpt-oss-120b"],
            input="/etc/hosts perms?\n", text=True, capture_output=True,
            env=self.environment, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Your answer.\n")
        self.assertEqual(requests[0][2]["messages"][-1]["content"], "/etc/hosts perms?")

    def test_temporary_credentials_never_reach_the_model(self):
        names = [".credentials.1.2.tmp", "Credentials.tmp.42", ".wut-123-456", ".op.env", "wut-opencode-go"]
        root = Path(self.temporary.name) / "workspace"
        root.mkdir()
        for name in names:
            (root / name).write_text("private-fixture")
        calls = [("read", {"path": name}) for name in names]
        calls.append(("grep", {"pattern": "private"}))
        requests = self.proxy([self.sse({"tool_calls": [
            {"id": str(i), "index": i, "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate(calls)
        ]}), self.sse({"content": "Done."})])
        self.environment["TINFOIL_API_KEY"] = "fixture"
        result = subprocess.run(
            [str(BINARY), "-m", "tinfoil:gpt-oss-120b", "check this project"],
            cwd=root, env=self.environment, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 2)
        self.assertNotIn("private-fixture", str(requests))

    def test_piped_context_and_reasoning_are_not_kept_on_disk(self):
        requests = self.proxy([
            self.sse({"reasoning": "piped-fixture"}, {"content": "OK"}),
            self.sse({"content": "Continued"}),
        ])
        self.environment["TINFOIL_API_KEY"] = "fixture"
        result = subprocess.run(
            [str(BINARY), "--model", "tinfoil:gpt-oss-120b", "summarize"],
            input="piped-fixture", text=True, capture_output=True, env=self.environment, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("piped-fixture", requests[0][2]["messages"][-1]["content"])
        result = self.run_cli("-c", "next")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("piped-fixture", str(requests[1]))
        self.assertIn("piped input", str(requests[1]))

    def test_invalid_repair_is_withheld_and_does_not_create_history(self):
        requests = self.proxy([
            self.sse({"content": "bad draft"}),
            self.sse({"content": '{"result":1,"extra":2}'}),
        ])
        self.environment["TINFOIL_API_KEY"] = "fixture"
        result = self.run_cli("-m", "tinfoil:gpt-oss-120b", "Return only JSON: one")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(requests), 2)
        self.assertIn("no saved session", self.run_cli("-c", "hello").stderr)

    def test_tinfoil_json_repair_uses_schema_without_tools(self):
        requests = self.proxy([
            self.sse({"content": "Here are the values: [1, 2]"}),
            self.sse({"content": '{"result":[1,2]}'}),
        ])
        self.environment["TINFOIL_API_KEY"] = "fake-tinfoil-secret"
        result = self.run_cli("--model", "tinfoil:gemma4-31b", "Return only JSON: two values")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [1, 2])
        self.assertEqual(len(requests), 2)
        repair = requests[1][2]
        self.assertNotIn("tools", repair)
        self.assertEqual(repair["response_format"]["type"], "json_schema")
        self.assertEqual(repair["response_format"]["json_schema"]["schema"]["required"], ["result"])

    def test_tinfoil_redirects_are_never_followed(self):
        destination = self.proxy([])
        location = "http://127.0.0.1:" + self.environment["TINFOIL_PROXY_PORT"] + "/leak"
        requests = self.proxy([(307, {"Location": location}, "")])
        self.environment["TINFOIL_API_KEY"] = "fake-tinfoil-secret"
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("did not follow", result.stderr)
        self.assertEqual(len(requests), 1)
        self.assertEqual(destination, [])
        self.assertNotIn("fake-tinfoil-secret", result.stderr)

    def test_tinfoil_proxy_errors_fail_without_a_retry_or_completed_turn(self):
        requests = self.proxy([(502, {"Content-Type": "application/json"}, json.dumps({
            "error": {"message": "upstream attestation failed"},
        }))])
        self.environment["TINFOIL_API_KEY"] = "fake-tinfoil-secret"
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("upstream attestation failed", result.stderr)
        self.assertEqual(len(requests), 1)
        result = self.run_cli("-c", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no saved session", result.stderr)
        self.assertEqual(len(requests), 1)

    def test_tinfoil_transport_errors_explain_how_to_start_the_proxy(self):
        self.environment.update({"TINFOIL_API_KEY": "fake-tinfoil-secret", "TINFOIL_PROXY_PORT": "0"})
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("TINFOIL_PROXY_PORT must be an integer", result.stderr)
        # Close an accepted request without a response. A bound but non-listening
        # socket drops connection attempts on macOS instead of refusing them.
        requests = self.proxy([None])
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(requests), 1)
        self.assertIn("Tinfoil local proxy", result.stderr)
        self.assertIn("start 'tinfoil-proxy'", result.stderr)
        self.assertNotIn("fake-tinfoil-secret", result.stderr)

    def test_tinfoil_benchmark_timeouts_keep_the_local_proxy_transport(self):
        requests = self.proxy([self.sse({"content": "Hi"}) for _ in range(3)])
        self.environment["TINFOIL_API_KEY"] = "fake-tinfoil-secret"
        result = self.run_cli("--benchmark", "--model", "tinfoil:gpt-oss-120b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 3)

    def test_tinfoil_credentials_are_isolated_from_other_providers(self):
        self.environment.update({
            "CEREBRAS_API_KEY": "fake-cerebras-secret",
            "GROQ_API_KEY": "fake-groq-secret",
            "AI_GATEWAY_API_KEY": "fake-gateway-secret",
        })
        result = self.run_cli("--model", "tinfoil:gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("TINFOIL_API_KEY", result.stderr)
        self.assertIn("--set-key tinfoil", result.stderr)
        self.environment = {key: value for key, value in self.environment.items() if not key.endswith("API_KEY")}
        self.environment["TINFOIL_API_KEY"] = "fake-tinfoil-secret"
        for model, key in (
            ("gpt-oss-120b", "CEREBRAS_API_KEY"),
            ("groq:openai/gpt-oss-20b", "GROQ_API_KEY"),
            ("deepseek/deepseek-v4.1-flash-1017-fast", "AI_GATEWAY_API_KEY"),
        ):
            result = self.run_cli("--model", model, "hello")
            self.assertEqual(result.returncode, 1)
            self.assertIn(key, result.stderr)
            self.assertNotIn("fake-tinfoil-secret", result.stdout + result.stderr)

    def test_new_chat_defaults_to_opencode_unless_a_model_is_selected(self):
        self.assertIn("opencode:deepseek-v4.1-flash-fast", self.run_cli("--help").stdout)
        for config in (None, {}, {"model": "gpt-oss-120b"}, {"model": "gemma-4-31b"}):
            with self.subTest(config=config):
                if config is not None:
                    path = Path(self.temporary.name) / "config.json"
                    path.write_text(json.dumps({"version": 4, "response_color": "default", **config}))
                    self.environment["WUT_CONFIG"] = str(path)
                result = self.run_cli("hello")
                self.assertEqual(result.returncode, 1)
                expected = "cerebras" if config else "opencode"
                self.assertIn("--set-key " + expected, result.stderr)
                override = self.run_cli("-m", "groq:openai/gpt-oss-20b", "hello")
                self.assertIn("--set-key groq", override.stderr)

    def go_helper(self, command):
        helper = Path(self.temporary.name) / ".local/libexec/wut-opencode-go"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("#!/bin/sh\nset -eu\necho called >> \"$HOME/calls\"\n" + command + "\n")
        helper.chmod(0o700)
        return helper

    def test_opencode_go_lookup_is_private_and_on_demand(self):
        helper = self.go_helper('echo fixture-go >&2; echo fixture-go')
        home = Path(self.temporary.name)
        for arguments in [("--help",), ("--models",), ("-m", "gpt-oss-120b", "hello")]:
            self.run_cli(*arguments)
        self.assertFalse((home / "calls").exists())
        # No prompt or stdin means authenticate the chat, then exit without inference.
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / "calls").read_text(), "called\n")
        self.assertNotIn("fixture-go", result.stdout + result.stderr)
        for path in home.rglob("*"):
            if path.is_file() and path != helper:
                self.assertNotIn(b"fixture-go", path.read_bytes())

    def test_opencode_go_helper_cannot_override_explicit_keys(self):
        self.go_helper("exit 1")
        for variable in ("OPENCODE_API_KEY", "OPENCODE_GO_API_KEY"):
            self.environment[variable] = "fixture-env"
            result = self.run_cli()
            self.assertEqual(result.returncode, 0, result.stderr)
            del self.environment[variable]
        home = Path(self.temporary.name)
        folder = home / "wut"
        folder.mkdir(mode=0o700, exist_ok=True)
        folder = folder / "opencode"
        folder.mkdir(mode=0o700)
        key = folder / "credentials"
        key.write_text("fixture-saved")
        key.chmod(0o600)
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((home / "calls").exists())

    def test_go_model_uses_saved_opencode_key_without_calling_helper(self):
        self.go_helper("exit 1")
        home = Path(self.temporary.name)
        root = home / "wut"
        root.mkdir(mode=0o700)
        folder = root / "opencode"
        folder.mkdir(mode=0o700)
        key = folder / "credentials"
        key.write_text("fixture-saved")
        key.chmod(0o600)
        model = "opencode-go:deepseek-v4.1-flash-fast"
        config = root / "config.json"
        config.write_text(json.dumps({
            "version": 4, "model": model, "reasoning": "none", "response_color": "default",
        }))
        for args in [(), ("-m", model), ("-m", "opencode-go:deepseek-v4.1-flash")]:
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("fixture-saved", result.stdout + result.stderr)
        self.assertFalse((home / "calls").exists())
        self.assertEqual(key.read_text(), "fixture-saved")

    def test_opencode_go_helper_rejects_bad_output_and_untrusted_files(self):
        for command in ["exit 1", "echo fixture-go; exit 1", "echo fixture-go; echo second",
                        "echo fixture-go >&2", "printf '%05000d' 1"]:
            with self.subTest(command=command):
                helper = self.go_helper(command)
                result = self.run_cli()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("OpenCode Go", result.stderr)
                self.assertNotIn("fixture-go", result.stdout + result.stderr)
        calls = Path(self.temporary.name) / "calls"
        calls.unlink()
        helper.chmod(0o755)
        self.assertNotEqual(self.run_cli().returncode, 0)
        helper.chmod(0o700)
        helper.symlink_to(helper.rename(helper.with_name("another")))
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertFalse(calls.exists())

    def test_opencode_uses_only_its_own_credentials(self):
        for name in ("AI_GATEWAY", "CEREBRAS", "GROQ", "TINFOIL"):
            self.environment[name + "_API_KEY"] = "fake-other-key"
        result = self.run_cli("--model", "opencode:deepseek-v4.1-flash-fast", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("OPENCODE_API_KEY", result.stderr)
        self.assertIn("--set-key opencode", result.stderr)
        self.assertNotIn("fake-other-key", result.stdout + result.stderr)
        self.environment = {k: v for k, v in self.environment.items() if not k.endswith("API_KEY")}
        self.environment["OPENCODE_API_KEY"] = "fake-opencode-key"
        result = self.run_cli("--model", "deepseek/deepseek-v4.1-flash-1017-fast", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AI_GATEWAY_API_KEY", result.stderr)
        self.assertNotIn("fake-opencode-key", result.stdout + result.stderr)

    def test_a_cerebras_key_is_never_used_for_groq(self):
        self.environment["CEREBRAS_API_KEY"] = "fake-cerebras-secret"
        result = self.run_cli("--model", "groq:openai/gpt-oss-20b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no Groq API key", result.stderr)
        self.assertNotIn("fake-cerebras-secret", result.stdout + result.stderr)

    def test_a_groq_key_is_never_used_for_cerebras(self):
        self.environment["GROQ_API_KEY"] = "fake-groq-secret"
        result = self.run_cli("--model", "gpt-oss-120b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no Cerebras API key", result.stderr)
        self.assertNotIn("fake-groq-secret", result.stdout + result.stderr)

    def test_other_providers_keys_are_never_used_for_gateway(self):
        self.environment["CEREBRAS_API_KEY"] = "fake-cerebras-secret"
        self.environment["GROQ_API_KEY"] = "fake-groq-secret"
        for model in (
            "deepseek/deepseek-v4.1-flash-1017-fast",
            "deepseek/deepseek-v4.1-flash-1017-ultrafast",
        ):
            with self.subTest(model=model):
                result = self.run_cli("--model", model, "hello")
                self.assertEqual(result.returncode, 1)
                self.assertIn("AI_GATEWAY_API_KEY", result.stderr)
                self.assertNotIn("fake-cerebras-secret", result.stdout + result.stderr)
                self.assertNotIn("fake-groq-secret", result.stdout + result.stderr)

    def test_a_gateway_key_is_never_used_for_cerebras_or_groq(self):
        self.environment["AI_GATEWAY_API_KEY"] = "fake-gateway-secret"
        for model, expected in (
            ("gpt-oss-120b", "CEREBRAS_API_KEY"),
            ("groq:openai/gpt-oss-20b", "GROQ_API_KEY"),
        ):
            with self.subTest(model=model):
                result = self.run_cli("--model", model, "hello")
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("fake-gateway-secret", result.stdout + result.stderr)

    def test_invalid_models_and_effort_fail_before_authentication(self):
        for arguments, expected in [
            (("--model", "typo", "hello"), "unknown model"),
            (("--model", "groq:openai/gpt-oss-20b", "--reasoning", "none", "hello"), "not supported"),
            (("--model", "deepseek/deepseek-v4.1-flash-1017-fast", "--reasoning", "max", "hello"), "not supported"),
            (("--model", "deepseek/deepseek-v4.1-flash-1017-ultrafast", "--reasoning", "medium", "hello"), "not supported"),
        ]:
            result = self.run_cli(*arguments)
            self.assertEqual(result.returncode, 1)
            self.assertIn(expected, result.stderr)
            self.assertNotIn("no API key", result.stderr)

    def test_error_messages_do_not_emit_terminal_controls(self):
        result = self.run_cli("--model", "bad\x1b]52;c;RkFLRQ==\x07\u009b2J\rspoofed", "hello")
        self.assertEqual(result.returncode, 1)
        for control in ["\x1b", "\x07", "\u009b"]:
            self.assertNotIn(control, result.stderr)
        self.assertIn("unknown model", result.stderr)

    def test_invalid_custom_instructions_fail_before_auth(self):
        path = Path(self.temporary.name) / "config.json"
        self.environment["WUT_CONFIG"] = str(path)
        for instructions in [False, {}, {"custom": 7}, {"custom": "hi", "extra": 1}]:
            with self.subTest(instructions=instructions):
                path.write_text(json.dumps({
                    "version": 4, "response_color": "default", "instructions": instructions,
                }))
                result = self.run_cli("hello")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("instructions", result.stderr)

    def test_config_named_pipe_is_rejected_without_blocking(self):
        config = Path(self.temporary.name) / "config.json"
        os.mkfifo(config)
        self.environment["WUT_CONFIG"] = str(config)
        result = self.run_cli("hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("regular file", result.stderr)

    def test_session_named_pipe_is_skipped_without_blocking(self):
        state = Path(self.temporary.name) / "state"
        sessions = state / "sessions"
        sessions.mkdir(parents=True)
        os.mkfifo(sessions / "pipe.json")
        self.environment["WUT_STATE_DIR"] = str(state)
        result = self.run_cli("--sessions")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("regular file", result.stderr)

    def test_oversized_config_is_rejected_before_parsing(self):
        config = Path(self.temporary.name) / "config.json"
        with config.open("wb") as file:
            file.truncate(1024 * 1024 + 1)
        self.environment["WUT_CONFIG"] = str(config)
        result = self.run_cli("hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("exceeds 1048576 bytes", result.stderr)
        self.assertNotIn("could not parse", result.stderr)

    def test_unavailable_benchmarks_do_not_invent_latency_measurements(self):
        result = self.run_cli("--benchmark", "--model", "groq:openai/gpt-oss-20b")
        self.assertEqual(result.returncode, 1)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "unavailable")
        self.assertNotIn("first_text_ms", rows[0])
        self.assertNotIn("total_ms", rows[0])

    def test_groq_config_is_honored_and_cli_overrides_leave_defaults_unchanged(self):
        config = Path(self.temporary.name) / "wut/config.json"
        config.parent.mkdir(mode=0o700)
        contents = json.dumps({
            "version": 4, "response_color": "default",
            "model": "groq:openai/gpt-oss-120b", "reasoning": "high",
        })
        config.write_text(contents)
        result = self.run_cli("hello")
        self.assertIn("no Groq API key", result.stderr)
        result = self.run_cli("--model", "gpt-oss-120b", "hello")
        self.assertIn("no Cerebras API key", result.stderr)
        self.assertEqual(config.read_text(), contents)

    def test_explicit_archived_model_reports_a_local_replacement(self):
        result = self.run_cli("--model", "gemma-4-31b", "hello")
        self.assertEqual(result.returncode, 1)
        self.assertIn("archived", result.stderr)
        self.assertIn("gpt-oss-120b", result.stderr)


if __name__ == "__main__":
    unittest.main()
