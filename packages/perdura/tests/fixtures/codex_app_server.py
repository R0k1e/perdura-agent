"""Deterministic Codex App Server JSON-RPC fixture over stdio."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping

APP_ID = "asdk_app_fixturelinear"


def _result(method: str, params: Mapping[str, object], *, mode: str) -> object:
    if method == "initialize":
        return {
            "codexHome": "/fixture/codex-home",
            "platformFamily": "unix",
            "platformOs": "fixture",
            "userAgent": "fixture-codex/1.0",
        }
    if method == "app/read":
        if mode == "missing-app":
            return {"apps": [], "missingAppIds": [APP_ID]}
        return {
            "apps": [{"id": APP_ID, "name": "Linear", "isAccessible": True}],
            "missingAppIds": [],
        }
    if method == "thread/start":
        return {
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "cwd": "/fixture",
            "model": "fixture",
            "modelProvider": "fixture",
            "sandbox": {"type": "readOnly"},
            "thread": {"id": "thread-fixture"},
        }
    if method == "mcpServerStatus/list":
        return {
            "data": [
                {
                    "authStatus": "bearerToken",
                    "name": "codex_apps",
                    "resourceTemplates": [],
                    "resources": [],
                    "serverInfo": {"name": "plugin-runtime", "version": "0.1.0"},
                    "tools": {
                        "linear.list_teams": {
                            "name": "linear.list_teams",
                            "description": "List Linear teams.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "limit": {"type": "integer"},
                                    "includeArchived": {"type": "boolean"},
                                },
                                "required": ["limit", "includeArchived"],
                            },
                            "annotations": {
                                "idempotentHint": True,
                                "readOnlyHint": True,
                            },
                            "_meta": {"connector_id": APP_ID},
                        },
                        "other.read": {
                            "name": "other.read",
                            "inputSchema": {"type": "object"},
                            "_meta": {"connector_id": "asdk_app_other"},
                        },
                    },
                }
            ],
            "nextCursor": None,
        }
    if method == "mcpServer/tool/call":
        if mode == "secret-error":
            raise RuntimeError("connector token fixture-secret-token is invalid")
        if params.get("tool") != "linear.list_teams":
            return {
                "content": [{"type": "text", "text": "unexpected tool"}],
                "isError": True,
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": '{"teams":[{"id":"team-1","name":"R0k1e"}]}',
                }
            ],
            "structuredContent": {"teams": [{"id": "team-1", "name": "R0k1e"}]},
            "isError": False,
        }
    raise ValueError(f"unsupported fixture method={method!r}")


def main() -> None:
    mode = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--mode" else "ok"
    for line in sys.stdin:
        payload = json.loads(line)
        if not isinstance(payload, dict):
            raise ValueError("fixture request must be an object")
        request_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise ValueError("fixture request requires method and object params")
        if mode == "timeout" and method == "initialize":
            time.sleep(10)
        try:
            result = _result(method, params, mode=mode)
            response = {"id": request_id, "result": result}
        except RuntimeError as error:
            response = {
                "id": request_id,
                "error": {"code": -32000, "message": str(error)},
            }
        sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
