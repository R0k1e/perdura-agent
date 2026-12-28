"""A local Feishu SDK transport; the real adapter owns dispatch and ACK."""

import asyncio
import json
import queue
import time
from types import ModuleType, SimpleNamespace

import pytest
from lark_oapi.api.im.v1 import CreateMessageResponse
from lark_oapi.core.model import RawRequest

from helpers.builtin_plugins import builtin_plugin_module


class _SDKConnection:
    def __init__(self, owner, app_id, event_handler):
        self.owner = owner
        self.app_id = app_id
        self.handler = event_handler

    async def _connect(self):
        self.owner.connections.append((self.app_id, time.monotonic()))
        refusal = self.owner.refusals.get(self.app_id)
        if refusal is not None:
            raise refusal

    async def _disconnect(self):
        return None

    def start(self):
        self.owner.module.loop.run_until_complete(self._connect())
        while (payload := self.owner.incoming.get()) is not None:
            try:
                request = RawRequest()
                request.uri = "/fixture/event"
                request.body = payload
                response = self.handler.do(request)
                if response.status_code != 200:
                    raise RuntimeError(
                        f"SDK event dispatch failed: status={response.status_code}"
                    )
            except Exception as error:
                self.owner.errors.append(error)
            self.owner.loop.call_soon_threadsafe(self.owner.acknowledged.set)


class _SDKBuilder:
    def __init__(self, owner):
        self.owner = owner

    def app_id(self, value):
        return self

    def app_secret(self, value):
        return self

    def timeout(self, value):
        return self

    def log_level(self, value):
        return self

    def build(self):
        return SimpleNamespace(
            config=SimpleNamespace(domain="https://open.feishu.cn"),
            im=SimpleNamespace(
                v1=SimpleNamespace(
                    message=SimpleNamespace(
                        create=self.owner.create_message,
                        get=self.owner.get_message,
                    ),
                    chat=SimpleNamespace(get=self.owner.identity),
                )
            ),
            contact=SimpleNamespace(
                v3=SimpleNamespace(user=SimpleNamespace(get=self.owner.identity))
            ),
        )


class ScriptedFeishuTransport:
    chat_id = "approval-chat"
    app_id = "approval-application"

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.loop = asyncio.get_running_loop()
        self.incoming: queue.Queue[bytes | None] = queue.Queue()
        self.acknowledged = asyncio.Event()
        self.card_sent = asyncio.Event()
        self.errors: list[Exception] = []
        # What the service answers a connection of an application with, and when
        # each one arrived.
        self.refusals: dict[str, Exception] = {}
        self.connections: list[tuple[str, float]] = []
        self.cards: list[dict] = []
        self.messages: list[tuple[str, dict]] = []
        self.module = SimpleNamespace(Client=self.connection)
        feishu = builtin_plugin_module("feishu", "adapter")
        monkeypatch.setattr(feishu.lark.Client, "builder", lambda: _SDKBuilder(self))
        self.serve(monkeypatch, feishu)

    def serve(self, monkeypatch: pytest.MonkeyPatch, adapter: ModuleType) -> None:
        """Also carry the Feishu adapter of another package revision."""

        monkeypatch.setattr(
            adapter, "load_websocket_client_module", lambda: self.module
        )
        monkeypatch.setattr(adapter, "fetch_bot_identity", self.bot_identity)

    async def bot_identity(self, config):
        return None

    def connection(self, app_id, *args, event_handler):
        return _SDKConnection(self, app_id, event_handler)

    def identity(self, request):
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(
                name="Approval conversation", user=SimpleNamespace(name="Operator")
            ),
        )

    def get_message(self, request):
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(items=[]),
        )

    def create_message(self, request):
        body = request.request_body
        content = json.loads(body.content)
        self.messages.append((body.msg_type, content))
        if body.msg_type == "interactive":
            self.cards.append(content)
            self.loop.call_soon_threadsafe(self.card_sent.set)
        return CreateMessageResponse(
            {
                "code": 0,
                "msg": "ok",
                "data": {
                    "message_id": f"provider-{len(self.messages)}",
                    "chat_id": self.chat_id,
                },
            }
        )

    async def message(
        self, identity: str, text: str, *, parent_id: str = "", group: bool = False
    ):
        self.acknowledged.clear()
        payload_message: dict[str, object] = {
            "message_id": identity,
            "chat_id": self.chat_id,
            "chat_type": "group" if group else "p2p",
            "message_type": "text",
            "content": json.dumps({"text": text}),
        }
        if group:
            payload_message["mentions"] = [
                {"key": "@_user_1", "id": {"open_id": "synthetic-bot"}, "name": "Bot"}
            ]
        if parent_id:
            payload_message["parent_id"] = parent_id
        self.incoming.put(
            json.dumps(
                {
                    "schema": "2.0",
                    "header": {
                        "event_type": "im.message.receive_v1",
                        "event_id": identity,
                    },
                    "event": {
                        "sender": {"sender_id": {"open_id": "synthetic-operator"}},
                        "message": payload_message,
                    },
                }
            ).encode()
        )
        await self.acknowledged.wait()
        assert self.errors == []

    async def click(self, value, *, form_value=None):
        self.acknowledged.clear()
        self.incoming.put(
            json.dumps(
                {
                    "schema": "2.0",
                    "header": {
                        "event_type": "card.action.trigger",
                        "event_id": "approval-click",
                    },
                    "event": {
                        "action": {
                            "value": value,
                            "tag": "button",
                            "form_value": form_value or {},
                        }
                    },
                }
            ).encode()
        )
        await self.acknowledged.wait()
        assert self.errors == []

    def close(self):
        self.incoming.put(None)


def card_values(value: object) -> list[dict]:
    if isinstance(value, dict):
        result = []
        nested = value.get("value")
        if isinstance(nested, dict) and "action" in nested:
            result.append(nested)
        for child in value.values():
            result.extend(card_values(child))
        return result
    if isinstance(value, list):
        return [item for child in value for item in card_values(child)]
    return []
