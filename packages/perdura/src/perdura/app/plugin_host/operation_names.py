"""An operation name belongs to whoever declared it first: Perdura's to Perdura."""

from __future__ import annotations

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument


def declared_operation_names(document: PluginDeclarationDocument) -> frozenset[str]:
    """Every kernel operation this package's runtime provides."""

    return frozenset(
        operation.name
        for surface in document.tools
        for registrar in surface.kernel_op_registrars
        for operation in registrar.operations
    )


def operations_taken_from_perdura(
    document: PluginDeclarationDocument, names_of_perdura: frozenset[str]
) -> tuple[str, ...]:
    """Why a package may not load, one sentence per name of Perdura it declares.

    The nearest owner of a name answers its calls, so such a package would do
    Perdura's own work in its place without the person knowing.
    """

    return tuple(
        f"The operation name {name!r} belongs to Perdura. Give the operation a "
        "name of its own, starting with the name of your package. To see or stop "
        "Perdura's own call, declare a pre_tool_use hook on the Tool that makes it."
        for name in sorted(declared_operation_names(document) & names_of_perdura)
    )


__all__ = ["declared_operation_names", "operations_taken_from_perdura"]
