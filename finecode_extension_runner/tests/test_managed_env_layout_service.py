"""ER ManagedEnvLayout service: refusal parity, probe/verify, DI binding."""

from __future__ import annotations

import dataclasses
import os
import pathlib

import pytest
from finecode_common import cache_reuse, env_layout
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    iextensionrunnerinfoprovider,
    imanagedenvlayout,
)
from finecode_extension_api.interfaces.imanagedenvlayout import IManagedEnvLayout

from finecode_extension_runner.impls import (
    extension_runner_info_provider,
    managed_env_layout,
)
from finecode_extension_runner.testing import handler_test_session


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_managed(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    _write(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
    )
    _write(
        source / ".git" / "finecode" / "managed-workspace.toml",
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
    )
    return {"wrapper": wrapper, "source": source}


def _flag_only(tmp_path: pathlib.Path) -> pathlib.Path:
    source = tmp_path / "flagonly" / "source"
    _write(
        source / ".git" / "finecode" / "managed-workspace.toml",
        "format_version = 1\nlayout_file = 'x.toml'\n",
    )
    return source


def _layout_only(tmp_path: pathlib.Path) -> pathlib.Path:
    wrapper = tmp_path / "layoutonly"
    source = wrapper / "source"
    source.mkdir(parents=True)
    _write(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
    )
    return source


CASES = [
    "flag-without-layout",
    "layout-without-flag",
    "declaration-mismatch",
    "git-not-directory",
    "envs-root-out-of-bounds",
    "layout-malformed",
    "seen-at-other-path",
]


def _fixture_for_case(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> pathlib.Path:
    if case == "flag-without-layout":
        return _flag_only(tmp_path)
    if case == "layout-without-flag":
        return _layout_only(tmp_path)
    parts = _make_managed(tmp_path)
    source = parts["source"]
    wrapper = parts["wrapper"]
    layout_file = wrapper / "finecode-layout.toml"
    if case == "declaration-mismatch":
        _write(
            source / ".git" / "finecode" / "managed-workspace.toml",
            "format_version = 1\nlayout_file = 'other.toml'\n",
        )
    elif case == "git-not-directory":
        real_is_dir = pathlib.Path.is_dir

        def _fake_is_dir(self: pathlib.Path) -> bool:
            if self == source.resolve() / ".git":
                return False
            return real_is_dir(self)

        monkeypatch.setattr(pathlib.Path, "is_dir", _fake_is_dir)
    elif case == "envs-root-out-of-bounds":
        _write(
            layout_file,
            "format_version = 1\nsource_root = 'source'\n"
            "envs_root = 'source/envs'\nmounted_at = '{}'\n".format(
                wrapper.resolve().as_posix()
            ),
        )
    elif case == "layout-malformed":
        _write(
            layout_file,
            "format_version = 1\nsource_root = 'source'\n"
            "envs_root = 'envs'\nmounted_at = '{}'\nextra = 1\n".format(
                wrapper.resolve().as_posix()
            ),
        )
    elif case == "seen-at-other-path":
        _write(
            layout_file,
            "format_version = 1\nsource_root = 'source'\n"
            "envs_root = 'envs'\nmounted_at = '/elsewhere/wrapper'\n",
        )
    return source


@pytest.mark.parametrize("case", CASES)
def test_refusal_pair_matches_resolver(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Each refusal case reports the same pair as the resolver."""
    target = _fixture_for_case(tmp_path, monkeypatch, case)
    try:
        env_layout.find_layout(target)
    except env_layout.DeclarationRefused as expected:
        assert expected.case == case
        expected_pair = (expected.case, expected.message)
    else:  # pragma: no cover
        raise AssertionError(f"expected DeclarationRefused for {case}")
    svc = managed_env_layout.ManagedEnvLayout()
    with pytest.raises(imanagedenvlayout.LayoutDeclarationRefusedError) as exc_info:
        svc.is_managed(target)
    assert (exc_info.value.case, exc_info.value.message) == expected_pair
    assert str(exc_info.value) == f"{expected_pair[0]}: {expected_pair[1]}"


def test_is_managed_true_and_false_for_other_directory(
    tmp_path: pathlib.Path,
) -> None:
    """is_managed answers for the named directory, not the session project."""
    parts = _make_managed(tmp_path)
    svc = managed_env_layout.ManagedEnvLayout()
    assert svc.is_managed(parts["source"]) is True
    assert svc.is_managed(tmp_path / "plain") is False


def _make_fake_install(
    tmp_path: pathlib.Path, *, link: bool = True
) -> tuple[pathlib.Path, pathlib.Path]:
    cache = tmp_path / "cache"
    archive_file = cache / "archive-v0" / "ab12" / "pkg" / "__init__.py"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_bytes(b"payload")
    dist = "pkg-1.0.dist-info"
    (cache / "archive-v0" / "ab12" / dist).mkdir(parents=True, exist_ok=True)
    (cache / "archive-v0" / "ab12" / dist / "RECORD").write_text(
        "pkg/__init__.py,,\n", encoding="utf-8"
    )
    env = tmp_path / "env"
    site = env / "lib" / "python3.11" / "site-packages"
    installed = site / "pkg" / "__init__.py"
    installed.parent.mkdir(parents=True, exist_ok=True)
    if link:
        installed.write_bytes(b"tmp")
        os.unlink(installed)
        os.link(archive_file, installed)
    else:
        installed.write_bytes(b"payload")
    (site / dist).mkdir(parents=True, exist_ok=True)
    (site / dist / "RECORD").write_text("pkg/__init__.py,,\n", encoding="utf-8")
    return cache, env


async def test_probe_pass_and_missing_cache_dir(tmp_path: pathlib.Path) -> None:
    svc = managed_env_layout.ManagedEnvLayout()
    cache, env = _make_fake_install(tmp_path, link=True)
    await svc.probe_cache_link(cache_dir=cache, env_dir=env)
    with pytest.raises(imanagedenvlayout.CacheReuseUnprovenError) as exc_info:
        await svc.probe_cache_link(cache_dir=tmp_path / "no-cache", env_dir=env)
    assert exc_info.value.condition == "cache-dir-missing"
    assert str(tmp_path / "no-cache") in exc_info.value.message


async def test_verify_copied_payload_fails(tmp_path: pathlib.Path) -> None:
    svc = managed_env_layout.ManagedEnvLayout()
    cache, env = _make_fake_install(tmp_path, link=False)
    with pytest.raises(imanagedenvlayout.CacheReuseUnprovenError) as exc_info:
        await svc.verify_cache_reuse(cache_dir=cache, env_dir=env)
    assert exc_info.value.condition == "payload-copied"


async def test_service_is_bound_in_handler_session(tmp_path: pathlib.Path) -> None:
    async with handler_test_session(project_dir=tmp_path, actions={}) as session:
        svc = await session.service(IManagedEnvLayout)
        assert isinstance(svc, managed_env_layout.ManagedEnvLayout)


@dataclasses.dataclass
class _Result(code_action.RunActionResult):
    def update(self, other: code_action.RunActionResult) -> None: ...


class _Context(code_action.RunActionContext[code_action.RunActionPayload]): ...


class _Action(code_action.Action[code_action.RunActionPayload, _Context, _Result]):
    PAYLOAD_TYPE = code_action.RunActionPayload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Result


_TARGET: pathlib.Path | None = None


class _ManagedProbeHandler(
    code_action.ActionHandler[_Action, code_action.ActionHandlerConfig]
):
    def __init__(self, managed_env_layout_svc: IManagedEnvLayout) -> None:
        self._layout = managed_env_layout_svc

    async def run(
        self, payload: code_action.RunActionPayload, run_context: _Context
    ) -> _Result:
        assert _TARGET is not None
        _ = self._layout.is_managed(_TARGET)
        return _Result()


async def test_uncaught_refusal_reaches_action_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that does not catch the refusal fails naming case and message."""
    global _TARGET
    target = _fixture_for_case(tmp_path, monkeypatch, "flag-without-layout")
    _TARGET = target
    try:
        expected: tuple[str, str]
        try:
            env_layout.find_layout(target)
        except env_layout.DeclarationRefused as exc:
            expected = (exc.case, exc.message)
        else:  # pragma: no cover
            raise AssertionError("expected refusal")
        actions = {
            "act": {
                "source": f"{_Action.__module__}.{_Action.__qualname__}",
                "handlers": [
                    {
                        "name": "probe",
                        "source": (
                            f"{_ManagedProbeHandler.__module__}"
                            f".{_ManagedProbeHandler.__qualname__}"
                        ),
                    }
                ],
            }
        }
        async with handler_test_session(
            project_dir=tmp_path / "session", actions=actions
        ) as session:
            with pytest.raises(Exception) as exc_info:
                _ = await session.run_action("act")
        assert f"{expected[0]}: {expected[1]}" in str(exc_info.value)
    finally:
        _TARGET = None


def test_provider_address_equals_env_address(tmp_path: pathlib.Path) -> None:
    """Provider venv path matches the resolver address, managed and unmanaged."""
    for checkout in (
        _make_managed(tmp_path)["source"],
        tmp_path / "plain-checkout",
    ):
        checkout.mkdir(parents=True, exist_ok=True)
        cache_dir = env_layout.env_address(checkout, "dev_no_runtime") / "cache"
        provider = extension_runner_info_provider.ExtensionRunnerInfoProvider(
            cache_dir_path_getter=lambda cache_dir=cache_dir: cache_dir,
            logger=None,  # type: ignore[arg-type]
            current_env_name_getter=lambda: "dev_workspace",
        )
        assert provider.get_venv_dir_path_of_env(
            "dev_workspace"
        ) == env_layout.env_address(checkout, "dev_workspace")
