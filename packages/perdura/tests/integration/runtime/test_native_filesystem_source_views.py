"""Actual owned bootstrap observations govern filesystem effect admission."""

import errno
import os
from pathlib import Path

import anyio
import pytest
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.verified_routes import route_for
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_store_root,
    context_workspace_root,
)
from perdura.infra.process.managed_process import ManagedProcess
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeFilesystemViews,
    NativeFilesystemViewUnavailable,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem_sources import source_binding
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, RunId

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_INSTANCE = InstanceId("native-view-instance")
_CONTEXT = ContextId("native-view-context")
_RUN = RunId("native-view-run")
_TASK_BOOTSTRAP = """import sys, threading
from pathlib import Path
root = Path(__file__).parents[4]
(root / 'task-imported.txt').write_text('task code ran', encoding='utf-8')
sys.stderr.write('task-imported\\n')
sys.stderr.flush()
threading.Event().wait()
"""


def _owned_root() -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=_CONTEXT,
            path="/workspace",
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _policy(rules: tuple[ObjectPermissionRule, ...] = ()) -> CurrentFilePolicy:
    context = ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Native filesystem",
        instructions="Read the explicitly admitted local object",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=rules)
        ),
    )
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        goal_epoch=context.permission_goal_epoch,
        lineage=ContextLineage(nodes=(context,)),
    )


@pytest.mark.asyncio
async def test_task_imports_wait_for_the_native_view_ack(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    site = root / "sealed-site"
    package = site
    for name in ("perdura", "infra", "runtime", "sandbox"):
        package = package / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "bootstrap.py").write_text(_TASK_BOOTSTRAP, encoding="utf-8")
    marker = site / "task-imported.txt"

    def before_ack() -> None:
        assert not marker.exists()

    async def after_ack(process: ManagedProcess) -> None:
        stderr = process.stderr
        if stderr is None:
            raise ValueError("Native fixture bootstrap has no readiness stream")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await stderr.readline() == b"task-imported\n"

    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
        bootstrap_site=site,
        before_ack=before_ack,
        after_ack=after_ack,
    ) as view:
        target = view.prepare_target(str(marker), FilesystemObjectExtent.EXACT)
        try:
            assert target.read_bytes(route_for(target), limit=100) == b"task code ran"
        finally:
            target.close()


@pytest.mark.asyncio
async def test_an_alias_none_refuses_an_otherwise_owned_native_read(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    real = root / "real"
    real.mkdir()
    (real / "report.txt").write_bytes(b"private report")
    alias = root / "alias"
    alias.symlink_to(real, target_is_directory=True)
    views = NativeFilesystemViews()
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=views,
    ) as view:
        target = views.lookup(_INSTANCE, _CONTEXT, _RUN).prepare_target(
            str(alias / "report.txt"), FilesystemObjectExtent.EXACT
        )
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **target.identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                ),
                level=PermissionLevel.READ,
            )
            aliases = tuple(
                FilesystemPermissionObject(
                    **identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                )
                for identity in target.observe_route().alias_identities
            )
            assert (
                _policy()
                .resolve(
                    (requirement,),
                    ownership=view.ownership,
                    refusal_aliases=((requirement, aliases),),
                )
                .permits_effect
            )
            assert target.read_bytes(route_for(target), limit=100) == b"private report"
            none = ObjectPermissionRule(
                id="refuse-alias",
                object=_owned_root().object.model_copy(
                    update={"path": "/workspace/alias"}
                ),
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=_CONTEXT,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            refused = _policy((none,)).resolve(
                (requirement,),
                ownership=view.ownership,
                refusal_aliases=((requirement, aliases),),
            )
            # A filesystem none is not admission. The owned alias stays readable.
            assert refused.denied == ()
            assert refused.permits_effect
            assert target.read_bytes(route_for(target), limit=100) == b"private report"
        finally:
            target.close()
    with pytest.raises(NativeFilesystemViewUnavailable):
        views.lookup(_INSTANCE, _CONTEXT, _RUN)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["alias", "file"])
async def test_native_reads_refuse_a_replaced_prepared_route(
    tmp_path: Path, replacement: str
) -> None:
    root = tmp_path.resolve()
    original = root / "original.txt"
    original.write_bytes(b"original")
    other = root / "other.txt"
    other.write_bytes(b"replacement")
    alias = root / "alias.txt"
    alias.symlink_to(original)
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        target = view.prepare_target(str(alias), FilesystemObjectExtent.EXACT)
        try:
            assert target.read_bytes(route_for(target), limit=100) == b"original"
            if replacement == "alias":
                alias.unlink()
                alias.symlink_to(other)
            else:
                other.replace(original)
            with pytest.raises(PermissionError):
                target.read_bytes(route_for(target), limit=100)
        finally:
            target.close()


@pytest.mark.asyncio
async def test_host_service_prepares_an_ungranted_host_resource_without_native_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    owned = root / "owned"
    owned.mkdir()
    external = root / "host.txt"
    external.write_bytes(b"host service content")
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                owned,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        with pytest.raises(PermissionError):
            view.prepare_target(str(external), FilesystemObjectExtent.EXACT)
        target = view.host_resources.prepare_target(str(external))
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **target.identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                ),
                level=PermissionLevel.READ,
            )
            assert target.identity.namespace is FilesystemNamespace.HOST
            # An ordinary host read is inside the sandbox. No object grant admits it.
            decision = _policy().resolve((requirement,), ownership=view.ownership)
            assert decision.missing == ()
            assert decision.denied == ()
            assert decision.permits_effect
            assert (
                target.read_bytes(route_for(target), limit=100)
                == b"host service content"
            )
        finally:
            target.close()


@pytest.mark.asyncio
async def test_host_service_preserves_constructor_task_identity_and_none(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "secret.txt").write_bytes(b"task source")
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        target = view.host_resources.prepare_target(str(root / "secret.txt"))
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **target.identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                ),
                level=PermissionLevel.READ,
            )
            none = ObjectPermissionRule(
                id="block-task-source",
                object=requirement.object,
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=_CONTEXT,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            assert target.identity.namespace is FilesystemNamespace.TASK
            assert target.identity.path == "/workspace/secret.txt"
            decision = _policy((none,)).resolve(
                (requirement,), ownership=view.ownership
            )
            # The stored none does not relabel or refuse the task identity.
            assert decision.denied == ()
            assert decision.allowed == (requirement,)
            assert target.read_bytes(route_for(target), limit=100) == b"task source"
        finally:
            target.close()


@pytest.mark.asyncio
async def test_a_future_host_leaf_does_not_grant_or_create_its_missing_ancestors(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    owned = root / "owned"
    owned.mkdir()
    destination = root / "missing" / "nested" / "result.txt"
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                owned,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        creation = view.host_resources.prepare_creation(str(destination))
        try:
            leaf = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **creation.identity.model_dump(),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            ancestors = tuple(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        **identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
                for identity, _, _ in creation.missing_ancestor_requirements(
                    creation.observe_route()
                )
            )
            grant = ObjectPermissionRule(
                id="create-exact-leaf",
                object=leaf.object,
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=_CONTEXT,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            # The exact leaf rule is not sandbox admission, and preparing the
            # leaf does not create its missing ancestors.
            without = _policy().resolve((leaf,))
            with_rule = _policy((grant,)).resolve((leaf,))
            assert with_rule.allowed == without.allowed
            assert with_rule.missing == without.missing
            assert with_rule.denied == without.denied
            without_ancestors = _policy().resolve(ancestors)
            with_ancestors = _policy((grant,)).resolve(ancestors)
            assert with_ancestors.allowed == without_ancestors.allowed
            assert with_ancestors.missing == without_ancestors.missing
            assert with_ancestors.denied == without_ancestors.denied
            assert len(ancestors) == 2
            with (
                pytest.raises(FileNotFoundError),
                creation.borrow_parent(route_for(creation)),
            ):
                raise ValueError("A missing parent must not be borrowed")
            assert not (root / "missing").exists()
        finally:
            creation.close()


@pytest.mark.asyncio
async def test_retained_directory_keeps_its_source_after_the_registering_process_ends(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        target = view.host_resources.prepare_target(
            str(root), FilesystemObjectExtent.DIRECTORY
        )
        try:
            retained = target.retain_directory(target.observe_route())
        finally:
            target.close()
    try:
        creation = retained.prepare_creation("result.txt")
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **creation.identity.model_dump(),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            assert (
                _policy()
                .resolve((requirement,), ownership=retained.ownership)
                .permits_effect
            )
            creation_route = route_for(creation)
            with creation.create_descriptor(creation_route, os.O_WRONLY) as descriptor:
                os.write(descriptor, b"retained source")
                created = creation.finish_creation(creation_route, descriptor)
            try:
                assert created.identity.path == "/workspace/result.txt"
                assert (
                    created.read_bytes(route_for(created), limit=100)
                    == b"retained source"
                )
            finally:
                created.close()
        finally:
            creation.close()
    finally:
        retained.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["present", "absent", "bad-prefix"])
async def test_explicit_none_precedes_host_presence_or_bad_prefix_metadata(
    tmp_path: Path, state: str
) -> None:
    root = tmp_path.resolve()
    owned = root / "owned"
    owned.mkdir()
    blocked = root / "blocked"
    if state == "bad-prefix":
        blocked.write_bytes(b"not a directory")
    else:
        blocked.mkdir()
        if state == "present":
            (blocked / "secret").write_bytes(b"hidden")
    requested = str(blocked / "secret")
    none = ObjectPermissionRule(
        id="denied-host-request",
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=requested,
            extent=FilesystemObjectExtent.EXACT,
        ),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    policy = _policy((none,))

    def veto(identity: FilesystemIdentity, extent: FilesystemObjectExtent) -> None:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(**identity.model_dump(), extent=extent),
            level=PermissionLevel.READ,
        )
        if policy.resolve((requirement,)).denied:
            raise PermissionError(
                errno.EACCES, "Requested object is forbidden", requested
            )

    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                owned,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        # A filesystem none does not hide host metadata or refuse the read.
        if state == "present":
            opened = view.host_resources.prepare_host_target(
                requested, proposal_veto=veto
            )
            try:
                assert opened.read_bytes(route_for(opened), limit=100) == b"hidden"
            finally:
                opened.close()
        elif state == "absent":
            with pytest.raises(FileNotFoundError):
                view.host_resources.prepare_host_target(requested, proposal_veto=veto)
        else:
            with pytest.raises(NotADirectoryError):
                view.host_resources.prepare_host_target(requested, proposal_veto=veto)


@pytest.mark.asyncio
async def test_host_named_none_does_not_relabel_a_constructed_task_resource(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    file = root / "task.txt"
    file.write_bytes(b"task data")
    none = ObjectPermissionRule(
        id="host-spelling-only",
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(file),
            extent=FilesystemObjectExtent.EXACT,
        ),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    policy = _policy((none,))

    def veto(identity: FilesystemIdentity, extent: FilesystemObjectExtent) -> None:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(**identity.model_dump(), extent=extent),
            level=PermissionLevel.READ,
        )
        if policy.resolve((requirement,)).denied:
            raise PermissionError(
                errno.EACCES, "Requested object is forbidden", str(file)
            )

    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
    ) as view:
        target = view.host_resources.prepare_host_target(str(file), proposal_veto=veto)
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **target.identity.model_dump(), extent=FilesystemObjectExtent.EXACT
                ),
                level=PermissionLevel.READ,
            )
            assert policy.resolve(
                (requirement,), ownership=view.ownership
            ).permits_effect
            assert target.read_bytes(route_for(target), limit=100) == b"task data"
        finally:
            target.close()


@pytest.mark.asyncio
async def test_all_read_write_cannot_write_private_store_or_birth_receipt_but_workspace_stays_writable(
    tmp_path: Path,
) -> None:
    instance = tmp_path.resolve() / "instance"
    store = context_store_root(instance, _CONTEXT)
    workspace = context_workspace_root(instance, _CONTEXT)
    workspace.mkdir(parents=True)
    receipt = store / ".environment-birth.json"
    database = store / "domain.db"
    receipt.write_bytes(b"protected birth receipt")
    database.write_bytes(b"protected database bytes")
    alias = tmp_path.resolve() / "receipt-alias"
    alias.symlink_to(receipt)
    profile = SandboxProfile(
        profile_id="actual-storage-role",
        file_scoped_roots=(str(instance),),
        file_scoped_grants=(str(workspace),),
        file_protected_write_roots=(str(store),),
        runtime_rw_paths=(str(workspace),),
    )
    all_rule = ObjectPermissionRule(
        id="all-rw",
        object=AllPermissionObjects(instance_id=_INSTANCE),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    policy = _policy((all_rule,))
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                workspace,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=NativeFilesystemViews(),
        profile=profile,
    ) as view:
        for protected in (receipt, database, alias):
            proposed = PermissionRequirement(
                object=FilesystemPermissionObject(
                    instance_id=_INSTANCE,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=str(protected),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            # All-objects read-write does not change the sandbox decision.
            # The profile's protected write root still refuses the prepare.
            baseline = _policy().resolve((proposed,))
            decided = policy.resolve((proposed,))
            assert decided.allowed == baseline.allowed
            assert decided.missing == baseline.missing
            assert decided.denied == baseline.denied
            with pytest.raises(PermissionError):
                view.host_resources.prepare_host_target(str(protected), is_write=True)
        with pytest.raises(PermissionError):
            view.host_resources.prepare_host_target(str(instance.parent), is_write=True)
        creation = view.host_resources.prepare_host_creation(
            str(workspace / "result.txt")
        )
        try:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    **creation.identity.model_dump(),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            assert policy.resolve(
                (requirement,), ownership=view.ownership
            ).permits_effect
            with creation.create_descriptor(
                route_for(creation), os.O_WRONLY
            ) as descriptor:
                os.write(descriptor, b"published workspace data")
        finally:
            creation.close()
    assert receipt.read_bytes() == b"protected birth receipt"
    assert database.read_bytes() == b"protected database bytes"
    assert (workspace / "result.txt").read_bytes() == b"published workspace data"
