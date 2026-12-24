"""Canonical current Context authority and browser provider peers for tests."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from perdura.abi.plugin.browser import BrowserConfig
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionRequiredError,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.browser.driver import (
    LOCATOR_REPLAY,
    PLAYWRIGHT_LAUNCH,
    BrowserDriver,
    BrowserNetworkProxy,
)
from perdura.plugins.builtin.browser.launched_processes import LaunchedProcesses
from perdura.primitive.identities import ContextId, InstanceId, MessageId

INSTANCE = InstanceId("browser-permission-fixture")
OWNER = ContextId("browser-owner")


class BrowserAuthority:
    def __init__(self, *, owner: ContextId = OWNER, instance_id: InstanceId = INSTANCE):
        self.owner = owner
        self.instance_id = instance_id
        self.rules = ()
        self.live = ContextLivePermissions(owner, self)

    async def lineage(self, context_id):
        return ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=self.owner,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Browser fixture",
                    instructions="",
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(rules=self.rules)
                    ),
                ),
            )
        )

    async def require_permissions(
        self,
        requirements,
        *,
        ownership=(),
        refusal_aliases=(),
        reason=None,
        disclosure=None,
    ):
        decision = await self.live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionRequiredError(
                requirements=decision.missing,
                request_message_ids=tuple(
                    MessageId(f"card-{i}") for i, _ in enumerate(decision.missing)
                ),
            )

    def grant(self, target, level):
        self.rules = (
            *self.rules,
            ObjectPermissionRule(
                id=f"rule-{len(self.rules)}",
                object=target,
                level=level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=self.owner,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            ),
        )


def endpoint(host="example.test"):
    return NetworkEndpointPermissionObject(
        instance_id=INSTANCE,
        namespace=NetworkNamespace.HOST,
        host=host,
        port=443,
    )


def browser_fixture():
    authority = BrowserAuthority()
    context = SimpleNamespace(
        instance_id=INSTANCE,
        context_id=OWNER,
        run_id="browser-run",
        require_permissions=authority.require_permissions,
    )
    context.network_egress = MagicMock()
    context.deadline = create_local_deadline(60)
    page = MagicMock()
    main_frame = SimpleNamespace(url="https://example.test/start")
    page.main_frame = main_frame
    page.frames = [main_frame]
    page.url = main_frame.url
    page.viewport_size = {"width": 800, "height": 600}
    page.is_closed.return_value = False
    effect = AsyncMock(return_value={"value": "observed"})
    browser_context = MagicMock()
    browser_context.route = AsyncMock()
    browser_context.route_web_socket = AsyncMock()
    browser_context.new_page = AsyncMock(return_value=page)
    browser_context.pages = [page]
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=browser_context)
    playwright = MagicMock()
    playwright.chromium.launch = AsyncMock(return_value=browser)

    class Implementations:
        def resolve(self, reference):
            if reference == PLAYWRIGHT_LAUNCH:
                return SimpleNamespace(
                    start_playwright=AsyncMock(return_value=playwright)
                )
            if reference == LOCATOR_REPLAY:

                async def call_member(root, member, *, arguments, **kwargs):
                    return await effect(member, {"arguments": arguments}, context)

                return SimpleNamespace(call_member=call_member)
            raise LookupError(reference)

    class FixtureDriver(BrowserDriver):
        """Open a synthetic transport through real public browser operations."""

        def __init__(self):
            super().__init__(implementations=Implementations())
            self.initialized = False

        async def initialize(self):
            if self.initialized:
                return
            launch_context = SimpleNamespace(**vars(context))
            launch_context.context_id = OWNER
            with (
                patch.object(BrowserNetworkProxy, "open", AsyncMock()),
                patch.object(
                    BrowserNetworkProxy,
                    "url",
                    PropertyMock(return_value="http://127.0.0.1:1"),
                ),
                patch.object(
                    LaunchedProcesses, "of", AsyncMock(return_value=MagicMock())
                ),
                patch(
                    "uuid.uuid4",
                    side_effect=[
                        SimpleNamespace(hex="browser"),
                        SimpleNamespace(hex="page"),
                    ],
                ),
            ):
                await self.open({}, launch_context, prepared_config=BrowserConfig())
                await self.browser_new_page({"browser_id": "browser"}, launch_context)
            self.initialized = True

        def ops(self):
            def wrapped(registration):
                original = registration.prepare
                if original is None:
                    return registration

                async def prepare(arguments, current):
                    await self.initialize()
                    prepared = await original(arguments, current)

                    async def execute(value, caller):
                        result = await prepared.invoke(caller)
                        # This fixture records permission admission of one call;
                        # the independent page report is tested by browser tests.
                        if isinstance(result, dict) and "value" in result:
                            return {"value": result["value"]}
                        return result

                    return PreparedEffect(
                        prepared.provider_input,
                        execute,
                        prepared.requirements,
                        target_evidence=prepared.target_evidence,
                        ownership=prepared.ownership,
                        disclosure=prepared.disclosure,
                        refusal_aliases=prepared.refusal_aliases,
                    )

                return replace(registration, prepare=prepare)

            return tuple(wrapped(registration) for registration in super().ops())

    return authority, context, FixtureDriver(), page, effect


async def prepare(driver, context, operation, arguments=None):
    registration = next(item for item in driver.ops() if item.name == operation)
    return await registration.prepare(
        {"browser_id": "browser", "page_id": "page", "arguments": arguments or {}},
        context,
    )


async def invoke(effect, context):
    await context.require_permissions(effect.requirements, ownership=effect.ownership)
    return await effect.invoke(context)
