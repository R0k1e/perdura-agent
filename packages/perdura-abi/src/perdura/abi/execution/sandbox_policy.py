"""One sandbox mode and one approval policy.

A run has a filesystem boundary and a policy for the five ways of leaving
that boundary. Presets are spellings of the pair, not a third control.
Stored values of the removed controls are rewritten here once, at load.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import sys
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import PurePath, PurePosixPath

from perdura.abi.execution.process_boundary import SandboxMode
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MIGRATION_NOTICE = (
    "Stored sandbox and permission settings are now one sandbox mode and one "
    "approval policy. An action outside the sandbox asks when the approval "
    "policy is on-request."
)

# The one list of protected paths of a home. The permission policy, the OS
# profile and the Linux home masks all read it.
PROTECTED_HOME_DIRECTORIES: tuple[str, ...] = (".ssh", ".aws", ".gnupg")
MACOS_KEYCHAIN_DIRECTORY = "Library/Keychains"
LINUX_KEYRING_DIRECTORIES: tuple[str, ...] = (
    ".local/share/keyrings",
    ".local/share/kwalletd",
)


@dataclass(frozen=True)
class ProtectedHomeFile:
    """One credential file of a home and the tool that keeps its login there."""

    path: str
    tool: str | None
    """`None` when several tools read it and none owns it."""
    missed: re.Pattern[str] | None = None
    """What the tool says when it could not open the file, if it names no path."""


# Single files whose folder keeps its ordinary rule. Whether one exists, its
# size and its times are readable; its content is not.
PROTECTED_HOME_FILES: tuple[ProtectedHomeFile, ...] = (
    ProtectedHomeFile(".netrc", tool=None),
    ProtectedHomeFile(
        ".git-credentials",
        tool="git",
        missed=re.compile(r"could not read (?:Username|Password) for "),
    ),
    ProtectedHomeFile(".docker/config.json", tool="docker"),
    ProtectedHomeFile(
        ".codex/auth.json",
        tool="codex",
        missed=re.compile(
            r"Error checking login status: |Not logged in\. Run `codex login`"
        ),
    ),
    ProtectedHomeFile(
        ".claude/.credentials.json",
        tool="claude",
        missed=re.compile(r"Not logged in . Please run /login"),
    ),
)
PROTECTED_LOGIN_TOOLS: tuple[str, ...] = tuple(
    file.tool for file in PROTECTED_HOME_FILES if file.tool is not None
)
_PROTECTED_HOME_RELATIVE: tuple[str, ...] = (
    *PROTECTED_HOME_DIRECTORIES,
    MACOS_KEYCHAIN_DIRECTORY,
    *LINUX_KEYRING_DIRECTORIES,
    *(file.path for file in PROTECTED_HOME_FILES),
)
_SYSTEM_KEYCHAIN = PurePath("/Library/Keychains")
# macOS shows every file of the data volume under this prefix as well.
_MACOS_DATA_VOLUME = "/System/Volumes/Data/"
# The approved sandbox temporary root, with the macOS spelling beside it.
_TEMPORARY_ROOTS: tuple[PurePath, ...] = (
    PurePath("/", "tmp"),
    PurePath("/", "private", "tmp"),
)


class ApprovalPolicy(StrEnum):
    """Whether leaving the sandbox asks the person or is refused."""

    ON_REQUEST = "on-request"
    NEVER = "never"


class RequestFlags(BaseModel):
    """The sandbox and approval one request stated for its work.

    An absent field follows the Instance setting as it is when it is read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sandbox: SandboxMode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    approval: ApprovalPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def stated(self) -> bool:
        return self != NO_REQUEST_FLAGS


NO_REQUEST_FLAGS = RequestFlags()


class EscalationKind(StrEnum):
    """One of the five ways an action leaves the sandbox."""

    WRITE_OUTSIDE = "write-outside"
    READ_PROTECTED = "read-protected"
    SHELL_EXTERNAL = "shell-external"
    PLUGIN_CHANGE = "plugin-change"
    NETWORK = "network"


class SecurityPreset(StrEnum):
    """A spelling of one sandbox mode and one approval policy."""

    AUTO = "auto"
    READ_ONLY = "read-only"
    UNATTENDED = "unattended"
    FULL_ACCESS = "full-access"


_PRESETS: dict[SecurityPreset, tuple[SandboxMode, ApprovalPolicy]] = {
    SecurityPreset.AUTO: (SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST),
    SecurityPreset.READ_ONLY: (SandboxMode.READ_ONLY, ApprovalPolicy.ON_REQUEST),
    SecurityPreset.UNATTENDED: (SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER),
    SecurityPreset.FULL_ACCESS: (SandboxMode.FULL_ACCESS, ApprovalPolicy.NEVER),
}

_KIND_BOUNDARY: dict[EscalationKind, str] = {
    EscalationKind.WRITE_OUTSIDE: "writing outside the writable roots",
    EscalationKind.READ_PROTECTED: "reading a protected path",
    EscalationKind.SHELL_EXTERNAL: "shell.external or sudo",
    EscalationKind.PLUGIN_CHANGE: "installing or enabling a plugin",
    EscalationKind.NETWORK: "network while network is turned off",
}


class GrantExtent(StrEnum):
    """How far one grant reaches from what it names.

    ``exact`` is the item itself. ``containing`` also reaches what lies under
    it: a path's descendants by whole path components, every port of a host,
    or every command whose argv starts with these whole arguments in the same
    directory.
    """

    EXACT = "exact"
    CONTAINING = "containing"


class CommandSelector(BaseModel):
    """The command one leaving runs: its argv in one directory, as whom.

    ``elevated`` is a ``shell.sudo`` command. Nothing but its exact item ever
    covers an elevated command. ``input_digest`` identifies what the command
    reads on standard input, so a grant of one script piped to an interpreter
    is not a grant of another one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    argv: tuple[str, ...] = Field(min_length=1)
    cwd: str = Field(min_length=1)
    elevated: bool = False
    input_digest: str | None = Field(default=None, min_length=1)

    @field_validator("cwd")
    @classmethod
    def _absolute_cwd(cls, value: str) -> str:
        if not PurePath(value).is_absolute():
            raise ValueError("A command selector names an absolute directory")
        return value


class AlwaysAllowEntry(BaseModel):
    """One grant of a leaving: a stored Always allow, or a task or once grant.

    ``target`` is the path, ``host:port``, host, package name or command text
    the grant names. A command grant also carries its typed ``command``; it
    is what a command is matched against.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EscalationKind
    target: str = Field(min_length=1)
    extent: GrantExtent = GrantExtent.EXACT
    command: CommandSelector | None = None

    @field_validator("target")
    @classmethod
    def _strip_target(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("An always-allow target names a path, host, or *")
        return stripped

    @model_validator(mode="after")
    def _keep_root_commands_exact(self) -> AlwaysAllowEntry:
        if self.command is not None and self.kind is not EscalationKind.SHELL_EXTERNAL:
            raise ValueError("Only a shell leaving names a command")
        if (
            self.command is not None
            and self.command.elevated
            and self.extent is not GrantExtent.EXACT
        ):
            raise ValueError("A shell.sudo command is granted only exactly")
        return self


class HostSecurity(BaseModel):
    """The sandbox, approval policy and network switch stated on a lineage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = ()
    instance_private_root: str | None = None
    # Host-observed spellings and resolved roots, not an Agent setting.
    protected_read_roots: tuple[str, ...] = ()
    migration_notice: str | None = None


def preset_for(sandbox: SandboxMode, approval: ApprovalPolicy) -> SecurityPreset | None:
    """The preset this pair spells, or none when a migration left another pair."""

    for preset, pair in _PRESETS.items():
        if pair == (sandbox, approval):
            return preset
    return None


def pair_for(preset: SecurityPreset) -> tuple[SandboxMode, ApprovalPolicy]:
    return _PRESETS[preset]


def kind_boundary(kind: EscalationKind) -> str:
    """The words an approval card uses for one leaving."""

    return _KIND_BOUNDARY[kind]


def boundary_refusal(kind: EscalationKind, *, denied_by: str) -> str:
    """A refusal that names the boundary, why it refused, and what remains possible.

    ``denied_by`` is ``never`` when the policy refuses without asking, and
    ``deny`` when the person denied the ask.
    """

    boundary = kind_boundary(kind)
    if denied_by == "never":
        why = "the approval policy is never, so this leaving is refused without asking"
        possible = "stay inside the sandbox, or choose an approval policy that asks"
    else:
        why = "the person denied this leaving"
        possible = "stay inside the sandbox; a later attempt can ask again"
    return (
        f"The sandbox boundary crossed is {boundary}, because {why}. "
        f"What is still possible: {possible}."
    )


def allow_covers(entry: AlwaysAllowEntry, item: AlwaysAllowEntry) -> bool:
    """Whether a grant permits one exact item of a leaving.

    A path grant matches by whole path components, a host grant by the host
    of ``host:port``, and a command grant by whole leading arguments in the
    same directory. An exact command grant also matches the standard input.
    ``*`` is the all-objects grant a migrated rule stated.
    """

    if entry.kind is not item.kind:
        return False
    if entry.target == "*":
        return True
    kind = item.kind
    if kind is EscalationKind.WRITE_OUTSIDE or kind is EscalationKind.READ_PROTECTED:
        candidate = PurePath(item.target)
        granted = PurePath(entry.target)
        if entry.extent is GrantExtent.CONTAINING:
            return candidate == granted or _is_relative_to(candidate, granted)
        return candidate == granted
    if kind is EscalationKind.NETWORK:
        if entry.extent is GrantExtent.CONTAINING:
            return item.target.rpartition(":")[0] == entry.target
        return entry.target == item.target
    if kind is EscalationKind.SHELL_EXTERNAL:
        wanted, granted_command = item.command, entry.command
        if wanted is None or granted_command is None:
            return (
                wanted is None
                and granted_command is None
                and (entry.target == item.target)
            )
        if (wanted.cwd, wanted.elevated) != (
            granted_command.cwd,
            granted_command.elevated,
        ):
            return False
        if entry.extent is GrantExtent.CONTAINING:
            return wanted.argv[
                : len(granted_command.argv)
            ] == granted_command.argv and granted_command.input_digest in {
                None,
                wanted.input_digest,
            }
        return (wanted.argv, wanted.input_digest) == (
            granted_command.argv,
            granted_command.input_digest,
        )
    return entry.target == item.target


def command_text(argv: tuple[str, ...]) -> str:
    """One shell-quoted line for an argv, as a person reads a command."""

    return shlex.join(argv)


def stdin_digest(text: str) -> str:
    """The identity of the text a command reads on standard input."""

    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def secret_stdin_digest(secret_name: str) -> str:
    """The identity of a secret a command reads on standard input: its name."""

    return f"secret:{secret_name}"


def command_item_target(argv: tuple[str, ...], input_digest: str | None) -> str:
    """The words a command grant names: its command, and its input when it has one."""

    if input_digest is None:
        return command_text(argv)
    kind, _, value = input_digest.partition(":")
    shown = value[:12] if kind == "sha256" else value
    return f"{command_text(argv)} < stdin {kind}:{shown}"


# Programs that run whatever code their arguments or input name. A prefix
# grant of one of them would be a grant of arbitrary code, so a person
# approves them once, or for one exact command and input within a task.
_CODE_RUNNERS: frozenset[str] = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "csh",
        "tcsh",
        "pwsh",
        "powershell",
        "node",
        "nodejs",
        "deno",
        "bun",
        "bunx",
        "npx",
        "uvx",
        "perl",
        "ruby",
        "php",
        "lua",
        "tclsh",
        "osascript",
        "Rscript",
        "claude",
        "codex",
        "env",
        "exec",
        "xargs",
        "nohup",
        "nice",
        "timeout",
        "time",
    }
)
_CODE_RUNNER_FAMILIES: tuple[str, ...] = ("python", "pypy")
# A package or task runner whose subcommand runs an arbitrary program or script.
_CODE_RUNNER_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "npm": frozenset({"run", "run-script", "exec", "x"}),
    "pnpm": frozenset({"run", "exec", "dlx"}),
    "yarn": frozenset({"run", "exec", "dlx"}),
    "uv": frozenset({"run", "tool"}),
    "mise": frozenset({"exec", "x", "run", "r"}),
    "poetry": frozenset({"run"}),
    "pipx": frozenset({"run"}),
    "cargo": frozenset({"run"}),
    "go": frozenset({"run"}),
    "docker": frozenset({"run", "exec"}),
}


def _program_family(program_path: str) -> str:
    """A program's file name, without the version a family spells into it."""

    program = PurePosixPath(program_path).name
    for family in _CODE_RUNNER_FAMILIES:
        version = program.removeprefix(family)
        if version != program and all(
            character.isdigit() or character == "." for character in version
        ):
            return family
    return program


def command_runs_any_code(argv: tuple[str, ...]) -> bool:
    """Whether a command's program runs whatever code its arguments or input name.

    Shells, language interpreters, Agent CLIs, program launchers and the run
    subcommands of package runners qualify, whatever directory names them.
    """

    if not argv:
        return False
    program = _program_family(argv[0])
    if program in _CODE_RUNNERS or program in _CODE_RUNNER_FAMILIES:
        return True
    subcommands = _CODE_RUNNER_SUBCOMMANDS.get(program)
    return subcommands is not None and len(argv) > 1 and argv[1] in subcommands


_SHELLS: frozenset[str] = frozenset(
    {"bash", "sh", "zsh", "dash", "ksh", "fish", "csh", "tcsh"}
)
_INLINE_PROGRAM_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "pypy": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "nodejs": frozenset({"-e", "--eval", "-p", "--print"}),
    "bun": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
    "osascript": frozenset({"-e"}),
    "pwsh": frozenset({"-c", "-Command"}),
    "powershell": frozenset({"-c", "-Command"}),
}


def inline_program(argv: tuple[str, ...]) -> str | None:
    """The program text an interpreter's argument carries, as in ``bash -lc``.

    None when the command names no inline program before its first operand.
    """

    if not argv:
        return None
    family = _program_family(argv[0])
    flags = _INLINE_PROGRAM_FLAGS.get(family)
    for index, argument in enumerate(argv[1:-1], start=1):
        if not argument.startswith("-"):
            return None
        if family in _SHELLS:
            if not argument.startswith("--") and "c" in argument[1:]:
                return argv[index + 1]
        elif flags is not None and argument in flags:
            return argv[index + 1]
    return None


def path_is_protected(
    path: PurePath,
    *,
    home: PurePath,
    instance_private_root: PurePath | None,
) -> bool:
    """Whether a path is unreadable unless the person allows that leaving.

    Protected paths are the home credential directories and files, the system
    keychain, and this instance's ``_instance`` directory.
    """

    return any(
        path_lies_in(path, root)
        for root in protected_path_roots(home, instance_private_root)
    )


def protected_path_roots(
    home: PurePath, instance_private_root: PurePath | None
) -> tuple[PurePath, ...]:
    roots = (_SYSTEM_KEYCHAIN, *(home / name for name in _PROTECTED_HOME_RELATIVE))
    return roots if instance_private_root is None else (*roots, instance_private_root)


def path_lies_in(path: PurePath, root: PurePath) -> bool:
    """Whether a path is a protected root or beneath it, however it is spelled."""

    return _is_relative_to(path, root) or (
        sys.platform == "darwin"
        and _is_relative_to(
            PurePath(one_spelling(str(path))), PurePath(one_spelling(str(root)))
        )
    )


@lru_cache(maxsize=4096)
def one_spelling(path: str) -> str:
    """One name for every spelling this platform gives the same path.

    A macOS volume ignores letter case by default and shows its files under
    the data volume's own prefix too. A case-sensitive volume is protected
    a little further than it needs.
    """

    if sys.platform != "darwin":
        return path
    folded = path.casefold()
    prefix = _MACOS_DATA_VOLUME.casefold()
    return "/" + folded.removeprefix(prefix) if folded.startswith(prefix) else folded


def path_is_temporary(path: PurePath) -> bool:
    return any(path == root or _is_relative_to(path, root) for root in _TEMPORARY_ROOTS)


def _is_relative_to(path: PurePath, root: PurePath) -> bool:
    # Every checked file asks this of every root; `relative_to` builds a path
    # for each parent.
    return path.parts[: len(root.parts)] == root.parts


def _token(value: object) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    if isinstance(raw, bool):
        return None
    text = str(raw).strip()
    return text or None


def map_legacy_controls(
    *,
    sandbox_mode: object = None,
    access_level: object = None,
    permissions: object = None,
) -> tuple[SandboxMode, ApprovalPolicy]:
    """Image of one stored sandbox mode, access level and permissions mode.

    A releasing sandbox mode wins over a narrower access level. When the old
    mode did not release isolation, the access level selects the sandbox mode.
    Both permissions modes become on-request, except ``dangerous_skip``, which
    is the Full access preset.
    """

    mode = _token(sandbox_mode)
    level = _token(access_level)
    if mode == "dangerous_skip":
        sandbox, approval = pair_for(SecurityPreset.FULL_ACCESS)
        if preset_for(sandbox, approval) is not SecurityPreset.FULL_ACCESS:
            raise ValueError(
                "dangerous_skip is the full-access preset; the preset table disagrees"
            )
        return sandbox, approval
    approval = ApprovalPolicy.ON_REQUEST
    if _token(permissions) not in {None, "off", "preview", "false"}:
        raise ValueError(
            "Stored permissions mode must be off or preview; "
            f"permissions={permissions!r}"
        )
    if mode == "unsandboxed":
        return SandboxMode.FULL_ACCESS, approval
    if mode not in {None, "auto", "managed_process"}:
        raise ValueError(
            "Stored sandbox mode is not one of the removed controls; "
            f"sandbox_mode={sandbox_mode!r}"
        )
    if level in {"read_only", "read-only"}:
        return SandboxMode.READ_ONLY, approval
    if level in {"full", "full-access", "full_access"}:
        return SandboxMode.FULL_ACCESS, approval
    if level not in {None, "standard", "workspace-write", "workspace_write"}:
        raise ValueError(
            "Stored access level is not one of the removed controls; "
            f"access_level={access_level!r}"
        )
    return SandboxMode.WORKSPACE_WRITE, approval


def migrate_persisted_security(data: object) -> object:
    """Rewrite removed settings keys before a model rejects them.

    This is the load path for records and config written by the removed
    controls. Callers that already speak the new keys are unchanged.
    """

    if not isinstance(data, dict):
        return data
    payload = dict(data)
    had_mode = "sandbox_mode" in payload
    had_level = "access_level" in payload
    had_permissions = "permissions" in payload
    if not had_mode and not had_level and not had_permissions:
        if "explicit_fields" in payload:
            payload["explicit_fields"] = _remap_explicit(payload.get("explicit_fields"))
        return payload
    sandbox, approval = map_legacy_controls(
        sandbox_mode=payload.get("sandbox_mode"),
        access_level=payload.get("access_level"),
        permissions=payload.get("permissions"),
    )
    payload.pop("sandbox_mode", None)
    payload.pop("access_level", None)
    payload.pop("permissions", None)
    payload.setdefault("sandbox", sandbox.value)
    payload["approval"] = approval.value
    payload.setdefault("network", True)
    if had_mode or had_level:
        if payload.get("security_migration_notice") in {None, ""}:
            payload["security_migration_notice"] = MIGRATION_NOTICE
    if "explicit_fields" in data:
        explicit = _remap_explicit(data.get("explicit_fields"))
        if (had_mode or had_level) and "sandbox" not in explicit:
            explicit = (*explicit, "sandbox")
        if (
            _token(data.get("sandbox_mode")) == "dangerous_skip"
            and "approval" not in explicit
        ):
            explicit = (*explicit, "approval")
        payload["explicit_fields"] = explicit
    return payload


def _remap_explicit(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    mapped: list[str] = []
    for item in value:
        token = _token(item)
        if token is None:
            continue
        renamed = {"sandbox_mode": "sandbox", "access_level": "sandbox"}.get(
            token, token
        )
        if renamed not in mapped:
            mapped.append(renamed)
    return tuple(mapped)
