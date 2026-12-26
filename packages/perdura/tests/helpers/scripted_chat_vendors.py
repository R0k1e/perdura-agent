"""The Bot API of Telegram and the iLink API of WeChat, each with one person.

Each class answers its vendor's protocol at the vendor's own address, behind
`helpers.scripted_vendors`. A test writes, presses and reads as the person on
the phone does.
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import count

from pydantic import TypeAdapter

from helpers.person_at_the_host import Json, Person, member
from helpers.scripted_vendors import VendorReply, VendorRequest, json_reply

# How long a vendor holds an update request that has nothing to return. The
# Host asks again at once, so the figure paces requests and bounds nothing.
_HELD_POLL_SECONDS = 0.5

_KEYBOARD = TypeAdapter(list[list[dict[str, str]]])


class Phone(ABC):
    """The conversation as the phone shows it, newest last."""

    host: str
    person: Person
    agent: str

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.received: list[Json] = []

    @abstractmethod
    def answer(self, request: VendorRequest) -> VendorReply:
        """Answer one request of the Host as the vendor does."""

    def _arrived(self, message: Json) -> None:
        with self.changed:
            self.received.append(message)
            self.changed.notify_all()

    async def reads(self, matches: Callable[[Json], bool], what: str) -> Json:
        """The first message on the phone that `matches`, once it is there."""

        async def shown() -> Json | None:
            return next((item for item in self.received if matches(item)), None)

        try:
            return await self.person.until(shown, what, context=self.agent)
        except AssertionError as missing:
            raise AssertionError(f"{missing} The phone shows {self.received}") from None

    async def reads_text(self, text: str) -> Json:
        return await self.reads(lambda item: text in str(item["text"]), repr(text))

    def belongs_to(self, person: Person, agent: str) -> None:
        """Name whose phone this is and which Agent they reach with it."""

        self.person, self.agent = person, agent


class TelegramPhone(Phone):
    """One private chat with one bot."""

    host = "api.telegram.org"
    token = "123456:scripted-bot-token"  # pragma: allowlist secret
    chat_id = "4242"

    def __init__(self) -> None:
        super().__init__()
        self._updates: list[Json] = []
        self._update_ids = count(1)
        self._last_update = 0
        self._message_ids = count(1000)
        self._files: dict[str, bytes] = {}
        self.pressed: list[str] = []
        self._refuse_send = False
        self._withholds = False
        self._read_up_to = 0

    def answer(self, request: VendorRequest) -> VendorReply:
        if request.path.startswith(f"/file/bot{self.token}/"):
            return VendorReply(self._files[request.path.rsplit("/", 1)[1]])
        prefix, _, method = request.path.rpartition("/")
        if prefix != f"/bot{self.token}":
            return json_reply(
                {"ok": False, "error_code": 401, "description": "Unauthorized"}, 401
            )
        if method.startswith("send") and method != "sendChatAction":
            with self.changed:
                refused, self._refuse_send = self._refuse_send, False
            if refused:
                return json_reply(
                    {
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests: retry after 1",
                        "parameters": {"retry_after": 1},
                    },
                    429,
                )
        result = self._result(method, request)
        if method == "sendMessage":
            with self.changed:
                self.changed.wait_for(lambda: not self._withholds)
        return json_reply({"ok": True, "result": result})

    @contextmanager
    def withholding_receipts(self) -> Iterator[None]:
        """Show each message, and tell the Host only afterwards that it is there."""

        with self.changed:
            self._withholds = True
        try:
            yield
        finally:
            with self.changed:
                self._withholds = False
                self.changed.notify_all()

    async def handed_over(self) -> None:
        """Wait until the Host has done with everything the person did so far."""

        last = self._last_update

        async def read() -> bool | None:
            return self._read_up_to > last or None

        await self.person.until(read, "the Host to take the updates")

    def is_told_of_arrival(self, request: VendorRequest) -> bool:
        """Whether this request confirms the last thing written here."""

        return request.path.endswith("/getUpdates") and (
            int(request.query["offset"]) > self._last_update
        )

    def refuse_next_send(self) -> None:
        """Answer the next message of the Agent with Telegram's rate limit."""

        with self.changed:
            self._refuse_send = True

    def _result(self, method: str, request: VendorRequest) -> object:
        if method == "getMe":
            return {"id": 123456, "is_bot": True, "username": "perdura_test_bot"}
        if method == "getUpdates":
            offset = int(request.query["offset"])
            with self.changed:
                self._read_up_to = max(self._read_up_to, offset)
                # Asking past an update confirms it, and Telegram forgets it.
                self._updates = [
                    row for row in self._updates if int(str(row["update_id"])) >= offset
                ]
                self.changed.wait_for(
                    lambda: any(
                        int(str(row["update_id"])) >= offset for row in self._updates
                    ),
                    _HELD_POLL_SECONDS,
                )
                return [
                    row for row in self._updates if int(str(row["update_id"])) >= offset
                ]
        if method == "getFile":
            return {"file_path": f"documents/{request.query['file_id']}"}
        if method == "answerCallbackQuery":
            self.pressed.append(str(request.json()["callback_query_id"]))
            return True
        if method in {"sendMessage", "sendDocument", "sendPhoto"}:
            message_id = next(self._message_ids)
            if method == "sendMessage":
                sent = request.json()
            else:
                # The one file is a part of a multipart form.
                sent = {"text": "", "file": request.body}
                assert self.chat_id.encode() in request.body
            self._arrived({**sent, "message_id": message_id})
            return {"message_id": message_id}
        return True

    def _update(self, content: Json) -> None:
        with self.changed:
            self._last_update = next(self._update_ids)
            self._updates.append({"update_id": self._last_update, **content})
            self.changed.notify_all()

    def _sender(self) -> Json:
        return {"id": int(self.chat_id), "is_bot": False, "first_name": "Lin"}

    def writes(
        self,
        text: str,
        *,
        file: tuple[str, bytes] | None = None,
        answers: Json | None = None,
    ) -> None:
        message: Json = {
            "message_id": next(self._message_ids),
            "from": self._sender(),
            "chat": {"id": int(self.chat_id), "type": "private", "first_name": "Lin"},
        }
        if file is None:
            message["text"] = text
        else:
            name, content = file
            self._files[name] = content
            message |= {
                "caption": text,
                "document": {
                    "file_id": name,
                    "file_name": name,
                    "mime_type": "text/plain",
                },
            }
        if answers is not None:
            message["reply_to_message"] = {"message_id": answers["message_id"]}
        self._update({"message": message})

    def presses(self, card: Json, button: str) -> str:
        """Press the button of `card` whose label starts with `button`."""

        keyboard = _KEYBOARD.validate_python(
            member(card, "reply_markup")["inline_keyboard"]
        )
        (pressed,) = (
            item for row in keyboard for item in row if item["text"].startswith(button)
        )
        press = f"press-{next(self._message_ids)}"
        self._update(
            {
                "callback_query": {
                    "id": press,
                    "from": self._sender(),
                    "message": {
                        "message_id": card["message_id"],
                        "chat": {"id": int(self.chat_id), "type": "private"},
                    },
                    "data": pressed["callback_data"],
                }
            }
        )
        return press


class WeChatPhone(Phone):
    """One person who scans the login code and then writes to the bot."""

    host = "ilinkai.weixin.qq.com"
    open_id = "person-openid"
    bot = "ilink-bot-1"
    token = "scripted-ilink-token"  # pragma: allowlist secret

    def __init__(self) -> None:
        super().__init__()
        self._messages: list[Json] = []
        self._codes = count(1)
        self._scanned: set[str] = set()
        self._expired: set[str] = set()
        self.unauthorized: list[str] = []

    def answer(self, request: VendorRequest) -> VendorReply:
        method = request.path.rsplit("/", 1)[1]
        if method == "get_bot_qrcode":
            code = f"login-code-{next(self._codes)}"
            return json_reply(
                {
                    "qrcode": code,
                    "qrcode_img_content": f"https://login.example.test/{code}",
                }
            )
        if method == "get_qrcode_status":
            code = request.query["qrcode"]
            if code not in self._scanned:
                return json_reply(
                    {"status": "expired" if code in self._expired else "wait"}
                )
            return json_reply(
                {
                    "status": "confirmed",
                    "ilink_bot_id": self.bot,
                    "bot_token": self.token,
                    "ilink_user_id": self.open_id,
                }
            )
        if request.headers.get("authorization") != f"Bearer {self.token}":
            self.unauthorized.append(method)
            return json_reply({"ret": -14, "errcode": -14})
        if method == "getupdates":
            # The cursor is the number of messages the Host has taken.
            read = int(str(request.json().get("get_updates_buf") or 0))
            with self.changed:
                self.changed.wait_for(
                    lambda: len(self._messages) > read, _HELD_POLL_SECONDS
                )
                return json_reply(
                    {
                        "ret": 0,
                        "msgs": self._messages[read:],
                        "get_updates_buf": str(len(self._messages)),
                    }
                )
        if method == "sendmessage":
            message = member(request.json(), "msg")
            items = message["item_list"]
            assert isinstance(items, list), message
            self._arrived(
                {
                    "text": "".join(
                        str(member(item, "text_item")["text"])
                        for item in items
                        if item["type"] == 1
                    ),
                    "to": message["to_user_id"],
                    "context_token": message.get("context_token"),
                }
            )
        return json_reply({"ret": 0})

    def lets_expire(self, shown: str) -> None:
        self._expired.add(shown.rsplit("/", 1)[1])

    def scans(self, shown: str) -> None:
        """Scan the login code the Dashboard shows and confirm on the phone."""

        self._scanned.add(shown.rsplit("/", 1)[1])

    def writes(self, text: str) -> str:
        """Send one message; return the reply token WeChat issues with it."""

        with self.changed:
            number = len(self._messages) + 1
            token = f"reply-token-{number}"
            self._messages.append(
                {
                    "msg_id": f"wechat-message-{number}",
                    "from_user_id": self.open_id,
                    "to_user_id": self.bot,
                    "context_token": token,
                    "item_list": [{"type": 1, "text_item": {"text": text}}],
                }
            )
            self.changed.notify_all()
        return token


__all__ = ["Phone", "TelegramPhone", "WeChatPhone"]
