"""Which free tools there are, whom each asks on the internet, and what it tells them.

The app shows a switch for each while it is set up, before anybody can sign in, and in the settings afterwards. The
switch itself is the adapter's name among the enabled ones.
"""

import logging
from typing import List, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from ciris_engine.schemas.api.responses import SuccessResponse

logger = logging.getLogger(__name__)

router = APIRouter()


class FreeTool(BaseModel):
    """One adapter that needs neither a key nor an account."""

    id: str = Field(..., description="The adapter's name, as it stands among the enabled ones")
    default_on: bool = Field(..., description="Whether the switch starts as on")
    asks: List[str] = Field(..., max_length=6, description="Who is asked, by name; follows the person's own settings")
    sends: Literal["place_rough", "place_exact", "question", "nothing"] = Field(
        ..., description="What they are told: the place to a kilometre, exactly, or the words of the question"
    )


class FreeToolsResponse(BaseModel):
    free_tools: List[FreeTool]


@router.get("/free-tools")
async def get_free_tools() -> SuccessResponse[FreeToolsResponse]:
    """The free tools of this version. Open to everybody: it says what the program can do, and nothing about anyone."""
    # Imported here: the adapters are optional, and a missing one costs its switch and not the setup.
    found: List[FreeTool] = []
    try:
        from ciris_adapters.weather.service import asks as weather_asks

        found.append(FreeTool(id="weather", default_on=True, asks=weather_asks(), sends="place_rough"))
    except ImportError as error:
        logger.info("no weather tools here: %s", error)
    try:
        from ciris_adapters.navigation.service import asks as navigation_asks

        found.append(FreeTool(id="navigation", default_on=True, asks=navigation_asks(), sends="place_exact"))
    except ImportError as error:
        logger.info("no navigation tools here: %s", error)
    try:
        from ciris_adapters.web_search.service import asks as web_asks

        found.append(FreeTool(id="web_search", default_on=True, asks=web_asks(), sends="question"))
    except ImportError as error:
        logger.info("no web tools here: %s", error)
    return SuccessResponse(data=FreeToolsResponse(free_tools=found))


__all__ = ["FreeTool", "FreeToolsResponse", "router"]
