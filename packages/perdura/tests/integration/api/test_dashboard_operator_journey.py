"""What a person does with their work on the Dashboard of one real Host.

Every step goes through the page: roles and visible text only. The model is
scripted; its code runs for real and produces what the pages then show.
"""

from __future__ import annotations

import io
import re
import textwrap
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.fake_tailscale import install_tailscale
from helpers.http_sdk_lane_app import open_served_lane_host
from helpers.queued_inference import (
    ProviderRefusal,
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from playwright.async_api import Page, async_playwright, expect

pytestmark = pytest.mark.anyio

_BUDGET_MS = RUNTIME_OBSERVATION_BUDGET_SECONDS * 1000

# The browser's notification service is the operating system's; this records
# what the Dashboard hands it and grants permission when the person asks.
_SYSTEM_NOTIFICATIONS = """
window.__shown = [];
window.Notification = class {
  static permission = "default";
  static async requestPermission() { this.permission = "granted"; return "granted"; }
  constructor(title, options) { window.__shown.push({ title, body: options?.body }); }
  close() {}
  addEventListener() {}
};
"""

_LOOK = """state => {
  Object.defineProperty(document, "visibilityState", { value: state, configurable: true });
  document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
}"""

_RECORD_THE_LEDGER = """
item = await work.create('Summarise the quince ledger', done_when='report delivered')
report = me.workspace / 'quince-report.md'
report.write_text('# Quince report\\nquince total 42\\n')
await item.complete(files=[report], result='quince totals', title='Quince report')
await me.dashboard.send('The quince harvest report is ready', files=[report])
await wiki.write('rates/quince.md', type='insight', title='Quince rate',
    content='The quince rate is 7.', description='Quince rate per crate')
async def tally(event):
    print('tally')
await events.subscribe(events.source.timer.every(1.0, max_fires=3), tally)
await events.subscribe(events.source.timer.every(3600.0), tally)
"""

_ASK_FOR_ONE_COMMAND_AFTER_ANOTHER = """
outcomes = []
for crate in ('first', 'second'):
    try:
        outcomes.append(await shell.external(
            ['/bin/echo', crate + '-crate'], f'Count the {crate} crate'))
    except Exception as refused:
        outcomes.append(refused)
print(outcomes)
await me.dashboard.send('The crate count is finished', alert=True)
"""

_ASK_FOR_TWO_COMMANDS = """
import asyncio
outcomes = await asyncio.gather(
    shell.external(['/bin/echo', 'first-crate'], 'Count the first crate'),
    shell.external(['/bin/echo', 'second-crate'], 'Count the second crate'),
)
outputs = [outcome['stdout'].strip() for outcome in outcomes]
await me.dashboard.send('Counted: ' + ', '.join(outputs), alert=True)
"""


# A tailscale client that is signed out until the person completes the link it
# prints, and that remembers what it was told to publish.
async def _until(holds: Callable[[], bool]) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not holds():
            await anyio.sleep(0.2)


@dataclass
class Desk:
    """One signed-in person and the scripted model behind their Host."""

    page: Page
    inference: QueuedInferenceServer
    base_url: str
    create_workspace: Callable[[str], Awaitable[None]]

    def script(self, code: str) -> None:
        self.inference.enqueue_response(
            execute_python_turn(
                "Doing it.",
                textwrap.dedent(code).strip() + "\n" + return_expression(),
            )
        )

    async def consumed(self) -> None:
        await self.inference.await_script_consumed(
            timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

    async def turn_over(self, code: str) -> None:
        """Wait until the model has been given what the code holding this did."""

        def answered(payload: dict) -> bool:
            call, result = payload["messages"][-2:]
            return result["role"] == "tool" and code in str(call)

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not any(map(answered, self.inference.received_payloads)):
                await anyio.sleep(0.2)

    async def agent_reads(self, text: str) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while text not in str(self.inference.received_payloads):
                await anyio.sleep(0.2)

    async def send(self, workspace: str, text: str) -> None:
        await self.page.get_by_role("textbox", name=f"Message {workspace}").fill(text)
        await self.page.get_by_role("button", name="Send message").click()

    async def open_home(self) -> None:
        await self.page.goto(f"{self.base_url}/dashboard/ui")

    async def open_workspace(self, name: str) -> None:
        await (
            self.page.get_by_role("navigation", name="Perdura")
            .get_by_role("button", name=re.compile(rf"^{name} · "))
            .click()
        )


@asynccontextmanager
async def _desk(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, sign_in_key: str = "sign-in"
) -> AsyncIterator[Desk]:
    async with (
        scripted_inference(root, monkeypatch, ("Ready.",)) as inference,
        open_served_lane_host(root) as host,
    ):
        completed = await host.http.post(
            "/ui-api/v1/setup/complete", headers={"Idempotency-Key": "setup"}
        )
        completed.raise_for_status()
        issued = await host.http.post(
            "/ui-api/v1/auth/sign-in-codes", headers={"Idempotency-Key": sign_in_key}
        )
        issued.raise_for_status()

        async def create_workspace(name: str) -> None:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": name, "instructions": f"Keep the {name}."},
                headers={"Idempotency-Key": name},
            )
            created.raise_for_status()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                page = await browser.new_page(
                    viewport={"width": 1440, "height": 900},
                    locale="en-US",
                    accept_downloads=True,
                )
                page.set_default_timeout(_BUDGET_MS)
                expect.set_options(timeout=_BUDGET_MS)
                await page.add_init_script(_SYSTEM_NOTIFICATIONS)
                await page.goto(
                    f"{host.base_url}/dashboard/ui#code={issued.json()['code']}"
                )
                await expect(
                    page.get_by_role("navigation", name="Perdura")
                ).to_be_visible()
                yield Desk(page, inference, host.base_url, create_workspace)
            finally:
                await browser.close()


async def test_a_person_follows_and_steers_their_work_on_the_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        main = page.get_by_role("main")
        sidebar = page.get_by_role("navigation", name="Perdura")
        desk.script(_RECORD_THE_LEDGER)
        await desk.create_workspace("Quince ledger")
        await desk.consumed()

        # The delivered report is in the conversation once the code has run.
        await desk.open_home()
        await desk.open_workspace("Quince ledger")
        await expect(
            page.get_by_role("article").filter(has_text="quince harvest report")
        ).to_be_visible()

        # Home shows the work by state and filters it by name (D1).
        await desk.open_home()
        await expect(page.get_by_role("heading", name="Now")).to_be_visible()
        states = page.get_by_role("group", name="Workspace state")
        await expect(states.get_by_role("button", name="All 1")).to_be_visible()
        finder = page.get_by_role("searchbox", name="Search workspaces", exact=True)
        await finder.fill("no such workspace")
        await expect(main.get_by_text("Quince ledger")).to_have_count(0)
        await finder.fill("quince")
        await expect(
            main.get_by_role("listitem").filter(has_text="Quince ledger")
        ).to_contain_text("Waiting for a timer · Fires")

        # One search finds the workspace, work item, message and file (D17).
        await sidebar.get_by_role("button", name="Search", exact=True).click()
        search = page.get_by_role("dialog", name="Search")
        box = search.get_by_role(
            "searchbox",
            name="Search workspaces, Work items, conversations and files",
        )
        await box.fill("quince")
        await box.press("Enter")
        for region, hit in (
            ("Workspaces", "Quince ledger"),
            ("Work items", "Summarise the quince ledger"),
            ("Conversations", "quince harvest report"),
            ("Files", "quince-report.md"),
        ):
            await expect(
                search.get_by_role("region", name=region)
                .get_by_role("button")
                .filter(has_text=hit)
                .first
            ).to_be_visible()
        await page.keyboard.press("Escape")

        # A timer's runs are listed, and a person stops one for good (E8, E9).
        await desk.open_workspace("Quince ledger")
        pages = page.get_by_role("navigation", name="Work pages")
        await pages.get_by_role("button", name="Automatic runs").click()
        fired = main.get_by_role("listitem").filter(has_text="Every 1 second")
        await expect(fired).to_contain_text("3 triggers")
        await fired.get_by_role("button", name="Details").click()
        timer = page.get_by_role("dialog", name="Timer")
        await expect(
            timer.get_by_role("listitem").filter(has_text="Succeeded")
        ).to_have_count(3)
        await timer.get_by_role("button", name="Close dialog").click()
        hourly = main.get_by_role("listitem").filter(has_text="Every 1 hour")
        await hourly.get_by_role("button", name="Details").click()
        await timer.get_by_role("button", name="Stop this trigger").click()
        await (
            page.get_by_role("dialog", name="Stop this trigger?")
            .get_by_role("button", name="Stop trigger")
            .click()
        )
        await expect(timer).to_contain_text("Stopped")
        await timer.get_by_role("button", name="Close dialog").click()
        await expect(hourly).to_contain_text("Stopped")
        await page.reload()
        await expect(hourly).to_contain_text("Stopped")

        # What the Agent remembered is readable, with who wrote it (T20).
        await pages.get_by_role("button", name="Files").click()
        for folder in ("memory", "rates"):
            await main.get_by_role("button", name=folder, exact=True).click()
        await main.get_by_role("button", name="quince.md").click()
        memory = page.get_by_role("dialog", name="rates/quince.md")
        await expect(memory).to_contain_text("The quince rate is 7.")
        await expect(memory).to_contain_text("Quince rate per crate")
        await expect(memory).to_contain_text("Written by")
        await page.keyboard.press("Escape")
        await pages.get_by_role("button", name="Overview").click()

        # A file attached in the composer reaches the Agent (M3).
        note = tmp_path / "harvest-notes.txt"
        note.write_text("north orchard: 12 crates\n")
        await page.get_by_role("button", name="Open actions menu").click()
        async with page.expect_file_chooser() as chooser:
            await page.get_by_role("button", name="Add from file").click()
        await (await chooser.value).set_files(str(note))
        await expect(
            page.get_by_role("button", name="Remove attachment harvest-notes.txt")
        ).to_be_visible()
        desk.script("print('noted')")
        await desk.send("Quince ledger", "Record these notes")
        await desk.consumed()
        await expect(
            page.get_by_role("article").get_by_role(
                "button", name=re.compile(r"harvest-notes\.txt")
            )
        ).to_be_visible()
        assert "harvest-notes.txt" in str(desk.inference.received_payloads[-1])
        # A message sent while its code runs would end that code's window, and
        # its end would then ask for a turn of its own.
        await desk.turn_over("noted")

        # A secret is collected without ever being shown (M17).
        secret = "quince-token-5d1f09"  # pragma: allowlist secret
        desk.inference.enqueue_response(
            code_tool_turn(
                "Asking for it.",
                "print(await me.dashboard.request_secret("
                "'Ledger token', body='Enter it.', fields=['TOKEN']))",
                wait=1,
            )
        )
        desk.inference.enqueue_response("The code waits for the token.")
        await desk.send("Quince ledger", "Ask me for the token")
        card = page.get_by_role("article").filter(has_text="Ledger token")
        await card.get_by_label("TOKEN").fill(secret)
        # Answer once that turn is over: the code ends then and wakes the Agent.
        await desk.turn_over("request_secret")
        desk.script("await me.dashboard.send('The ledger token is stored')")
        await card.get_by_role("button", name="Submit", exact=True).click()
        await expect(
            page.get_by_role("article").filter(has_text="ledger token is stored")
        ).to_be_visible()
        await page.reload()
        await expect(
            page.get_by_role("article").filter(has_text="ledger token is stored")
        ).to_be_visible()
        assert secret not in await page.locator("body").inner_text()
        assert secret not in str(desk.inference.received_payloads)
        logs = [
            log.read_text(errors="replace")
            for log in (tmp_path / "instance").rglob("*.log")
        ]
        assert not any(secret in log for log in logs)
        await desk.turn_over("ledger token is stored")

        # Refusing with a direction, allowing for good, and being told by the
        # system that something waits (M12, P5, D32).
        desk.script(_ASK_FOR_ONE_COMMAND_AFTER_ANOTHER)
        await desk.send("Quince ledger", "Count the crates")
        first = page.get_by_role("article").filter(has_text="Count the first crate")
        second = page.get_by_role("article").filter(has_text="Count the second crate")
        notices = page.get_by_role("region", name="System notifications")
        await notices.get_by_role("button", name="Enable").click()
        await first.get_by_role(
            "button", name="Deny, tell Perdura what to do instead"
        ).click()
        await first.get_by_role("textbox", name="What should Perdura do instead?").fill(
            "Count it by hand in the yard log"
        )
        await first.get_by_role("button", name="Deny", exact=True).click()
        # The system tells a person who looks elsewhere. What they see arrive in
        # the open conversation is seen, and needs no notification.
        await page.evaluate(_LOOK, "hidden")
        await second.get_by_role("button", name="Allow, never ask again").click()
        await page.wait_for_function(
            "() => window.__shown.some(n => n.body?.includes('count is finished'))"
        )
        await page.evaluate(_LOOK, "visible")
        await desk.agent_reads("Count it by hand in the yard log")

        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Permissions").click()
        allowed = page.get_by_role("listitem").filter(has_text="second-crate")
        await allowed.get_by_role("button", name="Revoke", exact=True).click()
        nothing_allowed = page.get_by_text("No actions are permanently allowed yet.")
        await expect(nothing_allowed).to_be_visible()
        await page.reload()
        await expect(nothing_allowed).to_be_visible()

        await desk.open_home()

        # The receipt list shows the delivered job (D10), and an archived
        # workspace leaves it until asked for, then comes back (D5).
        await sidebar.get_by_role("button", name="Work", exact=True).click()
        await main.get_by_role("button", name="Work actions").first.click()
        await page.get_by_role("menuitem", name="Archive").click()
        await page.get_by_role("button", name="Archive workspace").click()
        archived = main.get_by_role("button", name="Archived · 1")
        await expect(archived).to_be_visible()
        await sidebar.get_by_role("button", name="Receipts").click()
        await expect(page.get_by_role("heading", name="Receipts")).to_be_visible()
        delivered = main.get_by_text("Summarise the quince ledger")
        await expect(delivered.first).to_be_visible()
        include_archived = page.get_by_role("checkbox", name="Include archived")
        await include_archived.uncheck()
        await expect(delivered).to_have_count(0)
        await include_archived.check()
        await expect(delivered.first).to_be_visible()
        await sidebar.get_by_role("button", name="Work", exact=True).click()
        await archived.click()
        await main.get_by_role("button", name="Work actions").first.click()
        await page.get_by_role("menuitem", name="Restore").click()
        await expect(archived).to_have_count(0)

        # A failed job offers its diagnostics as a download (D36).
        desk.inference.enqueue_response(
            ProviderRefusal(400, {"error": {"message": "This model is not served."}})
        )
        await desk.create_workspace("Crate watch")
        await desk.open_home()
        await expect(
            main.get_by_role("listitem").filter(has_text="Crate watch")
        ).to_contain_text("The model provider refused the request")
        await desk.open_workspace("Crate watch")
        async with page.expect_download() as download:
            await main.get_by_role("button", name="Export diagnostics").click()
        exported = Path(await (await download.value).path()).read_bytes()
        assert zipfile.ZipFile(io.BytesIO(exported)).namelist()

        # Remote access is signed in, turned on and turned off again (R4).
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        scope = connection.get_by_role("group", name="Access scope")
        anywhere = scope.get_by_role("button", name="Anywhere")
        await anywhere.click()
        await connection.get_by_role("button", name="Start sign-in").click()
        await expect(
            connection.get_by_role("link", name="https://login.tailscale.com/a/ledger")
        ).to_be_visible()
        # Completing the sign-in opens access; no second choice is asked for.
        (tailscale / "state.in").touch()
        published = tailscale / "state.on"
        await _until(published.exists)
        await connection.get_by_role("button", name="Re-check").click()
        await expect(connection).to_contain_text("owner@example.test")
        await expect(connection).to_contain_text("Opening public access")
        local_only = scope.get_by_role("button", name="Local only")
        await local_only.click()
        await expect(local_only).to_have_attribute("aria-pressed", "true")
        await _until(lambda: not published.exists())
        await anywhere.click()
        await _until(published.exists)


async def test_approvals_of_one_call_are_decided_as_one_checklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        desk.script(_ASK_FOR_TWO_COMMANDS)
        await desk.create_workspace("Crate counter")
        await desk.consumed()
        await desk.open_home()
        await desk.open_workspace("Crate counter")
        card = (
            page.get_by_role("article").filter(has=page.get_by_role("checkbox")).first
        )
        boxes = card.get_by_role("checkbox")
        await expect(boxes).to_have_count(2)
        # An approval joining an already-open card arrives unticked; tick every
        # requested item before allowing both together.
        for index in range(2):
            await boxes.nth(index).check()
        await card.get_by_role(
            "button", name="Allow the 2 ticked requests", exact=True
        ).click()
        await expect(
            page.get_by_role("article").filter(
                has_text="Counted: first-crate, second-crate"
            )
        ).to_be_visible()


async def test_a_receipt_folds_the_repeated_wakes_of_one_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        desk.script(
            """
            import asyncio
            item = await work.create('Count the crates', done_when='counted')
            async def tick(event):
                print('tick')
            await events.subscribe(
                events.source.timer.every(1.0, max_fires=3), tick)
            await asyncio.sleep(8)
            await item.complete(result='counted')
            await me.dashboard.send('The crates are counted')
            """
        )
        await desk.create_workspace("Crate counter")
        await desk.consumed()
        await desk.open_home()
        await desk.open_workspace("Crate counter")
        await expect(
            page.get_by_role("article").filter(has_text="crates are counted")
        ).to_be_visible()
        pages = page.get_by_role("navigation", name="Work pages")
        await pages.get_by_role("button", name="Automatic runs").click()
        await expect(page.get_by_role("main")).to_contain_text("3 triggers")
        await (
            page.get_by_role("navigation", name="Perdura")
            .get_by_role("button", name="Receipts")
            .click()
        )
        await page.get_by_role("main").get_by_text("Count the crates").click()
        receipt = page.get_by_role("dialog", name="Receipt")
        await expect(receipt).to_contain_text("Work item")
        full = receipt.get_by_role("button", name="Show full record")
        if await full.count():
            await full.click()
        await expect(receipt).to_contain_text("3 times")


async def test_access_opens_for_the_person_who_has_just_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        anywhere = connection.get_by_role("group", name="Access scope").get_by_role(
            "button", name="Anywhere"
        )
        await anywhere.click()
        await connection.get_by_role("button", name="Start sign-in").click()
        await expect(
            connection.get_by_role("link", name="https://login.tailscale.com/a/ledger")
        ).to_be_visible()
        (tailscale / "state.in").touch()
        published = tailscale / "state.on"
        await _until(published.exists)
        await connection.get_by_role("button", name="Re-check").click()
        await expect(connection).to_contain_text("owner@example.test")
        await expect(connection).to_contain_text("Opening public access")
        assert published.is_file()


@pytest.mark.parametrize("seen_by", ["the person checks again", "the person returns"])
async def test_access_can_be_chosen_once_the_host_is_able_to_open_it(
    seen_by: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        anywhere = connection.get_by_role("group", name="Access scope").get_by_role(
            "button", name="Anywhere"
        )
        await anywhere.click()
        await expect(anywhere).to_have_attribute("aria-pressed", "true")
        await expect(
            connection.get_by_role("button", name="Start sign-in")
        ).to_be_visible()
        # The person signs the computer in from a terminal, not from this page.
        (tailscale / "state.in").touch()
        if seen_by == "the person returns":
            # A look during a read that began before the sign-in starts no other.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while await anywhere.get_attribute("aria-pressed") == "true":
                    await page.evaluate(_LOOK, "visible")
                    await anyio.sleep(0.2)
        else:
            # The page also refreshes by itself, and offers no check once it knows.
            await connection.get_by_role("button", name="Re-check").evaluate_all(
                "buttons => buttons.forEach((button) => button.click())"
            )
        await expect(anywhere).to_have_attribute("aria-pressed", "false")
        await expect(connection.get_by_role("button", name="Re-check")).to_have_count(0)
        await expect(connection).not_to_contain_text("Access from anywhere is ready.")
        assert not (tailscale / "state.on").exists()
        await anywhere.click()
        await _until((tailscale / "state.on").exists)


async def test_withdrawing_anywhere_before_signin_completes_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        scope = connection.get_by_role("group", name="Access scope")
        local_only = scope.get_by_role("button", name="Local only")
        anywhere = scope.get_by_role("button", name="Anywhere")
        await anywhere.click()
        await connection.get_by_role("button", name="Start sign-in").click()
        await expect(
            connection.get_by_role("link", name="https://login.tailscale.com/a/ledger")
        ).to_be_visible()
        # Withdraw Anywhere while sign-in is still waiting. The page shows the
        # choice at once; the Host knows it when it has answered.
        async with page.expect_response("**/remote-access/disable"):
            await local_only.click()
        await expect(local_only).to_have_attribute("aria-pressed", "true")
        # Complete the old sign-in later: nothing may be published.
        (tailscale / "state.in").touch()
        await _until((tailscale / "state.up_done").exists)
        await page.reload()
        await page.get_by_role("tab", name="Connection").click()
        await expect(local_only).to_have_attribute("aria-pressed", "true")
        assert not (tailscale / "state.enable_tried").exists()
        assert not (tailscale / "state.on").exists()


async def test_failed_enable_after_signin_reports_failure_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    (tailscale / "state.fail_enable").touch()
    async with _desk(tmp_path / "instance", monkeypatch) as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        anywhere = connection.get_by_role("group", name="Access scope").get_by_role(
            "button", name="Anywhere"
        )
        await anywhere.click()
        await connection.get_by_role("button", name="Start sign-in").click()
        await expect(
            connection.get_by_role("link", name="https://login.tailscale.com/a/ledger")
        ).to_be_visible()
        (tailscale / "state.in").touch()
        await _until((tailscale / "state.enable_tried").exists)
        await connection.get_by_role("button", name="Re-check").click()
        await expect(connection).to_contain_text(
            "Funnel is not enabled on this tailnet"
        )
        await expect(anywhere).to_have_attribute("aria-pressed", "false")
        assert not (tailscale / "state.on").exists()
        # Fixing the cause lets a second choice of Anywhere succeed.
        (tailscale / "state.fail_enable").unlink()
        await anywhere.click()
        await _until((tailscale / "state.on").exists)
        await expect(connection).to_contain_text("Opening public access")


@pytest.mark.parametrize("ends", ["the page closes", "the Host stops"])
async def test_local_only_is_reached_although_what_asked_for_it_is_gone(
    ends: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    (tailscale / "state.in").touch()
    published = tailscale / "state.on"
    instance = tmp_path / "instance"
    async with _desk(instance, monkeypatch, sign_in_key="sign-in-1") as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        scope = page.get_by_role("tabpanel", name="Connection").get_by_role(
            "group", name="Access scope"
        )
        await scope.get_by_role("button", name="Anywhere").click()
        await _until(published.exists)
        (tailscale / "state.hold_off").touch()
        await scope.get_by_role("button", name="Local only").click()
        await _until((tailscale / "state.at_off").exists)
        if ends == "the page closes":
            await page.close()
            (tailscale / "state.hold_off").unlink()
            await _until(lambda: not published.exists())
    (tailscale / "state.hold_off").unlink(missing_ok=True)
    async with _desk(instance, monkeypatch, sign_in_key="sign-in-2") as desk:
        await _until(lambda: not published.exists())
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        await expect(
            page.get_by_role("group", name="Access scope").get_by_role(
                "button", name="Local only"
            )
        ).to_have_attribute("aria-pressed", "true")


async def test_restarting_the_host_while_signin_waits_leaves_no_old_wish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tailscale = tmp_path / "bin"
    install_tailscale(tailscale, monkeypatch)
    instance = tmp_path / "instance"
    async with _desk(instance, monkeypatch, sign_in_key="sign-in-1") as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        await (
            connection.get_by_role("group", name="Access scope")
            .get_by_role("button", name="Anywhere")
            .click()
        )
        await connection.get_by_role("button", name="Start sign-in").click()
        await expect(
            connection.get_by_role("link", name="https://login.tailscale.com/a/ledger")
        ).to_be_visible()
    # The Host stopped while sign-in waited; sign-in finishes before restart.
    (tailscale / "state.in").touch()
    async with _desk(instance, monkeypatch, sign_in_key="sign-in-2") as desk:
        page = desk.page
        await page.goto(f"{desk.base_url}/dashboard/ui?center=settings")
        await page.get_by_role("tab", name="Connection").click()
        connection = page.get_by_role("tabpanel", name="Connection")
        scope = connection.get_by_role("group", name="Access scope")
        local_only = scope.get_by_role("button", name="Local only")
        anywhere = scope.get_by_role("button", name="Anywhere")
        await expect(connection).not_to_contain_text("Loading remote access")
        await expect(local_only).to_have_attribute("aria-pressed", "true")
        assert not (tailscale / "state.enable_tried").exists()
        assert not (tailscale / "state.on").exists()
        await anywhere.click()
        await _until((tailscale / "state.on").exists)
