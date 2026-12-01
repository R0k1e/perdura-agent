"""Content-addressed persistence contracts for frozen Run configurations."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.kernel.run.models import RunFacts, RunRecord
from perdura.primitive.derived_index import DerivedIndex
from pydantic import BaseModel, ConfigDict, Field


class RunConfigurationRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0)


_CONFIG_REFS: DerivedIndex[ResolvedContext, RunConfigurationRef] = DerivedIndex()


def configuration_ref(configuration: ResolvedContext) -> RunConfigurationRef:
    def compute() -> RunConfigurationRef:
        body = canonical_model_json(configuration).encode("utf-8")
        return RunConfigurationRef(sha256=sha256(body).hexdigest(), size=len(body))

    return _CONFIG_REFS.of(configuration, compute)


class StoredRun(RunFacts):
    configuration_ref: RunConfigurationRef

    @classmethod
    def from_run(cls, run: RunRecord) -> StoredRun:
        return cls.model_construct(
            **{name: getattr(run, name) for name in RunFacts.model_fields},
            configuration_ref=configuration_ref(run.configuration),
        )

    def hydrate(self, configuration: ResolvedContext) -> RunRecord:
        if configuration_ref(configuration) != self.configuration_ref:
            raise ValueError("Run configuration does not match its content reference")
        return RunRecord.model_validate(
            {
                **{name: getattr(self, name) for name in RunFacts.model_fields},
                "configuration": configuration,
            },
            context=INTERNAL_REVALIDATION_CONTEXT,
        )


class StoredRunMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run: StoredRun
