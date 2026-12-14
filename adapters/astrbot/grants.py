"""Dashboard source policies for startup and module changes."""

from ...core.contracts.administration import AdminOperation


def _merge_resources(*policies):
    """Union only trusted server-selected resource maps."""
    merged = {}
    for policy in policies:
        for target, names in policy.items():
            merged[target] = frozenset(merged.get(target, ())) | frozenset(names)
    return merged


def register_ordinary(core):
    return core.admin_authorization.register_source(
        "astrbot-dashboard",
        resources=_merge_resources(
            core.admin_operations.ordinary_resources(),
            core.admin_operations.legacy_config_resources(),
        ),
        operations={
            AdminOperation.READ_CONFIG,
            AdminOperation.UPDATE_CONFIG,
            AdminOperation.RECOVER_CONFIG,
        },
    )


def register_modules(core, resources):
    return core.admin_authorization.register_source(
        "astrbot-dashboard-modules",
        resources=resources,
        operations={
            AdminOperation.LIST_MODULES,
            AdminOperation.SET_ENABLED,
            AdminOperation.UNLOAD_MODULE,
        },
    )


def register_credentials(core):
    resources = core.admin_operations.credential_resources()
    if not resources:
        return None
    return core.admin_authorization.register_source(
        "astrbot-dashboard-source-credentials",
        resources=resources,
        operations={AdminOperation.READ_CONFIG, AdminOperation.UPDATE_CONFIG},
    )
