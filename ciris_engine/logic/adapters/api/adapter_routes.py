"""Routes that an adapter brings: they are in the API while the adapter runs, and at no other time."""

from typing import Any, List

from fastapi import APIRouter, FastAPI
from starlette.routing import BaseRoute


def _apps_of(runtime: Any) -> List[FastAPI]:
    apps = [getattr(adapter, "app", None) for adapter in getattr(runtime, "adapters", None) or []]
    return [app for app in apps if isinstance(app, FastAPI)]


def serve(runtime: Any, *routers: APIRouter) -> List[BaseRoute]:
    """Put an adapter's routes under /v1 of the running API. What comes back is what `stop_serving` takes."""
    served: List[BaseRoute] = []
    for app in _apps_of(runtime):
        brought = APIRouter(dependency_overrides_provider=app)
        for router in routers:
            brought.include_router(router, prefix="/v1")
        # Before the catch-all to the node, which answers every path that nothing before it did.
        catch_all = getattr(app.state, "catch_all", None)
        place = next((i for i, route in enumerate(app.router.routes) if route is catch_all), len(app.router.routes))
        app.router.routes[place:place] = brought.routes
        app.openapi_schema = None
        served += brought.routes
    return served


def stop_serving(runtime: Any, routes: List[BaseRoute]) -> None:
    """Take them out again."""
    for app in _apps_of(runtime):
        app.router.routes[:] = [route for route in app.router.routes if not any(route is gone for gone in routes)]
        app.openapi_schema = None


__all__ = ["serve", "stop_serving"]
