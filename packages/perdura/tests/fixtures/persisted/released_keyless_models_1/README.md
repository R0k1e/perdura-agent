# Models without a key that a released build stored

The Instance store the released Perdura v0.1.4
(`b3077220f66d1c591f11afe37a3d3dac3a27e76a`, revision 1) left once its model
settings named models without an API key. That release answered them through
the provider's own environment variables.

| Model | API base |
| --- | --- |
| `openai-without-a-base`, `responses-without-a-base`, `anthropic-without-a-base` | None |
| `openai-with-a-base`, `responses-with-a-base`, `anthropic-with-a-base` | `http://local-model.example` |

`openai-without-a-base` is the default. The API token, configuration, traces and
caches were left out.

## Capture

An export of the release tag ran this script with an empty Home, its package
sources on `PYTHONPATH`, `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`
and `RELEASED_CAPTURE_DIR=<directory>`.

```python
"""Capture the store a released (v0.1.4) Instance leaves with keyless models."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from perdura.app.config.scoped_settings import ScopedSettingsPatch
from perdura.bootstrap.settings_command import open_settings_command
from perdura.primitive.idempotency import IdempotencyKey

OUT = Path(os.environ["RELEASED_CAPTURE_DIR"])
ROOT = Path("/private/var/tmp/perdura-released/keyless_models/instance")
MODEL_NAMES = {"openai": "gpt-5.4", "responses": "gpt-5.4", "anthropic": "claude-sonnet-4-6"}


async def capture() -> None:
    shutil.rmtree(ROOT.parent, ignore_errors=True)
    ROOT.parent.mkdir(parents=True)
    models = [
        {
            "model_id": f"{provider}-{base}",
            "model_name": name,
            "protocol": provider,
            "api_base": address,
            "stream": False,
        }
        for provider, name in MODEL_NAMES.items()
        for base, address in (
            ("without-a-base", ""),
            ("with-a-base", "http://local-model.example"),
        )
    ]
    async with open_settings_command(config=None, store_root=ROOT) as services:
        await services.settings.patch_instance(
            services.runtime,
            ScopedSettingsPatch.model_validate(
                {
                    "models": {
                        "models": models,
                        "default_model_id": "openai-without-a-base",
                    }
                }
            ),
            IdempotencyKey("write-models"),
        )
    kept = Path("_instance/db/domain.db")
    target = OUT / "released_keyless_models_1" / "instance" / kept
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / kept, target)


if __name__ == "__main__":
    asyncio.run(capture())
```
