import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.published_instance_settings import published_instance_settings
from perdura.app.config.derive import project_inference_config
from perdura.kernel.instance.settings_models import (
    InstanceModelSettings,
    InstanceRetrySettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.primitive.secrets import EnvRef, SecretName


def test_projection_reads_dynamic_model_authority_without_plaintext_state() -> None:
    settings = published_instance_settings(
        InstanceSettingsPatch(
            default_model_id="model-1",
            models=(
                InstanceModelSettings(
                    model_id="model-1",
                    model_name="provider/model",
                    protocol="provider",
                    api_key_ref=SecretName("MODEL_KEY"),
                    args={"response_format": "json"},
                ),
            ),
            retry=InstanceRetrySettings(max_attempts=4),
        )
    )

    projected = project_inference_config(
        bootstrap=build_test_bootstrap_config(),
        settings=settings,
    )

    assert projected.default_model_id == "model-1"
    assert tuple(projected.models) == ("model-1",)
    api_key = projected.models["model-1"].api_key
    assert isinstance(api_key, EnvRef)
    assert api_key.env_name == "MODEL_KEY"
    _value_to_redact_1 = "secret-value"
    assert _value_to_redact_1 not in repr(projected)
    assert projected.retry.max_attempts == 4


@pytest.mark.parametrize(
    "settings",
    [InstanceSettingsState(), InstanceSettingsState(observation_window_ceiling=67)],
)
def test_inference_projection_preserves_the_instance_ceiling(
    settings: InstanceSettingsState,
) -> None:
    projected = project_inference_config(
        bootstrap=build_test_bootstrap_config(), settings=settings
    )
    assert projected.observation_window_ceiling == settings.observation_window_ceiling
