"""`values` of odoo_create / odoo_write: dict, list of dicts or JSON string
(Transgenia, 2026-12-01).

Some MCP clients drop the `"type": ["object", "array"]` union from the tool
schema and then send `values` as a JSON-encoded string. The MCP SDK validates
arguments against `inputSchema` before the handler runs, so those calls died
with `Input validation error: '...' is not of type 'object', 'array'`.

Three layers are covered, none of them touches the network:
  (a) the published `inputSchema` (same `jsonschema.validate` the SDK runs),
  (b) the handlers, with a fake connection,
  (c) the SDK's own CallToolRequest handler, end to end.

Run from odoo-rpc-mcp/:
    pytest tests/test_values_schema.py -v
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from mcp import types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP_ROOT = Path("/tmp/mcp-test-values-schema")
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MCP_STORAGE_DIR", str(_TMP_ROOT))
os.environ.setdefault("MCP_SSL_CERTS_DIR", str(_TMP_ROOT / "ssl_certs"))

import server  # noqa: E402


class _FakeConn:
    """Minimal stand-in for OdooConnection. Records calls, never hits Odoo."""

    def __init__(self):
        self.alias = "transgenia_v19"
        self.url = "https://example.invalid"
        self.calls = []
        self._next_id = 100

    def execute_kw(self, model, method, args, kwargs=None):
        self.calls.append((model, method, args))
        if method == "create":
            self._next_id += 1
            return self._next_id
        if method == "write":
            return True
        raise AssertionError(f"Unexpected method {method}")


@pytest.fixture(autouse=True)
def _stub_mgr(monkeypatch):
    """`_execute_tool` calls `_mgr()` before dispatching; stub it so the
    test doesn't need a real ConnectionManager on disk."""
    monkeypatch.setattr(server, "_mgr", lambda: SimpleNamespace(get=lambda alias: None))
    monkeypatch.delenv("MCP_ENFORCE_VOBO", raising=False)


@pytest.fixture
def fake_conn(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(server, "_conn", lambda args: conn)
    return conn


def _schema(tool_name):
    return next(t.inputSchema for t in server.TOOLS if t.name == tool_name)


def _create_args(values):
    return {"model": "res.partner", "values": values}


def _write_args(values):
    return {"model": "res.partner", "ids": [7], "values": values}


# ── (a) Published inputSchema ──────────────────────────────────

@pytest.mark.parametrize("tool_name", ["odoo_create", "odoo_write"])
def test_schema_is_valid_json_schema(tool_name):
    jsonschema.Draft202012Validator.check_schema(_schema(tool_name))


@pytest.mark.parametrize("values", [
    {"name": "A"},
    [{"name": "A"}, {"name": "B"}],
    '{"name": "A"}',
    '[{"name": "A"}, {"name": "B"}]',
])
def test_create_schema_accepts(values):
    jsonschema.validate(instance=_create_args(values), schema=_schema("odoo_create"))


@pytest.mark.parametrize("values", [5, True, None, [1, 2], ["a"]])
def test_create_schema_rejects(values):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=_create_args(values), schema=_schema("odoo_create"))


@pytest.mark.parametrize("values", [{"name": "B"}, '{"name": "B"}'])
def test_write_schema_accepts(values):
    jsonschema.validate(instance=_write_args(values), schema=_schema("odoo_write"))


@pytest.mark.parametrize("values", [5, True, None, [{"name": "B"}]])
def test_write_schema_rejects(values):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=_write_args(values), schema=_schema("odoo_write"))


# ── (b) Handlers coerce JSON strings ───────────────────────────

@pytest.mark.parametrize("values", [{"name": "A"}, '{"name": "A"}'])
def test_create_single_record(fake_conn, values):
    result = server._execute_tool("odoo_create", _create_args(values))
    assert result == {"created_ids": [101]}
    assert fake_conn.calls == [("res.partner", "create", [{"name": "A"}])]


@pytest.mark.parametrize("values", [
    [{"name": "A"}, {"name": "B"}],
    '[{"name": "A"}, {"name": "B"}]',
])
def test_create_batch(fake_conn, values):
    result = server._execute_tool("odoo_create", _create_args(values))
    assert result == {"created_ids": [101, 102]}
    assert fake_conn.calls == [
        ("res.partner", "create", [{"name": "A"}]),
        ("res.partner", "create", [{"name": "B"}]),
    ]


@pytest.mark.parametrize("values", [{"name": "B"}, '{"name": "B"}'])
def test_write_record(fake_conn, values):
    result = server._execute_tool("odoo_write", _write_args(values))
    assert result == {"success": True, "ids": [7]}
    assert fake_conn.calls == [("res.partner", "write", [[7], {"name": "B"}])]


@pytest.mark.parametrize("tool_name,args", [
    ("odoo_create", _create_args('{"name": "secret-payload"')),   # truncated JSON
    ("odoo_create", _create_args("5")),                           # JSON, not a dict
    ("odoo_create", _create_args('["secret-payload"]')),          # list of non-dicts
    ("odoo_create", _create_args('"secret-payload"')),            # JSON string
    ("odoo_write", _write_args("secret-payload")),                # not JSON at all
    ("odoo_write", _write_args('[{"name": "secret-payload"}]')),  # write takes one dict
    ("odoo_write", _write_args("null")),
])
def test_bad_string_is_refused_before_reaching_odoo(fake_conn, tool_name, args):
    with pytest.raises(ValueError) as exc:
        server._execute_tool(tool_name, args)
    assert "'values'" in str(exc.value)
    assert "secret-payload" not in str(exc.value)  # the error never echoes data
    assert fake_conn.calls == []


# ── (c) Through the SDK validation that used to reject the call ─

def _call_through_sdk(monkeypatch, name, arguments):
    async def _session():
        return SimpleNamespace(session_key="test")

    monkeypatch.setattr(server, "resolve_session_context", _session)
    handler = server.mcp_server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    result = asyncio.run(handler(request)).root
    return result.isError, result.content[0].text


@pytest.mark.parametrize("values", ['{"name": "A"}', {"name": "A"}])
def test_sdk_lets_create_through(monkeypatch, fake_conn, values):
    is_error, text = _call_through_sdk(monkeypatch, "odoo_create", _create_args(values))
    assert not is_error
    assert json.loads(text) == {"created_ids": [101]}
    assert fake_conn.calls == [("res.partner", "create", [{"name": "A"}])]


def test_sdk_lets_batch_create_string_through(monkeypatch, fake_conn):
    is_error, text = _call_through_sdk(
        monkeypatch, "odoo_create", _create_args('[{"name": "A"}, {"name": "B"}]'))
    assert not is_error
    assert json.loads(text) == {"created_ids": [101, 102]}


@pytest.mark.parametrize("values", ['{"name": "B"}', {"name": "B"}])
def test_sdk_lets_write_through(monkeypatch, fake_conn, values):
    is_error, text = _call_through_sdk(monkeypatch, "odoo_write", _write_args(values))
    assert not is_error
    assert json.loads(text) == {"success": True, "ids": [7]}
    assert fake_conn.calls == [("res.partner", "write", [[7], {"name": "B"}])]


@pytest.mark.parametrize("tool_name,args", [
    ("odoo_create", _create_args(5)),
    ("odoo_write", _write_args(5)),
])
def test_sdk_still_rejects_a_number(monkeypatch, fake_conn, tool_name, args):
    is_error, text = _call_through_sdk(monkeypatch, tool_name, args)
    assert is_error
    assert text.startswith("Input validation error")
    assert fake_conn.calls == []


def test_sdk_reports_undecodable_string_as_tool_error(monkeypatch, fake_conn):
    _is_error, text = _call_through_sdk(
        monkeypatch, "odoo_write", _write_args("secret-payload"))
    assert text.startswith("Error: 'values' is a string but not valid JSON")
    assert "secret-payload" not in text
    assert fake_conn.calls == []
