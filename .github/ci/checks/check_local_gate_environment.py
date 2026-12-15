"""Reject installation effects in local checks and require precise launch contracts.

This is a bounded source audit, not a Python, shell or JavaScript interpreter.
It follows literal argv, simple bindings, helper calls and embedded Python.
Opaque executable inputs need a typed declaration at their owning function.
Declarations never override a known installation. Recording declarations also
need a synthetic runner body or an actually removed installation-wrapper branch.
No represented command or test module is executed by this checker.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import multiprocessing
import os
import shlex
import subprocess
import sys
import textwrap
import tomllib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import final

import anyio
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_PATHS = TypeAdapter(tuple[str, ...])
_CARRIER = "tools/perdura_development/scripts/validation/local_launch_contract.py"
_PREFIXES = frozenset(
    {
        "tools.perdura_development.scripts.validation.local_launch_contract",
        "validation.local_launch_contract",
        "local_launch_contract",
    }
)
_LAUNCHERS = frozenset(
    {
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
        "anyio.run_process",
        "anyio.open_process",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "os.system",
        "os.popen",
        "os.execv",
        "os.execve",
        "os.execvp",
        "os.execvpe",
        "os.execl",
        "os.execlp",
        "os.execle",
        "os.execlpe",
        "os.posix_spawn",
        "os.posix_spawnp",
    }
)
_INSTALLERS = {
    "uv": {"sync", "add", "remove", "venv", "tool", "python"},
    "pip": {"install", "uninstall"},
    "pip3": {"install", "uninstall"},
    "npm": {"ci", "install", "uninstall", "exec"},
    "cargo": {"build", "check", "test", "run", "fetch", "install"},
    "brew": {"install", "reinstall", "upgrade"},
    "apt": {"install", "update", "upgrade"},
    "apt-get": {"install", "update", "upgrade"},
    "rustup": {"toolchain", "update", "install", "default"},
}
_BOOTSTRAP_APIS = frozenset(
    {
        "validation.prepared_hooks.prepare_hooks",
        "prepared_hooks.prepare_hooks",
        "pre_commit.repository.all_hooks",
        "pre_commit.repository.install_hook_envs",
        "pre_commit.repository._hook_install",
        "pre_commit.store.Store",
        "perdura.infra.runtime.execution.task_environment.publish_shared_task_environment",
        "me.packages.install",
        "me.packages.remove",
    }
)
# Fixed data utilities have no dependency-acquisition operation. Wrappers such
# as find/env/flock and interpreters are deliberately not in this set.
_DATA_TOOLS = frozenset(
    {
        "echo",
        "printf",
        "true",
        "false",
        "sleep",
        "cat",
        "pwd",
        "ls",
        "stat",
        "touch",
        "mkdir",
        "rm",
        "cp",
        "mv",
        "chmod",
        "ln",
        "uname",
        "which",
        "id",
        "ps",
        "kill",
        "readlink",
        "mkfifo",
        "mknod",
    }
)


_NODE_PROJECTION = r"""
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
const require = createRequire(import.meta.url), ts = require(process.argv[1]);
export const localLaunchContracts = Object.freeze({
  '$entrypoint': Object.freeze({effect:'data_only',reason:'This reader uses TypeScript syntax trees over source text; it never imports or executes the judged module.'}),
});
const file = process.argv[2], text = process.argv[3] ?? readFileSync(file,'utf8');
const root = ts.createSourceFile(file,text,ts.ScriptTarget.Latest,true,ts.ScriptKind.JS);
const aliases = new Map(), constants = new Map(), functions = new Set(), contracts = [], launches = [], entries = new Set();
const key = n => n && (ts.isIdentifier(n) || ts.isStringLiteral(n)) ? n.text : '';
const frozen = n => n && ts.isCallExpression(n) && n.expression.getText(root)==='Object.freeze' && n.arguments.length===1;
const unwrap = n => frozen(n) ? n.arguments[0] : n;
function literal(n,seen=new Set()) {
  if (!n) return null;
  if (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n)) return n.text;
  if (n.getText(root)==='process.execPath') return 'node';
  if (ts.isCallExpression(n) && ['resolve','join','path.resolve','path.join'].includes(n.expression.getText(root))) {
    const tail=literal(n.arguments[n.arguments.length-1],seen);
    if (typeof tail==='string' && /\.(py|mjs|js|cjs)$/.test(tail)) return tail;
  }
  if (ts.isArrayLiteralExpression(n)) return n.elements.map(x=>literal(x,seen));
  if (ts.isIdentifier(n) && constants.has(n.text) && !seen.has(n.text)) return literal(constants.get(n.text),new Set([...seen,n.text]));
  return null;
}
function owner(n) {
  for (let p=n.parent;p;p=p.parent) {
    if ((ts.isFunctionDeclaration(p)||ts.isMethodDeclaration(p)) && p.name) return key(p.name);
    if ((ts.isArrowFunction(p)||ts.isFunctionExpression(p)) && ts.isVariableDeclaration(p.parent)) return key(p.parent.name);
  }
  return '$entrypoint';
}
function qualified(n) {
  if (ts.isIdentifier(n)) return aliases.get(n.text) ?? '';
  if (ts.isPropertyAccessExpression(n) && ts.isIdentifier(n.expression) && aliases.get(n.expression.text)==='*') return n.name.text;
  if (ts.isPropertyAccessExpression(n) && ts.isCallExpression(n.expression) && n.expression.expression.getText(root)==='require' && ['child_process','node:child_process'].includes(literal(n.expression.arguments[0]))) return n.name.text;
  return '';
}
function collect(n) {
  if (ts.isImportDeclaration(n) && ['child_process','node:child_process'].includes(n.moduleSpecifier.text)) {
    const b=n.importClause?.namedBindings;
    if (b && ts.isNamespaceImport(b)) aliases.set(b.name.text,'*');
    if (b && ts.isNamedImports(b)) for (const x of b.elements) aliases.set(x.name.text,(x.propertyName??x.name).text);
    if (n.importClause?.name) aliases.set(n.importClause.name.text,'*');
  }
  if (ts.isVariableDeclaration(n) && ts.isObjectBindingPattern(n.name) && n.initializer && ts.isCallExpression(n.initializer) && n.initializer.expression.getText(root)==='require' && ['child_process','node:child_process'].includes(literal(n.initializer.arguments[0]))) {
    for (const binding of n.name.elements) aliases.set(key(binding.name),key(binding.propertyName??binding.name));
  }
  if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
    constants.set(n.name.text,n.initializer);
    if (ts.isCallExpression(n.initializer) && n.initializer.arguments.length && qualified(n.initializer.arguments[0])) aliases.set(n.name.text,qualified(n.initializer.arguments[0]));
    if (ts.isArrowFunction(n.initializer)||ts.isFunctionExpression(n.initializer)) functions.add(n.name.text);
    if (ts.isCallExpression(n.initializer) && n.initializer.expression.getText(root)==='require' && ['child_process','node:child_process'].includes(literal(n.initializer.arguments[0]))) aliases.set(n.name.text,'*');
    if (n.name.text==='localLaunchContracts') {
      if (!n.parent.parent.modifiers?.some(m=>m.kind===ts.SyntaxKind.ExportKeyword)) throw Error('launch contracts must be exported');
      const object=unwrap(n.initializer);
      if (!frozen(n.initializer) || !object || !ts.isObjectLiteralExpression(object)) throw Error('launch contracts must be a frozen literal object');
      for (const p of object.properties) {
        const value=unwrap(p.initializer);
        if (!ts.isPropertyAssignment(p)||!frozen(p.initializer)||!value||!ts.isObjectLiteralExpression(value)) throw Error('invalid launch contract');
        const fields=Object.fromEntries(value.properties.map(f=>[key(f.name),literal(f.initializer)]));
        contracts.push({owner:key(p.name),effect:fields.effect,reason:fields.reason});
      }
    }
  }
  if (ts.isFunctionDeclaration(n) && n.name) functions.add(n.name.text);
  ts.forEachChild(n,collect);
}
collect(root);
function visit(n) {
  if (ts.isCallExpression(n)) {
    const scope=owner(n), method=qualified(n.expression);
    if (scope==='$entrypoint' && ts.isIdentifier(n.expression) && functions.has(n.expression.text)) entries.add(n.expression.text);
    if (['spawn','spawnSync','exec','execSync','execFile','execFileSync'].includes(method)) {
      const command=literal(n.arguments[0]), argv=literal(n.arguments[1]);
      launches.push({owner:scope,line:root.getLineAndCharacterOfPosition(n.getStart(root)).line+1,command:typeof command==='string'?command:null,arguments:Array.isArray(argv)?argv:[],shell:method==='exec'||method==='execSync'});
    }
  }
  ts.forEachChild(n,visit);
}
visit(root);
for (const declaration of contracts) if (declaration.owner!=='$entrypoint' && !functions.has(declaration.owner)) throw Error('launch contract names no owning function: '+declaration.owner);
if (contracts.some(c=>c.owner==='$entrypoint') && functions.has('main') && entries.has('main')) throw Error('named main requires its own launch contract');
process.stdout.write(JSON.stringify({contracts,launches,entrypoints:[...entries.size?entries:new Set(['$entrypoint'])]}));
"""


class NodeContract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner: str
    effect: str
    reason: str


class NodeLaunch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner: str
    line: int
    command: str | None
    arguments: tuple[str | None, ...]
    shell: bool


class NodeProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    contracts: tuple[NodeContract, ...]
    launches: tuple[NodeLaunch, ...]
    entrypoints: tuple[str, ...]


@final
@dataclass(frozen=True)
class Classified:
    effect: str


@final
@dataclass(frozen=True)
class Source:
    text: str
    opaque: bool = False
    fragments: tuple[str, ...] = ()
    declared: str | None = None


@final
@dataclass(frozen=True)
class Program:
    code: Value


@final
@dataclass(frozen=True)
class Instance:
    name: str
    fields: tuple[tuple[str, Value], ...] = ()


@final
@dataclass(frozen=True)
class Launcher:
    name: str
    arguments: tuple[Value, ...] = ()
    keywords: tuple[tuple[str, Value], ...] = ()


@final
@dataclass(frozen=True)
class FunctionValue:
    module: str
    function: ast.FunctionDef | ast.AsyncFunctionDef
    captured: tuple[tuple[str, Value], ...]
    arguments: tuple[Value, ...] = ()
    keywords: tuple[tuple[str, Value], ...] = ()


@final
@dataclass(frozen=True)
class Choice:
    alternatives: tuple[Value, ...]


type Value = (
    str
    | int
    | Source
    | bool
    | tuple[Value, ...]
    | Program
    | Instance
    | Choice
    | Launcher
    | FunctionValue
    | Classified
    | None
)


@dataclass(frozen=True)
class Flow:
    returned: bool = False
    value: Value = None


@dataclass(frozen=True)
class Finding:
    test: str
    location: str
    reason: str


@dataclass
class Frame:
    effect: str | None
    recording: bool = False


@dataclass
class Module:
    path: str
    tree: ast.Module
    imports: dict[str, str] = field(default_factory=dict)
    bindings: dict[str, ast.expr] = field(default_factory=dict)
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(
        default_factory=dict
    )
    classes: dict[str, ast.ClassDef] = field(default_factory=dict)
    embedded_contract: str | None = None
    cli_args: tuple[Value, ...] | None = None


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _top_level(statements: list[ast.stmt]) -> list[ast.stmt]:
    result: list[ast.stmt] = []
    for statement in statements:
        if isinstance(statement, ast.If):
            result.extend(_top_level(statement.body + statement.orelse))
        else:
            result.append(statement)
    return result


def _exit_substitutions(source: str) -> tuple[str, ...]:
    """Read executable exit-status expansions without evaluating shell source."""
    results: list[str] = []
    quote = ""
    index = 0
    while index < len(source):
        character = source[index]
        if character == "\\" and quote != "'":
            index += 2
            continue
        if character in {"'", '"'}:
            if character == quote:
                quote = ""
            elif not quote:
                quote = character
        if quote != "'" and (source.startswith("$(", index) or character == "`"):
            parenthesized = character == "$"
            start = index + (2 if parenthesized else 1)
            end, depth, inner_quote = start, 1, ""
            while end < len(source):
                current = source[end]
                if current == "\\" and inner_quote != "'":
                    end += 2
                    continue
                if current in {"'", '"'}:
                    if current == inner_quote:
                        inner_quote = ""
                    elif not inner_quote:
                        inner_quote = current
                elif not inner_quote:
                    if parenthesized and current == "(":
                        depth += 1
                    elif current == (")" if parenthesized else "`"):
                        depth -= 1
                        if not depth:
                            break
                end += 1
            if depth:
                raise ValueError("Unterminated exit-status command substitution")
            body = source[start:end]
            results.append(body)
            results.extend(_exit_substitutions(body))
            index = end + 1
            continue
        index += 1
    return tuple(results)


class Audit:
    def __init__(self, root: Path, tests: tuple[str, ...] | None = None) -> None:
        self.root = root
        specification = importlib.util.spec_from_file_location(
            "repository_modules",
            ROOT / "tools/perdura_development/scripts/validation/repository_modules.py",
        )
        if specification is None or specification.loader is None:
            raise ValueError("Repository leaf loader is unavailable")
        loader = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(loader)
        # Type-boundary rationale: repository_module returns ModuleType; each
        # external inventory field is validated before it enters this audit.
        inventory = loader.repository_module(
            "tools/perdura_development/scripts/validation/repository_inventory.py"
        )
        paths = _PATHS.validate_python(inventory.repository_inventory(root))
        carrier = loader.repository_module(_CARRIER)
        self.effects = frozenset(carrier.LaunchEffect.__members__)
        self.effect_values = {
            member.value: member.name for member in carrier.LaunchEffect
        }
        self.node_cache: dict[tuple[str, str | None], NodeProjection] = {}
        config = tomllib.loads(
            (root / "tools/perdura_development/config/test-gates.toml").read_text()
        )
        self.roots = _PATHS.validate_python(config["test_roots"])
        self.dedicated_markers = frozenset(
            _PATHS.validate_python(config["dedicated_markers"])
        )
        self.dedicated_paths = frozenset(
            _PATHS.validate_python(config["dedicated_paths"])
        )
        self.paths: dict[str, str] = {}
        for path in paths:
            if path.endswith(".py"):
                for prefix in (
                    "",
                    *tuple(f"{base}/" for base in self.roots),
                    "packages/perdura/src/",
                    "apps/perdura-cli/src/",
                    "tools/perdura_development/scripts/",
                ):
                    if path.startswith(prefix):
                        self.paths[
                            path[len(prefix) :]
                            .removesuffix(".py")
                            .replace("/", ".")
                            .removesuffix(".__init__")
                        ] = path
        self.tests = tuple(
            path
            for path in paths
            if Path(path).name.startswith("test_")
            and path.endswith(".py")
            and any(path.startswith(f"{base}/") for base in self.roots)
            and (tests is None or path in tests)
        )
        self.modules: dict[str, Module] = {}
        self.findings: set[Finding] = set()
        self.frames: list[Frame] = []
        self.active: set[tuple[str, int]] = set()
        self.current = ""
        self.dedicated = False
        self.file_observed: set[str] = set()
        self.file_opaque: set[str] = set()
        self._observing = False

    def begin_observation(self) -> None:
        """Start one file's dependency record without dropping parsed modules."""

        self.file_observed = set()
        self.file_opaque = set()
        self.findings = set()
        self.frames = []
        self.active = set()
        self.current = ""
        self.dedicated = False
        self._observing = True

    def _note(self, path: Path) -> None:
        """Record a file this observation actually read.

        A symlink, a path outside the checkout, or a missing file cannot be
        hashed as the bytes the audit saw, so the observation is not stored.
        """

        if not self._observing:
            return
        absolute = path if path.is_absolute() else self.root / path
        try:
            relative = absolute.relative_to(self.root).as_posix()
        except ValueError:
            self.file_opaque.add(str(absolute))
            return
        if absolute.is_symlink() or any(
            parent.is_symlink() for parent in absolute.parents if parent != self.root
        ):
            self.file_opaque.add(relative)
            return
        if not absolute.is_file():
            self.file_opaque.add(relative)
            return
        self.file_observed.add(relative)

    def module(self, path: str) -> Module:
        self._note(self.root / path)
        if path in self.modules:
            return self.modules[path]
        module = Module(path, ast.parse((self.root / path).read_text(), filename=path))
        self.modules[path] = module
        for node in _top_level(module.tree.body):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module.imports[alias.asname or alias.name.split(".")[0]] = (
                        alias.name
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = (
                        f"{node.module}.{alias.name}"
                    )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                module.functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                module.classes[node.name] = node
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        module.bindings[target.id] = node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value
            ):
                module.bindings[node.target.id] = node.value
        return module

    def qualified(self, module: Module, node: ast.expr) -> str:
        first, dot, tail = _name(node).partition(".")
        return module.imports.get(first, first) + (dot + tail if dot else "")

    def contract(
        self, module: Module, function: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> str | None:
        declarations = list(function.decorator_list)
        annotation = function.returns
        if (
            isinstance(annotation, ast.Subscript)
            and self.qualified(module, annotation.value)
            in {"typing.Annotated", "typing_extensions.Annotated"}
            and isinstance(annotation.slice, ast.Tuple)
        ):
            declarations.extend(annotation.slice.elts[1:])
        for decorator in declarations:
            if not isinstance(decorator, ast.Call) or len(decorator.args) != 1:
                continue
            prefix, _, name = self.qualified(module, decorator.func).rpartition(".")
            if prefix not in _PREFIXES or name != "local_launch_effect":
                continue
            enum, _, effect = self.qualified(module, decorator.args[0]).rpartition(".")
            reason = next(
                (
                    keyword.value
                    for keyword in decorator.keywords
                    if keyword.arg == "reason"
                ),
                None,
            )
            if (
                enum != prefix + ".LaunchEffect"
                or effect not in self.effects
                or not isinstance(reason, ast.Constant)
                or not isinstance(reason.value, str)
                or not reason.value.strip()
            ):
                raise ValueError(
                    f"{module.path}:{decorator.lineno}: invalid typed launch contract"
                )
            return effect
        return None

    def finding(
        self,
        module: Module,
        node: ast.expr | ast.stmt,
        reason: str,
        *,
        installation: bool = False,
        required: bool = False,
    ) -> None:
        frame = self.frames[-1] if self.frames else Frame(None)
        classified = frame.effect in {"DATA_ONLY", "PREPARED_RUNTIME"} or (
            frame.effect == "RECORDING" and frame.recording
        )
        if not self.dedicated and (installation or required or not classified):
            self.findings.add(
                Finding(self.current, f"{module.path}:{node.lineno}", reason)
            )

    def target(
        self, module: Module, name: str
    ) -> tuple[Module, ast.FunctionDef | ast.AsyncFunctionDef | None]:
        if name in module.functions:
            return module, module.functions[name]
        parent, _, symbol = name.rpartition(".")
        path = self.paths.get(parent)
        if path and (
            any(path.startswith(f"{base}/") for base in self.roots)
            or path.startswith("tools/perdura_development/scripts/")
        ):
            owner = self.module(path)
            return owner, owner.functions.get(symbol)
        return module, None

    def bind(
        self,
        caller: Module,
        owner: Module,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        call: ast.Call,
        env: dict[str, Value],
    ) -> dict[str, Value]:
        result: dict[str, Value] = {}
        parameters = [*function.args.posonlyargs, *function.args.args]
        for parameter, default in zip(
            parameters[-len(function.args.defaults) :]
            if function.args.defaults
            else [],
            function.args.defaults,
            strict=True,
        ):
            result[parameter.arg] = self.value(owner, default, {})
        for parameter, default in zip(
            function.args.kwonlyargs, function.args.kw_defaults, strict=True
        ):
            if default:
                result[parameter.arg] = self.value(owner, default, {})
        actuals = self.value(caller, ast.Tuple(elts=list(call.args)), env)
        if isinstance(actuals, tuple):
            result.update(
                (parameter.arg, value)
                for parameter, value in zip(parameters, actuals, strict=False)
            )
            if function.args.vararg:
                result[function.args.vararg.arg] = actuals[len(parameters) :]
        elif isinstance(actuals, Choice):
            for index, parameter in enumerate(parameters):
                result[parameter.arg] = Choice(
                    tuple(
                        values[index]
                        if isinstance(values, tuple) and len(values) > index
                        else None
                        for values in actuals.alternatives
                    )
                )
            if function.args.vararg:
                result[function.args.vararg.arg] = Choice(
                    tuple(
                        values[len(parameters) :] if isinstance(values, tuple) else None
                        for values in actuals.alternatives
                    )
                )
        result.update(
            (keyword.arg, self.value(caller, keyword.value, env))
            for keyword in call.keywords
            if keyword.arg
        )
        return result

    def value(
        self,
        module: Module,
        node: ast.expr,
        env: dict[str, Value],
        seen: frozenset[str] = frozenset(),
    ) -> Value:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, (str, bool, int)) else None
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in module.bindings and node.id not in seen:
                return self.value(
                    module, module.bindings[node.id], env, seen | {node.id}
                )
            qualified = module.imports.get(node.id, "")
            parent, _, name = qualified.rpartition(".")
            if parent in self.paths and qualified not in seen:
                owner = self.module(self.paths[parent])
                if name in owner.bindings:
                    return self.value(
                        owner, owner.bindings[name], {}, seen | {qualified}
                    )
        if isinstance(node, ast.Name) and node.id in module.functions:
            return FunctionValue(
                module.path, module.functions[node.id], tuple(env.items())
            )
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            opaque = False
            for part in node.values:
                expression = (
                    part.value if isinstance(part, ast.FormattedValue) else part
                )
                value = self.value(module, expression, env, seen)
                if isinstance(value, Source):
                    opaque = opaque or value.opaque
                    parts.append(value.text)
                elif isinstance(value, (str, int)):
                    parts.append(
                        repr(value)
                        if isinstance(part, ast.FormattedValue)
                        and part.conversion == ord("r")
                        else str(value)
                    )
                else:
                    opaque = True
                    parts.append(
                        "'opaque'"
                        if isinstance(part, ast.FormattedValue)
                        and part.conversion == ord("r")
                        else "__opaque__"
                    )
            frame = self.frames[-1] if self.frames else Frame(None)
            classified = frame.effect in {"DATA_ONLY", "PREPARED_RUNTIME"} or (
                frame.effect == "RECORDING" and frame.recording
            )
            return Source("".join(parts), opaque and not classified)
        if isinstance(node, ast.Attribute):
            qualified = self.qualified(module, node)
            if qualified in _LAUNCHERS or qualified in _BOOTSTRAP_APIS:
                return Launcher(qualified)
            owner, function = self.target(module, qualified)
            if function:
                return FunctionValue(
                    owner.path, function, tuple(env.items()) if owner is module else ()
                )
            if self.qualified(module, node) == "sys.executable":
                return "python"
            receiver = self.value(module, node.value, env, seen)
            if isinstance(receiver, Program) and node.attr == "code":
                return receiver.code
            if isinstance(receiver, Instance):
                return dict(receiver.fields).get(node.attr)
        if isinstance(node, (ast.Tuple, ast.List)):
            variants: list[tuple[Value, ...]] = [()]
            for expression in node.elts:
                item = self.value(
                    module,
                    expression.value
                    if isinstance(expression, ast.Starred)
                    else expression,
                    env,
                    seen,
                )
                alternatives = (
                    item.alternatives if isinstance(item, Choice) else (item,)
                )
                variants = [
                    (
                        *prefix,
                        *(
                            alternative
                            if isinstance(expression, ast.Starred)
                            and isinstance(alternative, tuple)
                            else (alternative,)
                        ),
                    )
                    for prefix in variants
                    for alternative in alternatives
                ]
            return variants[0] if len(variants) == 1 else Choice(tuple(variants))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = (
                self.value(module, node.left, env, seen),
                self.value(module, node.right, env, seen),
            )
            if isinstance(left, (str, Source)) and isinstance(right, (str, Source)):
                a = left if isinstance(left, Source) else Source(left)
                b = right if isinstance(right, Source) else Source(right)
                return Source(
                    a.text + b.text,
                    a.opaque or b.opaque,
                    (a.fragments or (a.text,)) + (b.fragments or (b.text,)),
                )
            if isinstance(left, tuple) and isinstance(right, tuple):
                return left + right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            operand = self.value(module, node.operand, env, seen)
            return not operand if isinstance(operand, bool) else None
        if isinstance(node, ast.IfExp):
            condition = self.value(module, node.test, env, seen)
            if condition is True or condition is False:
                return self.value(
                    module, node.body if condition else node.orelse, env, seen
                )
            return Choice(
                (
                    self.value(module, node.body, env, seen),
                    self.value(module, node.orelse, env, seen),
                )
            )
        if isinstance(node, ast.Call):
            name = self.qualified(module, node.func)
            if name == "functools.partial" and node.args:
                callback = self.value(module, node.args[0], env, seen)
                arguments = tuple(
                    self.value(module, argument, env, seen)
                    for argument in node.args[1:]
                )
                if isinstance(callback, Launcher):
                    return Launcher(
                        callback.name,
                        (*callback.arguments, *arguments),
                        (
                            *callback.keywords,
                            *(
                                (
                                    keyword.arg,
                                    self.value(module, keyword.value, env, seen),
                                )
                                for keyword in node.keywords
                                if keyword.arg
                            ),
                        ),
                    )
                if isinstance(callback, FunctionValue):
                    return FunctionValue(
                        callback.module,
                        callback.function,
                        callback.captured,
                        (*callback.arguments, *arguments),
                        (
                            *callback.keywords,
                            *(
                                (
                                    keyword.arg,
                                    self.value(module, keyword.value, env, seen),
                                )
                                for keyword in node.keywords
                                if keyword.arg
                            ),
                        ),
                    )
            if name == "typer.Typer":
                return Instance(name)
            if name.endswith("execute_python_turn") and len(node.args) >= 2:
                return Program(self.value(module, node.args[1], env, seen))
            if name in {"repr", "textwrap.dedent"} and node.args:
                value = self.value(module, node.args[0], env, seen)
                if name == "repr":
                    return (
                        repr(value)
                        if isinstance(value, (str, int, bool))
                        else Source("'opaque'", True)
                    )
                if isinstance(value, str):
                    return textwrap.dedent(value)
                if isinstance(value, Source):
                    return Source(textwrap.dedent(value.text), value.opaque)
            if name in {"str", "Path", "pathlib.Path", "compile"} and node.args:
                return self.value(module, node.args[0], env, seen)
            symbol = name.rsplit(".", 1)[-1]
            if symbol in module.classes or symbol in {
                "SealedRuntime",
                "TaskEnvironmentManager",
                "ProcessRegistry",
                "TaskEnvironmentCommandRunner",
            }:
                return Instance(
                    name,
                    tuple(
                        (keyword.arg, self.value(module, keyword.value, env, seen))
                        for keyword in node.keywords
                        if keyword.arg
                    ),
                )
            owner, function = self.target(module, name)
            if function and name not in seen:
                bound = self.bind(module, owner, function, node, env)
                returned = self.function(owner, function, bound)
                effect = self.contract(owner, function)
                if isinstance(returned, Source) and effect:
                    return Source(
                        returned.text, fragments=returned.fragments, declared=effect
                    )
                if isinstance(returned, Program) and effect:
                    code = returned.code
                    if isinstance(code, str):
                        return Program(Source(code, declared=effect))
                    if isinstance(code, Source):
                        return Program(
                            Source(code.text, fragments=code.fragments, declared=effect)
                        )
                    return Program(Classified(effect))
                return (
                    returned
                    if returned is not None
                    else Classified(effect)
                    if effect
                    else None
                )
        return None

    def python(self, module: Module, node: ast.expr | ast.stmt, code: Value) -> None:
        if isinstance(code, Choice):
            for option in code.alternatives:
                self.python(module, node, option)
        elif isinstance(code, Classified):
            return
        elif isinstance(code, (str, Source)):
            if isinstance(code, Source) and code.opaque:
                self.finding(
                    module,
                    node,
                    "opaque executable interpolation needs an owning launch contract",
                )
            text = code.text if isinstance(code, Source) else code
            try:
                tree = ast.parse(text)
            except SyntaxError:
                # Preserve known executable fragments even when an opaque
                # composition makes the combined body unparsable.
                if isinstance(code, Source):
                    for fragment in code.fragments:
                        self.python(module, node, fragment)
                return
            inherited = code.declared if isinstance(code, Source) else None
            inherited = inherited or (self.frames[-1].effect if self.frames else None)
            embedded = Module(
                module.path,
                tree,
                imports=dict(module.imports),
                embedded_contract=inherited,
            )
            self.frames.append(Frame(inherited))
            try:
                self.statements(embedded, tree.body, {})
            finally:
                self.frames.pop()
        else:
            self.finding(
                module, node, "opaque executable Python needs an owning launch contract"
            )

    def command(
        self,
        module: Module,
        node: ast.expr | ast.stmt,
        command: Value,
        *,
        shell_language: bool = False,
    ) -> None:
        if isinstance(command, Source):
            if command.opaque:
                self.finding(
                    module, node, "opaque command interpolation needs a launch contract"
                )
            command = command.text
        if isinstance(command, Choice):
            for option in command.alternatives:
                self.command(module, node, option, shell_language=shell_language)
            return
        if isinstance(command, Classified):
            return
        if isinstance(command, str):
            try:
                lexer = shlex.shlex(
                    command,
                    posix=True,
                    punctuation_chars=";&|" if shell_language else False,
                )
                lexer.whitespace_split = True
                words: tuple[Value, ...] = tuple(lexer)
            except ValueError:
                self.finding(
                    module, node, "opaque shell quoting needs a launch contract"
                )
                return
        elif isinstance(command, tuple):
            words = command
        else:
            self.finding(
                module, node, "opaque process argv needs an owning launch contract"
            )
            return
        exit_head = words[:1] == ("exit",) or any(
            previous
            in {";", "&&", "||", "|", "&", "exec", "command", "then", "if", "do", "!"}
            and current == "exit"
            for previous, current in pairwise(words)
        )
        if shell_language and isinstance(command, str) and exit_head:
            try:
                substitutions = _exit_substitutions(command)
            except ValueError:
                self.finding(
                    module, node, "opaque exit-status expansion needs a launch contract"
                )
                return
            for substitution in substitutions:
                self.command(module, node, substitution, shell_language=True)
        if shell_language and any(
            word in {";", "&&", "||", "|", "&"} for word in words
        ):
            segment: list[Value] = []
            for word in (*words, ";"):
                if word in {";", "&&", "||", "|", "&"}:
                    if segment:
                        self.command(module, node, tuple(segment), shell_language=True)
                    segment = []
                else:
                    segment.append(word)
            return
        words = tuple(word.text if isinstance(word, Source) else word for word in words)
        for index, word in enumerate(words):
            if isinstance(word, Choice):
                for alternative in word.alternatives:
                    self.command(
                        module,
                        node,
                        (*words[:index], alternative, *words[index + 1 :]),
                        shell_language=shell_language,
                    )
                return
        if not words or not isinstance(words[0], str):
            self.finding(
                module, node, "opaque process executable needs a launch contract"
            )
            return
        executable, args = Path(words[0]).name, words[1:]
        manager_args = args
        if executable in _INSTALLERS:
            valued_options = {
                "--project",
                "--directory",
                "--python",
                "--cache-dir",
                "--config-file",
                "--prefix",
                "-C",
            }
            while args and isinstance(args[0], str) and args[0].startswith("-"):
                if args[0] in {"--version", "--help"}:
                    return
                skip = 2 if args[0] in valued_options and len(args) > 1 else 1
                args = args[skip:]
        if executable in {"exec", "command", "then", "if", "do", "!"}:
            self.command(
                module,
                node,
                args,
                shell_language=shell_language
                and not (executable == "exec" and args[:1] == ("exit",)),
            )
        elif (
            shell_language
            and words[0] == "exit"
            and (
                not args
                or (
                    len(args) == 1
                    and isinstance(args[0], str)
                    and (
                        args[0][1:] if args[0].startswith(("+", "-")) else args[0]
                    ).isascii()
                    and (
                        args[0][1:] if args[0].startswith(("+", "-")) else args[0]
                    ).isdecimal()
                )
            )
        ):
            # A literal numeric status is shell control flow, not an executable.
            return
        elif executable in {"bash", "sh", "zsh"}:
            self.command(
                module, node, args[args.index("-c") + 1], shell_language=True
            ) if "-c" in args else self.finding(
                module, node, "shell program needs an owning launch contract"
            )
        elif executable.startswith("python"):
            if "-c" in args and (
                "-m" not in args or args.index("-c") < args.index("-m")
            ):
                self.python(module, node, args[args.index("-c") + 1])
            elif "-m" in args:
                index = args.index("-m")
                name = args[index + 1] if len(args) > index + 1 else None
                if name in {"pip", "ensurepip", "venv", "build", "pre_commit"}:
                    self.finding(
                        module,
                        node,
                        f"environment bootstrap module: {name}",
                        installation=True,
                    )
                elif name == "perdura":
                    self.command(module, node, ("perdura", *args[index + 2 :]))
                else:
                    self.finding(
                        module,
                        node,
                        "Python module launch needs an owning launch contract",
                    )
            elif (
                args
                and isinstance(args[0], str)
                and args[0].endswith(".py")
                and (self.root / args[0]).is_file()
            ):
                owner = self.module(args[0])
                owner.cli_args = args[1:]
                self.statements(owner, owner.tree.body, {})
                if Path(args[0]).name == "validation_cache.py":
                    self.command(module, node, args[1:])
                elif Path(args[0]).name == "ratchet.py" and "--" in args:
                    self.command(module, node, args[args.index("--") + 1 :])
            else:
                self.finding(
                    module, node, "Python script launch needs an owning launch contract"
                )
        elif executable == "uv" and args[:1] == ("run",):
            if "--no-sync" not in args:
                self.finding(
                    module,
                    node,
                    "uv run may install without --no-sync",
                    installation=True,
                )
            else:
                self.command(
                    module,
                    node,
                    tuple(argument for argument in args[1:] if argument != "--no-sync"),
                )
        elif executable == "uv" and args[:1] == ("pip",):
            self.command(module, node, ("pip", *args[1:]))
        elif (
            executable == "npm"
            and args[:1] == ("ci",)
            and {"--dry-run", "--offline", "--ignore-scripts"}.issubset(args)
        ):
            return
        elif executable == "npm" and "run" in args:
            index = args.index("run")
            script = args[index + 1] if len(args) > index + 1 else None
            prefix_index = next(
                (
                    index
                    for index, value in enumerate(manager_args)
                    if value in {"--prefix", "-C"}
                ),
                None,
            )
            prefix = (
                manager_args[prefix_index + 1]
                if prefix_index is not None and len(manager_args) > prefix_index + 1
                else "."
            )
            if not isinstance(prefix, str) or not isinstance(script, str):
                self.finding(
                    module, node, "opaque npm script identity needs a launch contract"
                )
            else:
                package_path = self.root / prefix / "package.json"
                self._note(package_path)
                package: object = json.loads(package_path.read_text())
                scripts = package.get("scripts") if isinstance(package, dict) else None
                if not isinstance(scripts, dict) or not isinstance(
                    scripts.get(script), str
                ):
                    self.finding(
                        module, node, "npm script is absent from its package authority"
                    )
                else:
                    for name in ("pre" + script, script, "post" + script):
                        script_command = scripts.get(name)
                        if isinstance(script_command, str):
                            tokens = shlex.split(script_command)
                            if (
                                tokens[:1] == ["node"]
                                and len(tokens) > 1
                                and tokens[1].endswith((".js", ".mjs", ".cjs"))
                            ):
                                tokens[1] = str(
                                    (package_path.parent / tokens[1]).resolve()
                                )
                                self.command(module, node, tuple(tokens))
                            else:
                                self.command(
                                    module, node, script_command, shell_language=True
                                )
        elif executable in _INSTALLERS:
            subcommand = next(
                (
                    argument
                    for argument in args
                    if isinstance(argument, str) and not argument.startswith("-")
                ),
                None,
            )
            if subcommand in _INSTALLERS[executable]:
                self.finding(
                    module,
                    node,
                    f"environment installation: {executable} {subcommand}",
                    installation=True,
                )
            elif subcommand not in {
                "list",
                "show",
                "freeze",
                "metadata",
                "version",
                "help",
            }:
                self.finding(
                    module,
                    node,
                    "package-manager operation needs an owning launch contract",
                )
        elif executable == "mise":
            remaining = args
            while (
                remaining
                and isinstance(remaining[0], str)
                and remaining[0].startswith("-")
                and remaining[0] != "--"
            ):
                count = 2 if remaining[0] in {"-E", "--env", "-C", "--cd"} else 1
                remaining = remaining[count:]
            if remaining[:1] == ("--",):
                remaining = remaining[1:]
            if remaining[:1] == ("install",):
                self.finding(
                    module,
                    node,
                    "interpreter or tool installation: mise install",
                    installation=True,
                )
            elif remaining[:1] == ("exec",) and "--" in remaining:
                self.command(module, node, remaining[remaining.index("--") + 1 :])
            else:
                self.finding(
                    module, node, "Mise operation needs an owning launch contract"
                )
        elif executable == "git":
            while args[:1] == ("-C",) and len(args) > 1:
                args = args[2:]
            if len(args) == 3 and args[:2] == ("config", "--get"):
                return
            # Check-time preparation binds a worktree to an already published
            # commit hook deployment in that worktree's own configuration.
            if len(args) == 4 and args[:3] == (
                "config",
                "--worktree",
                "core.hooksPath",
            ):
                return
            if not args or args[0] not in {
                "rev-parse",
                "rev-list",
                "show",
                "log",
                "diff",
                "ls-files",
                "ls-tree",
                "merge-base",
                "status",
                "describe",
                "cat-file",
                "for-each-ref",
                "check-ignore",
            }:
                self.finding(
                    module,
                    node,
                    "Git mutation or dynamic operation needs an owning contract",
                )
        elif executable == "node":
            self.node_api(module, node, args)
        elif executable in {"actionlint", "vulture", "lint-imports", "bandit"}:
            return
        elif executable == "stylelint" and args == ("src/**/*.css",):
            return
        elif executable == "ty" and args[:1] == ("check",):
            return
        elif executable == "ruff" and (
            (args[:1] == ("check",) and "--fix" not in args)
            or (args[:1] == ("format",) and "--check" in args)
        ):
            return
        elif executable == "perdura":
            # This public API consumes the exact runtime proved by the local
            # selector before every test partition. Its config/transport verbs
            # do not acquire dependencies; agent programs are audited separately.
            while args[:1] == ("--instance",) and len(args) >= 2:
                args = args[2:]
            if not args or args[0] not in {
                "run",
                "start",
                "stop",
                "dashboard",
                "settings",
                "provider",
                "status",
                "remote-access",
                "session",
                "api-token",
                "--help",
                "--version",
            }:
                self.finding(module, node, "unclassified public CLI operation")
        elif executable == "find":
            for flag in ("-exec", "-execdir", "-ok", "-okdir"):
                if flag in args:
                    nested = args[args.index(flag) + 1 :]
                    end = next(
                        (
                            index
                            for index, argument in enumerate(nested)
                            if argument in {";", "+"}
                        ),
                        len(nested),
                    )
                    self.command(module, node, nested[:end])
        elif executable not in _DATA_TOOLS:
            self.finding(module, node, f"unclassified executable effect: {executable}")

    def node_api(
        self, module: Module, node: ast.expr | ast.stmt, args: tuple[Value, ...]
    ) -> None:
        inline_index = next(
            (index for index, value in enumerate(args) if value in {"-e", "--eval"}),
            None,
        )
        code = (
            args[inline_index + 1]
            if inline_index is not None and len(args) > inline_index + 1
            else None
        )
        path = next(
            (
                value
                for value in args
                if isinstance(value, str) and value.endswith((".mjs", ".js", ".cjs"))
            ),
            None,
        )
        if not isinstance(code, str) and not isinstance(path, str):
            self.finding(
                module, node, "opaque Node entrypoint needs an owning launch contract"
            )
            return
        resolved = self.root / path if isinstance(path, str) else None
        if resolved is not None and isinstance(path, str) and not resolved.is_file():
            source = Path(module.path)
            for parent in (source.parent, *source.parents):
                candidate = parent / "package.json"
                if candidate.is_file():
                    alternative = parent / path
                    if alternative.is_file():
                        resolved = alternative
                    break
        if resolved is not None and not resolved.is_file():
            if not isinstance(code, str):
                self.finding(
                    module, node, "Node script path needs an owning launch contract"
                )
                return
            # `-e` is the entrypoint. A suffix that is not a file is argv for
            # that program, including this checker's synthetic parser name.
            path = None
            resolved = None
        filename = str(resolved.resolve()) if resolved is not None else "inline.mjs"
        key = (filename, code if isinstance(code, str) else None)
        typescript = self.root / "node_modules/typescript/lib/typescript.js"
        self._note(typescript)
        if resolved is not None:
            self._note(resolved)
        projection = self.node_cache.get(key)
        if projection is None:
            if not typescript.is_file():
                raise ValueError(
                    "Prepared TypeScript parser is unavailable; run mise exec -- just prepare"
                )
            command = [
                "node",
                "--input-type=module",
                "-e",
                _NODE_PROJECTION,
                str(typescript),
                filename,
            ]
            if isinstance(code, str):
                command.append(code)
            completed = anyio.run(
                partial(
                    anyio.run_process,
                    command,
                    cwd=self.root,
                    env={"PATH": os.environ.get("PATH", "")},
                    check=False,
                )
            )
            if completed.returncode:
                raise ValueError(
                    "Node source projection failed: "
                    + completed.stderr.decode()[-2000:]
                )
            projection = NodeProjection.model_validate_json(completed.stdout)
            self.node_cache[key] = projection
        declared: dict[str, str] = {}
        for contract in projection.contracts:
            if contract.owner in declared:
                raise ValueError(f"{filename}: duplicate launch contract scope")
            if contract.effect not in self.effect_values or not contract.reason.strip():
                raise ValueError(f"{filename}: invalid typed Node launch contract")
            declared[contract.owner] = self.effect_values[contract.effect]
        if "$entrypoint" not in declared and not any(
            entrypoint in declared for entrypoint in projection.entrypoints
        ):
            self.finding(
                module,
                node,
                f"Node entrypoint needs a function contract: {filename}::{','.join(projection.entrypoints)}",
            )
        javascript = Module(filename, ast.Module(body=[], type_ignores=[]))
        for launch in projection.launches:
            location = ast.Expr(
                value=ast.Constant(value=launch.owner), lineno=launch.line, col_offset=0
            )
            self.frames.append(Frame(declared.get(launch.owner)))
            try:
                command = (
                    launch.command
                    if launch.shell
                    else (launch.command, *launch.arguments)
                )
                self.command(javascript, location, command, shell_language=launch.shell)
            finally:
                self.frames.pop()

    def invoke_reference(
        self,
        module: Module,
        node: ast.Call,
        reference: Launcher | FunctionValue,
        arguments: tuple[Value, ...],
        keywords: tuple[tuple[str, Value], ...] = (),
    ) -> None:
        values = (*reference.arguments, *arguments)
        options = dict((*reference.keywords, *keywords))
        if isinstance(reference, FunctionValue):
            owner = self.module(reference.module)
            bound = dict(reference.captured)
            parameters = (
                *reference.function.args.posonlyargs,
                *reference.function.args.args,
            )
            bound.update(
                (parameter.arg, value)
                for parameter, value in zip(parameters, values, strict=False)
            )
            if reference.function.args.vararg:
                bound[reference.function.args.vararg.arg] = values[len(parameters) :]
            bound.update(options)
            self.function(owner, reference.function, bound)
            return
        if reference.name in _BOOTSTRAP_APIS:
            self.finding(
                module,
                node,
                f"deferred preparation reached: {reference.name}",
                installation=True,
            )
            return
        command = values[0] if values else options.get("args", options.get("command"))
        if reference.name == "asyncio.create_subprocess_exec":
            command = values
        elif reference.name.startswith("os.execl"):
            command = (values[0], *values[2:]) if len(values) > 1 else None
        elif reference.name.startswith("os.exec") or reference.name.startswith(
            "os.posix_spawn"
        ):
            command = (
                (values[0], *values[1][1:])
                if len(values) > 1 and isinstance(values[1], tuple)
                else None
            )
        self.command(
            module,
            node,
            command,
            shell_language=reference.name.endswith("_shell")
            or reference.name in {"os.system", "os.popen"}
            or options.get("shell") is True,
        )

    def typer_dispatch(self, module: Module, node: ast.Call, app: str) -> None:
        commands: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        callbacks: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        for function in module.functions.values():
            for decorator in function.decorator_list:
                if (
                    not isinstance(decorator, ast.Call)
                    or not isinstance(decorator.func, ast.Attribute)
                    or _name(decorator.func.value) != app
                ):
                    continue
                if decorator.func.attr == "callback":
                    callbacks.append(function)
                elif decorator.func.attr == "command":
                    name = (
                        decorator.args[0].value
                        if decorator.args
                        and isinstance(decorator.args[0], ast.Constant)
                        and isinstance(decorator.args[0].value, str)
                        else function.name.replace("_", "-")
                    )
                    commands[name] = function
        arguments = module.cli_args
        selected = (
            commands.get(arguments[0])
            if arguments and isinstance(arguments[0], str)
            else None
        )
        if (
            selected is None
            and arguments
            and any(
                value is None or (isinstance(value, str) and value in commands)
                for value in arguments[1:]
            )
        ):
            self.finding(
                module,
                node,
                "ambiguous Typer argv requires a registered callback contract",
                required=True,
            )
            return

        if (
            selected is None
            and arguments is not None
            and len(commands) == 1
            and not callbacks
        ):
            selected = next(iter(commands.values()))
        if selected is None and not callbacks:
            self.finding(
                module,
                node,
                "Typer dispatch needs actual argv or a registered callback contract",
                required=True,
            )
            return
        targets = (*callbacks, *((selected,) if selected is not None else ()))
        for function in targets:
            if arguments is None and self.contract(module, function) is None:
                self.finding(
                    module,
                    node,
                    "Typer callback without actual argv needs its own function contract",
                    required=True,
                )
            self.function(module, function, {})

    def call(self, module: Module, node: ast.Call, env: dict[str, Value]) -> None:
        name = self.qualified(module, node.func)
        reference = (
            self.value(module, node.func, env)
            if isinstance(node.func, ast.Name)
            and (node.func.id in env or node.func.id in module.bindings)
            else None
        )
        callback = (
            self.value(module, node.args[0], env)
            if name in {"anyio.run", "asyncio.run", "typer.run"} and node.args
            else None
        )
        resolved_handoff = isinstance(callback, (Launcher, FunctionValue))
        if isinstance(reference, Instance) and reference.name == "typer.Typer":
            self.typer_dispatch(module, node, _name(node.func))
        elif isinstance(reference, (Launcher, FunctionValue)):
            self.invoke_reference(
                module,
                node,
                reference,
                tuple(self.value(module, argument, env) for argument in node.args),
                tuple(
                    (keyword.arg, self.value(module, keyword.value, env))
                    for keyword in node.keywords
                    if keyword.arg
                ),
            )
        elif resolved_handoff:
            self.invoke_reference(
                module,
                node,
                callback,
                tuple(self.value(module, argument, env) for argument in node.args[1:]),
            )
        elif name in _BOOTSTRAP_APIS:
            self.finding(
                module, node, f"explicit preparation reached: {name}", installation=True
            )
        elif name in _LAUNCHERS:
            argument = (
                node.args[0]
                if node.args
                else next(
                    (
                        keyword.value
                        for keyword in node.keywords
                        if keyword.arg in {"args", "command"}
                    ),
                    None,
                )
            )
            command = self.value(module, argument, env) if argument else None
            if name == "asyncio.create_subprocess_exec":
                command = self.value(module, ast.Tuple(elts=list(node.args)), env)
            elif name.startswith("os.execl"):
                executable = (
                    self.value(module, node.args[0], env) if node.args else None
                )
                command = (
                    executable,
                    *(self.value(module, argument, env) for argument in node.args[2:]),
                )
            elif name.startswith("os.exec") or name.startswith("os.posix_spawn"):
                executable = (
                    self.value(module, node.args[0], env) if node.args else None
                )
                argv = (
                    self.value(module, node.args[1], env)
                    if len(node.args) > 1
                    else None
                )
                command = (executable, *argv[1:]) if isinstance(argv, tuple) else None
            shell = (
                name.endswith("_shell")
                or name in {"os.system", "os.popen"}
                or any(
                    keyword.arg == "shell"
                    and self.value(module, keyword.value, env) is True
                    for keyword in node.keywords
                )
            )
            self.command(module, node, command, shell_language=shell)
        elif name in {"exec", "eval"} and node.args:
            self.python(module, node, self.value(module, node.args[0], env))
        elif name.endswith("execute_python_turn") and len(node.args) >= 2:
            self.python(module, node, self.value(module, node.args[1], env))
        else:
            owner, function = self.target(module, name)
            if function:
                self.function(
                    owner, function, self.bind(module, owner, function, node, env)
                )
        if isinstance(node.func, ast.Attribute):
            receiver = self.value(module, node.func.value, env)
            if (
                node.func.attr == "run"
                and isinstance(receiver, Instance)
                and receiver.name.rsplit(".", 1)[-1]
                in {"ProcessRegistry", "TaskEnvironmentCommandRunner"}
            ):
                self.command(
                    module,
                    node,
                    self.value(module, node.args[0], env) if node.args else None,
                )
            if isinstance(receiver, Instance):
                parent, _, symbol = receiver.name.rpartition(".")
                owner = (
                    self.module(self.paths[parent]) if parent in self.paths else module
                )
                definition = owner.classes.get(symbol or receiver.name)
                if definition is not None:
                    method = next(
                        (
                            child
                            for child in definition.body
                            if isinstance(
                                child, (ast.FunctionDef, ast.AsyncFunctionDef)
                            )
                            and child.name == node.func.attr
                        ),
                        None,
                    )
                    if method is not None:
                        call = ast.Call(
                            func=node.func,
                            args=[ast.Name(id="__receiver__"), *node.args],
                            keywords=node.keywords,
                        )
                        bound = self.bind(
                            module,
                            owner,
                            method,
                            call,
                            {**env, "__receiver__": receiver},
                        )
                        self.function(owner, method, bound)
            if node.func.attr == "write_text" and node.args:
                expression = node.args[0]
                if (
                    isinstance(expression, ast.Call)
                    and isinstance(expression.func, ast.Attribute)
                    and expression.func.attr == "replace"
                    and len(expression.args) == 2
                ):
                    before = self.value(module, expression.func.value, env)
                    removed, replacement = (
                        self.value(module, argument, env)
                        for argument in expression.args
                    )
                    if (
                        isinstance(before, str)
                        and before.startswith("#!")
                        and isinstance(removed, str)
                        and removed
                        and replacement == ""
                    ):
                        for frame in reversed(self.frames):
                            if frame.effect == "RECORDING":
                                frame.recording = True
                                break
        arguments = (
            node.args[1:]
            if name == "functools.partial" or resolved_handoff
            else node.args
        )
        for argument in (*arguments, *(keyword.value for keyword in node.keywords)):
            self.expression(module, argument, env)

    def expression(self, module: Module, node: ast.expr, env: dict[str, Value]) -> None:
        if isinstance(node, ast.Call):
            self.call(module, node, env)
        elif isinstance(node, ast.Name) and node.id in module.bindings:
            binding = module.bindings[node.id]
            key = (module.path, id(binding))
            if key not in self.active:
                self.active.add(key)
                self.expression(module, binding, env)
                self.active.remove(key)
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self.expression(module, child, env)
                elif isinstance(child, ast.comprehension):
                    self.expression(module, child.iter, env)
                    for condition in child.ifs:
                        self.expression(module, condition, env)

    def statements(
        self, module: Module, body: list[ast.stmt], env: dict[str, Value]
    ) -> Flow:
        early: list[Value] = []
        for statement in body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                module.functions[statement.name] = statement
                continue
            if isinstance(statement, ast.If):
                self.expression(module, statement.test, env)
                condition = self.value(module, statement.test, env)
                left, right = dict(env), dict(env)
                returns: list[Flow] = []
                if condition is not False:
                    returns.append(self.statements(module, statement.body, left))
                if condition is not True:
                    returns.append(self.statements(module, statement.orelse, right))
                for name in left.keys() | right.keys():
                    a, b = left.get(name), right.get(name)
                    env[name] = (
                        a
                        if condition is True or a == b
                        else b
                        if condition is False
                        else Choice((a, b))
                    )
                ended = [flow.value for flow in returns if flow.returned]
                early.extend(ended)
                if returns and all(flow.returned for flow in returns):
                    return Flow(
                        True, early[0] if len(early) == 1 else Choice(tuple(early))
                    )
                continue
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.expr):
                    self.expression(module, child, env)
                elif isinstance(child, ast.withitem):
                    self.expression(module, child.context_expr, env)
                elif isinstance(child, ast.stmt):
                    self.statements(module, [child], dict(env))
                elif isinstance(child, ast.ExceptHandler):
                    if child.type is not None:
                        self.expression(module, child.type, env)
                    self.statements(module, child.body, dict(env))
                elif isinstance(child, ast.match_case):
                    if child.guard is not None:
                        self.expression(module, child.guard, env)
                    self.statements(module, child.body, dict(env))
            if isinstance(statement, ast.Return):
                value = (
                    self.value(module, statement.value, env)
                    if statement.value
                    else None
                )
                return Flow(True, Choice((*early, value)) if early else value)
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    value = self.value(module, statement.value, env)
                    if isinstance(target, ast.Name):
                        env[target.id] = value
                    elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(
                        value, tuple
                    ):
                        for binding, item in zip(target.elts, value, strict=False):
                            if isinstance(binding, ast.Name):
                                env[binding.id] = item
            elif (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and statement.value
            ):
                env[statement.target.id] = self.value(module, statement.value, env)
        return Flow(False, Choice((*early, None)) if early else None)

    def recording_runner(self, module: Module, definition: ast.ClassDef) -> bool:
        methods = {
            node.name: node
            for node in definition.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        checked: set[int] = set()
        output = False
        pure = {
            "str",
            "int",
            "float",
            "bytes",
            "len",
            "min",
            "max",
            "set",
            "tuple",
            "list",
            "dict",
            "range",
            "enumerate",
            "pathlib.Path",
            "RuntimeError",
            "AssertionError",
            "ValueError",
            "anyio.fail_after",
            "anyio.sleep",
            "anyio.sleep_forever",
            "anyio.current_time",
        }
        data_methods = {
            "mkdir",
            "write_text",
            "write_bytes",
            "read_text",
            "read_bytes",
            "exists",
            "is_file",
            "is_dir",
            "is_absolute",
            "resolve",
            "encode",
            "decode",
            "add",
            "append",
            "set",
            "wait",
            "joinpath",
            "open",
            "write",
            "flush",
        }

        def prove(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
            nonlocal output
            if function.lineno in checked:
                return True
            checked.add(function.lineno)
            for statement in function.body:
                for call in (
                    node for node in ast.walk(statement) if isinstance(node, ast.Call)
                ):
                    name = self.qualified(module, call.func)
                    terminal = name.rsplit(".", 1)[-1]
                    if (
                        name in _LAUNCHERS
                        or name in _BOOTSTRAP_APIS
                        or name in {"exec", "eval"}
                    ):
                        return False
                    if name == "perdura.infra.process.managed_process.ProcessOutput":
                        output = True
                    elif (
                        name.startswith("self.")
                        and name.count(".") == 1
                        and terminal in methods
                    ):
                        if not prove(methods[terminal]):
                            return False
                    elif name in module.functions:
                        if not prove(module.functions[name]):
                            return False
                    elif name in pure or terminal in data_methods:
                        continue
                    else:
                        return False
            return True

        return "run" in methods and prove(methods["run"]) and output

    def function(
        self,
        module: Module,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        env: dict[str, Value],
    ) -> Value:
        key = (module.path, function.lineno)
        if key in self.active:
            return None
        self.active.add(key)
        env = dict(env)
        for parameter in (
            *function.args.posonlyargs,
            *function.args.args,
            *function.args.kwonlyargs,
        ):
            if parameter.arg not in env and parameter.annotation:
                annotation = self.qualified(module, parameter.annotation)
                if annotation.rsplit(".", 1)[-1] in {
                    "ProcessRegistry",
                    "TaskEnvironmentCommandRunner",
                }:
                    env[parameter.arg] = Instance(annotation)
        frame = Frame(self.contract(module, function) or module.embedded_contract)
        definition = next(
            (
                definition
                for definition in module.classes.values()
                if function in definition.body
            ),
            None,
        )
        frame.recording = (
            frame.effect == "RECORDING"
            and definition is not None
            and self.recording_runner(module, definition)
        )
        self.frames.append(frame)
        try:
            has_launcher = any(
                isinstance(node, (ast.Call, ast.Attribute))
                and self.qualified(
                    module, node.func if isinstance(node, ast.Call) else node
                )
                in _LAUNCHERS
                for statement in function.body
                for node in ast.walk(statement)
            )
            if frame.effect in {"DATA_ONLY", "PREPARED_RUNTIME"} and has_launcher:
                for parameter in ("command", "arguments"):
                    if isinstance(env.get(parameter), (tuple, Choice)):
                        self.command(module, function, env[parameter])
            return self.statements(module, function.body, dict(env)).value
        finally:
            self.frames.pop()
            self.active.remove(key)

    def markers(self, module: Module, expressions: list[ast.expr]) -> set[str]:
        return {
            name.split(".")[2]
            for expression in expressions
            for node in ast.walk(expression)
            if isinstance(node, ast.Attribute)
            and (name := self.qualified(module, node)).startswith("pytest.mark.")
            and len(name.split(".")) >= 3
        }

    def static_roots(self) -> None:
        path = "tools/perdura_development/scripts/validation/quality_gate.sh"
        shell_path = self.root / path
        self._note(shell_path)
        shell = shell_path.read_text().replace("\\\n", " ")
        module = Module(path, ast.Module(body=[], type_ignores=[]))
        self.current = f"{path}[static]"
        constants: dict[str, str] = {}
        for number, line in enumerate(shell.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            try:
                tokens = shlex.split(stripped, comments=True)
            except ValueError:
                continue
            if tokens[:1] == ["readonly"] and len(tokens) == 2 and "=" in tokens[1]:
                name, _, value = tokens[1].partition("=")
                constants[name] = value
                continue
            # `run_check <name> <command...>` times one check and runs it.
            if tokens[:1] == ["run_check"]:
                tokens = tokens[2:]
            if not tokens or tokens[0] not in {
                "uv",
                "mise",
                "npm",
                "node",
                "pip",
                "pip3",
                "cargo",
                "bash",
                "sh",
            }:
                continue
            words = tuple(
                constants.get(word[2:-1], word)
                if word.startswith("${") and word.endswith("}")
                else word
                for word in tokens
            )
            node = ast.Expr(value=ast.Constant(value=line), lineno=number, col_offset=0)
            self.command(module, node, words)

    def _audit_one_test(self, path: str) -> None:
        module = self.module(path)
        inherited = (
            self.markers(module, [module.bindings["pytestmark"]])
            if "pytestmark" in module.bindings
            else set()
        )
        for function in ast.walk(module.tree):
            if isinstance(
                function, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and function.name.startswith("test_"):
                self.current = f"{path}::{function.name}"
                self.dedicated = path in self.dedicated_paths or bool(
                    (inherited | self.markers(module, function.decorator_list))
                    & self.dedicated_markers
                )
                self.function(module, function, {})

    def _audit_roots(self) -> None:
        self.dedicated = False
        for path, name in (
            ("tools/perdura_development/scripts/prepare_worktree.py", "check_worktree"),
            (
                "tools/perdura_development/scripts/validation/prepared_hooks.py",
                "run_prepared_hooks",
            ),
            (
                "tools/perdura_development/scripts/validation/prepared_environment.py",
                "materialize_dependencies",
            ),
            (
                "tools/perdura_development/scripts/validation/test_gate.py",
                "_prepared_integration_environment",
            ),
        ):
            owner = self.module(path)
            self.current = f"{path}::{name}[check-only]"
            self.function(owner, owner.functions[name], {})
        self.static_roots()

    def collect(self) -> tuple[Finding, ...]:
        for path in self.tests:
            self._audit_one_test(path)
        self._audit_roots()
        return tuple(
            sorted(
                self.findings,
                key=lambda finding: (finding.test, finding.location, finding.reason),
            )
        )


class LocalGateObservation(BaseModel):
    """One completed file or roots audit, reused only for those exact bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    digest: str
    dependencies: tuple[str, ...]
    findings: tuple[tuple[str, str, str], ...]


def _sort_findings(findings: set[Finding] | list[Finding]) -> tuple[Finding, ...]:
    return tuple(
        sorted(
            findings,
            key=lambda finding: (finding.test, finding.location, finding.reason),
        )
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Reads the prepared Node version as cache identity; it does not install Node or run a repository script.",
)
def _node_version() -> str:
    completed = subprocess.run(
        ["node", "--version"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise OSError("node version is unavailable")
    return completed.stdout.strip()


def _checker_identity(root: Path) -> str:
    """Hash the checker and the tools whose behavior changes its findings."""

    from validation_cache import InputDigest

    digest = InputDigest()
    digest.add("format", b"local-gate-identity-v1")
    for relative in (
        ".github/ci/checks/check_local_gate_environment.py",
        "tools/perdura_development/scripts/validation/local_launch_contract.py",
        "tools/perdura_development/scripts/validation/repository_inventory.py",
        "tools/perdura_development/scripts/validation/repository_modules.py",
        "tools/perdura_development/scripts/validation/local_gate_audit.py",
        "tools/perdura_development/config/test-gates.toml",
    ):
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise OSError(f"checker identity is unreadable: {relative}")
        digest.file(relative, path)
    digest.add("node", _node_version().encode())
    typescript = root / "node_modules/typescript/lib/typescript.js"
    if typescript.is_file() and not typescript.is_symlink():
        digest.file("typescript.js", typescript)
    else:
        digest.add("typescript.js", b"absent")
    digest.add("python", sys.version.encode())
    python = Path(sys.executable).resolve()
    if python.is_symlink() or not python.is_file():
        raise OSError("python executable is unreadable")
    digest.file("python", python)
    return digest.hexdigest()


def _observation_digest(
    root: Path, identity: str, record_path: str, dependencies: tuple[str, ...]
) -> str:
    from validation_cache import InputDigest

    digest = InputDigest()
    digest.add("format", b"local-gate-observation-v1")
    digest.add("identity", identity.encode())
    digest.add("path", record_path.encode())
    for relative in dependencies:
        path = root / relative
        if (
            path.is_symlink()
            or any(parent.is_symlink() for parent in path.parents if parent != root)
            or not path.is_file()
        ):
            raise OSError(f"observed dependency changed: {relative}")
        digest.file(relative, path)
    return digest.hexdigest()


def _observation_path(cache_root: Path, relative: str) -> Path:
    name = hashlib.sha256(relative.encode()).hexdigest()
    directory = "roots" if relative == "" else "by-path"
    return cache_root / "local-gate" / directory / f"{name}.json"


def _load_observation(
    root: Path, cache_root: Path, identity: str, relative: str
) -> LocalGateObservation | None:
    path = _observation_path(cache_root, relative)
    if not path.is_file():
        return None
    try:
        record = LocalGateObservation.model_validate_json(path.read_bytes())
    except (OSError, ValidationError, json.JSONDecodeError):
        return None
    if record.path != relative:
        return None
    try:
        current = _observation_digest(root, identity, relative, record.dependencies)
    except (OSError, ValueError):
        return None
    if record.digest != current:
        return None
    return record


def _store_observation(
    root: Path,
    cache_root: Path,
    identity: str,
    relative: str,
    dependencies: tuple[str, ...],
    findings: tuple[Finding, ...],
) -> None:
    from validation_cache import atomic_publish

    if any(
        (root / dependency).is_symlink() or not (root / dependency).is_file()
        for dependency in dependencies
    ):
        return
    digest = _observation_digest(root, identity, relative, dependencies)
    record = LocalGateObservation(
        path=relative,
        digest=digest,
        dependencies=dependencies,
        findings=tuple(
            (finding.test, finding.location, finding.reason) for finding in findings
        ),
    )
    atomic_publish(
        _observation_path(cache_root, relative),
        record.model_dump_json().encode(),
    )


def _findings_from_record(record: LocalGateObservation) -> tuple[Finding, ...]:
    return tuple(
        Finding(test, location, reason) for test, location, reason in record.findings
    )


def _worker_strings(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"audit worker returned a malformed {label}")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"audit worker returned a malformed {label}")
        items.append(item)
    return tuple(items)


def _worker_findings(value: object) -> tuple[Finding, ...]:
    if not isinstance(value, tuple):
        raise ValueError("audit worker returned a malformed finding list")
    findings: list[Finding] = []
    for entry in value:
        if not isinstance(entry, tuple) or len(entry) != 3:
            raise ValueError("audit worker returned a malformed finding")
        test, location, reason = entry
        if (
            not isinstance(test, str)
            or not isinstance(location, str)
            or not isinstance(reason, str)
        ):
            raise ValueError("audit worker returned a malformed finding")
        findings.append(Finding(test, location, reason))
    return tuple(findings)


def _audit_roots_once(root: Path) -> tuple[tuple[Finding, ...], tuple[str, ...], bool]:
    audit = Audit(root, ())
    audit.begin_observation()
    audit._audit_roots()
    return (
        _sort_findings(audit.findings),
        tuple(sorted(audit.file_observed)),
        bool(audit.file_opaque),
    )


def audit_tree(
    root: Path, tests: tuple[str, ...] | None, *, width: int | None = None
) -> int:
    """Audit test files concurrently and reuse a completed observation.

    ``width`` is an explicit probe width. The product path leaves it unset and
    uses the existing allocator. Zero test files still audit the check-only roots.
    """

    audit = Audit(root, tests)
    files = audit.tests
    identity: str | None
    try:
        identity = _checker_identity(root)
    except (OSError, ValueError) as error:
        identity = None
        print(
            f"local-gate-environment cache=bypass reason={error}",
            file=sys.stderr,
        )
    if not files:
        chosen = 0
        rationale = "no-files"
    elif width is None:
        validation = ROOT / "tools/perdura_development/scripts/validation"
        if str(validation) not in sys.path:
            sys.path.insert(0, str(validation))
        from test_gate import bounded_width

        allocation = bounded_width(len(files), "local-gate-environment")
        chosen = allocation.count
        rationale = allocation.rationale
    else:
        chosen = max(1, width)
        rationale = "explicit"
    # One canonical root for this invocation. The next invocation resolves again.
    cache_root: Path | None = None
    if identity is not None:
        from validation_cache import validation_cache_root

        cache_root = validation_cache_root(root)
    hits = 0
    misses: list[str] = []
    findings: set[Finding] = set()
    errors: list[str] = []
    for relative in files:
        if identity is None or cache_root is None:
            misses.append(relative)
            continue
        record = _load_observation(root, cache_root, identity, relative)
        if record is None:
            misses.append(relative)
            continue
        hits += 1
        findings.update(_findings_from_record(record))
    if misses:
        workers = min(chosen, len(misses))
        buckets: list[list[str]] = [[] for _ in range(workers)]
        for index, relative in enumerate(misses):
            buckets[index % workers].append(relative)
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from tools.perdura_development.scripts.validation.local_gate_audit import (
            audit_chunk,
        )

        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
            futures = [
                pool.submit(audit_chunk, str(root), tuple(bucket)) for bucket in buckets
            ]
            for future in futures:
                try:
                    batch = future.result()
                except Exception as error:
                    errors.append(f"{type(error).__name__}: {error}")
                    continue
                for item in batch:
                    path = item.get("path")
                    if not isinstance(path, str):
                        errors.append("audit worker omitted a path")
                        continue
                    if "error" in item:
                        errors.append(f"{path}: {item['error']}")
                        continue
                    try:
                        file_findings = _worker_findings(item.get("findings"))
                        opaque = _worker_strings(item.get("opaque"), "opaque list")
                        dependencies = _worker_strings(
                            item.get("dependencies"), "dependency list"
                        )
                    except ValueError as error:
                        errors.append(f"{path}: {error}")
                        continue
                    findings.update(file_findings)
                    if identity is None or cache_root is None or opaque:
                        continue
                    try:
                        _store_observation(
                            root,
                            cache_root,
                            identity,
                            path,
                            tuple(sorted(dependencies)),
                            file_findings,
                        )
                    except (OSError, ValueError) as error:
                        print(
                            "local-gate-environment cache=not-published "
                            f"reason={type(error).__name__}: {error}",
                            file=sys.stderr,
                        )
    roots_label = "bypass" if identity is None else "miss"
    root_record = (
        _load_observation(root, cache_root, identity, "")
        if identity is not None and cache_root is not None
        else None
    )
    if root_record is not None:
        findings.update(_findings_from_record(root_record))
        roots_label = "hit"
    else:
        try:
            root_findings, dependencies, opaque = _audit_roots_once(root)
        except (OSError, ValueError, SyntaxError) as error:
            errors.append(f"roots: {type(error).__name__}: {error}")
            roots_label = "error"
        else:
            findings.update(root_findings)
            if identity is not None and cache_root is not None and not opaque:
                try:
                    _store_observation(
                        root,
                        cache_root,
                        identity,
                        "",
                        tuple(sorted(dependencies)),
                        root_findings,
                    )
                except (OSError, ValueError) as error:
                    print(
                        "local-gate-environment cache=not-published "
                        f"reason={type(error).__name__}: {error}",
                        file=sys.stderr,
                    )
                roots_label = "miss"
    print(
        f"local-gate-environment width={chosen} files={len(files)} "
        f"hits={hits} misses={len(misses)} roots={roots_label} "
        f"rationale={rationale}",
        file=sys.stderr,
    )
    ordered = _sort_findings(findings)
    for finding in ordered:
        print(f"{finding.location}: {finding.test}: {finding.reason}", file=sys.stderr)
    if errors:
        for error in errors:
            print(
                f"[check_local_gate_environment] audit failed: {error}",
                file=sys.stderr,
            )
        return 1
    print(f"[check_local_gate_environment] tests={len(files)} findings={len(ordered)}")
    return int(bool(ordered))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--probe-script", type=Path)
    parser.add_argument(
        "--tests",
        nargs="*",
        default=None,
        help="audit only these test modules; the check-only roots are always audited",
    )
    options = parser.parse_args()
    root = options.root.resolve()
    try:
        if options.probe_script:
            audit = Audit(root, ())
            audit.current = str(options.probe_script)
            module = audit.module(str(options.probe_script.resolve()))
            audit.statements(module, module.tree.body, {})
            findings = tuple(audit.findings)
            for finding in findings:
                print(
                    f"{finding.location}: {finding.test}: {finding.reason}",
                    file=sys.stderr,
                )
            print(
                "[check_local_gate_environment] "
                f"tests={len(audit.tests)} findings={len(findings)}"
            )
            return int(bool(findings))
        return audit_tree(root, None if options.tests is None else tuple(options.tests))
    except (OSError, ValueError, SyntaxError) as error:
        print(
            f"[check_local_gate_environment] invalid audit input: {error}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
