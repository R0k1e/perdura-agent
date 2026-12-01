"""Project recorded Step errors consistently across Dashboard reads."""

from perdura.app.model_failure_view import dashboard_model_failure
from perdura.contracts.dashboard.steps import DashboardStepTerminalErrorView
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.observation_render import executed_line_count


def dashboard_step_error(
    error: StepError | None,
) -> DashboardStepTerminalErrorView | None:
    if error is None:
        return None
    return DashboardStepTerminalErrorView(
        category=error.category.value,
        summary=error.developer.summary,
        location=error.location,
        executed_line_count=executed_line_count(failure_location=error.location),
        model_failure=dashboard_model_failure(error.model_failure),
        failure_code=error.failure_code,
    )
