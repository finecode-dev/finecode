"""The Hub's own operation catalogue."""

from __future__ import annotations

from .api_types import OperationScope
from .engine import OperationCatalogue, OperationSpec, run_status
from .records import IfServerDies


def release_catalogue() -> OperationCatalogue:
    """The operations this release serves."""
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
            )
        ]
    )
