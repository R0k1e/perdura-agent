"""Closed Host-private admission variants retained by native Operations."""

from typing import Annotated

from perdura.abi.execution.search_admission import (
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
)
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from pydantic import Field

NativeOperationAdmission = Annotated[
    ConfiguredSearchAdmission | ModelSearchAdmission | WebTransferAdmission,
    Field(discriminator="kind"),
]
