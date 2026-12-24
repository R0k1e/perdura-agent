"""Check references across 45 production prompt and namespace renderings.

The grammar recognizes me paths, named Handle members, explicit module
headings, catalog-qualified paths, and bracketed section references.
The in-process matrix uses production builders; three isolated Host requests
exercise the runtime wiring and lifecycle.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
from pydantic import BaseModel, ConfigDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_VALIDATION_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPOSITORY_ROOT))
sys.path.insert(0, str(REPOSITORY_ROOT / "packages/perdura/tests"))
if str(_VALIDATION_DIR) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_DIR))

from helpers.queued_inference import (  # noqa: E402
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    write_scripted_models,
)
from perdura.abi.tool.info_doc import InfoDoc  # noqa: E402
from perdura.infra.runtime.execution.task_environment_cache import (  # noqa: E402
    remove_tree,
)
from perdura.infra.setup.playwright_runtime_probe import (  # noqa: E402
    CHROMIUM_INSTALL_ACTION,
    PlaywrightProbeStatus,
    probe_chromium_executable,
)
from perdura.kernel.communication.context_opening import (  # noqa: E402
    operator_channel_id,
)
from perdura.primitive.identities import ContextId  # noqa: E402
from prompt_reference_rendering import (  # noqa: E402
    CHILD_GOAL,
    LEVELS,
    MAN_TARGET,
    PHASES,
    ROLES,
    ROOT_GOAL,
    CaseKey,
    NamespaceCapture,
    Phase,
    RenderCase,
    render_matrix,
)

from tools.perdura_development.scripts.validation.temporary_host import (  # noqa: E402
    HostEnvironment,
    ProviderConfiguration,
    TemporaryHost,
)
from tools.perdura_development.scripts.validation.validation_host_session import (  # noqa: E402
    ValidationHostSession,
    ValidationHostSettings,
)


@dataclass(frozen=True, order=True)
class ReferenceProblem:
    case: CaseKey
    source: str
    line: int
    kind: str
    name: str


ME_PATH = re.compile(r"\bme\.[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?![\w.…])")
HANDLE_MEMBER = re.compile(r"\b((?:[A-Z]\w*)?Handle)\.([a-z]\w*)")
QUALIFIED_PATH = re.compile(r"\b[a-z]\w*(?:\.[A-Za-z_]\w*)+\b(?![\w.…])")
MODULE_HEADING = re.compile(r"(?m)^\s*module\s+([a-z]\w*(?:\.[a-z]\w*)*)\b")
SECTION = re.compile(r"(?<![\w.])\[([A-Z][A-Za-z ]*)\](?!\s*\()")
HEADING = re.compile(r"(?m)^\[([A-Z][A-Za-z ]*)(?: @ Step \d+)?\](?: Step=\d+)?$")


def expected_matrix() -> frozenset[CaseKey]:
    return frozenset(CaseKey(*key) for key in itertools.product(LEVELS, ROLES, PHASES))


def sources(case: RenderCase) -> Iterable[tuple[str, str]]:
    for index, text in enumerate(case.prompt):
        yield f"prompt:{index}", text
    for target, doc in case.capture.docs.items():
        if doc.kind != "unknown":
            yield f"man:{target}", doc.text


def reference_candidates(text: str) -> tuple[tuple[int, str, str], ...]:
    """Scan each distinct rendered text once, independent of availability."""
    return (
        *((match.start(), "me", match.group()) for match in ME_PATH.finditer(text)),
        *(
            (match.start(), "Handle", match.group())
            for match in HANDLE_MEMBER.finditer(text)
        ),
        *((match.start(), "catalog", match[1]) for match in MAN_TARGET.finditer(text)),
        *(
            (match.start(), "heading", match[1])
            for match in MODULE_HEADING.finditer(text)
        ),
        *(
            (match.start(), "module", match.group())
            for match in QUALIFIED_PATH.finditer(text)
        ),
        *((match.start(), "section", match[1]) for match in SECTION.finditer(text)),
    )


def check_references(cases: tuple[RenderCase, ...]) -> tuple[ReferenceProblem, ...]:
    """Judge each reference against its own role and live namespace."""
    module_universe = {module for case in cases for module in case.capture.modules}
    module_roots = {module.split(".")[0] for module in module_universe}
    sections: dict[tuple[str, str], set[str]] = {}
    # Empty sections remain addressable in this configuration. Witness their
    # headings across its lifecycle, never by borrowing another role.
    for case in cases:
        available = sections.setdefault((case.key.level, case.key.role), set())
        for text in case.prompt:
            available.update(HEADING.findall(text))
    problems: set[ReferenceProblem] = set()
    candidates: dict[str, tuple[tuple[int, str, str], ...]] = {}
    for case in cases:
        paths = (
            frozenset(case.capture.paths)
            | frozenset(case.capture.modules)
            | frozenset(
                f"{target}.{handle.name}"
                for target, doc in case.capture.docs.items()
                if target in case.capture.modules
                for handle in doc.handles
            )
        )
        handles: dict[str, set[str]] = {}
        for doc in case.capture.docs.values():
            for handle in doc.handles:
                names = handles.setdefault(handle.name, set())
                names.update(member.name for member in handle.methods)
                names.update(attribute.name for attribute in handle.attributes)
        known = {
            "me": paths,
            "Handle": {
                f"{handle}.{name}"
                for handle, names in handles.items()
                for name in names
            },
            "catalog": {
                target
                for target, doc in case.capture.docs.items()
                if doc.kind != "unknown"
            },
            "heading": frozenset(case.capture.modules),
            "module": paths,
            "section": sections[(case.key.level, case.key.role)],
        }
        for source, text in sources(case):
            if text not in candidates:
                candidates[text] = reference_candidates(text)
            for offset, kind, name in candidates[text]:
                if kind == "module" and name.split(".")[0] not in module_roots:
                    continue
                if name not in known[kind]:
                    problems.add(
                        ReferenceProblem(
                            case.key,
                            source,
                            text.count("\n", 0, offset) + 1,
                            "module" if kind == "heading" else kind,
                            name,
                        )
                    )
    return tuple(sorted(problems))


class PromptSuccess(BaseModel):
    """One complete successful matrix. A failure is never stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str
    evidence: str
    case_count: int
    problem_count: int


class _IdentityError(Exception):
    """The cache identity could not be read. The check still runs."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def require_complete_matrix(cases: tuple[RenderCase, ...]) -> None:
    keys = [case.key for case in cases]
    missing = expected_matrix() - set(keys)
    extra = set(keys) - expected_matrix()
    if missing or extra or len(keys) != len(set(keys)):
        raise ValueError(
            f"Incomplete reference matrix: missing={sorted(missing)} extra={sorted(extra)} duplicate={len(keys) != len(set(keys))}"
        )


SAMPLES = (
    CaseKey("default", "root", "first"),
    CaseKey("default", "child", "ordinary"),
    CaseKey("default", "Personal", "woken"),
)


def capture_turn(key: CaseKey, sample: CaseKey) -> ExecutePythonTurn:
    # Each phase is one native CodeRun; its number in the Context is its phase.
    code = ""
    if key == sample:
        code += (
            "import json\n"
            "from pathlib import Path\n"
            "_doc = await man()\n"
            "_capture = Path(me.agentdir, 'reference.tmp')\n"
            "_capture.write_text(json.dumps("
            f"{{'step': {PHASES.index(key.phase)}, 'context_id': str(me.context_id), "
            "'manual': _doc.model_dump(mode='json')}))\n"
            "_capture.replace(me.agentdir / 'reference.json')\n"
        )
    if key.role == "root" and sample.role == "child":
        code += f"child = await agents.create({CHILD_GOAL!r})\n"
    shaping = key != sample and key.role == sample.role
    if shaping and key.phase == "first":
        code += (
            "_skills = await skill.list()\n"
            'if any(skill["name"] == "plugin-authoring" for skill in _skills):\n'
            '    await skill.activate("plugin-authoring")\n'
            "def reference_probe():\n"
            "    return None\n"
            "probe_value = 1\n"
        )
    elif shaping and key.phase == "ordinary":
        code += 'try:\n    await show("reference-check-missing-file.txt")\n'
        code += "except Exception:\n    pass\n"
        if key.role != "Personal":
            # Personal holds no events module; the check wakes it by speaking.
            code += "await events.subscribe(source=events.source.timer.after(1.0), )\n"
    return ExecutePythonTurn(
        summary="Check the available references.", code=code or "pass\n"
    )


def ends_inference(key: CaseKey, sample: CaseKey) -> bool:
    """Whether the Agent answers once more and ends the Inference after this phase."""

    return key == sample or key.role != sample.role or key.phase == "ordinary"


def instructed(text: str, goal: str) -> bool:
    """Whether a prompt's standing instructions entry is exactly this goal."""

    return re.search(rf"\[\S+ instructions\]\n{re.escape(goal)}\n", text) is not None


def message_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (tuple, list)):
        return "\n".join(
            str(block.get("text", "")) for block in value if isinstance(block, dict)
        )
    return ""


class SampleProvider(QueuedInferenceServer):
    def __init__(self, sample: CaseKey) -> None:
        super().__init__((), measures_request_size=True)
        self.sample = sample
        self.remaining: dict[str, deque[Phase]] = {
            sample.role: deque(PHASES[: PHASES.index(sample.phase) + 1])
        }
        if sample.role == "child":
            self.remaining["root"] = deque(("first",))
        self.frames: dict[CaseKey, tuple[str, ...]] = {}
        # Roles whose next request is the text answer that ends their Inference.
        self.ending: set[str] = set()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        payload = request.payload
        if not isinstance(payload, dict):
            raise ValueError("Provider request payload is not an object")
        messages = payload.get("messages", [])
        if not isinstance(messages, list):
            raise ValueError("Provider request has no messages")
        # The native prompt states the instructions in its standing context.
        user_text = "\n".join(
            message_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") in {"system", "user"}
        )
        role = (
            "root"
            if instructed(user_text, ROOT_GOAL)
            else "child"
            if instructed(user_text, CHILD_GOAL)
            else "Personal"
        )
        phases = self.remaining.get(role)
        if role in self.ending or not phases:
            self.ending.discard(role)
            return "Idle."
        phase = phases.popleft()
        key = CaseKey(self.sample.level, role, phase)
        if ends_inference(key, self.sample):
            self.ending.add(role)
        self.frames[key] = tuple(
            message_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") in {"system", "user"}
        )
        return capture_turn(key, self.sample)


def browser_assets(session: ValidationHostSession) -> None:
    # Reuse installed browser binaries, never an operator profile or session.
    relative = (
        Path("Library/Caches/ms-playwright")
        if sys.platform == "darwin"
        else Path(".cache/ms-playwright")
    )
    installed = Path(
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / relative))
    )
    target = session.host.root / "home" / relative
    if installed.is_dir() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(installed, target_is_directory=True)


async def speak_to_personal(
    client: httpx.AsyncClient, personal_id: str, request_id: str
) -> None:
    response = await client.post(
        f"/api/v1/contexts/{personal_id}/channels/{operator_channel_id(ContextId(personal_id))}/messages",
        json={"message": "Check the available references."},
        headers={"Idempotency-Key": request_id, "X-Request-ID": request_id},
    )
    response.raise_for_status()


async def parked(client: httpx.AsyncClient, context_id: str) -> bool:
    response = await client.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    response.raise_for_status()
    runs = response.json().get("items", [])
    # The Agent ended its Inference with text: nothing runs until it is spoken to.
    return bool(runs) and all(run["phase"] == "succeeded" for run in runs)


async def validate_lifecycle(
    client: httpx.AsyncClient, context_id: str, step: int
) -> bool:
    response = await client.get(
        f"/ui-api/v1/contexts/{context_id}/code-runs", params={"limit": 100}
    )
    response.raise_for_status()
    # Each phase is one CodeRun, in Context order, owned by its Inference.
    owners = [
        item["inference_id"]
        for item in sorted(response.json()["items"], key=lambda item: item["number"])
    ]
    if len(owners) < step + 1:
        return False
    if (step >= 1 and owners[0] != owners[1]) or (step == 2 and owners[1] == owners[2]):
        raise ValueError("Sample rendered at an unexpected execution boundary")
    return True


def _embeds_instance_path(instance_dir: Path) -> bool:
    needle = str(instance_dir).encode()
    for path in instance_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if needle in path.read_bytes():
            return True
    return False


async def _prepare_template(output: Path, repository: Path) -> Path | None:
    """One prepared instance, copied per level. A failed prepare is not reused."""

    root = output / "template-host"
    try:
        root.mkdir()
        host = TemporaryHost(
            root=root,
            environment=HostEnvironment.build(
                repository_root=repository,
                home=root / "home",
                task_environment_cache=output / "template-task-cache",
            ),
        )
        await host.prepare(
            ProviderConfiguration(
                protocol="openai",
                model=SCRIPTED_MODEL_ID,
                model_id=SCRIPTED_MODEL_ID,
                api_key_env="PERDURA_REFERENCE_FIXTURE_KEY",  # pragma: allowlist secret
            ),
            {},
        )
        if _embeds_instance_path(host.instance_dir):
            raise RuntimeError("instance path is embedded")
        (root / ".template-complete").write_text("complete", encoding="utf-8")
        return host.instance_dir
    except Exception as error:
        remove_tree(root)
        print(
            f"prompt_references template=fallback reason={type(error).__name__}",
            flush=True,
        )
        return None


async def render_sample(
    case: RenderCase,
    output: Path,
    repository: Path,
    template: Path | None,
) -> RenderCase:
    level = "-".join((case.key.level, case.key.role, case.key.phase))
    provider = SampleProvider(case.key)
    with provider:
        session = ValidationHostSession(
            ValidationHostSettings(
                output_dir=output / "runs",
                repository_root=repository,
                provider=ProviderConfiguration(
                    protocol="openai",
                    model=SCRIPTED_MODEL_ID,
                    model_id=SCRIPTED_MODEL_ID,
                    api_base=f"http://127.0.0.1:{provider.port}/v1",
                    api_key_env="PERDURA_REFERENCE_FIXTURE_KEY",  # pragma: allowlist secret
                ),
                task_environment_cache=output / "caches" / level,
            ),
            run_name=level,
        )
        try:
            browser_assets(session)
            if template is not None:
                session.host.import_prepared_instance(template)
                await session.host.read_token()
            else:
                await session.host.prepare(session.settings.provider, {})
            await write_scripted_models(
                session.host.instance_dir, provider.port, (ScriptedModel(),)
            )
            boot_started = time.monotonic()
            await session.host.start()
            print(
                f"prompt-references sample={level} boot_seconds={time.monotonic() - boot_started:.3f}",
                flush=True,
            )
            sample_started = time.monotonic()
            with anyio.fail_after(session.settings.phase_deadline_seconds):
                if case.key.role != "Personal":
                    await session.create_context(ROOT_GOAL)
                async with httpx.AsyncClient(
                    base_url=session.host.base_url,
                    headers={"Authorization": f"Bearer {session.host.token}"},
                    timeout=None,  # noqa: S113 - the validation phase owns the budget
                ) as client:
                    personal_id: str | None = None
                    if case.key.role == "Personal":
                        response = await client.get("/ui-api/v1/personal-context")
                        response.raise_for_status()
                        personal_id = response.json()["context_id"]
                        await speak_to_personal(
                            client, personal_id, f"references-{level}"
                        )
                    awaiting_wake = (
                        personal_id is not None and case.key.phase == "woken"
                    )
                    while True:
                        if (
                            awaiting_wake
                            and personal_id is not None
                            and await parked(client, personal_id)
                        ):
                            await speak_to_personal(
                                client, personal_id, f"references-{level}-wake"
                            )
                            awaiting_wake = False
                        files = tuple(
                            session.host.instance_dir.glob(
                                "contexts/*/shared/reference.json"
                            )
                        )
                        if files:
                            capture = json.loads(files[0].read_text())
                            step = PHASES.index(case.key.phase)
                            if capture["step"] != step:
                                raise ValueError(
                                    f"Unexpected Step for sample {case.key}"
                                )
                            if await validate_lifecycle(
                                client, capture["context_id"], step
                            ):
                                break
                        await anyio.sleep(0.2)
            if InfoDoc.model_validate(capture["manual"]) != case.capture.docs["ROOT"]:
                raise ValueError(
                    f"Host manual differs from the in-process index for {case.key}"
                )
            print(
                f"prompt-references sample={level} request_seconds={time.monotonic() - sample_started:.3f}",
                flush=True,
            )
            return RenderCase(case.key, case.capture, provider.frames[case.key])
        finally:
            with anyio.CancelScope(shield=True):
                await session.__aexit__(None, None, None)


async def run_samples(
    cases: tuple[RenderCase, ...], output: Path, repository: Path
) -> tuple[RenderCase, ...]:
    os.environ["PERDURA_REFERENCE_FIXTURE_KEY"] = "local-scripted-reference-fixture"
    template = await _prepare_template(output, repository)
    from test_gate import bounded_width

    allocation = bounded_width(len(SAMPLES), "prompt-references")
    limiter = anyio.CapacityLimiter(max(1, allocation.count))
    samples: dict[CaseKey, RenderCase] = {}
    by_key = {case.key: case for case in cases}

    async def one(key: CaseKey) -> None:
        async with limiter:
            samples[key] = await render_sample(
                by_key[key], output, repository, template
            )
        print(
            f"prompt-references sampled={key.level}/{key.role}/{key.phase}", flush=True
        )

    async with anyio.create_task_group() as group:
        for key in SAMPLES:
            group.start_soon(one, key)
    return tuple(samples[key] for key in SAMPLES)


def _evidence_text(
    cases: tuple[RenderCase, ...], problems: tuple[ReferenceProblem, ...]
) -> str:
    ordered = tuple(sorted(cases, key=lambda case: case.key))
    return json.dumps(
        {
            "cases": [
                {
                    "level": case.key.level,
                    "role": case.key.role,
                    "phase": case.key.phase,
                    "namespace": case.capture.model_dump(mode="json"),
                    "prompt": list(case.prompt),
                }
                for case in ordered
            ],
            "problems": [
                {
                    "level": problem.case.level,
                    "role": problem.case.role,
                    "phase": problem.case.phase,
                    "source": problem.source,
                    "line": problem.line,
                    "kind": problem.kind,
                    "name": problem.name,
                }
                for problem in problems
            ],
        },
        indent=2,
    )


def _cases_from_evidence(text: str) -> tuple[RenderCase, ...]:
    document = json.loads(text)
    cases: list[RenderCase] = []
    for item in document["cases"]:
        cases.append(
            RenderCase(
                CaseKey(item["level"], item["role"], item["phase"]),
                NamespaceCapture.model_validate(item["namespace"]),
                tuple(item["prompt"]),
            )
        )
    return tuple(cases)


def _tool_bytes(name: str) -> bytes:
    binary = shutil.which(name)
    if binary is None:
        raise _IdentityError(f"missing tool: {name}")
    resolved = Path(binary).resolve()
    if not resolved.is_file() or resolved.is_symlink():
        raise _IdentityError(f"tool is not a regular file: {name}")
    try:
        return resolved.read_bytes()
    except OSError as error:
        raise _IdentityError(f"tool is not a regular file: {name}") from error


def prompt_digest(repository: Path) -> str:
    """Hash every tracked or non-ignored input. An unknown input misses."""

    from repository_inventory import repository_inventory
    from validation_cache import InputDigest

    def hash_path(digest: InputDigest, relative: str) -> None:
        path = repository / relative
        for parent in path.parents:
            if parent == repository:
                break
            if parent.is_symlink():
                raise _IdentityError(f"symlink parent: {relative}")
        try:
            if path.is_symlink():
                target = path.resolve()
                try:
                    target.relative_to(repository.resolve())
                except ValueError as error:
                    raise _IdentityError(
                        f"symlink leaves the repository: {relative}"
                    ) from error
                if target.is_symlink() or not target.is_file():
                    raise _IdentityError(
                        f"symlink target is not a regular file: {relative}"
                    )
                digest.add(f"link/{relative}", os.readlink(path).encode())
                digest.file(f"target/{relative}", target)
                return
            if path.is_file():
                digest.file(relative, path)
                return
        except OSError as error:
            raise _IdentityError(f"inventory path is unreadable: {relative}") from error
        except ValueError as error:
            raise _IdentityError(
                f"inventory path is not a regular file: {relative}"
            ) from error
        raise _IdentityError(f"inventory path is not a regular file: {relative}")

    if repository.resolve() != REPOSITORY_ROOT:
        raise _IdentityError("repository differs from the imported source tree")
    if os.environ.get("PYTHONPATH") or os.environ.get("PYTHONHOME"):
        raise _IdentityError("custom Python import environment")
    digest = InputDigest()
    digest.add("format", b"prompt-references-success-v2")
    digest.add("runtime", sys.version.encode())
    python = Path(sys.executable).resolve()
    if not python.is_file() or python.is_symlink():
        raise _IdentityError("python executable is unreadable")
    try:
        digest.file("python", python)
    except (OSError, ValueError) as error:
        raise _IdentityError("python executable is unreadable") from error
    digest.add("uv", _tool_bytes("uv"))
    digest.add("mise", _tool_bytes("mise"))
    for relative in repository_inventory(repository):
        hash_path(digest, relative)
    return digest.hexdigest()


def _load_success(repository: Path, digest: str) -> tuple[RenderCase, ...] | None:
    from pydantic import ValidationError
    from validation_cache import validation_cache_root

    path = validation_cache_root(repository) / "prompt-references" / f"{digest}.json"
    if not path.is_file():
        print(f"prompt_references_cache=miss digest={digest}", file=sys.stderr)
        return None
    try:
        record = PromptSuccess.model_validate_json(path.read_bytes())
    except (OSError, ValidationError, json.JSONDecodeError):
        print(f"prompt_references_cache=miss digest={digest}", file=sys.stderr)
        return None
    if (
        record.digest != digest
        or record.case_count != len(expected_matrix())
        or record.problem_count != 0
    ):
        print(f"prompt_references_cache=miss digest={digest}", file=sys.stderr)
        return None
    try:
        cases = _cases_from_evidence(record.evidence)
        require_complete_matrix(cases)
        if check_references(cases):
            raise ValueError("stored evidence is not a pass")
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        print(f"prompt_references_cache=miss digest={digest}", file=sys.stderr)
        return None
    print("prompt_references_cache=hit", file=sys.stderr)
    return cases


def _publish_success(
    repository: Path,
    digest: str,
    cases: tuple[RenderCase, ...],
    problems: tuple[ReferenceProblem, ...],
) -> None:
    from validation_cache import atomic_publish, validation_cache_root

    if problems or len(cases) != len(expected_matrix()):
        return
    try:
        if prompt_digest(repository) != digest:
            print(
                "prompt_references_cache=not-published reason=digest-changed",
                file=sys.stderr,
            )
            return
    except _IdentityError as error:
        print(
            f"prompt_references_cache=not-published reason={error.reason}",
            file=sys.stderr,
        )
        return
    record = PromptSuccess(
        digest=digest,
        evidence=_evidence_text(cases, problems),
        case_count=len(cases),
        problem_count=0,
    )
    atomic_publish(
        validation_cache_root(repository) / "prompt-references" / f"{digest}.json",
        record.model_dump_json().encode(),
    )


def _emit(
    cases: tuple[RenderCase, ...], problems: tuple[ReferenceProblem, ...]
) -> None:
    for problem in problems:
        print(
            f"location={problem.source}:{problem.line} case={problem.case.level}/{problem.case.role}/{problem.case.phase} kind={problem.kind} missing={problem.name}"
        )
    print(
        f"prompt-references cases={len(cases)} problems={len(problems)} result={'failed' if problems else 'passed'}"
    )


def _emit_hit(cases: tuple[RenderCase, ...]) -> None:
    print(
        f"prompt_references width=0 levels={len(LEVELS)} rationale=reused-success",
        flush=True,
    )
    print("prompt-references evidence=reused-success", flush=True)
    for level in LEVELS:
        print(f"prompt-references rendered={level} cases=9", flush=True)
    _emit(cases, ())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="Keep isolated render evidence here"
    )
    parser.add_argument("--repository", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument(
        "--reuse-success",
        action="store_true",
        help="Reuse a successful exact-input result. Final does not pass this.",
    )
    arguments = parser.parse_args()
    repository = arguments.repository.resolve()
    if repository != REPOSITORY_ROOT:
        parser.error("--repository must name the checkout running this script")
    digest: str | None = None
    if arguments.reuse_success:
        try:
            digest = prompt_digest(repository)
        except _IdentityError as error:
            print(
                f"prompt_references_cache=bypass reason={error.reason}",
                file=sys.stderr,
            )
        else:
            reused = _load_success(repository, digest)
            if reused is not None:
                _emit_hit(reused)
                return 0
    else:
        print(
            "prompt_references_cache=miss reason=reuse-not-requested",
            file=sys.stderr,
        )
        try:
            digest = prompt_digest(repository)
        except _IdentityError as error:
            print(
                f"prompt_references_cache=bypass reason={error.reason}",
                file=sys.stderr,
            )
    # The in-process index teaches the browser module, which a Host withdraws
    # when the Chromium its Playwright release pins is absent. The Host samples
    # reuse the installed browsers, so they need that Chromium to compare.
    chromium = anyio.run(probe_chromium_executable)
    if chromium.status is PlaywrightProbeStatus.FAILED:
        print(
            "location=check_prompt_references cause=the Host samples need the "
            f"browser module context={chromium.reason} "
            f"expected={CHROMIUM_INSTALL_ACTION}",
            file=sys.stderr,
        )
        return 1
    output = (
        arguments.output.resolve()
        if arguments.output is not None
        else Path(tempfile.mkdtemp(prefix="perdura-prompt-references-"))
    )
    output.mkdir(parents=True, exist_ok=True)
    print(f"prompt-references evidence={output}", flush=True)
    started = time.monotonic()
    cases = render_matrix(output)
    print(
        f"prompt-references matrix_seconds={time.monotonic() - started:.3f}",
        flush=True,
    )
    require_complete_matrix(cases)
    comparison_started = time.monotonic()
    problems = check_references(cases)
    comparison_seconds = time.monotonic() - comparison_started
    if not problems:
        sample_started = time.monotonic()
        samples = anyio.run(run_samples, cases, output, repository)
        print(
            f"prompt-references samples_seconds={time.monotonic() - sample_started:.3f}",
            flush=True,
        )
        sample_frames = {sample.key: sample.prompt for sample in samples}
        # Keep the synthetic renderings and include the sampled provider
        # frames in the same reference judgment and cached evidence.
        cases = tuple(
            RenderCase(
                case.key,
                case.capture,
                case.prompt + sample_frames.get(case.key, ()),
            )
            for case in cases
        )
        comparison_started = time.monotonic()
        problems = check_references(cases)
        comparison_seconds += time.monotonic() - comparison_started
    print(f"prompt-references comparison_seconds={comparison_seconds:.3f}", flush=True)
    evidence = output / "references.json"
    evidence.write_text(_evidence_text(cases, problems), encoding="utf-8")
    _emit(cases, problems)
    if not problems and digest is not None:
        _publish_success(repository, digest, cases, problems)
    if not problems and arguments.output is None:
        remove_tree(output)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
