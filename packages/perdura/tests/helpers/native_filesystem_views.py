"""Acquire a filesystem view through a real owned bootstrap and kernel descriptors."""

import asyncio
import os
import stat
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path, PurePosixPath

from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox import isolated_bootstrap
from perdura.infra.runtime.sandbox.bootstrap_view import (
    acknowledge_bootstrap_view,
    bootstrap_view_channel,
    receive_bootstrap_view,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemBindIntent,
    HeldDirectoryAnchor,
    HeldFileAnchor,
    HeldFilesystemView,
    NativeExecutionContextBuilder,
    NativeFilesystemViews,
    pin_constructor_private_tmp,
    walk_anchored,
)
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from perdura.kernel.context.filesystem_sources import FilesystemSourceBinding
from perdura.primitive.identities import ContextId, InstanceId, RunId

from helpers.subprocess_environment import subprocess_environment
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_BOOTSTRAP_PROGRAM = """
import json, os, runpy, sys, threading
if len(sys.argv) > 2:
    os.makedirs(sys.argv[2], exist_ok=True)
    with open(sys.argv[2] + '/owned.txt', 'wb') as output:
        output.write(b'constructor private bytes')
entry = runpy.run_path(sys.argv[1])
entry['export_initial_view']()
sys.stderr.write(json.dumps({'uid': os.getuid(), 'euid': os.geteuid()}) + '\\n')
sys.stderr.flush()
threading.Event().wait()
"""


@asynccontextmanager
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Start the fixed stdlib view-export program or trusted isolated bootstrap with a local fixture site path; neither path installs packages or acquires an interpreter.",
)
async def acquired_native_filesystem_view(
    *,
    bindings: tuple[FilesystemSourceBinding, ...],
    ownership: tuple[PermissionRequirement, ...],
    instance_id: InstanceId,
    context_id: ContextId,
    run_id: RunId,
    views: NativeFilesystemViews | None = None,
    bootstrap_site: Path | None = None,
    before_ack: Callable[[], None] | None = None,
    after_ack: Callable[[ManagedProcess], Awaitable[None]] | None = None,
    execution_context_builder: NativeExecutionContextBuilder | None = None,
    profile: SandboxProfile | None = None,
    private_tmp: bool = False,
    task_tmp_directory: str | None = None,
    home_registry: ProcessHomeRegistry | None = None,
    credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    code_runs: bool = False,
) -> AsyncIterator[HeldFilesystemView]:
    """Retain authenticated observation, exact backing objects and their owner.

    With ``code_runs`` the source is sealed for native CodeRuns, as a resident
    process seals it, instead of for a Run; ``views`` is then unused.
    """
    receiver, sender = bootstrap_view_channel()
    receiver.settimeout(10.0)
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            home_lease = None
            if profile is not None and profile.process_home is not None:
                if home_registry is None:
                    raise ValueError(
                        "A fixture home needs its independently owned registry"
                    )
                home_lease = await home_registry.acquire(
                    runtime_identity=str(run_id), process_home=profile.process_home
                )
            command = (
                (
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _BOOTSTRAP_PROGRAM,
                    isolated_bootstrap.__file__,
                )
                if bootstrap_site is None
                else (
                    sys.executable,
                    "-I",
                    "-S",
                    isolated_bootstrap.__file__,
                    str(bootstrap_site),
                )
            )
            if task_tmp_directory is not None:
                if (
                    not private_tmp
                    or not PurePosixPath(task_tmp_directory).is_relative_to(
                        SANDBOX_TEMPORARY_DIRECTORY
                    )
                    or ".." in PurePosixPath(task_tmp_directory).parts
                ):
                    raise ValueError(
                        "Fixture private data requires its actual born tmp"
                    )
                command = (*command, task_tmp_directory)
            if private_tmp:
                command = tuple(
                    build_bwrap_cmd(
                        list(command),
                        Path.cwd(),
                        sandbox_profile=profile,
                        credential=credential,
                        extra_ro_paths=[
                            sys.prefix,
                            sys.base_prefix,
                            str(Path(isolated_bootstrap.__file__).parent),
                        ],
                    )
                )
                if home_lease is not None:
                    command = home_lease.wrap(
                        command, credential=NamespaceCredential.ELEVATED
                    )
            process = await ManagedProcess.spawn_bootstrap(
                command,
                view_export=sender,
                registry=registry,
                env=subprocess_environment(),
                pass_fds=() if home_lease is None else home_lease.pass_fds,
            )
            sender.close()
            try:
                observation = await asyncio.to_thread(
                    receive_bootstrap_view, receiver, process=process
                )
                async with AsyncExitStack() as release:
                    release.callback(observation.close)
                    descriptor = os.open(
                        "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY
                    )
                    try:
                        host_root = HeldDirectoryAnchor(descriptor, host_root=True)
                    finally:
                        os.close(descriptor)
                    release.callback(host_root.close)
                    intents: list[FilesystemBindIntent] = []
                    for binding in bindings:
                        if (
                            private_tmp
                            and str(binding.native_root) == SANDBOX_TEMPORARY_DIRECTORY
                        ):
                            continue
                        previous = next(
                            (
                                intent
                                for intent in intents
                                if str(intent.view_root) == str(binding.native_root)
                            ),
                            None,
                        )
                        if previous is not None:
                            if previous.identity != binding.identity:
                                raise ValueError(
                                    "Fixture source placement is ambiguous"
                                )
                            continue
                        if (
                            profile is not None
                            and profile.process_home is not None
                            and str(binding.native_root)
                            == profile.process_home.host_home
                        ):
                            if home_lease is None:
                                raise ValueError("The actual overlay source is missing")
                            intents.append(
                                FilesystemBindIntent(
                                    PurePosixPath(str(binding.native_root)),
                                    binding.identity,
                                    home_lease.merged_anchor,
                                )
                            )
                            continue
                        route = walk_anchored(host_root, str(binding.native_root))
                        try:
                            with route.borrow_descriptor() as descriptor:
                                anchor = (
                                    HeldDirectoryAnchor(descriptor, route=route)
                                    if stat.S_ISDIR(os.fstat(descriptor).st_mode)
                                    else HeldFileAnchor(descriptor, route=route)
                                )
                        except BaseException:
                            route.close()
                            raise
                        release.callback(anchor.close)
                        intents.append(
                            FilesystemBindIntent(
                                PurePosixPath(str(binding.native_root)),
                                binding.identity,
                                anchor,
                            )
                        )
                    if private_tmp:
                        tmp_intent = pin_constructor_private_tmp(
                            observation,
                            FilesystemIdentity(
                                instance_id=instance_id,
                                namespace=FilesystemNamespace.TASK,
                                owner_context_id=context_id,
                                path=SANDBOX_TEMPORARY_DIRECTORY,
                            ),
                        )
                        release.callback(tmp_intent.backing.close)
                        intents.append(tmp_intent)
                    view = HeldFilesystemView(
                        observation,
                        tuple(intents),
                        ownership=ownership,
                        profile=profile,
                    )
                    release.push_async_callback(view.aclose)
                    if code_runs:
                        view.seal_code_run_sources(
                            context_id=context_id, namespace_owner=home_lease
                        )
                    else:
                        view.seal_source_owner(
                            context_id=context_id,
                            run_id=run_id,
                            namespace_owner=home_lease,
                        )
                    if before_ack is not None:
                        before_ack()
                    acknowledge_bootstrap_view(receiver, observation)
                    if after_ack is not None:
                        await after_ack(process)
                    if not code_runs:
                        if views is None:
                            raise ValueError("A Run's view is published to its views")
                        views.publish(
                            instance_id,
                            context_id,
                            run_id,
                            view,
                            execution_context_builder,
                        )
                        release.callback(
                            views.withdraw, instance_id, context_id, run_id, view
                        )
                    yield view
            finally:
                await process.terminate(grace_s=0.1)
                if home_lease is not None:
                    await home_lease.release()
    finally:
        receiver.close()
        sender.close()
