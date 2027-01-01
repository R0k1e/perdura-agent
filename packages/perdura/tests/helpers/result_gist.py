"""What a delivered result states of its value, by its Handle type's rule."""

from perdura.abi.tool.gist import gist_of
from perdura.abi.tool.handle import ResultCapability


def result_gist(handle_type: type[ResultCapability], value: object) -> object:
    """The value itself, unless the type declares a digest and the value is large."""

    if not handle_type.declares_result_digest():
        return value
    return gist_of(value, handle_type.result_digest)
