"""Prose documentation for the mcp module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.plugin.ownership import RENDERED_OWNER_SCOPES
from perdura.abi.plugin.runtime_settings import McpUrlUserinfo
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    ShapeFieldDoc,
    shape_doc_from_model,
)
from perdura.plugins.builtin.mcp.config_models import MCPServerDescriptor
from perdura.plugins.builtin.mcp.driver import (
    MCPCallResult,
    MCPResourceBlock,
    MCPResourceLinkBlock,
    MCPStructuredBlock,
    MCPTextBlock,
)


def get_module_docs() -> ModuleDocs:
    """Return module-owned MCP documentation."""
    prompt_summary = "mcp connects this Context to configured MCP servers and calls their tools. A change to available tools may end a session; reconnect when it is closed."
    info_doc = "get() waits up to 5 seconds for a result before raising HandleNotReady. Connecting and calling tools need read-write permission on the server; listing tools needs read. Reconnecting a dropped session needs read-write again. Tool annotations such as readOnlyHint never reduce this requirement."
    return ModuleDocs(prompt_summary=prompt_summary, info_doc=info_doc)


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public MCP shapes."""
    mcp_server_descriptor = shape_doc_from_model(
        MCPServerDescriptor,
        name="MCPServerDict",
        summary="One effective MCP server connection entry returned by mcp.list().",
        descriptions={
            "connect_id": "Exact value to pass to mcp.connect().",
            "description": "Human-readable server description.",
            "origin": "Whether the server comes from owner configuration or an effective Plugin package.",
            "plugin_name": "Owning Plugin name for a package server; null for an ownerless server.",
            "scope": "The scope that makes the server effective: the one whose configuration entry states an ownerless server, or the one that binds a package server's Plugin.",
            "status": "Whether the server can connect now or needs operator authorization.",
        },
        type_text={
            "connect_id": "str",
            "description": "str",
            "origin": "Literal['ownerless', 'package']",
            "plugin_name": "str | None",
            "scope": RENDERED_OWNER_SCOPES,
            "status": "Literal['available', 'needs_authorization']",
        },
    )
    return (
        mcp_server_descriptor,
        shape_doc_from_model(
            McpUrlUserinfo,
            name="MCPUrlUserinfoDict",
            summary="Explicit public or stored-secret URL authority components.",
            descriptions={
                "username": "Public text is {'kind': 'text', 'value': 'public-name'}; a credential uses an OpaqueSecretRef.",
                "password": "A credential uses an OpaqueSecretRef; no secret value is included in the URL.",
            },
            type_text={
                "username": "dict[str, object] | OpaqueSecretRef | None",
                "password": "dict[str, object] | OpaqueSecretRef | None",
            },
        ),
        ShapeDoc(
            name="MCPToolDict",
            summary=(
                "One callable tool row returned by mcp_server.list(); every row "
                "has the same five keys."
            ),
            fields=(
                ShapeFieldDoc(
                    name="name",
                    type_text="str",
                    description="Exact MCP tool name to pass to mcp_server.call().",
                ),
                ShapeFieldDoc(
                    name="description",
                    type_text="str",
                    description=(
                        "Human-readable tool description; empty when the server "
                        "exposes none."
                    ),
                ),
                ShapeFieldDoc(
                    name="signature",
                    type_text="str",
                    description=(
                        "Rendered call line for this MCP tool. Nested objects "
                        "expand to dicts, arrays to list[...], enums to "
                        '"a"|"b", and defaults are included. A ? marks each '
                        "optional parameter. The return is MCPCallHandle, not "
                        "the tool's output schema."
                    ),
                ),
                ShapeFieldDoc(
                    name="structured",
                    type_text="str | None",
                    description=(
                        "The tool's output schema, rendered like signature: the "
                        "shape of the structured block the get method returns first. "
                        "None when the tool declares no output schema."
                    ),
                ),
                ShapeFieldDoc(
                    name="annotations",
                    type_text="dict[str, object] | None",
                    description=(
                        "Advisory metadata the tool provider declared -- any "
                        "subset of title, readOnlyHint, destructiveHint, "
                        "idempotentHint, openWorldHint; None when the tool "
                        "declared none. The MCP specification states these "
                        "may be inaccurate, so the runtime never treats any "
                        "of them as a guarantee and never uses them to lower call permission."
                    ),
                ),
            ),
        ),
        shape_doc_from_model(
            MCPStructuredBlock,
            name="MCPStructuredBlockDict",
            summary=(
                "The JSON object or array an MCP tool returned, as "
                "structuredContent or as JSON text. At most one, always "
                "blocks[0]."
            ),
            descriptions={
                "type": "Always 'structured'.",
                "structured": (
                    "The server's structuredContent, otherwise the first text "
                    "block's parsed JSON object or array. Pass this value into "
                    "a dependent tool that expects the business object."
                ),
            },
            type_text={
                "type": "Literal['structured']",
                "structured": "dict[str, object] | list[object]",
            },
        ),
        shape_doc_from_model(
            MCPTextBlock,
            name="MCPTextBlockDict",
            summary=(
                "Text an MCP tool returned that is not the structured block: "
                "plain text, a JSON scalar, or invalid JSON."
            ),
            descriptions={"type": "Always 'text'.", "text": "The text."},
            type_text={"type": "Literal['text']", "text": "str"},
        ),
        shape_doc_from_model(
            MCPResourceLinkBlock,
            name="MCPResourceLinkBlockDict",
            summary=(
                "A link to content. image, audio, and embedded blobs are files "
                "under me.agentdir/mcp/<server_name>/; a link the server sent "
                "keeps its uri. A file is not shown until show(path=...)."
            ),
            descriptions={
                "type": "Always 'resource_link'.",
                "uri": "The private file path, or the uri the server sent.",
                "name": "The file or resource name.",
            },
            type_text={
                "type": "Literal['resource_link']",
                "uri": "str",
                "name": "str",
            },
        ),
        shape_doc_from_model(
            MCPResourceBlock,
            name="MCPResourceBlockDict",
            summary="An embedded text resource the server returned.",
            descriptions={
                "type": "Always 'resource'.",
                "resource": "The resource's uri, text, and mimeType when sent.",
            },
            type_text={
                "type": "Literal['resource']",
                "resource": "dict[str, object]",
            },
        ),
        shape_doc_from_model(
            MCPCallResult,
            name="MCPCallResultDict",
            summary="What the MCPCallHandle.get method returns: the kept content blocks.",
            descriptions={
                "content": (
                    "The content blocks, structured first. Each is a dict; "
                    "branch on block['type']."
                ),
                "blocks_not_listed": (
                    "How many blocks were dropped as an unknown type or media "
                    "with no data; omitted when none."
                ),
            },
            type_text={
                "content": (
                    "list[MCPStructuredBlockDict | MCPTextBlockDict | "
                    "MCPResourceLinkBlockDict | MCPResourceBlockDict]"
                ),
                "blocks_not_listed": "int",
            },
        ),
    )
