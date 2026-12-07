"""Load-time validation for separate partial-result types.

A separate partial type is accepted only when it is a dataclass subclass of
RunActionPartialResult with its own update(), the result type stays a
RunActionResult, and the run context is not a scheduler context.
"""

from __future__ import annotations

import dataclasses

import pytest
from finecode_extension_api import code_action

from finecode_extension_runner import domain
from finecode_extension_runner._services import run_action as ra


@dataclasses.dataclass
class _Delta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        assert isinstance(other, _Delta)
        self.text += other.text


@dataclasses.dataclass
class _OtherDelta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        assert isinstance(other, _OtherDelta)
        self.text += other.text


@dataclasses.dataclass
class _Summary(code_action.RunActionResult):
    text: str = ""

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Summary):
            self.text += other.text


@dataclasses.dataclass
class _Payload(code_action.RunActionPayload):
    marker: str = ""


def _make_action_class(
    name: str,
    *,
    partial=None,
    result_type=_Summary,
    run_context_type=code_action.RunActionContext,
    parent=None,
) -> type:
    namespace: dict = {
        "PAYLOAD_TYPE": _Payload,
        "RESULT_TYPE": result_type,
        "RUN_CONTEXT_TYPE": run_context_type,
    }
    if partial != "absent":
        namespace["PARTIAL_RESULT_TYPE"] = partial
    if parent is not None:
        namespace["PARENT_ACTION"] = parent
    return type(name, (code_action.Action,), namespace)


def _exec_info_for(cls: type, monkeypatch: pytest.MonkeyPatch) -> domain.ActionExecInfo:
    source = f"testmod.{cls.__name__}"
    monkeypatch.setattr(
        ra.run_utils,
        "import_module_member_by_source_str",
        lambda _s: cls,
    )
    decl = domain.ActionDeclaration(name="a", config={}, handlers=[], source=source)
    return ra.create_action_exec_info(decl)


def test_valid_separate_type_loads(monkeypatch) -> None:
    """A well-formed separate type loads and is recorded on exec info."""
    cls = _make_action_class("ValidA", partial=_Delta)
    info = _exec_info_for(cls, monkeypatch)
    assert info.partial_result_type is _Delta


def test_result_type_as_partial_fails(monkeypatch) -> None:
    """RESULT_TYPE is not a valid partial type; partials of RESULT_TYPE use None."""
    cls = _make_action_class("SameT", partial=_Summary)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.SameT" in str(exc.value.message)
    assert "_Summary" in str(exc.value.message)


def test_non_dataclass_partial_fails(monkeypatch) -> None:
    """A partial type must be a dataclass; the error names action and type."""

    class _Plain(code_action.RunActionPartialResult):
        def update(self, other) -> None: ...

    cls = _make_action_class("BadPlain", partial=_Plain)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.BadPlain" in str(exc.value.message)
    assert "_Plain" in str(exc.value.message)


def test_partial_subclassing_result_fails(monkeypatch) -> None:
    """A partial type must not subclass RunActionResult."""

    @dataclasses.dataclass
    class _Both(_Summary, code_action.RunActionPartialResult):
        def update(self, other) -> None: ...

    cls = _make_action_class("BadBoth", partial=_Both)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.BadBoth" in str(exc.value.message)
    assert "_Both" in str(exc.value.message)


def test_non_partial_type_fails(monkeypatch) -> None:
    """A type outside the partial hierarchy is rejected, naming both."""

    @dataclasses.dataclass
    class _NotPartial:
        text: str = ""

    cls = _make_action_class("BadOther", partial=_NotPartial)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.BadOther" in str(exc.value.message)
    assert "_NotPartial" in str(exc.value.message)


def test_result_type_must_not_be_partial(monkeypatch) -> None:
    """RESULT_TYPE stays a RunActionResult even for separate-type actions."""

    @dataclasses.dataclass
    class _BadResult(code_action.RunActionPartialResult):
        text: str = ""

        def update(self, other) -> None:
            self.text += getattr(other, "text", "")

    cls = _make_action_class("BadResult", partial=_Delta, result_type=_BadResult)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.BadResult" in str(exc.value.message)
    assert "_BadResult" in str(exc.value.message)


def test_missing_update_fails_and_inherited_update_loads(monkeypatch) -> None:
    """The partial type needs its own update(); an inherited one is enough."""

    @dataclasses.dataclass
    class _NoUpdate(code_action.RunActionPartialResult):
        text: str = ""

    cls = _make_action_class("NoUpdateA", partial=_NoUpdate)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.NoUpdateA" in str(exc.value.message)
    assert "_NoUpdate" in str(exc.value.message)

    @dataclasses.dataclass
    class _Child(_Delta):
        extra: str = ""

    cls2 = _make_action_class("InheritedA", partial=_Child)
    info = _exec_info_for(cls2, monkeypatch)
    assert info.partial_result_type is _Child


def test_scheduler_context_refused(monkeypatch) -> None:
    """Separate-type actions cannot use the scheduler context."""
    cls = _make_action_class(
        "SchedA",
        partial=_Delta,
        run_context_type=code_action.RunActionWithPartialResultsContext,
    )
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(cls, monkeypatch)
    assert "testmod.SchedA" in str(exc.value.message)


def test_subaction_pairs(monkeypatch) -> None:
    """Parent/child separate types must nest; mismatches name both types."""
    parent = _make_action_class("ParentP", partial=_Delta)
    child_same = _make_action_class("ChildSame", partial=_Delta, parent=parent)

    @dataclasses.dataclass
    class _ChildDelta(_Delta):
        extra: str = ""

    child_sub = _make_action_class("ChildSub", partial=_ChildDelta, parent=parent)
    # D2.G3/G4: same type and subclass load.
    assert _exec_info_for(child_same, monkeypatch).partial_result_type is _Delta
    assert _exec_info_for(child_sub, monkeypatch).partial_result_type is _ChildDelta

    # D2.G2: child without a type under a separate parent fails naming both.
    child_none = _make_action_class("ChildNone", partial=None, parent=parent)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(child_none, monkeypatch)
    assert "_Delta" in str(exc.value.message)

    # D2.G5: unrelated type fails.
    child_other = _make_action_class("ChildOther", partial=_OtherDelta, parent=parent)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(child_other, monkeypatch)
    assert "_Delta" in str(exc.value.message)
    assert "_OtherDelta" in str(exc.value.message)

    # Parent subclass of child fails: child base, parent subclass.
    parent_with_sub = _make_action_class("ParentWithSub", partial=_ChildDelta)
    child_with_base = _make_action_class(
        "ChildWithBase", partial=_Delta, parent=parent_with_sub
    )
    with pytest.raises(ra.ActionFailedException):
        _exec_info_for(child_with_base, monkeypatch)

    # Inherited attribute names the defining class.
    base_with = _make_action_class("BaseWith", partial=_Delta)
    heir = type("Heir", (base_with,), {})
    child_heir = _make_action_class("ChildHeir", partial=_OtherDelta, parent=heir)
    with pytest.raises(ra.ActionFailedException) as exc:
        _exec_info_for(child_heir, monkeypatch)
    assert "BaseWith" in str(exc.value.message)

    # Neither side separate loads as today (cold and cached agree).
    plain_parent = _make_action_class("PlainParent", partial=None)
    plain_child = _make_action_class("PlainChild", partial=None, parent=plain_parent)
    info = _exec_info_for(plain_child, monkeypatch)
    assert info.partial_result_type is None
