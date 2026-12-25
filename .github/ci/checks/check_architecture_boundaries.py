"""Check live architectural boundaries over one explicitly selected source tree."""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
PERDURA = "packages/perdura/src/perdura"
ABI = "packages/perdura-abi/src/perdura"
CLI = "apps/perdura-cli/src/perdura"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    cause: str

    def render(self) -> str:
        return f"location={self.path}:{self.line} rule={self.rule} cause={self.cause}"


class Corpus:
    def __init__(self, root: Path) -> None:
        self.root = root

    @cached_property
    def sources(self) -> dict[str, str]:
        roots = [
            *self.root.glob("packages/*/src/perdura"),
            *self.root.glob("apps/*/src/perdura"),
            self.root / "scripts",
        ]
        return {
            p.relative_to(self.root).as_posix(): p.read_text(encoding="utf-8")
            for root in sorted(roots)
            for p in sorted(root.rglob("*.py"))
            if "__pycache__" not in p.parts
        }

    @cached_property
    def trees(self) -> dict[str, ast.Module]:
        return {p: ast.parse(source, filename=p) for p, source in self.sources.items()}

    @cached_property
    def example_plugins(self) -> dict[str, ast.Module]:
        return {
            p.relative_to(self.root).as_posix(): ast.parse(
                p.read_text(encoding="utf-8")
            )
            for p in sorted(self.root.glob("examples/plugins/**/*.py"))
        }


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _finding(path: str, node: ast.AST, rule: str, cause: str) -> Finding:
    return Finding(path, getattr(node, "lineno", 1), rule, cause)


def cut_mark_authority(corpus: Corpus) -> Iterator[Finding]:
    rule = "cut-mark-authority"
    excluded = {
        f"{ABI}/primitive/text.py",
        *[
            f"{PERDURA}/{p}"
            for p in (
                "plugins/builtin/llm_wiki/store.py",
                "plugins/builtin/litellm/service.py",
                "plugins/builtin/litellm/response_shape.py",
                "infra/runtime/inference/retry.py",
            )
        ],
    }

    def sliced(n: ast.AST) -> bool:
        return isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice)

    def marked(n: ast.AST) -> bool:
        return (
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and any(m in n.value for m in ("…", "...", "──"))
        )

    for path, tree in corpus.trees.items():
        if path in excluded or not path.startswith((PERDURA, ABI)):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                if (sliced(node.left) and marked(node.right)) or (
                    marked(node.left) and sliced(node.right)
                ):
                    yield _finding(
                        path,
                        node,
                        rule,
                        "slice and cut mark must be joined by primitive.text",
                    )
            if (
                isinstance(node, ast.JoinedStr)
                and any(
                    isinstance(p, ast.FormattedValue) and sliced(p.value)
                    for p in node.values
                )
                and any(marked(p) for p in node.values)
            ):
                yield _finding(
                    path,
                    node,
                    rule,
                    "interpolated slice and cut mark bypass primitive.text",
                )


def memory_runtimes_constructed_once(corpus: Corpus) -> Iterator[Finding]:
    rule = "memory-runtimes-constructed-once"
    authority = f"{PERDURA}/bootstrap/application_host.py"
    sites = [
        (p, i)
        for p, s in corpus.sources.items()
        if p.startswith(PERDURA + "/")
        for i, line in enumerate(s.splitlines(), 1)
        if re.search(r"\bMemoryRuntimes\(", line)
    ]
    if not sites and any(p.startswith(PERDURA + "/") for p in corpus.sources):
        yield Finding(
            authority, 1, rule, "the Instance has no MemoryRuntimes construction"
        )
    for path, line in sites:
        if len(sites) != 1 or path != authority:
            yield Finding(
                path,
                line,
                rule,
                "MemoryRuntimes must be constructed exactly once in the composition root",
            )


def no_work_between_fork_and_exec(corpus: Corpus) -> Iterator[Finding]:
    rule = "no-work-between-fork-and-exec"
    for path, tree in corpus.trees.items():
        if not path.startswith((PERDURA, ABI, CLI)):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and any(
                k.arg == "preexec_fn" for k in n.keywords
            ):
                yield _finding(path, n, rule, "process launch passes preexec_fn")
    broker = f"{PERDURA}/infra/process/broker_server.py"
    if broker in corpus.sources:
        text = corpus.sources[broker]
        for token in ("PR_SET_PDEATHSIG", "prctl", "ctypes"):
            for line, content in enumerate(text.splitlines(), 1):
                if token in content:
                    yield Finding(
                        broker,
                        line,
                        rule,
                        f"{token} bypasses the parent_death authority",
                    )
        if "arm_parent_death_signal" not in text:
            yield Finding(
                broker, 1, rule, "broker does not arm its parent-death signal"
            )


_PRODUCT_TOKENS = (
    "codex",
    "claude",
    "himalaya",
    "example-agent-cli",
    "nvm",
    "cargo",
    "homebrew",
)
_PRODUCT_EXECUTABLES = {"codex", "claude", "himalaya", "example-agent-cli"}
_PLANNING_TOKENS = {"planner", "planning", "plan", "scheduler", "schedule"}
_SPAWN_CALLEES = {
    "which",
    "run",
    "call",
    "check_call",
    "check_output",
    "Popen",
    "run_process",
    "open_process",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "system",
    "execvp",
    "execvpe",
    "spawnv",
}


def _tokens(name: str) -> set[str]:
    return set(name.lower().replace("-", "_").split("_"))


def no_product_specific_dispatch(corpus: Corpus) -> Iterator[Finding]:
    rule = "no-product-specific-dispatch"
    roots = tuple(
        f"{PERDURA}/{p}/"
        for p in (
            "plugins/builtin/shell",
            "infra/runtime/sandbox",
            "infra/runtime/execution",
            "infra/config",
        )
    )
    for path, tree in corpus.trees.items():
        if path.startswith(roots):
            docstrings = {
                id(n.body[0].value)
                for n in ast.walk(tree)
                if isinstance(
                    n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
                and n.body
                and isinstance(n.body[0], ast.Expr)
                and isinstance(n.body[0].value, ast.Constant)
                and isinstance(n.body[0].value.value, str)
            }
            for node in ast.walk(tree):
                text = ""
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                ):
                    text = node.value
                elif isinstance(node, ast.Name):
                    text = node.id
                elif isinstance(node, ast.Attribute):
                    text = node.attr
                elif isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    text = node.name
                for token in _PRODUCT_TOKENS:
                    if re.search(
                        rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text.lower()
                    ):
                        yield _finding(
                            path, node, rule, f"executable CLI dispatch names {token!r}"
                        )
        relative = path.removeprefix(f"{PERDURA}/plugins/builtin/")
        if relative != path and relative.split("/")[0].endswith("_provider"):
            for node in ast.walk(tree):
                if (
                    not isinstance(node, ast.Call)
                    or _name(node.func).rsplit(".", 1)[-1] not in _SPAWN_CALLEES
                ):
                    continue
                for arg in node.args:
                    values = (
                        arg.elts[:1]
                        if isinstance(arg, (ast.List, ast.Tuple))
                        else [arg]
                    )
                    for value in values:
                        if (
                            isinstance(value, ast.Constant)
                            and isinstance(value.value, str)
                            and _tokens(Path(value.value).name) & _PRODUCT_EXECUTABLES
                        ):
                            yield _finding(
                                path,
                                node,
                                rule,
                                f"Provider spawns or resolves Agent CLI {value.value!r}",
                            )
    for path in sorted(
        (corpus.root / PERDURA / "plugins/builtin").glob("*/plugin.json")
    ):
        name = json.loads(path.read_text(encoding="utf-8"))["name"]
        if _tokens(name) & _PLANNING_TOKENS:
            yield Finding(
                path.relative_to(corpus.root).as_posix(),
                1,
                rule,
                "a builtin Plugin duplicates the Work planning authority",
            )
    for path in sorted((corpus.root / ".agents").glob("*")):
        if path.is_dir() and _tokens(path.name) & (
            _PLANNING_TOKENS | _PRODUCT_EXECUTABLES
        ):
            yield Finding(
                path.relative_to(corpus.root).as_posix(),
                1,
                rule,
                "repository Skill is a planner or product-specific CLI",
            )


def seed_fingerprint_matches_cache_keys(corpus: Corpus) -> Iterator[Finding]:
    rule = "seed-fingerprint-matches-cache-keys"
    source = corpus.trees.get(f"{PERDURA}/infra/runtime/execution/task_environment.py")
    if source is None:
        return
    constants = {
        n.targets[0].id: n.value.value
        for n in source.body
        if isinstance(n, ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], ast.Name)
        and isinstance(n.value, ast.Constant)
        and isinstance(n.value.value, str)
    }
    packages = {
        "packages/perdura": (
            "PERDURA_BUILD_FINGERPRINT_ENV",
            "PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV",
        ),
        "packages/perdura-abi": ("PERDURA_ABI_BUILD_FINGERPRINT_ENV",),
    }
    environment = corpus.trees.get(f"{PERDURA}/infra/config/host_environment.py")
    if environment is not None:
        constants.update(
            {
                n.targets[0].id: n.value.value
                for n in environment.body
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str)
            }
        )
    known = {constants[n] for names in packages.values() for n in names}
    for package, names in packages.items():
        path = f"{package}/pyproject.toml"
        manifest = tomllib.loads((corpus.root / path).read_text(encoding="utf-8"))
        keys = {
            key["env"]
            for key in manifest.get("tool", {}).get("uv", {}).get("cache-keys", [])
            if isinstance(key, dict) and "env" in key
        }
        expected = {constants[n] for n in names}
        if expected - keys or keys - known:
            yield Finding(
                path,
                1,
                rule,
                f"cache-key environments missing={sorted(expected - keys)} unknown={sorted(keys - known)}",
            )


def environment_cache_is_composed(corpus: Corpus) -> Iterator[Finding]:
    rule = "environment-cache-is-composed"
    builders = {"SealedRuntime", "TaskEnvironmentRegistry"}
    for path, tree in corpus.trees.items():
        if not path.startswith(PERDURA + "/"):
            continue
        for n in ast.walk(tree):
            if (
                isinstance(n, ast.Call)
                and _name(n.func).rsplit(".", 1)[-1] in builders
                and not any(k.arg == "shared_cache" for k in n.keywords)
            ):
                yield _finding(path, n, rule, "environment builder omits shared_cache")
            if isinstance(n, ast.ClassDef) and n.name in builders:
                for f in n.body:
                    if (
                        not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                        or f.name != "__init__"
                    ):
                        continue
                    args = [*f.args.posonlyargs, *f.args.args]
                    defaults = (
                        dict(
                            zip(
                                [a.arg for a in args][-len(f.args.defaults) :],
                                f.args.defaults,
                                strict=True,
                            )
                        )
                        if f.args.defaults
                        else {}
                    )
                    defaults.update(
                        {
                            a.arg: d
                            for a, d in zip(
                                f.args.kwonlyargs, f.args.kw_defaults, strict=True
                            )
                            if d is not None
                        }
                    )
                    if (
                        "shared_cache"
                        not in {a.arg for a in [*args, *f.args.kwonlyargs]}
                        or "shared_cache" in defaults
                    ):
                        yield _finding(
                            path,
                            f,
                            rule,
                            "shared_cache must be a required constructor parameter",
                        )


ANY_BOUNDARY_INVENTORY = {
    "packages/perdura-abi/src/perdura/abi/execution/namespace.py": (
        1,
        "runtime-schema",
    ),
    "packages/perdura-abi/src/perdura/abi/execution/sandbox.py": (
        2,
        "external-protocol",
    ),
    "packages/perdura-abi/src/perdura/abi/notice/message.py": (1, "runtime-schema"),
    "packages/perdura-abi/src/perdura/abi/tool/documentation_snapshot.py": (
        1,
        "runtime-schema",
    ),
    "packages/perdura/src/perdura/api/http/response_docs.py": (5, "external-protocol"),
    "packages/perdura/src/perdura/infra/runtime/registration.py": (
        1,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/plugins/builtin/browser/locator_replay.py": (
        3,
        "third-party",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/bootstrap.py": (
        14,
        "runtime-schema",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/bootstrap_commands.py": (
        7,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/code_run_flow.py": (
        9,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/code_run_protocol.py": (
        1,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/patches.py": (5, "third-party"),
    "packages/perdura/src/perdura/infra/runtime/sandbox/process.py": (
        22,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/process_env.py": (
        2,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/process_ipc.py": (
        11,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/process_state.py": (
        8,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/sandbox_channel.py": (
        1,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/infra/runtime/sandbox/syscall_bus.py": (
        10,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/kernel/execution/profile_config.py": (
        1,
        "runtime-schema",
    ),
    "packages/perdura/src/perdura/plugins/builtin/feishu/adapter.py": (
        6,
        "third-party",
    ),
    "packages/perdura/src/perdura/plugins/builtin/file/arg_types.py": (
        2,
        "runtime-schema",
    ),
    "packages/perdura/src/perdura/plugins/builtin/litellm/service.py": (
        21,
        "third-party",
    ),
    "packages/perdura/src/perdura/plugins/builtin/mcp/driver.py": (
        12,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/plugins/builtin/mcp/handles.py": (
        14,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/plugins/builtin/telegram/adapter.py": (
        22,
        "external-protocol",
    ),
    "packages/perdura/src/perdura/plugins/builtin/web/arg_types.py": (
        1,
        "runtime-schema",
    ),
    "packages/perdura/src/perdura/plugins/builtin/web/driver.py": (2, "third-party"),
    "packages/perdura/src/perdura/plugins/gateway/common/tencent_text.py": (
        2,
        "external-protocol",
    ),
    "packages/perdura-sdk/src/perdura/sdk/_generated/models.py": (
        4,
        "external-protocol",
    ),
}

# Only reviewed adapters read canonical Context rules directly. Effect providers
# use their current permission port rather than interpreting stored rules.
_PERMISSION_READERS = {
    "resolve_context_permissions": frozenset(
        {
            "perdura/kernel/context/permissions.py",
            "perdura/kernel/context/file_permissions.py",
            "perdura/app/context_live_permissions.py",
            "perdura/app/context_plugin_use_cases.py",
            "perdura/app/email_connection_use_cases.py",
            "perdura/app/email_delivery_use_cases.py",
            "perdura/app/im_delivery_use_cases.py",
            "perdura/infra/runtime/execution/operation_executor.py",
            "perdura/infra/runtime/execution/web_transfer_operation.py",
        }
    ),
}


def external_boundaries(corpus: Corpus) -> Iterator[Finding]:
    constructors = {
        "SettingsUseCases",
        "SetupService",
        "PluginUseCases",
        "PluginAgentUseCases",
        "DurableDeliveryExecutor",
        "DurableScheduleExecutor",
    }
    bypass = re.compile(
        r"(?:(?<![\w.])(?:typing\.)?cast\s*\(|#\s*noqa\b|#\s*type:\s*ignore\b)"
    )
    actual_any: dict[str, int] = {}
    for path, tree in corpus.trees.items():
        count = sum(isinstance(n, ast.Name) and n.id == "Any" for n in ast.walk(tree))
        if count:
            actual_any[path] = count
        if count != ANY_BOUNDARY_INVENTORY.get(path, (0, ""))[0]:
            node = next(
                (
                    n
                    for n in ast.walk(tree)
                    if isinstance(n, ast.Name) and n.id == "Any"
                ),
                tree,
            )
            yield _finding(
                path,
                node,
                "reviewed-any-boundaries",
                f"Any count={count} reviewed={ANY_BOUNDARY_INVENTORY.get(path, (0, ''))[0]}",
            )
        for line, text in enumerate(corpus.sources[path].splitlines(), 1):
            if bypass.search(text):
                yield Finding(
                    path,
                    line,
                    "no-type-bypasses",
                    "production source contains a typing or lint bypass",
                )
        for n in ast.walk(tree):
            if (
                path.startswith(f"{PERDURA}/infra/")
                and isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id in constructors
            ):
                yield _finding(
                    path,
                    n,
                    "infra-does-not-compose-use-cases",
                    f"Infra constructs {n.func.id}",
                )
            if isinstance(n, ast.Subscript) and _name(n.value) in {
                "Literal",
                "typing.Literal",
            }:
                members = n.slice.elts if isinstance(n.slice, ast.Tuple) else [n.slice]
                if not all(isinstance(m, ast.Attribute) for m in members):
                    yield _finding(
                        path,
                        n,
                        "enum-literal-annotations",
                        "Literal must name enum members",
                    )
            if (
                isinstance(n, ast.Call)
                and _name(n.func) == "logger.configure"
                and "/perdura/api/http/" not in f"/{path}"
                and "/perdura/cli/" not in f"/{path}"
            ):
                yield _finding(
                    path,
                    n,
                    "entry-boundary-logging",
                    "global logger configuration belongs to an entry boundary",
                )
    if corpus.sources:
        for path in sorted(set(ANY_BOUNDARY_INVENTORY) - set(corpus.sources)):
            # A partial fixture corpus need not reproduce the entire repository.
            if (
                corpus.root / "tools/perdura_development/config/test-gates.toml"
            ).is_file():
                yield Finding(
                    path,
                    1,
                    "reviewed-any-boundaries",
                    "reviewed Any boundary no longer exists",
                )
    http = corpus.root / PERDURA / "api/http"
    if http.is_dir():
        for old in ("routes", "core.py"):
            if (http / old).exists():
                yield Finding(
                    (http / old).relative_to(corpus.root).as_posix(),
                    1,
                    "http-plane-layout",
                    "route module has no single plane",
                )
        for plane in ("public", "dashboard", "ingress", "bridge", "host"):
            if not tuple((http / plane).glob("*.py")):
                yield Finding(
                    (http / plane).relative_to(corpus.root).as_posix(),
                    1,
                    "http-plane-layout",
                    "HTTP plane is missing or empty",
                )


def _public_symbols(tree: ast.Module, *, operation_inventory: bool = False) -> set[str]:
    result: set[str] = set()
    for n in tree.body:
        if (
            isinstance(n, ast.ClassDef)
            and not n.name.startswith("_")
            and not operation_inventory
        ):
            result.add(n.name)
        if (
            isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Call)
            and _name(n.value.func)
            == ("PublicOperation" if operation_inventory else "NewType")
        ):
            result.update(
                t.id
                for t in n.targets
                if isinstance(t, ast.Name) and not t.id.startswith("_")
            )
    return result


def sdk_projection_authority(corpus: Corpus) -> Iterator[Finding]:
    rule = "sdk-projection-authority"
    generated = "packages/perdura-sdk/src/perdura/sdk/_generated"
    models = corpus.trees.get(f"{generated}/models.py")
    client = corpus.trees.get(f"{generated}/client_types.py")
    if models is not None and client is not None:
        overlap = _public_symbols(models) & _public_symbols(client)
        if overlap:
            yield Finding(
                f"{generated}/client_types.py",
                1,
                rule,
                f"client types redefine OpenAPI symbols {sorted(overlap)}",
            )
    schemas = corpus.root / "schemas/openapi"
    expected = {
        "bridge-v1.json",
        "host-v1.json",
        "ingress-v1.json",
        "public-v1.json",
        "ui-v1.json",
    }
    if (
        schemas.is_dir()
        and {p.name for p in schemas.iterdir() if p.is_file()} != expected
    ):
        yield Finding(
            "schemas/openapi",
            1,
            rule,
            "OpenAPI schema authority must contain exactly the five planes",
        )
    template = "packages/perdura-sdk/codegen/transport.py.template"
    path = corpus.root / template
    if not path.is_file():
        return
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and (
                "/api/" in node.value
                or node.value in {"DELETE", "GET", "PATCH", "POST", "PUT"}
            )
        ):
            yield _finding(
                template,
                node,
                rule,
                "transport redefines generated HTTP operation metadata",
            )
    inventory = corpus.trees.get(f"{generated}/operation_inventory.py")
    if inventory is not None:
        symbols = _public_symbols(inventory, operation_inventory=True)
        referenced = {
            n.attr
            for n in ast.walk(tree)
            if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name)
            and n.value.id == "operations"
            and n.attr in symbols
        }
        if referenced != symbols:
            yield Finding(
                template,
                1,
                rule,
                f"transport omits generated operations {sorted(symbols - referenced)}",
            )


def raw_media_boundary(corpus: Corpus) -> Iterator[Finding]:
    for path, text in corpus.sources.items():
        if not path.startswith(f"{PERDURA}/kernel/"):
            continue
        for line, content in enumerate(text.splitlines(), 1):
            if any(
                token in content
                for token in (
                    "data:{media_type};base64",
                    '"source": {"type": "base64"',
                    '__type__": "ContentBlock"',
                )
            ) or (path.startswith(f"{PERDURA}/kernel/media/") and "base64" in content):
                yield Finding(
                    path,
                    line,
                    "raw-media-boundary",
                    "kernel media presentation constructs raw provider payload",
                )


def permission_state_readers(corpus: Corpus) -> Iterator[Finding]:
    rule = "permission-state-readers"
    roots = (
        "packages/perdura/src/",
        "packages/perdura-abi/src/",
        "apps/perdura-cli/src/",
    )
    for path, tree in corpus.trees.items():
        prefix = next((root for root in roots if path.startswith(root)), None)
        if prefix is None:
            continue
        relative = path.removeprefix(prefix)
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.keyword) and node.arg is not None:
                names = [node.arg]
            elif isinstance(node, ast.alias):
                names = [node.name.rsplit(".", 1)[-1]]
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                names = [node.name]
            for name in names:
                if (
                    name in _PERMISSION_READERS
                    and relative not in _PERMISSION_READERS[name]
                ):
                    yield _finding(path, node, rule, f"unlisted reader of {name}")


def _boundary_call(node: ast.Call) -> bool:
    name = _name(node.func)
    return (
        name
        in {"open", "subprocess.run", "subprocess.Popen", "os.system", "socket.socket"}
        or name.endswith((".read_bytes", ".write_bytes"))
        or name.startswith(("httpx.", "requests."))
    )


def tools_do_not_touch_host_boundaries(corpus: Corpus) -> Iterator[Finding]:
    rule = "tools-do-not-touch-host-boundaries"
    for path, tree in corpus.trees.items():
        if not path.startswith(
            (f"{PERDURA}/plugins/builtin/", f"{PERDURA}/plugins/tool/")
        ):
            continue
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef):
                continue
            bases = {_name(b).rsplit(".", 1)[-1] for b in cls.bases}
            contract = next(
                (
                    n.value
                    for n in cls.body
                    if isinstance(n, ast.Assign)
                    and any(
                        isinstance(t, ast.Name) and t.id == "contract"
                        for t in n.targets
                    )
                ),
                None,
            )
            local = (
                "Tool" in bases
                and isinstance(contract, ast.Call)
                and _name(contract.func) == "tool_contract"
                and any(
                    k.arg == "call_kind"
                    and isinstance(k.value, ast.Attribute)
                    and k.value.attr == "LOCAL"
                    for k in contract.keywords
                )
            )
            methods = (
                {
                    n.args[0].value
                    for n in ast.walk(contract)
                    if isinstance(n, ast.Call)
                    and _name(n.func) == "handle_python_contract"
                    and n.args
                    and isinstance(n.args[0], ast.Constant)
                    and isinstance(n.args[0].value, str)
                }
                if contract is not None
                else set()
            )
            owners: list[ast.ClassDef] = [cls] if local else []
            if "BaseHandle" in bases:
                owners.extend(
                    n
                    for n in cls.body
                    if isinstance(n, ast.ClassDef)
                    and n.name in methods
                    and any(
                        _name(b).rsplit(".", 1)[-1] == "HandleTool" for b in n.bases
                    )
                )
            for owner in owners:
                call = next(
                    (
                        n
                        for n in owner.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and n.name == "__call__"
                    ),
                    None,
                )
                if call is not None:
                    for node in ast.walk(call):
                        if isinstance(node, ast.Call) and _boundary_call(node):
                            yield _finding(
                                path,
                                node,
                                rule,
                                f"{cls.name}.{owner.name} touches {_name(node.func)}",
                            )
            if path == f"{PERDURA}/plugins/builtin/im/im.py" and (
                "Namespace" in cls.name or cls.name.endswith("ModuleHandle")
            ):
                for method in cls.body:
                    if isinstance(
                        method, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and not method.name.startswith("_"):
                        for node in ast.walk(method):
                            if isinstance(node, ast.Call) and _name(node.func).endswith(
                                ("ctx.sys_call", "_ctx.sys_call")
                            ):
                                yield _finding(
                                    path,
                                    node,
                                    rule,
                                    "public namespace bypasses the registered tool contract",
                                )


@dataclass
class _DictLiteral:
    keys: set[str]
    added_keys: set[str] = field(default_factory=set)


def _dict_literals(function: ast.AST) -> Iterator[_DictLiteral]:
    """Every string-keyed dict literal the function builds, with added keys."""

    bound: dict[str, _DictLiteral] = {}
    literals: list[_DictLiteral] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Dict) and all(
            isinstance(key, ast.Constant) and isinstance(key.value, str)
            for key in node.keys
        ):
            literals.append(
                _DictLiteral(
                    {
                        str(key.value)
                        for key in node.keys
                        if isinstance(key, ast.Constant)
                    }
                )
            )
            continue
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Dict)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            keys = {
                str(key.value)
                for key in node.value.keys
                if isinstance(key, ast.Constant)
            }
            for literal in literals:
                if literal.keys == keys:
                    bound[node.targets[0].id] = literal
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.targets[0].value, ast.Name)
            and node.targets[0].value.id in bound
            and isinstance(node.targets[0].slice, ast.Constant)
        ):
            bound[node.targets[0].value.id].added_keys.add(
                str(node.targets[0].slice.value)
            )
    yield from literals


# A producer and the keys selecting its result literal, from the former shape check.
_SHAPE_WITNESSES = {
    "MCPToolDict": (
        "plugins/builtin/mcp/driver.py",
        "_project_listed_tool",
        {"signature"},
        set(),
    ),
    "SkillRowDict": (
        "app/plugin_agent_use_cases.py",
        "SkillAgentUseCases.execute_skill",
        {"when_to_use"},
        set(),
    ),
    "SkillActivationResultDict": (
        "app/plugin_agent_use_cases.py",
        "SkillAgentUseCases.execute_skill",
        {"changed", "state"},
        {"when_to_use"},
    ),
    "SkillDeactivationResultDict": (
        "app/plugin_agent_use_cases.py",
        "SkillAgentUseCases.execute_skill",
        {"name", "state"},
        {"locator", "when_to_use"},
    ),
    "WebResponseDict": (
        "plugins/builtin/web/http_request.py",
        "_exchange",
        {"content_path"},
        set(),
    ),
}


def shape_doc_keys_match_returns(corpus: Corpus) -> Iterator[Finding]:
    rule = "shape-doc-keys-match-returns"
    shapes: dict[str, tuple[str, ast.Call]] = {}
    for path, tree in corpus.trees.items():
        if not path.startswith(f"{PERDURA}/plugins/") or not path.endswith("/docs.py"):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name(node.func) == "ShapeDoc":
                name = next(
                    (
                        k.value.value
                        for k in node.keywords
                        if k.arg == "name"
                        and isinstance(k.value, ast.Constant)
                        and isinstance(k.value.value, str)
                    ),
                    None,
                )
                if name is None:
                    yield _finding(
                        path, node, rule, "hand-written shape has no literal name"
                    )
                    continue
                shapes[name] = (path, node)
    if not shapes:
        return
    declaration = corpus.trees.get(f"{ABI}/abi/tool/shape_documentation.py")
    required_default: bool | None = None
    if declaration is not None:
        for model in declaration.body:
            if isinstance(model, ast.ClassDef) and model.name == "ShapeFieldDoc":
                for member in model.body:
                    if (
                        isinstance(member, ast.AnnAssign)
                        and isinstance(member.target, ast.Name)
                        and member.target.id == "required"
                        and isinstance(member.value, ast.Constant)
                        and isinstance(member.value.value, bool)
                    ):
                        required_default = member.value.value
    if required_default is None:
        yield Finding(
            f"{ABI}/abi/tool/shape_documentation.py",
            1,
            rule,
            "ShapeFieldDoc.required has no resolvable Boolean default",
        )
        return
    for name in sorted(set(shapes) | set(_SHAPE_WITNESSES)):
        if name not in shapes:
            yield Finding(f"{PERDURA}/plugins", 1, rule, f"stale shape witness {name}")
            continue
        path, call = shapes[name]
        if name not in _SHAPE_WITNESSES:
            yield _finding(
                path, call, rule, f"hand-written shape {name} has no producer witness"
            )
            continue
        fields = next((k.value for k in call.keywords if k.arg == "fields"), None)
        if not isinstance(fields, (ast.Tuple, ast.List)):
            yield _finding(
                path, call, rule, f"{name} fields are not a literal field list"
            )
            continue
        documented: set[str] = set()
        required: set[str] = set()
        for item in fields.elts:
            if not isinstance(item, ast.Call) or _name(item.func) != "ShapeFieldDoc":
                yield _finding(path, item, rule, f"{name} has an unresolvable field")
                continue
            key = next(
                (
                    k.value.value
                    for k in item.keywords
                    if k.arg == "name"
                    and isinstance(k.value, ast.Constant)
                    and isinstance(k.value.value, str)
                ),
                None,
            )
            if key is None:
                yield _finding(path, item, rule, f"{name} has an unnamed field")
                continue
            documented.add(key)
            requirement = next(
                (
                    keyword.value
                    for keyword in item.keywords
                    if keyword.arg == "required"
                ),
                None,
            )
            if requirement is not None and not (
                isinstance(requirement, ast.Constant)
                and isinstance(requirement.value, bool)
            ):
                yield _finding(
                    path, item, rule, f"{name}.{key} has an unresolvable required flag"
                )
                continue
            is_required = (
                requirement.value
                if isinstance(requirement, ast.Constant)
                else required_default
            )
            if is_required:
                required.add(key)
        producer, function, must_have, must_lack = _SHAPE_WITNESSES[name]
        producer_tree = corpus.trees.get(f"{PERDURA}/{producer}")
        if producer_tree is None:
            yield _finding(path, call, rule, f"{name} producer {producer} is missing")
            continue
        scope = producer_tree.body
        found: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None = None
        for part in function.split("."):
            found = next(
                (
                    n
                    for n in scope
                    if isinstance(
                        n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    )
                    and n.name == part
                ),
                None,
            )
            if found is None:
                break
            scope = found.body
        if found is None:
            yield _finding(
                path,
                call,
                rule,
                f"{name} producer {producer}:{function} does not exist",
            )
            continue
        matching = [
            v
            for v in _dict_literals(found)
            if must_have <= v.keys and not (must_lack & v.keys)
        ]
        if not matching:
            yield _finding(path, call, rule, f"{name} witness matches no producer dict")
            continue
        always = set.intersection(*(v.keys for v in matching))
        anywhere = set().union(*(v.keys | v.added_keys for v in matching))
        if documented != anywhere or not required <= always:
            yield _finding(
                path,
                call,
                rule,
                f"{name} documented={sorted(documented)} returned={sorted(anywhere)} required_not_always_returned={sorted(required - always)}",
            )


# The modules that assemble what an Agent reads. Each states an error through
# its `agent_sentence` alone (decision-constraints: the Agent reads the
# sentence); developer text lives on `.developer`, which the import contract
# keeps out of these modules.
_AGENT_TEXT_MODULES = (
    f"{PERDURA}/kernel/execution/agent_prompt_",
    f"{ABI}/abi/plugin/tool_result.py",
)


def _formats_an_exception(node: ast.AST, caught: set[str]) -> bool:
    """`str(e)`, `repr(e)` or an f-string field of a name an `except` bound."""

    if isinstance(node, ast.Call) and _name(node.func) in {"str", "repr"}:
        value = node.args[0] if node.args else None
    elif isinstance(node, ast.FormattedValue):
        value = node.value
    else:
        return False
    return isinstance(value, ast.Name) and value.id in caught


def agent_text_reads_no_developer_diagnostic(corpus: Corpus) -> Iterator[Finding]:
    rule = "agent-text-reads-no-developer-diagnostic"
    for path, tree in corpus.trees.items():
        if not path.startswith(_AGENT_TEXT_MODULES):
            continue
        caught = {
            handler.name
            for handler in ast.walk(tree)
            if isinstance(handler, ast.ExceptHandler) and handler.name
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "developer":
                yield _finding(path, node, rule, "reads a developer diagnostic")
            elif _formats_an_exception(node, caught):
                yield _finding(path, node, rule, "formats an exception's text")


_OPERATION_DECLARATIONS = frozenset(
    {"kernel_op", "KernelOperationRegistration", "PluginOperationDocument"}
)


def operations_state_their_class(corpus: Corpus) -> Iterator[Finding]:
    """A package outside this repository may omit the class and gets a second."""

    for path, tree in (corpus.trees | corpus.example_plugins).items():
        aliases = {
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name in _OPERATION_DECLARATIONS and alias.asname
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _name(node.func).rpartition(".")[2]
                in _OPERATION_DECLARATIONS | aliases
                and all(keyword.arg != "ceiling" for keyword in node.keywords)
            ):
                yield _finding(
                    path,
                    node,
                    "operations-state-their-class",
                    "a kernel operation states no ceiling",
                )


def check(root: Path) -> tuple[Finding, ...]:
    corpus = Corpus(root)
    return tuple(
        finding
        for rule in (
            cut_mark_authority,
            memory_runtimes_constructed_once,
            no_work_between_fork_and_exec,
            no_product_specific_dispatch,
            seed_fingerprint_matches_cache_keys,
            environment_cache_is_composed,
            external_boundaries,
            sdk_projection_authority,
            raw_media_boundary,
            permission_state_readers,
            tools_do_not_touch_host_boundaries,
            shape_doc_keys_match_returns,
            agent_text_reads_no_developer_diagnostic,
            operations_state_their_class,
        )
        for finding in rule(corpus)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPOSITORY_ROOT)
    args = parser.parse_args(argv)
    findings = check(args.root.resolve())
    for finding in findings:
        print(finding.render(), file=sys.stderr)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
