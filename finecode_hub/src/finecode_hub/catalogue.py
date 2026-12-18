"""The Hub's own operation catalogue."""

from __future__ import annotations

import os
import pwd
from pathlib import Path

from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.boundaries.engine import ContainerEngine
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.services import ProductServices
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.runner import HubGit

from .api_types import OperationScope
from .engine import OperationCatalogue, OperationSpec, run_status
from .paths import HubPaths, server_environment
from .products import ops as product_ops
from .records import IfServerDies


def release_catalogue(
    paths: HubPaths, *, container_engine: ContainerEngine | None = None
) -> OperationCatalogue:
    """The operations this release serves, closed over the install."""
    # Owner-only from the start: makedirs applies its mode to the leaf
    # alone, so each missing level is created with mode 0700 itself.
    # ensure_state_dir rightly refuses anything else at startup.
    for directory in (paths.state_dir, paths.repositories_dir):
        if os.path.islink(directory):
            raise HubRefusal(
                ReasonName.STATE_DIR_UNSAFE,
                f"State directory entry is a symlink: {directory}",
                path=str(directory),
            )
        if not directory.exists():
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                os.chmod(directory, 0o700)
    boundary_engine = (
        container_engine
        if container_engine is not None
        else DockerEngine.for_server(paths)
    )
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    git = HubGit(
        paths.repositories_dir,
        environment=server_environment(paths),
        user_home=home,
    )
    return OperationCatalogue(
        [
            OperationSpec(
                name="status",
                scope=OperationScope.QUERY,
                time_bound_s=60.0,
                if_server_dies=IfServerDies.DISCARDED,
                may_clear=lambda state: False,
                requires_registered_product=False,
                exempt_from_ownership=True,
                allowed_outside_version_range=True,
                initial_workspace_exclusion=False,
                run=run_status,
            ),
            product_ops.propose_registration_spec(paths, git, home),
            product_ops.register_product_spec(paths, git),
            product_ops.reconfirm_product_spec(paths, git),
            product_ops.set_credentials_spec(paths),
            product_ops.record_supported_range_spec(paths),
            product_ops.set_otel_spec(paths),
            product_ops.unregister_product_spec(
                paths, boundary_engine, services=ProductServices(paths, boundary_engine)
            ),
            product_ops.move_ownership_spec(paths),
            product_ops.propose_layout_spec(paths),
            *boundary_specs(paths, boundary_engine),
        ]
    )
