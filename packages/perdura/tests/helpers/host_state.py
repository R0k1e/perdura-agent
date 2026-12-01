"""Read the actual Host state installed by the HTTP application lifetime."""

from fastapi import FastAPI
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState


def host_server_state(app: FastAPI) -> HostServerState:
    state = getattr(app.state, SERVER_STATE_KEY)
    if not isinstance(state, HostServerState):
        raise TypeError(
            "helpers.host_state.host_server_state: "
            f"reason=unexpected Host state {type(state).__name__}; "
            "context=FastAPI lifespan did not install HostServerState"
        )
    return state
