"""Local Spec 027 MCP registry and shared JSON-RPC dispatcher."""

from __future__ import annotations

import hmac
import re
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from ipaddress import ip_address
from os import environ
from time import monotonic
from urllib.parse import parse_qsl

from starlette.responses import Response

from app.core.config import get_settings
from app.modules.quality_guards import _scope_key as _quality_scope_selector
from app.modules.submission_hub import _validate_payload
from app.submission_hub.service import canonical_json_bytes, parse_strict_json

from . import history
from .service import ACCOUNT, OpsCenterError, OpsCenterService, _identifier, _region

PROTOCOL_VERSION = "2025-11-25"
_SERVER_INFO = {"name": "katyusha-ops-center", "version": "1.0.0"}
_NO_STORE = {"Cache-Control": "no-store", "X-Katyusha-Brain-Calls": "0"}
_REJECTED = "@REJECTED"
_PARSE_FAILURES = (ValueError, ArithmeticError, RecursionError)
_POSSIBLE_CALL = re.compile(rb'"method"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _object(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_TEXT = {"type": "string", "minLength": 1}
_REGION = {**_TEXT, "pattern": r"^[A-Za-z0-9_]+$"}
_UUID = {**_TEXT, "format": "uuid"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}
_REF = {"oneOf": [_TEXT, _object({"kind": _TEXT, "id": _TEXT}, ("kind", "id"))]}
_DATE_TIME = {**_TEXT, "format": "date-time"}


def _enum(*items):
    return {"type": "string", "enum": list(items)}


@dataclass(frozen=True)
class _Tool:
    description: str
    operation: str
    action: str
    inputs: dict
    outputs: tuple[str, ...]
    toggle: str | None = None

    def descriptor(self, name):
        return {
            "name": name, "description": self.description, "inputSchema": deepcopy(self.inputs),
            "outputSchema": {"type": "object", "required": ["brain_calls", *self.outputs],
                             "properties": {"brain_calls": {"type": "integer", "const": 0}}},
            "annotations": {"readOnlyHint": self.toggle is None, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
        }


def _tool(description, method, action, required, optional, outputs, *, toggle=None, revision=0):
    fields = {"region": _REGION, **required}
    if toggle:
        fields.update(request_id=_UUID, expected_revision={"type": "integer", "minimum": 0, "default": revision})
    return _Tool(description, method, action, _object({**fields, **optional}, fields), outputs, toggle)


TOOLS = {
    "katyusha_catalog_search": _tool(
        "Search locally verified catalog evidence.", "search_catalog", "catalog.read",
        {"query": _TEXT}, {"kind": _enum("FIELD", "DATASET", "OPERATOR", "field", "dataset", "operator"),
                           "limit": _LIMIT}, ("items", "status", "source"),
    ),
    "katyusha_alpha_dossier": _tool(
        "Read a scoped saved Alpha Dossier.", "get_alpha_dossier", "dossier.read",
        {"alpha_id": _TEXT}, {}, ("dossier", "links", "status"),
    ),
    "katyusha_staging_summary": _tool(
        "Read saved staging summaries and coverage.", "get_staging_summary", "staging.read",
        {}, {"status": _enum("STAGED", "SUBMITTED", "REMOVED"), "limit": _LIMIT}, ("items", "coverage"),
    ),
    "katyusha_preflight_check": _tool(
        "Evaluate verified local candidate evidence with Preflight.", "get_preflight_check", "preflight.read",
        {"candidate_ref": _REF}, {}, ("source_refs",),
    ),
    "katyusha_radar_status": _tool(
        "Read saved Radar evidence and coverage.", "get_radar_status", "radar.read",
        {}, {"snapshot_id": _UUID}, ("snapshot", "status"),
    ),
    "katyusha_job_status": _tool(
        "Read a scoped job, its blockers and redacted receipt.", "get_job", "jobs.read",
        {"job_id": _UUID}, {}, ("id", "status", "receipt", "blockers"),
    ),
    "katyusha_cost_roi_summary": _tool(
        "Summarize saved regional costs and ROI.", "get_cost_roi", "cost_roi.read",
        {"from": _DATE_TIME, "to": _DATE_TIME}, {}, ("branches", "coverage"),
    ),
    "katyusha_playbook_query": _tool(
        "Query saved and verified Playbook exemplars.", "get_playbook", "playbook.read",
        {}, {"version": {"type": "integer", "minimum": 1}, "operator": _TEXT, "dataset": _TEXT,
             "limit": _LIMIT}, ("items", "version"),
    ),
    "katyusha_osmosis_preview": _tool(
        "Save a local order preview for a sealed Osmosis plan.", "create_order_preview", "order_preview.create",
        {"scope_key": {**_TEXT, "pattern": r"^[A-Z0-9_]+/D(?:0|[1-9][0-9]*)$"}, "plan_ref": _REF},
        {}, ("id", "status", "order_changes", "links"), toggle="mcp_osmosis_preview", revision=1,
    ),
    "katyusha_queue_enqueue": _tool(
        "Propose an unconfirmed correlation queue item.", "enqueue_correlation", "queue.enqueue",
        {"alpha_id": _TEXT, "check_kind": _enum("PRODUCTION", "SELF", "PP"), "source_ref": _REF},
        {"priority": {"type": "integer", "minimum": 0, "maximum": 2, "default": 1}},
        ("deduplicated",), toggle="mcp_queue_enqueue",
    ),
}


@dataclass(frozen=True)
class MCPCaller:
    """A trusted local credential's configured actor and capabilities."""

    caller_id: str
    capabilities: frozenset[str] = frozenset({"read"})


@dataclass
class _Connection:
    phase: str = "NEW"


class _RPCError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


def _reply(request_id, *, result=None, error=None):
    payload = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        return {**payload, "error": {"code": error.code, "message": error.message}}
    return {**payload, "result": result}


def _tool_result(data, *, error=False):
    return {"content": [{"type": "text", "text": canonical_json_bytes(data).decode("utf-8")}],
            "structuredContent": data, "isError": error}


def _schema_valid(schema, value):
    if "oneOf" in schema:
        return sum(_schema_valid(option, value) for option in schema["oneOf"]) == 1
    if schema["type"] == "object":
        fields = schema["properties"]
        return (isinstance(value, dict) and set(schema["required"]) <= value.keys() <= fields.keys()
                and all(_schema_valid(fields[key], item) for key, item in value.items()))
    if schema["type"] == "integer":
        return type(value) is int and schema.get("minimum", value) <= value <= schema.get("maximum", value)
    if not _identifier(value) or ("enum" in schema and value not in schema["enum"]):
        return False
    if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
        return False
    try:
        if schema.get("format") == "uuid":
            history._uuid(value)
        elif schema.get("format") == "date-time":
            history._time(value)
    except history.HistoryError:
        return False
    return True


def _claimed_call(raw, payload=None):
    if isinstance(payload, dict):
        return payload.get("method") == "tools/call"
    if isinstance(payload, list):
        return any(_claimed_call(b"", item) for item in payload if isinstance(item, (dict, list)))
    for token in _POSSIBLE_CALL.findall(raw):
        try:
            if parse_strict_json(b'"' + token + b'"') == "tools/call":
                return True
        except _PARSE_FAILURES:
            continue
    return False


def load_callers():
    """Load the trusted launcher's local capabilities for either transport."""
    records = parse_strict_json(environ.get("KATYUSHA_MCP_CALLERS", "{}"))
    if not isinstance(records, dict):
        raise ValueError("Invalid MCP caller provisioning.")
    callers = {}
    for secret, record in records.items():
        if (not isinstance(record, dict) or record.keys() != {"caller_id", "capabilities"}
                or not isinstance(record["capabilities"], list)
                or any(not isinstance(value, str) for value in record["capabilities"])):
            raise ValueError("Invalid MCP caller provisioning.")
        callers[secret] = MCPCaller(record["caller_id"], frozenset(record["capabilities"]))
    return callers


def scope_selector(key):
    normalized = "".join(char for char in key.casefold() if char.isalnum())
    additional = {
        "userid", "user", "callerid", "caller", "capability", "capabilities", "session", "sessiontoken",
        "scopeaccount", "scopeactor", "scopeowner", "xregion", "xscopekey", "xview", "requesthash",
    }
    # MCP initialization uses the standard capabilities field as protocol metadata.
    return (_quality_scope_selector(normalized) or normalized in additional
            or normalized.removeprefix("x") in additional)


def reject_scope(value, *, selectors=()):
    def visit(item, path=()):
        if isinstance(item, dict):
            for key, child in item.items():
                field = (*path, key)
                if field not in selectors and (scope_selector(key) or key in {"region", "scope_key", "view"}):
                    raise OpsCenterError("INVALID_INPUT", "Caller identity and scope are selected by the server.")
                visit(child, field)
        elif isinstance(item, list):
            for child in item:
                visit(child, (*path, None))

    visit(value)


def guard_http(request, expected_port, frontend_origin):
    headers = request.headers
    hosts, origins = headers.getlist("host"), headers.getlist("origin")
    sites, modes = headers.getlist("sec-fetch-site"), headers.getlist("sec-fetch-mode")
    host = hosts[0] if len(hosts) == 1 else ""
    match = re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", host, re.I)
    try:
        address = ip_address(request.client.host if request.client else "")
        local = (getattr(address, "ipv4_mapped", None) or address).is_loopback
    except ValueError:
        local = False
    scheme = request.scope["scheme"]
    port = int(match[2]) if match and match[2] else (443 if scheme == "https" else 80)
    if (not local or not match or port != expected_port or len(origins) > 1
            or any(origin not in {f"{scheme}://{host}", frontend_origin} for origin in origins)
            or len(sites) > 1 or any(site not in {"same-origin", "same-site", "none"} for site in sites)
            or len(modes) > 1 or any(mode not in {"cors", "same-origin"} for mode in modes)):
        raise OpsCenterError("LOCAL_ACCESS_DENIED", "Ops Center requires approved loopback access.")
    try:
        raw_query = request.scope["query_string"].decode("ascii")
        if re.search(r"%(?![a-fA-F0-9]{2})", raw_query):
            raise ValueError
        keys = [key for key, _ in parse_qsl(raw_query, keep_blank_values=True, errors="strict", strict_parsing=True)]
        if (len(set(keys)) != len(keys)
                or any(not key or any(ord(char) < 32 or ord(char) == 127 for char in key) for key in keys)
                or any(scope_selector(key) for key in (*headers.keys(), *keys))
                or any(key in {"region", "scope_key", "scope-key", "view"} for key in headers)):
            raise ValueError
    except ValueError:
        raise OpsCenterError("INVALID_INPUT", "Invalid query or caller scope selector.") from None


class MCPServer:
    """Provision callers in the host and bind each call to the current local selection."""

    def __init__(self, service=None, *, credentials=None, expected_port=None, frontend_origin=None):
        self.service = service if service is not None else OpsCenterService()
        self.credentials = dict(credentials or {})
        for secret, caller in self.credentials.items():
            if (not isinstance(secret, str) or not secret.isascii() or not secret
                    or any(char.isspace() for char in secret) or not isinstance(caller, MCPCaller)
                    or not _identifier(caller.caller_id) or caller.caller_id == secret):
                raise ValueError("Invalid MCP caller provisioning.")
        settings = get_settings()
        self.expected_port = settings.port if expected_port is None else expected_port
        self.frontend_origin = settings.frontend_dev_origin if frontend_origin is None else frontend_origin

    def _caller(self, secret):
        if isinstance(secret, str) and secret.isascii():
            for key, caller in self.credentials.items():
                if hmac.compare_digest(key, secret):
                    return caller
        raise OpsCenterError("AUTH_REQUIRED", "A provisioned local MCP credential is required.")

    def _bind(self, caller, channel):
        service = copy(self.service)
        service._channel = channel
        if caller is None:
            service._identity = lambda: None
            service._permission = lambda *_: False
            return service

        context = self.service._identity_value()

        def identity():
            try:
                current = self.service._identity_value()
            except OpsCenterError:
                return None
            if current == context:
                return (current[0], caller.caller_id, *current[2:])
            return None

        def permission(db, scope, action):
            if action.endswith(".read"):
                has_capability = "read" in caller.capabilities or action in caller.capabilities
            else:
                toggle = next((tool.toggle for tool in TOOLS.values() if tool.action == action), None)
                has_capability = toggle is not None and toggle in caller.capabilities
            if not has_capability:
                return False
            base_scope = replace(scope, actor_id=context[1], channel=self.service._channel)
            return self.service._permission(db, base_scope, action) is True

        service._identity, service._permission = identity, permission
        return service

    @staticmethod
    def _availability(db, service, scope, tool):
        try:
            service._authorize(db, scope, tool.action)
        except OpsCenterError as exc:
            if exc.code != "POLICY_DENIED":
                raise
            return False, exc.message
        return True, None

    def list_tools(self, service, region=None, *, include_disabled=False):
        partition = _region(region, account_default=True)
        if region is None:
            _, _, *selected = service._identity_value()
            if selected:
                partition = _region(selected[0])
        # Discovery authorizes each tool independently, including granular read capabilities.
        with self.service._sessions() as db, db.begin():
            history._ensure_read_snapshot(db)
            scope = service._scope(db, partition)
            policy = service._policy(db, scope.account_id)
            tools = []
            for name, tool in TOOLS.items():
                enabled, reason = self._availability(db, service, scope, tool)
                if enabled or include_disabled:
                    descriptor = tool.descriptor(name)
                    if include_disabled:
                        descriptor.update(enabled=enabled, denied_reason=reason)
                    tools.append(descriptor)
            if service._scope(db, partition) != scope:
                raise OpsCenterError("AUTH_REQUIRED", "The verified local selection changed.")
            return {"tools": tools, "policy_revision": policy.revision if policy else 0, "brain_calls": 0}

    @staticmethod
    def _audit(service, name, status, started, *, region=None, reason="MCP_INVOCATION", quarantined=False):
        try:
            service.record_mcp_call(tool_name=name, status=status, started=started, region=region,
                                    reason=reason, quarantined=quarantined)
        except Exception:
            raise _RPCError(-32603, "The MCP audit could not be committed.") from None

    def _call(self, service, params, started):
        name = params.get("name") if isinstance(params, dict) else None
        args = params.get("arguments") if isinstance(params, dict) else None
        registered = isinstance(name, str) and name in TOOLS
        marker = name if registered else _REJECTED
        region = args.get("region") if isinstance(args, dict) else None
        if (not isinstance(params, dict) or params.keys() != {"name", "arguments"}
                or not _identifier(name) or not isinstance(args, dict)):
            self._audit(service, marker, "ERROR", started, region=region, reason="INVALID_INPUT")
            raise _RPCError(-32602, "Invalid tool call parameters.")
        if not registered:
            self._audit(service, marker, "DENIED", started, region=region, reason="UNKNOWN_TOOL")
            return _tool_result(dict(code="NOT_FOUND", message="The tool is unavailable.",
                                     reason="UNKNOWN_TOOL", brain_calls=0), error=True)
        tool = TOOLS[name]
        if not _schema_valid(tool.inputs, args):
            self._audit(service, name, "ERROR", started, region=region, reason="INVALID_INPUT")
            raise _RPCError(-32602, "Arguments do not match the tool schema.")

        arguments = dict(args)
        if name == "katyusha_cost_roi_summary":
            arguments.update(from_ts=arguments.pop("from"), to_ts=arguments.pop("to"))
        if tool.toggle:
            # The service checks the capability and policy again at its write boundary.
            # The command owns all replay and commit audits for these two tools.
            arguments["mcp_started"] = started
        try:
            data = getattr(service, tool.operation)(**arguments)
            result = _tool_result(data)
        except OpsCenterError as exc:
            if not tool.toggle:
                self._audit(service, name, "DENIED" if exc.status_code in (401, 403, 404) else "ERROR",
                            started, region=region, reason=exc.code)
            if exc.status_code >= 500:
                raise _RPCError(-32603, "The tool could not complete.") from None
            return _tool_result(dict(code=exc.code, message=exc.message, reason=exc.code, brain_calls=0), error=True)
        except Exception:
            if not tool.toggle:
                self._audit(service, name, "ERROR", started, region=region, reason="INTERNAL_ERROR")
            raise _RPCError(-32603, "The tool could not complete.") from None
        if not tool.toggle:
            self._audit(service, name, "OK", started, region=region)
        return result

    def _dispatch(self, service, payload, started, *, connection=None):
        request_id = None
        notification = False
        call_pending = _claimed_call(b"", payload)
        try:
            if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                    or not isinstance(payload.get("method"), str)
                    or payload.keys() - {"jsonrpc", "id", "method", "params"}
                    or ("id" in payload and type(payload["id"]) not in (str, int))):
                raise _RPCError(-32600, "Invalid JSON-RPC request.")
            request_id = payload.get("id")
            notification = "id" not in payload
            method, params = payload["method"], payload.get("params", {})
            selectors = {
                "initialize": {("params", "capabilities")},
                "tools/call": {("params", "arguments", "region"), ("params", "arguments", "scope_key")},
            }
            try:
                reject_scope(payload, selectors=selectors.get(method, ()))
            except OpsCenterError:
                raise _RPCError(-32602, "Caller identity and scope are selected by the server.") from None
            if connection is not None:
                expected = {"NEW": "initialize", "NEGOTIATED": "notifications/initialized"}.get(connection.phase)
                if (expected is not None and method != expected
                        or expected is None and method in {"initialize", "notifications/initialized"}):
                    raise _RPCError(-32600, "Invalid stdio initialization sequence.")
            if method == "initialize":
                if (notification or not isinstance(params, dict)
                        or params.keys() != {"protocolVersion", "capabilities", "clientInfo"}
                        or params.get("protocolVersion") != PROTOCOL_VERSION
                        or not isinstance(params.get("capabilities"), dict)
                        or not isinstance(params.get("clientInfo"), dict)
                        or not all(_identifier(params["clientInfo"].get(key)) for key in ("name", "version"))):
                    raise _RPCError(-32602, "Invalid initialization parameters or unsupported protocol version.")
                if connection is not None:
                    connection.phase = "NEGOTIATED"
                return _reply(request_id, result={"protocolVersion": PROTOCOL_VERSION, "serverInfo": _SERVER_INFO,
                                                  "capabilities": {"tools": {"listChanged": False}}})
            if method == "notifications/initialized":
                if not notification or params != {}:
                    raise _RPCError(-32602, "Expected an initialized notification.")
                if connection is not None:
                    connection.phase = "READY"
                return None
            if method in {"ping", "tools/list"}:
                if params != {} or notification:
                    raise _RPCError(-32602, "Invalid RPC parameters.")
                result = {} if method == "ping" else {"tools": self.list_tools(service)["tools"]}
            elif method == "tools/call":
                if notification:
                    raise _RPCError(-32600, "Tool calls require a JSON-RPC ID.")
                call_pending = False
                result = self._call(service, params, started)
            else:
                raise _RPCError(-32601, "Unsupported RPC method.")
            return _reply(request_id, result=result)
        except (OpsCenterError, _RPCError) as exc:
            if call_pending:
                try:
                    self._audit(service, _REJECTED, "ERROR", started, reason="INVALID_INPUT", quarantined=True)
                except _RPCError as audit_error:
                    exc = audit_error
            if isinstance(exc, OpsCenterError):
                exc = _RPCError(-32603, "The local MCP request could not complete.")
            return None if notification else _reply(request_id, error=exc)

    def _parse(self, service, raw, started):
        try:
            payload = parse_strict_json(raw)
            history._validate_json(payload)
            _validate_payload(payload, allow_account=True)
            return payload, None
        except _PARSE_FAILURES:
            error = _RPCError(-32700, "Expected strict UTF-8 JSON.")
            if _claimed_call(raw):
                try:
                    self._audit(service, _REJECTED, "ERROR", started, reason="PARSE_ERROR", quarantined=True)
                except _RPCError as audit_error:
                    error = audit_error
            return None, error

    def _guard_http(self, request):
        guard_http(request, self.expected_port, self.frontend_origin)

    @staticmethod
    def _json_response(payload, status=200, *, headers=None):
        return Response(canonical_json_bytes(payload), status_code=status, media_type="application/json",
                        headers={**_NO_STORE, **(headers or {})})

    def _http_error(self, exc, *, headers=None):
        return self._json_response({"error": {"code": exc.code, "message": exc.message, "details": {}}},
                                   exc.status_code, headers=headers)

    def _http_service(self, request):
        values = request.headers.getlist("authorization")
        match = re.fullmatch(r"Bearer ([\x21-\x7e]+)", values[0], re.I) if len(values) == 1 else None
        return self._bind(self._caller(match[1] if match else None), "HTTP_MCP")

    async def handle_http_rpc(self, request):
        """Handle a loopback HTTP RPC request without creating session state."""
        started = monotonic()
        raw = await request.body() if request.method == "POST" else b""
        unverified = self._bind(None, "HTTP_MCP")

        def transport_error(error):
            if _claimed_call(raw):
                try:
                    self._audit(unverified, _REJECTED, "DENIED", started, reason=error.code, quarantined=True)
                except _RPCError as exc:
                    return self._json_response(_reply(None, error=exc), 500)
            return self._http_error(error)

        try:
            self._guard_http(request)
            if request.query_params:
                raise OpsCenterError("INVALID_INPUT", "RPC does not accept query parameters.")
            if request.method == "OPTIONS":
                method = request.headers.getlist("access-control-request-method")
                requested = request.headers.getlist("access-control-request-headers")
                allowed = {"authorization", "content-type", "mcp-protocol-version", "accept"}
                if (method != ["POST"] or len(requested) > 1 or "origin" not in request.headers
                        or any(header.strip().lower() not in allowed for value in requested for header in value.split(","))):
                    raise OpsCenterError("INVALID_INPUT", "Invalid MCP preflight.")
                return Response(status_code=204, headers={**_NO_STORE, "Vary": "Origin",
                    "Access-Control-Allow-Origin": request.headers["origin"], "Access-Control-Allow-Methods": "POST",
                    "Access-Control-Allow-Headers": ", ".join(sorted(allowed))})
            if request.method != "POST":
                return self._http_error(OpsCenterError("METHOD_NOT_ALLOWED", "Use POST for MCP RPC."),
                                        headers={"Allow": "POST, OPTIONS"})
            service = self._http_service(request)
            content = request.headers.getlist("content-type")
            accept = {part.partition(";")[0].strip().lower() for value in request.headers.getlist("accept")
                      for part in value.split(",") if not re.search(r";\s*q=0(?:\.0*)?\s*$", part, re.I)}
            if (len(content) != 1 or content[0].partition(";")[0].strip().lower() != "application/json"
                    or not {"application/json", "text/event-stream"} <= accept):
                raise OpsCenterError("INVALID_INPUT", "Expected JSON content and both MCP Accept media types.")
        except OpsCenterError as exc:
            return transport_error(exc)
        payload, error = self._parse(unverified, raw, started)
        if error is not None:
            return self._json_response(_reply(None, error=error), 400 if error.code == -32700 else 500)
        version = request.headers.getlist("mcp-protocol-version")
        if version and version != [PROTOCOL_VERSION]:
            error = _RPCError(-32600, "Unsupported MCP protocol version.")
            if _claimed_call(raw, payload):
                try:
                    self._audit(unverified, _REJECTED, "DENIED", started, reason="INVALID_INPUT", quarantined=True)
                except _RPCError as exc:
                    error = exc
            return self._json_response(_reply(None, error=error), 400 if error.code != -32603 else 500)
        reply = self._dispatch(service, payload, started)
        if reply is None:
            return Response(status_code=202, headers=_NO_STORE)
        return self._json_response(reply)

    def serve_stdio(self, stdin, stdout, *, credential):
        """Serve one JSON-RPC message per line after offline launcher authentication."""
        caller = self._caller(credential)
        self._bind(caller, "STDIO_MCP").resolve_verified_account()
        connection = _Connection()
        for line in stdin:
            raw = line.encode("utf-8") if isinstance(line, str) else line
            started = monotonic()
            unverified = self._bind(None, "STDIO_MCP")
            payload, error = self._parse(unverified, raw, started)
            if error is None:
                try:
                    service = self._bind(caller, "STDIO_MCP")
                    reply = self._dispatch(service, payload, started, connection=connection)
                except OpsCenterError:
                    error = _RPCError(-32603, "The verified local MCP identity is unavailable.")
                    if _claimed_call(raw, payload):
                        try:
                            self._audit(unverified, _REJECTED, "DENIED", started,
                                        reason="AUTH_REQUIRED", quarantined=True)
                        except _RPCError as exc:
                            error = exc
            if error is not None:
                reply = _reply(None, error=error)
            if reply is not None:
                stdout.write(canonical_json_bytes(reply) + b"\n")
                stdout.flush()


async def handle_http_rpc(server, request):
    return await server.handle_http_rpc(request)


def list_tools(server, request):
    """HTTP discovery for the same guarded, provisioned local caller."""
    try:
        server._guard_http(request)
        if set(request.query_params) - {"region"}:
            raise OpsCenterError("INVALID_INPUT", "Invalid discovery query.")
        service = server._http_service(request)
        results = server.list_tools(service, request.query_params.get("region"), include_disabled=True)
        return server._json_response(results)
    except OpsCenterError as exc:
        return server._http_error(exc)
    except Exception:
        return server._http_error(OpsCenterError("INTERNAL_ERROR", "MCP discovery could not complete."))


def serve_stdio(server, stdin, stdout, *, credential):
    return server.serve_stdio(stdin, stdout, credential=credential)


__all__ = ["MCPCaller", "MCPServer", "PROTOCOL_VERSION", "TOOLS", "handle_http_rpc", "list_tools", "serve_stdio"]
