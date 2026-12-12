"""Build FF14 errors with each capability's own identity and audience."""

from ...yomihime_game_link_sdk.display import Privacy
from ...yomihime_game_link_sdk.results import (
    CapabilityResult,
    ErrorCode,
    ErrorDetail,
    ResultStatus,
)


def error_result(
    result_id: str, code: ErrorCode, message: str, *, privacy: Privacy
) -> CapabilityResult:
    return CapabilityResult(
        result_id=result_id,
        status=ResultStatus.ERROR,
        privacy=privacy,
        error=ErrorDetail(code, message),
    )
