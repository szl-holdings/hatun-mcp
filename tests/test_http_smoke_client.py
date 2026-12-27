"""Hermetic client-contract regressions; no credentials or remote calls required."""
import copy
import importlib.util
import io
import json
import sys
import unittest
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


SPEC = importlib.util.spec_from_file_location(
    "hatun_http_smoke_client", Path(__file__).with_name("smoke_mcp_client.py")
)
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


def result(status="success", *, value=None, mode="PLACEHOLDER", is_error=False):
    payload = {
        "status": status,
        "data": {"value": value},
        "khipu_receipt": {"chain_verified": True, "continuum_hash": "a" * 64},
        "dsse": {"_mode": mode},
    }
    return SimpleNamespace(
        content=[SimpleNamespace(text=json.dumps(payload))], isError=is_error
    )


def session(results=None, names=None):
    return SimpleNamespace(
        initialize=AsyncMock(),
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[
            SimpleNamespace(name=name) for name in (smoke.REQUIRED_TOOLS if names is None else names)
        ])),
        call_tool=AsyncMock(side_effect=results if results is not None else [
            result(), result(value=0.5), result("declined"),
        ]),
    )


class HttpSmokeClientTests(unittest.IsolatedAsyncioTestCase):
    def test_no_implicit_demo_key(self):
        for env in ({}, {"HATUN_MCP_TEST_KEY": ""}, {"HATUN_MCP_TEST_KEY": "not-admitted"}):
            with self.subTest(env_names=list(env)), self.assertRaises(ValueError):
                smoke.read_config(env)

    def test_one_credential_source_and_exact_transport_path(self):
        url, headers = smoke.read_config({"HATUN_MCP_TEST_KEY": "szl_fixture_only"})
        self.assertEqual(url, "http://127.0.0.1:7860/mcp/")
        self.assertEqual(headers, {"Authorization": "Bearer szl_fixture_only"})

    def test_bad_endpoints_fail_before_network(self):
        for url in (
            "https://gateway.example/mcp", "http://gateway.example/mcp/",
            "https://user:password@gateway.example/mcp/",
            "https://gateway.example/mcp/?key=hidden", "https://gateway.example/mcp/#fragment",
            "https://gateway.example:0/mcp/", "https://gateway.example:70000/mcp/",
            "https://gateway.example/other", " https://gateway.example/mcp/",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                smoke.read_config({"HATUN_MCP_URL": url, "HATUN_MCP_TEST_KEY": "szl_fixture_only"})

    async def test_exercises_only_the_permitted_local_tools(self):
        client = session()
        output = io.StringIO()
        with redirect_stdout(output):
            summary = await smoke.exercise(client)
        self.assertEqual(client.call_tool.await_args_list[1].args, (
            "szl_formula_evaluate", {"name": "sigmoid", "args": {"x": 0}},
        ))
        self.assertEqual([call.args[0] for call in client.call_tool.await_args_list], [
            "szl_yuyay_score", "szl_formula_evaluate", "szl_yuyay_score",
        ])
        self.assertEqual(summary["status"], "PASS")
        self.assertFalse(summary["signature_verified"])
        self.assertFalse(summary["upstream_health_verified"])
        self.assertEqual(json.loads(output.getvalue())["tool_calls"], 3)

    async def test_does_not_require_full_unrestricted_catalog(self):
        with redirect_stdout(io.StringIO()):
            await smoke.exercise(session(names=list(smoke.REQUIRED_TOOLS)))

    async def test_missing_required_tool_stops_before_calls(self):
        client = session(names=["szl_yuyay_score"])
        with self.assertRaises(RuntimeError):
            await smoke.exercise(client)
        client.call_tool.assert_not_called()

    async def test_governed_failure_stops_remaining_calls(self):
        client = session([result("failure")])
        with self.assertRaises(RuntimeError):
            await smoke.exercise(client)
        self.assertEqual(client.call_tool.await_count, 1)

    async def test_mcp_error_cannot_pass_a_success_payload(self):
        with self.assertRaises(RuntimeError):
            await smoke.exercise(session([result(is_error=True)]))

    def test_receipt_shape_and_chain_failure_are_rejected(self):
        for change in (
            {"chain_verified": False, "continuum_hash": "a" * 64},
            {"chain_verified": True, "continuum_hash": "not-a-receipt"},
            {},
        ):
            response = result()
            payload = json.loads(response.content[0].text)
            payload["khipu_receipt"] = change
            response.content[0].text = json.dumps(payload)
            with self.subTest(receipt=change), self.assertRaises(RuntimeError):
                smoke.checked_payload(response, "success")

    async def test_wrong_formula_value_is_not_reported_as_pass(self):
        client = session([result(), result(value=0.75)])
        with self.assertRaises(RuntimeError):
            await smoke.exercise(client)
        self.assertEqual(client.call_tool.await_count, 2)

    async def test_injection_case_must_actually_be_declined(self):
        with self.assertRaises(RuntimeError):
            await smoke.exercise(session([result(), result(value=0.5), result()]))

    async def test_main_passes_one_header_and_disables_redirects_and_proxies(self):
        calls = {}
        fake_session = session()

        @asynccontextmanager
        async def http_client(**kwargs):
            calls["http"] = copy.deepcopy(kwargs)
            yield "client"

        @asynccontextmanager
        async def transport(url, **kwargs):
            calls["transport"] = (url, kwargs)
            yield "read", "write"

        @asynccontextmanager
        async def client_session(read, write):
            self.assertEqual((read, write), ("read", "write"))
            yield fake_session

        modules = {
            "httpx2": SimpleNamespace(AsyncClient=http_client),
            "mcp": SimpleNamespace(ClientSession=client_session),
            "mcp.client": SimpleNamespace(),
            "mcp.client.streamable_http": SimpleNamespace(streamable_http_client=transport),
        }
        with patch.dict(sys.modules, modules), patch.dict(smoke.os.environ, {
            "HATUN_MCP_TEST_KEY": "szl_fixture_only",
            "HATUN_MCP_URL": "https://gateway.example/mcp/",
        }, clear=True), redirect_stdout(io.StringIO()):
            await smoke.main()
        self.assertEqual(calls["http"]["headers"], {"Authorization": "Bearer szl_fixture_only"})
        self.assertFalse(calls["http"]["follow_redirects"])
        self.assertFalse(calls["http"]["trust_env"])
        self.assertEqual(calls["http"]["timeout"], 15.0)
        self.assertEqual(calls["transport"][0], "https://gateway.example/mcp/")

    def test_cli_does_not_echo_exception_credentials(self):
        output = io.StringIO()
        with patch.object(smoke, "main", AsyncMock(side_effect=ValueError("szl_do_not_log"))), redirect_stderr(output):
            self.assertEqual(smoke.cli(), 1)
        self.assertNotIn("szl_do_not_log", output.getvalue())
        self.assertEqual(output.getvalue().strip(), "SMOKE FAILED: ValueError")


if __name__ == "__main__":
    unittest.main()
