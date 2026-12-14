"""Run explicit Dashboard module operations under the caller's live request fence."""

import asyncio
import sys
from time import monotonic, time

from ...core.contracts.administration import AdminAuthorizationDenied
from .web_public import WebPublicRejected


async def job(
    action, data, *, current_core, permitted, core, binding, subject, current, check
):
    import base64

    from ...services.extension_permissions import plain
    from ...yomihime_game_link_sdk.jobs import JobRequest

    identity = {"owner", "page", "runtime_id", "module_epoch", "page_session"}

    def guard():
        if (
            not current()
            or core is not current_core()
            or not core.registry.is_active(
                core.registry.snapshot().module(binding.owner)
            )
        ):
            return False
        identity_now = core.lifecycle.current_identity(binding.owner)
        return (
            identity_now is not None
            and identity_now.runtime_id == binding.runtime_id
            and identity_now.module_epoch == binding.module_epoch
            and permitted(
                binding.owner,
                core.registry.snapshot().module(binding.owner).manifest,
            )
        )

    bound = await core.jobs.for_dashboard(
        subject=subject, module_id=binding.owner, current=guard
    )
    if action == "module-job-submit":
        if (
            set(data) - identity - {"request"}
            or type(data.get("request")) is not dict
            or set(data["request"]) - {"handler_id", "parameters", "idempotency_key"}
        ):
            raise ValueError("invalid job request")
        result = await bound.submit(JobRequest(**data["request"]))
    elif action in {"module-job-status", "module-job-resource"}:
        required = {"job_id", "asset_id"} if action.endswith("resource") else {"job_id"}
        if set(data) != identity | required:
            raise ValueError("invalid job selector")
        if action.endswith("resource"):
            mime, content = await bound.read_result_asset(
                data["job_id"], data["asset_id"]
            )
            result = {
                "media_type": mime,
                "base64": base64.b64encode(content).decode("ascii"),
            }
        else:
            result = await bound.status(data["job_id"])
    elif action == "module-job-result":
        if (
            set(data) - identity - {"job_id", "cursor", "page_size"}
            or "job_id" not in data
        ):
            raise ValueError("invalid job result selector")
        result = await bound.result(
            data["job_id"],
            cursor=data.get("cursor"),
            page_size=data.get("page_size", 20),
        )
    elif action in {"module-job-cancel", "module-job-retry"}:
        if set(data) != identity | {"job_id", "expected_revision"}:
            raise ValueError("invalid job mutation")
        method = bound.cancel if action.endswith("cancel") else bound.retry
        result = await method(
            data["job_id"], expected_revision=data["expected_revision"]
        )
    else:
        raise ValueError("unknown job operation")
    await check(binding.owner, binding.page, binding.module_epoch, action)
    return plain(result)


async def invoke(
    action,
    data,
    *,
    validator_for,
    generation,
    invoke_public_web,
    core,
    binding,
    raw,
    expiry,
    bearer,
    current,
    check,
):
    """A Dashboard page grant, never the optional external-origin ingress."""
    from .web_public import page_invocation

    identity = {"owner", "page", "runtime_id", "module_epoch", "page_session"}
    if set(data) != identity | {"capability_id", "parameters"}:
        raise ValueError("invalid module query")
    try:
        owner, page, capability, parameters = page_invocation(data)
    except WebPublicRejected:
        raise ValueError("invalid module query") from None
    declared = next(
        item
        for item in core.registry.snapshot().module(binding.owner).manifest.pages
        if item.route_id == binding.page
    )
    if capability != declared.capability_id or not current():
        raise AdminAuthorizationDenied
    validator = validator_for()
    if validator is None:
        raise AdminAuthorizationDenied
    connected = True

    def live():
        return connected and current()

    endpoint = (owner, page, capability)
    try:
        ticket = validator.begin(endpoint, bearer, expiry, current=live)
    except WebPublicRejected:
        if not live():
            raise AdminAuthorizationDenied from None
        raise RuntimeError("module query unavailable") from None
    try:
        facts = validator.deadline_facts(ticket)
        route = validator.route_for(ticket, endpoint)
        state = (validator, ticket, core, generation(), facts)
        task = asyncio.current_task()
        watcher_stop = False

        async def disconnect():
            nonlocal connected
            while not watcher_stop:
                disconnected = await raw.is_disconnected()
                if watcher_stop:
                    return
                if disconnected:
                    connected = False
                    task.cancel()
                    return
                await asyncio.sleep(0.02)

        def fence():
            if (
                not live()
                or validator is not validator_for()
                or facts[0] <= monotonic()
                or facts[1] <= time()
            ):
                raise AdminAuthorizationDenied
            try:
                validator.require_route_current(endpoint, route)
            except WebPublicRejected:
                raise AdminAuthorizationDenied from None

        watcher = asyncio.create_task(disconnect(), name="ygl:module-invoke-disconnect")
        try:
            result = await asyncio.wait_for(
                invoke_public_web(
                    state, endpoint, parameters, images=action == "module-preview"
                ),
                timeout=max(0, validator.remaining(ticket)),
            )
            await check(binding.owner, binding.page, binding.module_epoch, action)
            fence()
            return result
        except WebPublicRejected as error:
            fence()
            if error.args == ("request_rejected",):
                raise ValueError("invalid module query") from None
            raise RuntimeError("module query unavailable") from None
        finally:
            primary_error = sys.exception()
            watcher_stop = True
            cancellation_pending = False
            watcher_error = None
            try:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    cancellation_pending = task.cancelling() > 0
                except Exception as error:
                    watcher_error = error
                cancellation_pending = cancellation_pending or task.cancelling() > 0
                if not cancellation_pending and not isinstance(
                    primary_error, asyncio.CancelledError
                ):
                    fence()
                    if primary_error is None and watcher_error is not None:
                        raise watcher_error
            finally:
                validator.revoke(ticket)
            if cancellation_pending and not isinstance(
                primary_error, asyncio.CancelledError
            ):
                raise asyncio.CancelledError
    except WebPublicRejected:
        if not live():
            raise AdminAuthorizationDenied from None
        raise RuntimeError("module query unavailable") from None
    finally:
        validator.revoke(ticket)
