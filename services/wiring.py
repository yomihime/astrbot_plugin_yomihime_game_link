"""Build immutable policies and repositories. CoreRuntime owns their lifetimes."""

from __future__ import annotations

from types import MappingProxyType

from ..core.contracts.validation_boundary import validate_contract
from ..core.policy import supports_public_read_only
from ..core.ports import SubscriptionGateBinding
from ..infrastructure.sqlite.repositories import SQLiteRepositories
from ..yomihime_game_link_sdk.contexts import InvocationOrigin
from ..yomihime_game_link_sdk.services import ConfigTarget
from .b04_runtime import B04Repositories
from .module_services import RegistryRegistrationLookup


def execution_budgets(
    bundled_manifests,
    external_timeout_manifests,
    *,
    command_timeout,
    capability_timeouts,
    collector_timeouts,
):
    from ..core.invocation_budget import (
        InvocationBudgetPolicy,
        freeze_execution_timeouts,
    )

    capability_timeouts = freeze_execution_timeouts(
        capability_timeouts,
        targets={
            (owner, item.capability_id)
            for owner, manifest in bundled_manifests.items()
            for item in manifest.capabilities
        }
        | {
            (owner, item.capability_id)
            for owner, manifest in external_timeout_manifests.items()
            for item in manifest.capabilities
            if supports_public_read_only(item)
            and InvocationOrigin.WEB_PUBLIC in item.effective_origins
        },
    )
    collector_timeouts = freeze_execution_timeouts(
        collector_timeouts,
        targets={
            (owner, item.collector_id)
            for owner, manifest in bundled_manifests.items()
            for item in manifest.schedules
        },
    )
    return InvocationBudgetPolicy(
        command_timeout, capability_timeouts
    ), collector_timeouts


def subscription_bindings(config_principal_id, subscription_gates):
    execution_gate_bindings = MappingProxyType(
        {
            module_id: SubscriptionGateBinding(
                validate_contract(ConfigTarget(config_principal_id, module_id)),
                gate.field,
                *module_id.split("/", 1),
            )
            for module_id, gate in subscription_gates.items()
        }
    )
    fields = MappingProxyType(
        {
            binding.target: (binding.field,)
            for binding in execution_gate_bindings.values()
        }
    )
    return fields, execution_gate_bindings


def repositories(
    database,
    registry,
    *,
    file_store,
    secret_store,
    gate_fields,
    execution_gate_bindings,
    utc_clock,
):
    lookup = RegistryRegistrationLookup(registry)
    main = SQLiteRepositories(
        database,
        lookup,
        file_store=file_store,
        secret_store=secret_store,
        subscription_gate_fields=gate_fields,
        config_clock=utc_clock,
    )
    subscriptions = B04Repositories(
        database,
        utc_clock=utc_clock,
        subscription_gate_bindings=execution_gate_bindings,
    )
    return main, subscriptions
