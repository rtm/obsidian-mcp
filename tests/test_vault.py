"""Tests for the server: per-call vault selection, the write gate, the CLI
failure detectors, argument building, and the HTTP auth gate. No Obsidian is
needed: the CLI is a fake subprocess. Run with: python -m unittest discover tests"""

import asyncio
import os
import platform
import shutil
import sys
import unittest
from unittest import mock

os.environ["OBSIDIAN_CLI"] = "obsidian-test"  # skip binary auto-detection
os.environ["OBSIDIAN_VAULT"] = "Vault"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
from mcp.client import Client  # noqa: E402

VAULT_FREE_TOOLS = {"list_vaults", "version"}

# Arguments that satisfy each tool. Every tool the server registers is in one of
# the tables, which the tests check, so a new tool has to declare which it is.
READ_CALLS = {
    "vault_info": {}, "list_vaults": {}, "read_note": {"path": "a.md"},
    "file_info": {"path": "a.md"}, "outline": {"path": "a.md"},
    "search": {"query": "x"}, "read_property": {"name": "tags"},
    "daily_read": {}, "daily_path": {}, "list_files": {}, "list_folders": {},
    "list_tags": {}, "backlinks": {"path": "a.md"}, "orphans": {},
    "unresolved_links": {}, "list_tasks": {}, "list_templates": {},
    "read_template": {"name": "Daily"}, "list_bookmarks": {},
    "list_properties": {}, "list_commands": {}, "list_plugins": {},
    "sync_status": {}, "version": {},
}
WRITE_CALLS = {
    "create_note": {"name": "New"}, "append_to_note": {"path": "a.md", "content": "x"},
    "prepend_to_note": {"path": "a.md", "content": "x"},
    "set_property": {"name": "k", "value": "v", "path": "a.md"},
    "remove_property": {"name": "k", "path": "a.md"},
    "daily_append": {"content": "x"}, "daily_prepend": {"content": "x"},
    "move_file": {"path": "a.md", "to": "b"}, "rename_file": {"path": "a.md", "name": "b"},
    "delete_file": {"path": "a.md"}, "toggle_task": {"path": "a.md"},
}
# Not read-only, but not gated either: an Obsidian command may do anything and
# may legitimately print nothing, so neither write guard can judge its output.
UNGATED_CALLS = {"run_command": {"id": "editor:toggle-bold"}}


def command(cmd: tuple[str, ...]) -> str:
    """The CLI command in a recorded call: the first argument after the binary
    and the optional vault= selector."""
    return next(a for a in cmd[1:] if not a.startswith("vault="))


class _FakeProc:
    def __init__(self, stdout: bytes = b"ok\n", stderr: bytes = b"", returncode: int = 0):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class FakeCliTest(unittest.TestCase):
    """The CLI is a fake subprocess: every call is recorded, the health probe
    answers per vault, and any other command's reply can be set per test."""

    def setUp(self):
        self.calls: list[tuple[str, ...]] = []
        self.replies: dict[str, _FakeProc] = {}  # by command
        self.enabled_plugins: dict[str, bytes] = {}  # by vault= selector
        server._healthy_vaults.clear()

        async def fake_exec(*cmd, **_):
            self.calls.append(cmd)
            await asyncio.sleep(0)  # a real spawn yields; concurrent calls interleave here
            if "plugins:enabled" in cmd:
                return _FakeProc(self.enabled_plugins.get(cmd[1], b"breadcrumbs\n"))
            return self.replies.get(command(cmd), _FakeProc())

        patcher = mock.patch.object(server.asyncio, "create_subprocess_exec", fake_exec)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, tool: str, **args):
        return asyncio.run(server.mcp.call_tool(tool, args))

    def cli_args(self, tool: str, **args) -> list[str]:
        """The arguments the tool handed the CLI, after the binary and the
        vault selector."""
        self.calls.clear()
        self.call(tool, **args)
        return [a for a in self.calls[-1][1:] if not a.startswith("vault=")]

    def probes(self) -> list[str]:
        return [c[1] for c in self.calls if "plugins:enabled" in c]


class VaultSelectionTest(FakeCliTest):
    def test_every_vault_tool_takes_a_vault_argument(self):
        tools = asyncio.run(server.mcp.list_tools())
        for tool in tools:
            has_vault = "vault" in tool.input_schema.get("properties", {})
            self.assertEqual(has_vault, tool.name not in VAULT_FREE_TOOLS, tool.name)
            self.assertNotIn("vault", tool.input_schema.get("required", []), tool.name)

    def test_default_vault_when_omitted(self):
        self.call("read_note", path="a.md")
        self.assertEqual(self.calls[-1][:2], ("obsidian-test", "vault=Vault"))

    def test_explicit_vault_overrides_default(self):
        self.call("read_note", path="a.md", vault="Notebooks")
        self.assertEqual(self.calls[-1][:2], ("obsidian-test", "vault=Notebooks"))

    def test_concurrent_calls_keep_their_own_vault(self):
        # Writes, because the health probe gives each call a point to be
        # suspended at while the other call picks its vault. A module-level
        # selection would hand the first call's write the second call's vault.
        async def both():
            await asyncio.gather(
                server.mcp.call_tool("append_to_note", {"path": "a.md", "content": "x", "vault": "Notebooks"}),
                server.mcp.call_tool("append_to_note", {"path": "a.md", "content": "x"}),
            )

        asyncio.run(both())
        # Both probes before either write: the calls did interleave, so the
        # test is not passing because they happened to run one after the other.
        self.assertEqual(
            [command(c) for c in self.calls], ["plugins:enabled", "plugins:enabled", "append", "append"])
        appends = sorted(c[1] for c in self.calls if command(c) == "append")
        self.assertEqual(appends, ["vault=Notebooks", "vault=Vault"])

    def test_health_check_runs_once_per_vault(self):
        self.call("append_to_note", path="a.md", content="x")
        self.call("append_to_note", path="a.md", content="x")
        self.call("append_to_note", path="a.md", content="x", vault="Notebooks")
        self.call("append_to_note", path="a.md", content="x", vault="Notebooks")
        self.assertEqual(self.probes(), ["vault=Vault", "vault=Notebooks"])

    def test_write_refused_when_vault_has_no_enabled_community_plugins(self):
        self.enabled_plugins["vault=Notebooks"] = b""
        with self.assertRaisesRegex(Exception, "restricted mode"):
            self.call("append_to_note", path="a.md", content="x", vault="Notebooks")
        self.assertEqual(command(self.calls[-1]), "plugins:enabled", "the write went through")
        self.call("append_to_note", path="a.md", content="x")  # default vault still fine

    def test_a_refused_vault_is_probed_again_next_time(self):
        self.enabled_plugins["vault=Vault"] = b""
        with self.assertRaisesRegex(Exception, "restricted mode"):
            self.call("append_to_note", path="a.md", content="x")
        del self.enabled_plugins["vault=Vault"]  # the trust dialog was dismissed
        self.call("append_to_note", path="a.md", content="x")
        self.assertEqual(self.probes(), ["vault=Vault", "vault=Vault"])

    def test_a_failing_probe_does_not_block_the_write(self):
        async def probe_fails(*cmd, **_):
            self.calls.append(cmd)
            if "plugins:enabled" in cmd:
                return _FakeProc(b"", b"boom", returncode=1)
            return _FakeProc()

        with mock.patch.object(server.asyncio, "create_subprocess_exec", probe_fails):
            self.call("append_to_note", path="a.md", content="x")
        self.assertEqual([command(c) for c in self.calls], ["plugins:enabled", "append"])

    def test_refusal_text_reaches_the_client(self):
        # The SDK forwards only ToolError messages; any other exception arrives
        # as a bare "Error executing tool", and the caller cannot tell a wedged
        # vault from a typo.
        self.enabled_plugins["vault=Vault"] = b""

        async def over_the_wire():
            async with Client(server.mcp) as client:
                return await client.call_tool(
                    "append_to_note", {"path": "a.md", "content": "x"}
                )

        result = asyncio.run(over_the_wire())
        self.assertTrue(result.is_error)
        self.assertIn("restricted mode", result.content[0].text)

    def test_cli_output_reaches_the_client(self):
        self.replies["read"] = _FakeProc(b"# Title\n\nBody\n")

        async def over_the_wire():
            async with Client(server.mcp) as client:
                return await client.call_tool("read_note", {"path": "a.md"})

        result = asyncio.run(over_the_wire())
        self.assertFalse(result.is_error)
        self.assertEqual(result.content[0].text, "# Title\n\nBody\n")


class WriteGateTest(FakeCliTest):
    def test_every_tool_is_declared_as_reading_or_writing(self):
        tools = asyncio.run(server.mcp.list_tools())
        for tool in tools:
            self.assertIsNotNone(tool.annotations, f"{tool.name} has no hints")
        readers = {t.name for t in tools if t.annotations.read_only_hint}
        writers = {t.name for t in tools if not t.annotations.read_only_hint}
        self.assertEqual(readers, set(READ_CALLS))
        self.assertEqual(writers, set(WRITE_CALLS) | set(UNGATED_CALLS))

    def test_destructive_hint_marks_the_tools_that_remove_things(self):
        tools = {t.name: t.annotations for t in asyncio.run(server.mcp.list_tools())}
        destructive = {name for name, a in tools.items() if a.destructive_hint}
        self.assertEqual(destructive, {"delete_file", "remove_property"})
        self.assertIsNone(tools["read_note"].destructive_hint)

    def test_every_writing_tool_is_gated_on_the_vault_being_open(self):
        for name, args in WRITE_CALLS.items():
            with self.subTest(tool=name):
                server._healthy_vaults.clear()
                self.calls.clear()
                self.call(name, **args)
                self.assertEqual(
                    [command(c) for c in self.calls[:1]], ["plugins:enabled"], "no health probe")
                self.assertIn(command(self.calls[1]), server._MUTATING)

    def test_reading_tools_skip_the_health_probe(self):
        for name, args in READ_CALLS.items():
            with self.subTest(tool=name):
                self.calls.clear()
                self.call(name, **args)
                self.assertEqual(len(self.calls), 1)
                self.assertNotIn(command(self.calls[0]), server._MUTATING)

    def test_run_command_is_neither_gated_nor_read_only(self):
        self.assertEqual(
            self.cli_args("run_command", **UNGATED_CALLS["run_command"]),
            ["command", "id=editor:toggle-bold"])
        self.assertEqual(self.probes(), [])

    def test_every_gated_command_belongs_to_a_tool(self):
        # An entry no tool sends is dead, and a dead entry is how toggle_task
        # went ungated: the command had been renamed and the set had not.
        used = set()
        for name, args in WRITE_CALLS.items():
            self.calls.clear()
            self.call(name, **args)
            used.add(command(self.calls[-1]))
        self.assertEqual(server._MUTATING, used)


class CliFailureTest(FakeCliTest):
    """The three ways the CLI reports failure, none of which may become a
    successful tool result."""

    def test_nonzero_exit_fails_with_stderr(self):
        self.replies["read"] = _FakeProc(b"", b"vault not found\n", returncode=2)
        with self.assertRaisesRegex(Exception, r"exit 2\): vault not found$"):
            self.call("read_note", path="a.md")

    def test_nonzero_exit_with_silent_stderr_reports_stdout(self):
        self.replies["read"] = _FakeProc(b"something broke\n", b"", returncode=1)
        with self.assertRaisesRegex(Exception, r"exit 1\): something broke$"):
            self.call("read_note", path="a.md")

    def test_error_line_on_stdout_fails_despite_exit_0(self):
        self.replies["append"] = _FakeProc(b'Error: File "nonexistent" not found.\n')
        with self.assertRaisesRegex(Exception, r'obsidian CLI: Error: File "nonexistent" not found\.$'):
            self.call("append_to_note", path="nonexistent", content="x")

    def test_silent_write_is_not_confirmed(self):
        self.replies["create"] = _FakeProc(b"\n")
        with self.assertRaisesRegex(Exception, "'create' exited 0 but produced no output"):
            self.call("create_note", name="New")

    def test_silent_read_is_fine(self):
        self.replies["orphans"] = _FakeProc(b"")
        self.call("orphans")  # an empty list is a valid answer

    def test_spawn_failure_text_reaches_the_client(self):
        async def fail_exec(*cmd, **_):
            raise FileNotFoundError(2, "No such file or directory", cmd[0])

        with mock.patch.object(server.asyncio, "create_subprocess_exec", fail_exec):
            with self.assertRaisesRegex(Exception, "cannot run the Obsidian CLI"):
                self.call("read_note", path="a.md")


class ArgumentTest(FakeCliTest):
    def test_a_note_must_be_named_by_file_or_path(self):
        for tool in ("read_note", "file_info", "backlinks", "move_file", "rename_file", "delete_file"):
            with self.subTest(tool=tool):
                extra = {"move_file": {"to": "b"}, "rename_file": {"name": "b"}}.get(tool, {})
                with self.assertRaisesRegex(Exception, "Provide file= or path="):
                    self.call(tool, **extra)
                self.assertEqual(self.calls, [], "the CLI was called anyway")

    def test_file_and_path_are_both_passed_when_given(self):
        self.assertEqual(self.cli_args("read_note", file="A", path="a.md"), ["read", "file=A", "path=a.md"])

    def test_optional_values_and_flags(self):
        self.assertEqual(
            self.cli_args("search", query="q", path="notes", limit=5, case_sensitive=True),
            ["search:context", "query=q", "format=json", "path=notes", "limit=5", "case"])
        self.assertEqual(self.cli_args("search", query="q"), ["search:context", "query=q", "format=json"])

    def test_task_filters(self):
        self.assertEqual(self.cli_args("list_tasks", done=False, daily=True), ["tasks", "format=json", "todo", "daily"])
        self.assertEqual(self.cli_args("list_tasks", done=True), ["tasks", "format=json", "done"])
        self.assertEqual(self.cli_args("list_tasks"), ["tasks", "format=json"])

    def test_toggle_task_names_the_line(self):
        self.assertEqual(self.cli_args("toggle_task", path="a.md", line=3), ["task", "path=a.md", "toggle", "line=3"])

    def test_create_note_options(self):
        self.assertEqual(
            self.cli_args("create_note", path="n.md", content="hi", template="T", overwrite=True),
            ["create", "path=n.md", "content=hi", "template=T", "overwrite"])

    def test_delete_is_to_trash_unless_permanent(self):
        self.assertEqual(self.cli_args("delete_file", path="a.md"), ["delete", "path=a.md"])
        self.assertEqual(self.cli_args("delete_file", path="a.md", permanent=True), ["delete", "path=a.md", "permanent"])

    def test_tags_and_template_options(self):
        self.assertEqual(
            self.cli_args("list_tags", path="a.md", counts=True, sort="count"),
            ["tags", "format=json", "path=a.md", "counts", "sort=count"])
        self.assertEqual(
            self.cli_args("read_template", name="Daily", resolve=True, title="Mon"),
            ["template:read", "name=Daily", "resolve", "title=Mon"])


class TransportSecurityTest(unittest.TestCase):
    def test_unset_means_the_sdk_default(self):
        with mock.patch.dict(os.environ):  # restores the variable afterwards
            os.environ.pop("OBSIDIAN_MCP_ALLOWED_HOSTS", None)
            self.assertIsNone(server._transport_security())

    def test_hosts_and_origins_are_split_and_trimmed(self):
        env = {
            "OBSIDIAN_MCP_ALLOWED_HOSTS": "example.com, 127.0.0.1:8788,,",
            "OBSIDIAN_MCP_ALLOWED_ORIGINS": " https://example.com ",
        }
        with mock.patch.dict(os.environ, env):
            settings = server._transport_security()
        self.assertEqual(settings.allowed_hosts, ["example.com", "127.0.0.1:8788"])
        self.assertEqual(settings.allowed_origins, ["https://example.com"])
        self.assertTrue(settings.enable_dns_rebinding_protection)

    def test_app_factory_accepts_our_keywords(self):
        # The HTTP path only runs on the networked host, so a bad keyword to the
        # SDK's app factory would otherwise surface as a crash-looping service.
        with mock.patch.dict(os.environ, {"OBSIDIAN_MCP_ALLOWED_HOSTS": "example.com"}):
            app = server.mcp.streamable_http_app(
                host="127.0.0.1", transport_security=server._transport_security())
        self.assertIsNotNone(app)


class _StubAccess:
    def verify(self, token: str) -> bool:
        return token == "good"


class AuthGateTest(unittest.TestCase):
    def _gate(self, token=None, access=None):
        async def accepted(scope, receive, send):
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        return server._AuthASGI(accepted, token=token, access=access)

    def _status(self, app, headers):
        import httpx

        async def go():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                return (await client.post("/mcp", json={}, headers=headers)).status_code

        return asyncio.run(go())

    def test_gate_rejects_missing_or_wrong_token(self):
        app = self._gate(token="secret")
        self.assertEqual(self._status(app, {}), 401)
        self.assertEqual(self._status(app, {"Authorization": "Bearer nope"}), 401)
        self.assertEqual(self._status(app, {"Authorization": "secret"}), 401)

    def test_gate_admits_the_token(self):
        app = self._gate(token="secret")
        self.assertEqual(self._status(app, {"Authorization": "Bearer secret"}), 204)

    def test_gate_admits_a_valid_access_assertion(self):
        app = self._gate(access=_StubAccess())
        self.assertEqual(self._status(app, {"Cf-Access-Jwt-Assertion": "good"}), 204)
        self.assertEqual(self._status(app, {"Cf-Access-Jwt-Assertion": "bad"}), 401)
        self.assertEqual(self._status(app, {}), 401)

    def test_either_credential_admits(self):
        app = self._gate(token="secret", access=_StubAccess())
        self.assertEqual(self._status(app, {"Authorization": "Bearer secret", "Cf-Access-Jwt-Assertion": "bad"}), 204)
        self.assertEqual(self._status(app, {"Authorization": "Bearer nope", "Cf-Access-Jwt-Assertion": "good"}), 204)
        self.assertEqual(self._status(app, {"Authorization": "Bearer nope", "Cf-Access-Jwt-Assertion": "bad"}), 401)

    def test_a_bearer_token_is_not_checked_as_an_access_assertion(self):
        # No token configured: a bearer header alone cannot get in.
        app = self._gate(access=_StubAccess())
        self.assertEqual(self._status(app, {"Authorization": "Bearer good"}), 401)

    def test_non_http_scopes_pass_through(self):
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])

        app = server._AuthASGI(inner, token="secret")
        asyncio.run(app({"type": "lifespan"}, None, None))
        self.assertEqual(seen, ["lifespan"])


class FindCliTest(unittest.TestCase):
    def test_the_environment_wins(self):
        with mock.patch.dict(os.environ, {"OBSIDIAN_CLI": r"D:\tools\Obsidian.com"}):
            self.assertEqual(server._find_cli(), r"D:\tools\Obsidian.com")

    def test_nothing_found_is_a_clear_error(self):
        with mock.patch.dict(os.environ, {}), \
                mock.patch.object(platform, "system", return_value="Linux"), \
                mock.patch.object(os.path, "isfile", return_value=False), \
                mock.patch.object(shutil, "which", return_value=None):
            os.environ.pop("OBSIDIAN_CLI", None)
            with self.assertRaisesRegex(FileNotFoundError, "Set OBSIDIAN_CLI"):
                server._find_cli()


if __name__ == "__main__":
    unittest.main()
