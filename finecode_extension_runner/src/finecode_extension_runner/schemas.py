from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from finecode_extension_api import code_action


@dataclass
class BaseSchema:
    def to_dict(self):
        return asdict(self)


@dataclass
class ActionHandler(BaseSchema):
    name: str
    source: str | None = None
    config: dict[str, Any] | None = None
    env: str | None = None


@dataclass
class Action(BaseSchema):
    name: str
    handlers: list[ActionHandler]
    source: str | None = None
    config: dict[str, Any] | None = None


@dataclass
class ServiceDeclaration(BaseSchema):
    interface: str
    # `None` for a config-only entry, which carries config for a binding an
    # activator owns and registers nothing itself (ADR-0070).
    source: str | None = None
    config: dict[str, Any] | None = None


@dataclass
class UpdateConfigRequest(BaseSchema):
    working_dir: Path
    project_name: str
    project_def_path: Path
    actions: dict[str, Action]
    action_handler_configs: dict[str, dict[str, Any]]
    services: list[ServiceDeclaration] = field(default_factory=list)
    # Service config overrides keyed by derived alias, forwarded verbatim by the
    # WM and matched against bindings here (ADR-0070).
    service_config_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    # If provided, eagerly instantiate these handlers after config update.
    # Keys are action names, values are lists of handler names within that action.
    # None means no eager initialization (lazy, on first use).
    handlers_to_initialize: dict[str, list[str]] | None = None


@dataclass
class UpdateConfigResponse(BaseSchema): ...


@dataclass
class PartialTypeCheck(BaseSchema):
    # The parent's expectation for the child's PARTIAL_RESULT_TYPE: the
    # qualified name of a class in the child's declared type's MRO, or None
    # when the parent expects a result-typed action.
    expected: str | None


# Final outcome of a separate-partial-type run: "stop" = a handler stopped
# with a final value, "returned" = handlers returned a result, "none" = no
# final value (result_by_format is {}; the WM decides how to treat it).
FinalOutcomeKind = Literal["stop", "returned", "none"]


@dataclass
class RunActionRequest(BaseSchema):
    action_name: str
    params: dict[str, Any]


@dataclass
class RunActionOptions(BaseSchema):
    run_id: str
    meta: code_action.RunActionMeta
    partial_result_token: int | str | None = None
    progress_token: int | str | None = None
    result_formats: list[Literal["json", "string"]] = field(
        default_factory=lambda: ["json"]
    )
    caller_kwargs: dict | None = None
    traceparent: str | None = None
    # Sent by a parent ER and checked before any handler
    # runs; None means no check.
    partial_type_check: PartialTypeCheck | None = None


@dataclass
class RunActionResponse(BaseSchema):
    return_code: int
    # result can be empty(=None) e.g. if it was sent as a list of partial results
    result_by_format: dict[str, dict[str, Any] | str] | None
    # True when the action declares PARTIAL_RESULT_TYPE; final_outcome is set
    # only then.
    separate_partial_type: bool = False
    final_outcome: FinalOutcomeKind | None = None


@dataclass
class RunHandlersRequest(BaseSchema):
    action_name: str
    handler_names: list[str]
    params: dict[str, Any] = field(default_factory=dict)
    previous_result: dict[str, Any] | None = None
    previous_context: dict[str, Any] | None = None
    caller_kwargs: dict | None = None


@dataclass
class RunHandlersResponse(BaseSchema):
    return_code: int
    # serialized RunActionResult for context chaining to the next segment
    result: dict[str, Any]
    # formatted output; empty for intermediate segments
    result_by_format: dict[str, dict[str, Any] | str]
    # serialized STATE_TYPE for context chaining to the next segment
    context: dict[str, Any] | None = None
    # True when the action declares PARTIAL_RESULT_TYPE; final_outcome is set
    # only then.
    separate_partial_type: bool = False
    final_outcome: FinalOutcomeKind | None = None
