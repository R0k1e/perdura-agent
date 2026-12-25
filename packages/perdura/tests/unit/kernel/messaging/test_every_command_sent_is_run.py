"""A Command that some module names has a table that runs it.

A Command without one is refused when it arrives, which stops the whole Context.
The names are read from the source. The kernel declares and runs Commands, so a
module outside it that names one sends it; the kernel sends what it builds.
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import perdura.abi.plugin.events
import pytest
from perdura.kernel.context import command_table
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.instance.definitions import INSTANCE_COMMANDS

pytestmark = pytest.mark.contract_family("runtime.context")

_KERNEL = Path(command_table.__file__).parents[1]
_PRODUCT = _KERNEL.parent
_ABI = Path(perdura.abi.plugin.events.__file__).parents[1]


def _written_name(node: ast.AST) -> Iterator[str]:
    """The names a call of `CommandName` can give, if the source states them."""

    if (
        not isinstance(node, ast.Call)
        or not isinstance(node.func, ast.Name)
        or node.func.id != "CommandName"
    ):
        return
    (value,) = node.args
    if isinstance(value, ast.Constant):
        yield str(value.value)
    elif isinstance(value, ast.Subscript) and isinstance(value.value, ast.Dict):
        for item in value.value.values:
            assert isinstance(item, ast.Constant), ast.unparse(node)
            yield str(item.value)


def _declared() -> dict[str, str]:
    """Every constant that holds a Command name, by the constant's own name."""

    found = {}
    for root in (_PRODUCT, _ABI):
        for path in root.rglob("*.py"):
            text = path.read_text()
            for node in ast.parse(text).body if "CommandName(" in text else ():
                if isinstance(node, ast.Assign) and isinstance(
                    target := node.targets[0], ast.Name
                ):
                    for name in _written_name(node.value):
                        assert found.setdefault(target.id, name) == name, target.id
    return found


def _built(node: ast.AST) -> Iterator[str]:
    """The constant that names a Command built here."""

    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Command"
    ):
        (name,) = [item.value for item in node.keywords if item.arg == "name"]
        assert isinstance(name, ast.Name), ast.unparse(node)
        yield name.id


def _used(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.ImportFrom):
        yield from (item.name for item in node.names)
    elif isinstance(node, ast.Attribute):
        yield node.attr


def _sent() -> dict[str, str]:
    """Every Command name the product sends, and one module that does."""

    declared = _declared()
    found = {}
    named = re.compile("|".join(("Command\\(", "CommandName\\(", *declared)))
    for path in _PRODUCT.rglob("*.py"):
        kernel = path.is_relative_to(_KERNEL)
        text = path.read_text()
        for node in ast.walk(ast.parse(text)) if named.search(text) else ():
            if kernel:
                names = [declared[constant] for constant in _built(node)]
            else:
                names = [declared[item] for item in _used(node) if item in declared]
                names += _written_name(node)
            found |= dict.fromkeys(names, str(path.relative_to(_PRODUCT)))
    return found


def test_every_command_a_module_sends_is_in_a_table() -> None:
    tables = INSTANCE_COMMANDS.keys() | context_commands(
        skill_is_effective=lambda *_: True, bytes_match=lambda *_: True
    )
    sent = _sent()
    # The search sees Commands of both logs, and those of a Plugin.
    assert {
        "code_run.submit",
        "context.bind_plugin",
        "event.register_subscription",
        "instance.provision_context",
        "observation.show.publish",
    } <= sent.keys()
    assert {name: module for name, module in sent.items() if name not in tables} == {}
