"""Recover absent plugin imports using AstrBot's own installation policy."""

from __future__ import annotations

import importlib
import sys
from importlib.util import find_spec

# The host imports the thin Star before it can see runtime imports. Only these
# declared distributions may be requested, never an exception's module name.
RUNTIME_REQUIREMENTS = {
    "aiohttp": "aiohttp>=3.12",
    "yarl": "yarl",
    "cryptography": "cryptography>=2.6",
    "icalendar": "icalendar>=7",
    "dateutil": "python-dateutil>=2.7",
    "tzdata": "tzdata",
    "PIL": "Pillow>=9.1",
    "resvg_py": "resvg_py>=0.1.6",
    "qrcode": "qrcode",
}
_CALENDAR = (RUNTIME_REQUIREMENTS["icalendar"], RUNTIME_REQUIREMENTS["dateutil"])
_SVG = (RUNTIME_REQUIREMENTS["resvg_py"],)
_FEATURE_WAIT_SECONDS = 15


def missing_requirements():
    """Probe top-level names without executing native or feature modules."""
    return tuple(
        spec
        for name, spec in RUNTIME_REQUIREMENTS.items()
        if sys.modules.get(name) is None and find_spec(name) is None
    )


async def restore_requirements(generation, requirements, logger):
    # Use only the fixed specs present in this generation's verified metadata.
    declared = {line.strip() for line in requirements.decode("utf-8-sig").splitlines()}
    missing = [spec for spec in missing_requirements() if spec in declared]
    if not missing:
        return
    logger.info("游戏连结正在通过 AstrBot 补装缺失依赖（%s）。", ", ".join(missing))
    required = [spec for spec in missing if spec not in _CALENDAR + _SVG]
    if required:
        await generation.install_dependencies(
            _install(generation, (required,), logger), timeout=None
        )
    # pip resolves a request as a unit. A missing native SVG wheel must not
    # roll back calendar recovery, or prevent the base packages from loading.
    features = [
        [spec for spec in group if spec in missing] for group in (_CALENDAR, _SVG)
    ]
    if not any(features):
        return
    generation.feature_install_pending = any(spec in missing for spec in _CALENDAR)
    if not await generation.install_dependencies(
        _install(generation, features, logger), timeout=_FEATURE_WAIT_SECONDS
    ):
        logger.warning(
            "功能依赖安装仍在进行，游戏连结将先启动。安装完成后将自动复查受影响的功能。"
        )


async def refresh_installed_health(generation, logger):
    """Meet at activation or installer completion, whichever happened last."""
    if not generation.dependency_health_pending or generation.state != "active":
        return
    generation.dependency_health_pending = False

    def current():
        return (
            generation.state == "active"
            and generation.installation_current()
            and generation.runtime.ready
        )

    try:
        if current():
            core = generation.runtime.core_runtime
            restored, remaining = await core.refresh_dependency_health(current)
            if restored and current():
                logger.info("游戏连结已恢复 %d 项功能，无需重载。", restored)
            if remaining and current():
                logger.warning(
                    "已检测到日历依赖包，但仍有 %d 项功能未通过依赖检查。"
                    "请确认当前实例可加载 %s 并提供所需接口，修复后重载。",
                    remaining,
                    ", ".join(_CALENDAR),
                )
    except Exception:
        # Keep the last validated health report. Never log plugin exceptions.
        logger.warning("游戏连结依赖状态复查失败，请在安装完成后重载。")


async def _install(generation, groups, logger):
    requested = []
    for group in groups:
        if not group:
            continue
        if (
            generation.state in ("cleanup_pending", "quiet")
            or not generation.installation_current()
        ):
            return
        absent = missing_requirements()
        missing = [spec for spec in group if spec in absent]
        if missing:
            requested.extend(missing)
            try:
                from astrbot.core import pip_installer

                await pip_installer.install(
                    package_name="\n".join(missing), allow_target_upgrade=False
                )
            except Exception:
                # The host logs details. Recheck imports without copying index URLs.
                pass
            importlib.invalidate_caches()
        if any(spec in _CALENDAR for spec in group):
            # Do not wait for an unrelated native wheel to finish downloading.
            generation.feature_install_pending = False
            if not set(_CALENDAR).intersection(missing_requirements()):
                generation.dependency_health_pending = True
                await refresh_installed_health(generation, logger)
    remaining = [spec for spec in missing_requirements() if spec in requested]
    if remaining:
        logger.warning(
            "游戏连结仍缺少依赖（%s）。请在当前 AstrBot 实例中按插件的 "
            "requirements.txt 补齐后重载。受影响的功能将不可用。",
            ", ".join(remaining),
        )
    elif requested:
        logger.info("当前实例已检测到本轮请求的依赖包（%s）。", ", ".join(requested))
