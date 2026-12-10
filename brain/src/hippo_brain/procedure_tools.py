"""Default-off MCP procedure proposal and argument-binding tools."""

import logging
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, ValidationError

from hippo_brain.procedure_preflight import FilePrerequisites
from hippo_brain.procedure_service import ProcedureService
from hippo_brain.procedures import ProcedureDraft, Ref, canonical
from hippo_brain.telemetry import add, get_meter

logger = logging.getLogger(__name__)
NAMES = ("propose_procedure", "bind_procedure")
Refs = Annotated[list[Ref], Field(min_length=1, max_length=8)]
Snapshot = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Bindings = Annotated[dict[str, str], Field(max_length=8)]
MCP_INPUT_BYTES = 18_000
MCP_RESULT_BYTES = 54_000


class _ProcedureMetadata(FuncMetadata):
    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        try:
            if len(canonical(arguments_to_validate)) > MCP_INPUT_BYTES or set(
                arguments_to_validate
            ) - set(self.arg_model.model_fields):
                raise ValueError("invalid procedure arguments")
            return super().validate_arguments(arguments_to_validate)
        except ValueError, TypeError, RecursionError:
            raise ValidationError.from_exception_data(
                "ProcedureArguments",
                [
                    {
                        "type": "value_error",
                        "loc": (),
                        "input": None,
                        "ctx": {
                            "error": ValueError(
                                "Invalid or oversized procedure arguments. Use the advertised input schema."
                            )
                        },
                    }
                ],
                hide_input=True,
            ) from None

    def convert_result(self, result: Any) -> CallToolResult:
        frame = CallToolResult(
            content=[TextContent(type="text", text=canonical(result).decode("utf-8"))],
            structured_content=result,
        )
        frame = super().convert_result(frame)
        if (
            len(frame.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
            > MCP_RESULT_BYTES
        ):
            return super().convert_result(
                {
                    "status": "abstained",
                    "reason": "response_budget_exceeded",
                    "execution_authorized": False,
                }
            )
        return frame


def register_procedure_tools(
    server: MCPServer, config: dict, *, base_url: str, model: str, connection_factory
) -> None:
    for name in NAMES:
        if server._tool_manager.get_tool(name) is not None:
            server.remove_tool(name)
    if not isinstance(config, dict) or type(config.get("enabled", False)) is not bool:
        raise ValueError("invalid procedure configuration")
    if not config.get("enabled", False):
        return
    service = ProcedureService(
        config.get("projects", {}),
        source_class=config.get("source_class", "unknown"),
        base_url=base_url,
        model=model,
        connection_factory=connection_factory,
    )
    meter = get_meter()
    errors = (
        meter.create_counter(
            "hippo.brain.procedures.errors", description="Procedure operation failures"
        )
        if meter
        else None
    )

    async def invoke(operation, function, *args):
        try:
            return await function(*args)
        except Exception as exc:
            logger.error("Procedure %s failed (%s)", operation, type(exc).__name__)
            add(errors, operation=operation)
            raise ToolError(
                "Procedure operation failed. Check configured sources, model, schema and bounded inputs. No procedure validation or execution was confirmed."
            ) from None

    async def propose_procedure(project: str, query: str, refs: Refs) -> dict[str, Any]:
        """Extract a review-only procedure candidate from selected captured shell sources.

        First use search_events to select shell-N refs. Supply a configured project
        name and the intended task. This makes one bounded, non-retried request to
        the configured numeric-loopback inference endpoint. Source quotes and
        selected source identities are checked; meaning and command safety are not.
        Empty conditions mean unknown. Exit codes are not task success. Returns a
        candidate, never fixture/deployment validation, execution permission, or an
        installed instruction. No commands run. No durable candidate is saved.
        """
        return await invoke("propose", service.propose, project, query, refs)

    async def bind_procedure(
        project: str,
        refs: Refs,
        source_snapshot_sha256: Snapshot,
        draft: ProcedureDraft,
        bindings: Bindings,
        file_prerequisites: FilePrerequisites | None = None,
    ) -> dict[str, Any]:
        """Recheck selected sources and bind a candidate's whole argument slots.

        Copy refs, source_snapshot_sha256 and draft from propose_procedure. Supply
        exactly the declared parameter names. Token values cannot inject options or
        shell text. Declared relative_path parameters and literal arguments containing
        '/' are checked for current project containment. Other operands are not identified
        as paths. Returns argv data only, not shell strings, permission, command safety, a
        disposable-boundary check, or protection against later path changes. Drafts
        remain caller submissions; hashes do not authenticate them. Current
        permissions and prerequisite review still govern any separate execution.

        Optionally supply up to eight distinct repository-relative file prerequisites
        with caller-declared expected_sha256 values. Null means the expected identity
        is unknown, not that a new baseline should be inferred. A mismatch or an
        uncheckable file withholds all bound_argv. Matching file bytes do not prove
        compatibility, complete prerequisites or a disposable boundary. Omitted
        conditions remain explicitly unchecked. No file contents are returned.
        """
        return await invoke(
            "bind",
            service.bind,
            project,
            refs,
            source_snapshot_sha256,
            draft,
            bindings,
            file_prerequisites,
        )

    for function, idempotent, open_world in (
        (propose_procedure, False, True),
        (bind_procedure, True, False),
    ):
        server.add_tool(
            function,
            structured_output=True,
            annotations=ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=idempotent,
                open_world_hint=open_world,
            ),
        )
        tool = server._tool_manager.get_tool(function.__name__)
        metadata = tool.fn_metadata
        tool.fn_metadata = _ProcedureMetadata(
            arg_model=metadata.arg_model,
            output_schema=metadata.output_schema,
            output_model=metadata.output_model,
            wrap_output=metadata.wrap_output,
        )
        tool.parameters["additionalProperties"] = False
        tool.parameters["properties"]["project"]["enum"] = sorted(service.projects)
