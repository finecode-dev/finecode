from __future__ import annotations

import dataclasses
import enum
import typing
from pathlib import Path

from finecode_extension_api import code_action, service

from finecode_extension_runner.impls import process_executor as process_executor_impl


class ActionDeclaration:
    def __init__(
        self,
        name: str,
        config: dict[str, typing.Any],
        handlers: list[ActionHandlerDeclaration],
        source: str,
    ) -> None:
        self.name: str = name
        self.config: dict[str, typing.Any] = config
        self.handlers: list[ActionHandlerDeclaration] = handlers
        self.source: str = source


class ActionHandlerDeclaration:
    def __init__(
        self,
        name: str,
        source: str,
        config: dict[str, typing.Any],
        env: str | None = None,
    ) -> None:
        self.name = name
        self.source = source
        self.config = config
        self.env = env


class Project:
    def __init__(
        self,
        name: str,
        dir_path: Path,
        def_path: Path,
        actions: dict[str, ActionDeclaration],
        action_handler_configs: dict[str, dict[str, typing.Any]],
    ) -> None:
        self.name = name
        self.dir_path = dir_path
        self.def_path = def_path
        self.actions = actions
        self.action_handler_configs = action_handler_configs

    def __str__(self) -> str:
        return f'Project(name="{self.name}", dir_path="{self.dir_path}")'


class ActionExecInfo:
    def __init__(
        self,
        payload_type: type[code_action.RunActionPayload] | None,
        run_context_type: type[code_action.RunActionContext] | None,
        result_type: type[code_action.RunActionResult] | None = None,
        handler_execution: code_action.HandlerExecution = code_action.HandlerExecution.SEQUENTIAL,
        partial_result_type: type[code_action.RunActionPartialResult] | None = None,
    ) -> None:
        self.payload_type: type[code_action.RunActionPayload] | None = payload_type
        self.run_context_type: type[code_action.RunActionContext] | None = (
            run_context_type
        )
        self.result_type: type[code_action.RunActionResult] | None = result_type
        self.handler_execution: code_action.HandlerExecution = handler_execution
        self.partial_result_type: type[code_action.RunActionPartialResult] | None = (
            partial_result_type
        )
        # instantiation of process executor impl is cheap. To avoid analyzing all
        # action handlers and checking whether they need process executor, just
        # instantiate here. It will be started only if handlers need it.
        self.process_executor = process_executor_impl.ProcessExecutor()


class ActionHandlerExecInfo:
    def __init__(self) -> None:
        self.lifecycle: code_action.ActionHandlerLifecycle | None = None
        self.status: ActionHandlerExecInfoStatus = ActionHandlerExecInfoStatus.CREATED


class ActionHandlerExecInfoStatus(enum.Enum):
    CREATED = enum.auto()
    INITIALIZED = enum.auto()
    SHUTDOWN = enum.auto()


@dataclasses.dataclass
class ActionCache:
    exec_info: ActionExecInfo | None = None
    handler_cache_by_name: dict[str, ActionHandlerCache] = dataclasses.field(
        default_factory=dict
    )


@dataclasses.dataclass
class ActionHandlerCache:
    # set all values by default to None and cache will be filled step-by-step if step
    # was successful
    instance: code_action.ActionHandler | None = None
    exec_info: ActionHandlerExecInfo | None = None
    used_services: list[service.Service] | None = None


class TextDocumentInfo:
    def __init__(self, uri: str, version: str, text: str) -> None:
        self.uri = uri
        self.version = version
        self.text = text

    def __str__(self) -> str:
        return (
            f'TextDocumentInfo(uri="{self.uri}", version="{self.version}",'
            f' text="{self.text}")'
        )


class TextDocumentNotOpened(Exception): ...


class PartialResult(typing.NamedTuple):
    token: int | str
    value: typing.Any


@dataclasses.dataclass
class RunningServiceInfo:
    used_by: list[code_action.ActionHandler]
