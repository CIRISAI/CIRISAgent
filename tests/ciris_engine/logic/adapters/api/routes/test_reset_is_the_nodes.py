"""Reset and wipe belong to the node: the agent's own copies left logs with chat words and kept running."""

from fastapi import FastAPI

from ciris_engine.logic.adapters.api.routes.system import router


def test_the_agent_serves_no_reset_or_wipe() -> None:
    app = FastAPI()
    app.include_router(router)
    paths = app.openapi()["paths"]
    assert "/system/health" in paths  # the router is really loaded
    assert not [path for path in paths if path.startswith("/system/data/")]
