from __future__ import annotations

import dataclasses

from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner


@dataclasses.dataclass
class _Result(code_action.RunActionResult):
    text: str = ""

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Result):
            self.text += other.text


@dataclasses.dataclass
class _Partial(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _Partial):
            self.text += other.text


class _Plain(
    code_action.Action[
        code_action.RunActionPayload, code_action.RunActionContext, _Result
    ]
):
    PAYLOAD_TYPE = code_action.RunActionPayload
    RESULT_TYPE = _Result


class _DeclaresOwn(
    code_action.Action[
        code_action.RunActionPayload, code_action.RunActionContext, _Result
    ]
):
    PAYLOAD_TYPE = code_action.RunActionPayload
    RESULT_TYPE = _Result
    PARTIAL_RESULT_TYPE = _Partial


class _Base(
    code_action.Action[
        code_action.RunActionPayload, code_action.RunActionContext, _Result
    ]
):
    PAYLOAD_TYPE = code_action.RunActionPayload
    RESULT_TYPE = _Result
    PARTIAL_RESULT_TYPE = _Partial


class _Child(_Base):
    pass


def test_partial_result_type_cases() -> None:
    """PARTIAL_RESULT_TYPE distinguishes declared, inherited and absent cases."""
    assert _Plain.PARTIAL_RESULT_TYPE is None
    assert _DeclaresOwn.PARTIAL_RESULT_TYPE is _Partial
    # Inherited attribute counts as declared (RT7).
    assert _Child.PARTIAL_RESULT_TYPE is _Partial


def test_action_ref_from_type_sets_partial_type() -> None:
    """ActionRef.from_type carries the separate partial type when declared."""
    ref = iprojectactionrunner.ActionRef.from_type(_DeclaresOwn)
    assert ref.partial_result_type is _Partial
    assert ref.result_type is _Result
    plain = iprojectactionrunner.ActionRef.from_type(_Plain)
    assert plain.partial_result_type is None


def test_run_action_partial_result_is_not_a_result() -> None:
    """Partial base is a distinct dataclass without coverage joining."""
    assert not issubclass(
        code_action.RunActionPartialResult, code_action.RunActionResult
    )
    assert [
        f.name for f in dataclasses.fields(code_action.RunActionPartialResult)
    ] == []
    partial = _Partial(text="x")
    partial.update(_Partial(text="y"))
    assert partial.text == "xy"
    base = code_action.RunActionPartialResult()
    try:
        base.update(code_action.RunActionPartialResult())
    except NotImplementedError:
        pass
    else:
        raise AssertionError("base update must raise NotImplementedError")
