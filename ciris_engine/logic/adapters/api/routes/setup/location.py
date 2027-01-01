"""Location search and update endpoints for setup wizard.

Provides fast typeahead search for international cities using GeoNames data,
and endpoints to update user location preferences.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, field_validator

from ciris_engine.logic.utils.env_file import on_one_line, set_env_values
from ciris_engine.logic.utils.path_resolution import get_env_file_path
from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.types import JSONDict

from .llm_routes import SetupOrAdminDep

logger = logging.getLogger(__name__)

router = APIRouter()

# Common field description constants
DESC_CITY_NAME = "City name"
DESC_REGION_NAME = "State/province/region name"
DESC_COUNTRY_NAME = "Country name"
DESC_COUNTRY_CODE = "ISO 3166-1 alpha-2 country code"
DESC_TIMEZONE = "IANA timezone"

# Path to the cities database
# location.py is at ciris_engine/logic/adapters/api/routes/setup/location.py
# Database is at ciris_engine/data/geo/cities.db
# Need 6 parents to get to ciris_engine/
GEO_DB_PATH = Path(__file__).parent.parent.parent.parent.parent.parent / "data" / "geo" / "cities.db"


class LocationResult(BaseModel):
    """A single location search result."""

    city: str = Field(..., description=DESC_CITY_NAME)
    region: Optional[str] = Field(None, description=DESC_REGION_NAME)
    country: str = Field(..., description=DESC_COUNTRY_NAME)
    country_code: str = Field(..., description=DESC_COUNTRY_CODE)
    latitude: float = Field(..., description="Latitude")
    longitude: float = Field(..., description="Longitude")
    population: int = Field(..., description="City population")
    timezone: Optional[str] = Field(None, description=DESC_TIMEZONE)
    display_name: str = Field(..., description="Formatted display name")


class LocationSearchResponse(BaseModel):
    """Response from location search endpoint."""

    results: list[LocationResult] = Field(default_factory=list, description="Search results")
    query: str = Field(..., description="Original search query")
    count: int = Field(..., description="Number of results")


class CountryInfo(BaseModel):
    """Country information."""

    code: str = Field(..., description=DESC_COUNTRY_CODE)
    name: str = Field(..., description=DESC_COUNTRY_NAME)
    currency_code: Optional[str] = Field(None, description="Currency code (ISO 4217)")
    currency_name: Optional[str] = Field(None, description="Currency name")


class CountriesResponse(BaseModel):
    """Response from countries list endpoint."""

    countries: list[CountryInfo] = Field(default_factory=list, description="List of countries")
    count: int = Field(..., description="Number of countries")


def _get_db_connection() -> sqlite3.Connection:
    """Open the static cities.db lookup file (stdlib sqlite3).

    This is the documented exception to the 2.9.0 "no SQL libs outside
    ciris_adapters" rule: cities.db is read-only static reference data
    that ships with the app, not agent state. Persist is not the right
    substrate for FTS5-indexed lookup files.
    """
    conn = sqlite3.connect(str(GEO_DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _search_locations_impl(
    q: str,
    country: Optional[str] = None,
    limit: int = 10,
) -> LocationSearchResponse:
    """Implementation of location search (can be called directly for testing).

    Args:
        q: Search query (city name or partial)
        country: Optional country code filter (ISO 3166-1 alpha-2)
        limit: Maximum number of results (1-50)

    Returns:
        LocationSearchResponse with matching cities
    """
    if not GEO_DB_PATH.exists():
        return LocationSearchResponse(results=[], query=q, count=0)

    conn = _get_db_connection()
    cursor = conn.cursor()

    # Use FTS5 for fast prefix search
    search_query = q.replace('"', '""')  # Escape quotes

    try:
        if country:
            # Filter by country
            cursor.execute(
                """
                SELECT c.id, c.name, c.ascii_name, c.country_code, c.admin1_code,
                       c.latitude, c.longitude, c.population, c.timezone,
                       co.name as country_name, a.name as region_name
                FROM cities c
                LEFT JOIN countries co ON c.country_code = co.code
                LEFT JOIN admin1 a ON c.admin1_code = a.code
                WHERE c.id IN (
                    SELECT rowid FROM cities_fts WHERE cities_fts MATCH ?
                )
                AND c.country_code = ?
                ORDER BY c.population DESC
                LIMIT ?
                """,
                (f'"{search_query}"*', country.upper(), limit),
            )
        else:
            cursor.execute(
                """
                SELECT c.id, c.name, c.ascii_name, c.country_code, c.admin1_code,
                       c.latitude, c.longitude, c.population, c.timezone,
                       co.name as country_name, a.name as region_name
                FROM cities c
                LEFT JOIN countries co ON c.country_code = co.code
                LEFT JOIN admin1 a ON c.admin1_code = a.code
                WHERE c.id IN (
                    SELECT rowid FROM cities_fts WHERE cities_fts MATCH ?
                )
                ORDER BY c.population DESC
                LIMIT ?
                """,
                (f'"{search_query}"*', limit),
            )

        rows = cursor.fetchall()
    except sqlite3.OperationalError:
        # Fallback to LIKE search if FTS fails
        if country:
            cursor.execute(
                """
                SELECT c.id, c.name, c.ascii_name, c.country_code, c.admin1_code,
                       c.latitude, c.longitude, c.population, c.timezone,
                       co.name as country_name, a.name as region_name
                FROM cities c
                LEFT JOIN countries co ON c.country_code = co.code
                LEFT JOIN admin1 a ON c.admin1_code = a.code
                WHERE (c.name LIKE ? OR c.ascii_name LIKE ?)
                AND c.country_code = ?
                ORDER BY c.population DESC
                LIMIT ?
                """,
                (f"{q}%", f"{q}%", country.upper(), limit),
            )
        else:
            cursor.execute(
                """
                SELECT c.id, c.name, c.ascii_name, c.country_code, c.admin1_code,
                       c.latitude, c.longitude, c.population, c.timezone,
                       co.name as country_name, a.name as region_name
                FROM cities c
                LEFT JOIN countries co ON c.country_code = co.code
                LEFT JOIN admin1 a ON c.admin1_code = a.code
                WHERE c.name LIKE ? OR c.ascii_name LIKE ?
                ORDER BY c.population DESC
                LIMIT ?
                """,
                (f"{q}%", f"{q}%", limit),
            )
        rows = cursor.fetchall()

    results = []
    for row in rows:
        region_name = row["region_name"]
        country_name = row["country_name"] or row["country_code"]

        # Build display name
        if region_name:
            display_name = f"{row['name']}, {region_name}, {country_name}"
        else:
            display_name = f"{row['name']}, {country_name}"

        results.append(
            LocationResult(
                city=row["name"],
                region=region_name,
                country=country_name,
                country_code=row["country_code"],
                latitude=row["latitude"],
                longitude=row["longitude"],
                population=row["population"],
                timezone=row["timezone"],
                display_name=display_name,
            )
        )

    conn.close()
    return LocationSearchResponse(results=results, query=q, count=len(results))


@router.get("/location-search")
async def search_locations(
    q: Annotated[str, Query(..., min_length=2, max_length=100, description="Search query (city name or partial)")],
    country: Annotated[
        Optional[str], Query(max_length=2, description="Filter by country code (ISO 3166-1 alpha-2)")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50, description="Maximum number of results")] = 10,
) -> LocationSearchResponse:
    """Search for cities by name.

    Supports typeahead/autocomplete search with optional country filtering.
    Results are sorted by population (largest cities first).

    Examples:
    - /setup/location-search?q=New - Returns "New York", "New Delhi", "New Orleans", etc.
    - /setup/location-search?q=Paris - Returns Paris, France and other cities named Paris
    - /setup/location-search?q=Tok&country=JP - Returns Tokyo, Japan
    """
    return _search_locations_impl(q=q, country=country, limit=limit)


@router.get("/countries")
async def list_countries() -> CountriesResponse:
    """Get list of all countries with currency information.

    Returns countries sorted alphabetically by name.
    """
    if not GEO_DB_PATH.exists():
        return CountriesResponse(countries=[], count=0)

    conn = _get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT code, name, currency_code, currency_name
        FROM countries
        ORDER BY name
        """
    )

    countries = [
        CountryInfo(
            code=row["code"],
            name=row["name"],
            currency_code=row["currency_code"] if row["currency_code"] else None,
            currency_name=row["currency_name"] if row["currency_name"] else None,
        )
        for row in cursor.fetchall()
    ]

    conn.close()
    return CountriesResponse(countries=countries, count=len(countries))


class UpdateLocationRequest(BaseModel):
    """Request to update user location."""

    city: str = Field(..., max_length=200, description=DESC_CITY_NAME)
    region: Optional[str] = Field(None, max_length=200, description=DESC_REGION_NAME)
    country: str = Field(..., max_length=200, description=DESC_COUNTRY_NAME)
    country_code: str = Field(..., max_length=200, description=DESC_COUNTRY_CODE)
    latitude: float = Field(..., ge=-90.0, le=90.0, allow_inf_nan=False, description="Latitude")
    longitude: float = Field(..., ge=-180.0, le=180.0, allow_inf_nan=False, description="Longitude")
    timezone: Optional[str] = Field(None, max_length=200, description=DESC_TIMEZONE)

    @field_validator("city", "region", "country", "country_code", "timezone")
    @classmethod
    def _a_name_is_one_line(cls, value: Optional[str]) -> Optional[str]:
        return value if value is None else on_one_line(value)


class UpdateLocationResponse(BaseModel):
    """Response from update location endpoint."""

    success: bool = Field(..., description="Whether update succeeded")
    message: str = Field(..., description="Status message")
    location_display: str = Field(..., description="Formatted location display string")


class CurrentLocationResponse(BaseModel):
    """Response from get current location endpoint."""

    configured: bool = Field(..., description="Whether location is configured")
    city: Optional[str] = Field(None, description=DESC_CITY_NAME)
    region: Optional[str] = Field(None, description=DESC_REGION_NAME)
    country: Optional[str] = Field(None, description=DESC_COUNTRY_NAME)
    latitude: Optional[float] = Field(None, description="Latitude")
    longitude: Optional[float] = Field(None, description="Longitude")
    timezone: Optional[str] = Field(None, description=DESC_TIMEZONE)
    display_name: Optional[str] = Field(None, description="Formatted location display string")


def _build_location_display(city: str, region: Optional[str], country: str) -> str:
    """Build formatted location display string."""
    parts = [p for p in [city, region, country] if p]
    return ", ".join(parts)


#: Where the settings have it.
_SETTINGS_OF_THE_PLACE = (
    "CIRIS_USER_CITY",
    "CIRIS_USER_REGION",
    "CIRIS_USER_COUNTRY",
    "CIRIS_USER_LOCATION",
    "CIRIS_USER_LATITUDE",
    "CIRIS_USER_LONGITUDE",
    "CIRIS_USER_TIMEZONE",
)


def _build_location_updates(request: UpdateLocationRequest, location_display: str) -> dict[str, str]:
    """Build dict of env var updates from request."""
    return {
        "CIRIS_USER_CITY": request.city,
        "CIRIS_USER_REGION": request.region or "",
        "CIRIS_USER_COUNTRY": request.country,
        "CIRIS_USER_LOCATION": location_display,
        "CIRIS_USER_LATITUDE": str(request.latitude),
        "CIRIS_USER_LONGITUDE": str(request.longitude),
        "CIRIS_USER_TIMEZONE": request.timezone or "",
    }


def _apply_env_updates(updates: dict[str, str]) -> None:
    """Apply updates to os.environ for immediate effect."""
    for key, value in updates.items():
        if value:
            os.environ[key] = value
        elif key in os.environ:
            del os.environ[key]


def _tell_the_tools(request: Request) -> None:
    """The tools that run go by the place that is in the settings now, and what they said of the one before is gone.

    They are in the registry, however each was started. Up to 3.1.5 this looked for them in a manager that the runtime
    doesn't have, found none, and a new place counted from the next start on."""
    from ciris_engine.logic.context.system_snapshot_helpers import (
        _extract_adapter_type,
        _get_tool_providers,
        get_enrichment_cache,
    )

    registry = getattr(getattr(request.app.state, "runtime", None), "service_registry", None)
    for tools, adapter in _get_tool_providers(registry) if registry is not None else []:
        if not hasattr(tools, "refresh_location"):
            continue
        try:
            changed = tools.refresh_location()
            logger.info("[LOCATION] %s: the place is %s", adapter, "another now" if changed else "the same")
        except Exception as error:  # the settings have it, so the next start brings it
            logger.warning("[LOCATION] %s could not be told: %s", adapter, type(error).__name__)
        get_enrichment_cache().forget(_extract_adapter_type(adapter))


def place_as_noted(
    city: Optional[str] = None,
    region: Optional[str] = None,
    country: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    timezone: Optional[str] = None,
) -> JSONDict:
    """A person's place as what the assistant has noted of them holds it. Every part is named, also one that isn't
    known: a note keeps what a change doesn't name, and "Lima" would go on being in the region of the town before."""
    return {
        "location": _build_location_display(city or "", region, country or "") or None,
        "location_city": city or None,
        "location_region": region or None,
        "location_country": country or None,
        "location_latitude": latitude,
        "location_longitude": longitude,
        "timezone": timezone or None,
    }


def _note(person: str, place: JSONDict) -> None:
    """Into both notes the assistant is told of the person from: the setup's, and the one with their own settings."""
    from ciris_engine.logic.context.system_snapshot_helpers import extract_node_attributes
    from ciris_engine.logic.persistence import add_graph_node, get_graph_node
    from ciris_engine.logic.services.lifecycle.time.service import TimeService
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

    now, clock = datetime.now(timezone.utc), TimeService()
    if place["location"] or get_graph_node(f"preferences/{person}", GraphScope.LOCAL) is not None:
        note = GraphNode(
            id=f"preferences/{person}",
            type=NodeType.CONCEPT,
            scope=GraphScope.LOCAL,
            attributes=place,
            updated_by="place_setting",
            updated_at=now,
        )
        add_graph_node(note, clock)
    known = get_graph_node(f"user/{person}", GraphScope.LOCAL)
    if known is not None and extract_node_attributes(known).get("location"):
        their_own = GraphNode(
            id=f"user/{person}",
            type=NodeType.USER,
            scope=GraphScope.LOCAL,
            attributes={"location": place["location"]},
            updated_by="place_setting",
            updated_at=now,
        )
        add_graph_node(their_own, clock)


async def _whose_place(caller: AuthContext) -> str:
    """The owner's. An admin who isn't the owner sets it for them."""
    from ciris_engine.logic.utils.node_ownership import is_node_owner, read_owner_record

    if caller.role is not UserRole.SYSTEM_ADMIN and await is_node_owner(caller.user_id) is False:
        owner = await read_owner_record()
        if owner is not None:
            return owner.wa_id
    return caller.user_id


async def _keep(
    request: Request, caller: Optional[AuthContext], settings: dict[str, str], noted: JSONDict
) -> Optional[str]:
    """The place in all the assistant goes by, or why not. Whoever hears a no can ask for the same again.

    In the first run nobody has been noted yet: the end of the setup does it (``complete._store_user_preferences``)."""
    env_path = get_env_file_path()
    if not env_path or not env_path.exists():
        logger.error("[LOCATION] .env file not found")
        return "Configuration file not found"
    try:
        if caller is not None:
            await asyncio.to_thread(_note, await _whose_place(caller), noted)
        set_env_values(env_path, settings)
    except Exception as error:
        # The kind of error only: its text may name the place.
        logger.error("[LOCATION] The place could not be kept: %s", type(error).__name__)  # NOSONAR - see above
        return f"The place could not be kept ({type(error).__name__}). Please try again."
    _apply_env_updates(settings)
    _tell_the_tools(request)
    return None


@router.post("/location")
async def update_user_location(
    update_request: UpdateLocationRequest, request: Request, caller: Annotated[Optional[AuthContext], SetupOrAdminDep]
) -> UpdateLocationResponse:
    """Say where the person is, or say it anew.

    The settings, the running tools and what the assistant has noted of the person have it from then on. It is a
    setting of the agent, so after setup it takes an admin's session.
    """
    display = _build_location_display(update_request.city, update_request.region, update_request.country)
    noted = place_as_noted(
        update_request.city,
        update_request.region,
        update_request.country,
        update_request.latitude,
        update_request.longitude,
        update_request.timezone,
    )
    why_not = await _keep(request, caller, _build_location_updates(update_request, display), noted)
    if why_not:
        return UpdateLocationResponse(success=False, message=why_not, location_display="")
    return UpdateLocationResponse(success=True, message="Location updated successfully", location_display=display)


@router.delete("/location")
async def forget_user_location(
    request: Request, caller: Annotated[Optional[AuthContext], SetupOrAdminDep]
) -> UpdateLocationResponse:
    """Take the person's place back: the settings, the running tools and what the assistant has noted of the person
    name none afterwards. That there was none is no error."""
    why_not = await _keep(request, caller, dict.fromkeys(_SETTINGS_OF_THE_PLACE, ""), place_as_noted())
    if why_not:
        return UpdateLocationResponse(success=False, message=why_not, location_display="")
    return UpdateLocationResponse(success=True, message="Location removed", location_display="")


@router.get("/location", dependencies=[SetupOrAdminDep])
async def get_current_location() -> CurrentLocationResponse:
    """Get the user's currently configured location from .env.

    Returns location details if configured, or configured=False if not set. After setup it takes an admin's session:
    it is where the owner lives.
    """
    city = os.environ.get("CIRIS_USER_CITY")
    region = os.environ.get("CIRIS_USER_REGION")
    country = os.environ.get("CIRIS_USER_COUNTRY")
    display = os.environ.get("CIRIS_USER_LOCATION")
    lat_str = os.environ.get("CIRIS_USER_LATITUDE")
    lon_str = os.environ.get("CIRIS_USER_LONGITUDE")
    timezone = os.environ.get("CIRIS_USER_TIMEZONE")

    # Check if location is configured (need at least city)
    if not city:
        return CurrentLocationResponse(configured=False)

    # Parse lat/lon if available
    latitude = float(lat_str) if lat_str else None
    longitude = float(lon_str) if lon_str else None

    # Build display name if not set
    if not display:
        display = _build_location_display(city, region, country or "")

    return CurrentLocationResponse(
        configured=True,
        city=city,
        region=region if region else None,
        country=country,
        latitude=latitude,
        longitude=longitude,
        timezone=timezone if timezone else None,
        display_name=display,
    )
