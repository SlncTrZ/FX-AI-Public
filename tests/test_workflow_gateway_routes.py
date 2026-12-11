"""Workflow telemetry stays behind existing read-only gateways, 2026-11-07 00:15."""
from scripts import lan_gateway, owner_gateway


def test_workflow_is_an_allowed_read_only_gateway_route():
    route = '/api/execution-workflow'
    assert lan_gateway.allowed_route('GET', route)
    assert route in owner_gateway.READ_ROUTES
    assert not lan_gateway.allowed_route('POST', route)
    assert route not in owner_gateway.CONTROL_ROUTES


def test_owner_instance_config_gateway_route_and_permissions():
    route = "/api/owner/instance-config"
    # Route membership in write control sets
    assert route in owner_gateway.CONTROL_ROUTES
    assert route in owner_gateway.OWNER_SETUP_WRITE
    assert not lan_gateway.allowed_route("POST", route)

    # Handler permission verification
    replies = []
    proxied = []
    handler = owner_gateway.Handler.__new__(owner_gateway.Handler)
    handler.reply = lambda code, payload: replies.append((code, payload))
    handler._proxy = lambda method, r, body: proxied.append((method, r, body))
    handler._route = lambda: route
    handler.origin_allowed = lambda: True

    # 1. Unauthenticated (role is None) -> 401
    handler._role = lambda: None
    handler.do_POST()
    assert replies[-1] == (401, {"error": "LOGIN_REQUIRED"})

    # 2. Viewer role -> 403 VIEWER_READ_ONLY
    handler._role = lambda: "viewer"
    handler.do_POST()
    assert replies[-1] == (403, {"error": "VIEWER_READ_ONLY"})

    # 3. Owner role but missing X-Forex-AI-Action header -> 403 OWNER_ACTION_HEADER_REQUIRED
    handler._role = lambda: "owner"
    handler.headers = {"Content-Type": "application/json"}
    handler.do_POST()
    assert replies[-1] == (403, {"error": "OWNER_ACTION_HEADER_REQUIRED"})

    # 4. Valid owner role, headers and JSON body -> proxied to backend
    handler.headers = {
        "X-Forex-AI-Action": "operator-v1",
        "Content-Type": "application/json",
    }
    handler._body = lambda max_size: b'{"instance_id": "test", "parameters": {}}'
    handler.do_POST()
    assert len(proxied) == 1
    assert proxied[0] == ("POST", route, b'{"instance_id": "test", "parameters": {}}')

