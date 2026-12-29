"""
Home Assistant Integration Service.

Provides comprehensive Home Assistant integration with:
- Device control and automation triggering
- Sensor data retrieval
- Event detection from cameras (person, vehicle, motion, etc.)
- Camera frame extraction for vision pipeline

SAFE DOMAIN: Home automation only. Medical/health capabilities are prohibited.

Designed for CIRISHome hardware: Jetson + HA Yellow + Voice PE
"""

import asyncio
import logging
import os
import socket
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, TypeVar, Union
from urllib.parse import urlparse

import aiohttp

# Type for generic async request handler
T = TypeVar("T")

from ciris_engine.logic.utils.halt_latch import hold_tick, read_halt_latch
from ciris_engine.schemas.services.core import ServiceCapabilities

from .schemas import (
    CameraAnalysisResult,
    CameraFrame,
    CameraStatus,
    DetectionEvent,
    EventType,
    HAAutomationResult,
    HADeviceState,
    HAEventType,
    HANotification,
    HAResultingState,
    in_our_units,
)

logger = logging.getLogger(__name__)

# Optional imports for camera functionality
try:
    import cv2  # noqa: F401
    import numpy as np

    OPENCV_AVAILABLE = True
except ImportError:
    OPENCV_AVAILABLE = False
    logger.info("OpenCV not available - camera features disabled")


#: How long an answer to "does Home Assistant answer us" is believed before it is asked again.
CONNECTION_CHECK_INTERVAL_S = 30.0


class HAIntegrationService:
    """
    Home Assistant integration service with multi-modal capabilities.

    Provides:
    - Chat bridge for notifications and conversations
    - Device control (lights, switches, automations)
    - Event detection (person, vehicle, motion via cameras)
    - Camera frame extraction for vision processing

    SAFE DOMAIN: Home automation only. Medical capabilities are blocked.

    Supervisor Mode:
    When running as an HA addon, SUPERVISOR_TOKEN is automatically available
    and the API is accessed via http://supervisor/core/api. No OAuth needed.
    """

    PROHIBITED_CAPABILITIES = {
        "medical",
        "health",
        "clinical",
        "patient",
        "vital",
        "diagnosis",
        "treatment",
        "symptom",
    }

    EVENT_TYPE_MAP = {
        "person": HAEventType.CAMERA_PERSON,
        "vehicle": HAEventType.CAMERA_VEHICLE,
        "animal": HAEventType.CAMERA_ANIMAL,
        "package": HAEventType.CAMERA_PACKAGE,
        "motion": HAEventType.CAMERA_MOTION,
        "activity": HAEventType.CAMERA_ACTIVITY,
    }

    # Supervisor API endpoint (when running as HA addon)
    SUPERVISOR_API_URL = "http://supervisor/core/api"

    @staticmethod
    def is_supervisor_mode() -> bool:
        """Check if running inside Home Assistant as an addon.

        When running as an HA addon, the SUPERVISOR_TOKEN env var is
        automatically injected by the HA Supervisor.
        """
        return bool(os.getenv("SUPERVISOR_TOKEN"))

    def __init__(self) -> None:
        """Initialize the Home Assistant integration service."""
        # HA configuration - NOTE: Token is fetched dynamically via property
        # to support OAuth flows where token is set after adapter initialization
        self._ha_url: Optional[str] = None
        self._ha_token: Optional[str] = None

        # Check for supervisor mode (running as HA addon)
        self._supervisor_mode = self.is_supervisor_mode()
        if self._supervisor_mode:
            logger.info("[HA] Running in SUPERVISOR MODE (HA addon)")
            logger.info(f"[HA] Using Supervisor API: {self.SUPERVISOR_API_URL}")

        # Camera configuration
        self.go2rtc_url = os.getenv("GO2RTC_SERVER_URL", "http://127.0.0.1:8554")
        self.camera_urls = self._parse_camera_urls()
        self.sensitivity = float(os.getenv("EVENT_DETECTION_SENSITIVITY", "0.7"))

        # State
        # Which devices there are, and what they are called. How one of them stands is read whenever it is asked.
        self._entity_list_cache: List[HADeviceState] = []
        self._list_cache_timestamp: Optional[datetime] = None
        self._cache_ttl = 30  # seconds
        self._detection_tasks: Dict[str, asyncio.Task[None]] = {}
        self._event_history: List[DetectionEvent] = []
        self._initialized = False
        self._init_failures = 0

        # The last answer to "does Home Assistant answer us" (is_connected / check_connection)
        self._connected = False
        self._connection_checked_at: Optional[float] = None
        self._connection_check: Optional["asyncio.Task[bool]"] = None
        self._max_init_retries = 2  # Stop retrying after 2 failures

        # Token refresh management
        self._token_refresh_lock = asyncio.Lock()
        self._last_token_refresh: Optional[datetime] = None
        self._token_refresh_min_interval = 30  # seconds between refresh attempts

        # Re-authentication tracking - set when refresh token is revoked/invalid
        self._needs_reauth = False
        self._reauth_reason: Optional[str] = None

        logger.info(f"HAIntegrationService initialized for {self.ha_url}")
        logger.info(f"Configured {len(self.camera_urls)} cameras via go2rtc")

    @property
    def ha_url(self) -> str:
        """Get HA URL - fetched dynamically from env or cached value.

        In supervisor mode (HA addon), uses http://supervisor/core/api.
        Otherwise uses HOME_ASSISTANT_URL env var or default.
        """
        if self._ha_url:
            return self._ha_url
        # Supervisor mode: use internal Supervisor API
        if self._supervisor_mode:
            return self.SUPERVISOR_API_URL.rstrip("/")
        return os.getenv("HOME_ASSISTANT_URL", "http://homeassistant.local:8123").rstrip("/")

    @ha_url.setter
    def ha_url(self, value: str) -> None:
        """Set HA URL explicitly."""
        self._ha_url = value.rstrip("/") if value else None

    @property
    def ha_token(self) -> Optional[str]:
        """Get HA token - fetched dynamically from env or cached value.

        In supervisor mode, uses SUPERVISOR_TOKEN (auto-injected by HA).
        Otherwise uses HOME_ASSISTANT_TOKEN from OAuth flow.

        This is critical for OAuth flows where the token is set via environment
        variable AFTER the service is initialized.
        """
        if self._ha_token:
            return self._ha_token
        # Supervisor mode: use SUPERVISOR_TOKEN (auto-injected by HA)
        if self._supervisor_mode:
            token = os.getenv("SUPERVISOR_TOKEN")
            if token:
                logger.debug("[HA TOKEN] Using SUPERVISOR_TOKEN (addon mode)")
            return token
        # Normal mode: use OAuth token
        token = os.getenv("HOME_ASSISTANT_TOKEN")
        if token:
            logger.debug(
                f"[HA TOKEN] Retrieved from env: {token[:20]}..."
                if len(token) > 20
                else f"[HA TOKEN] Retrieved from env: {token}"
            )
        return token

    @ha_token.setter
    def ha_token(self, value: Optional[str]) -> None:
        """Set HA token explicitly."""
        self._ha_token = value
        if value:
            logger.info(
                f"[HA TOKEN] Token set explicitly: {value[:20]}..." if len(value) > 20 else "[HA TOKEN] Token set"
            )

    @property
    def ma_enabled(self) -> bool:
        """Check if Music Assistant integration is available.

        MA is accessed through HA services (music_assistant.* domain).
        Returns True as MA availability is checked at runtime.
        """
        return True

    @property
    def needs_reauth(self) -> bool:
        """Check if re-authentication is required.

        This is set when the refresh token is revoked/expired and a new OAuth
        flow is needed. The mobile app should show this on the adapters page.

        In supervisor mode (HA addon), authentication is automatic via
        SUPERVISOR_TOKEN, so re-auth is never required.

        Also returns True if no token is configured at all.
        """
        # Supervisor mode: auth is automatic, never needs re-auth
        if self._supervisor_mode:
            logger.debug("[HA_NEEDS_REAUTH] Supervisor mode - auth is automatic")
            return False
        # If explicitly flagged for reauth (e.g., token expired during operation)
        if self._needs_reauth:
            logger.info("[HA_NEEDS_REAUTH] _needs_reauth=True, returning True")
            return True
        # Also need reauth if no token configured
        has_token = bool(self.ha_token)
        logger.info(f"[HA_NEEDS_REAUTH] _needs_reauth=False, ha_token exists={has_token}")
        if not self.ha_token:
            logger.info("[HA_NEEDS_REAUTH] No token, returning True")
            return True
        logger.info("[HA_NEEDS_REAUTH] Has token, returning False")
        return False

    @property
    def reauth_reason(self) -> Optional[str]:
        """Get the reason re-authentication is required."""
        if self._reauth_reason:
            return self._reauth_reason
        # Provide default reason if no token
        if not self.ha_token:
            return "No Home Assistant token configured. Please authenticate."
        return None

    def clear_reauth_flag(self) -> None:
        """Clear the re-auth flag after successful re-authentication."""
        self._needs_reauth = False
        self._reauth_reason = None
        logger.info("[HA] Re-auth flag cleared after successful authentication")

    def _parse_camera_urls(self) -> Dict[str, str]:
        """Parse camera URLs from environment variable."""
        urls_env = os.getenv("WEBRTC_CAMERA_URLS", "")
        camera_urls: Dict[str, str] = {}

        if urls_env:
            for camera_def in urls_env.split(","):
                if ":" in camera_def:
                    parts = camera_def.split(":", 1)
                    if len(parts) == 2:
                        name, url = parts
                        camera_urls[name.strip()] = url.strip()

        return camera_urls

    def get_capabilities(self) -> ServiceCapabilities:
        """Return service capabilities."""
        return ServiceCapabilities(
            service_name="ha_integration",
            actions=[
                "ha_chat_bridge",
                "ha_device_control",
                "ha_automation_trigger",
                "ha_sensor_data",
                "ha_event_detection",
                "ha_camera_frames",
            ],
            version="1.0.0",
            dependencies=[],
            metadata={
                "capabilities": [
                    "ha_chat_bridge",
                    "ha_device_control",
                    "ha_automation_trigger",
                    "ha_sensor_data",
                    "ha_event_detection",
                    "ha_camera_frames",
                    "provider:home_assistant",
                    "modality:vision:camera",
                    "modality:event:motion",
                    "domain:home_automation",
                ]
            },
        )

    async def _check_host_reachable(self, timeout_seconds: float = 1.0) -> bool:
        """Quick check if the HA host is reachable via TCP socket.

        This is much faster than a full HTTP request when the host is unreachable.
        Returns True if we can establish a TCP connection, False otherwise.
        """
        try:
            parsed = urlparse(self.ha_url)
            host = parsed.hostname or "localhost"
            port = parsed.port or (443 if parsed.scheme == "https" else 8123)

            # Run socket connect in executor to avoid blocking
            loop = asyncio.get_event_loop()

            def try_connect() -> bool:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(timeout_seconds)
                try:
                    sock.connect((host, port))
                    sock.close()
                    return True
                except (socket.timeout, socket.error, OSError):
                    return False
                finally:
                    try:
                        sock.close()
                    except Exception:
                        pass

            reachable = await loop.run_in_executor(None, try_connect)
            if not reachable:
                logger.debug(f"[HA] Host {host}:{port} not reachable (timeout={timeout_seconds}s)")
            return reachable
        except Exception as e:
            logger.debug(f"[HA] Reachability check failed: {e}")
            return False

    async def initialize(self) -> bool:
        """Initialize the service and verify connectivity.

        Uses a quick reachability check before attempting HTTP connection
        to fail fast when HA server is unreachable.
        """
        if self._initialized:
            return True

        if not self.ha_token:
            logger.warning("Cannot initialize - no HA token configured")
            self._needs_reauth = True
            self._reauth_reason = "No Home Assistant token configured. Please authenticate."
            return False

        # Quick reachability check (1 second timeout) - fail fast if host unreachable
        if not await self._check_host_reachable(timeout_seconds=1.0):
            logger.warning(f"[HA] Host unreachable: {self.ha_url} - skipping initialization")
            return False

        try:
            # Test HA connection with reduced timeout (3 seconds instead of 10)
            headers = self._get_headers()
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.ha_url}/api/",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as response:
                    if response.status == 200:
                        self._initialized = True
                        self._note_connection(True, "")
                        logger.info("Home Assistant connection verified")
                        return True
                    elif response.status == 401:
                        logger.warning("HA connection returned 401 - token expired, attempting refresh")
                        if await self._try_refresh_token():
                            # Retry with refreshed token
                            async with aiohttp.ClientSession() as retry_session:
                                async with retry_session.get(
                                    f"{self.ha_url}/api/",
                                    headers=self._get_headers(),
                                    timeout=aiohttp.ClientTimeout(total=3),
                                ) as retry_response:
                                    if retry_response.status == 200:
                                        self._initialized = True
                                        self._note_connection(True, "")
                                        logger.info("Home Assistant connection verified after token refresh")
                                        return True
                                    logger.error(f"HA connection failed after refresh: status {retry_response.status}")
                        else:
                            logger.error("HA token refresh failed during initialization")
                        return False
                    else:
                        logger.error(f"HA connection failed with status {response.status}")
                        return False
        except asyncio.TimeoutError:
            logger.warning(f"[HA] Connection timeout (3s) to {self.ha_url}")
            return False
        except Exception as e:
            logger.error(f"Failed to initialize HA integration: {e}")
            return False

    # ========== Connection health ==========

    def is_connected(self) -> bool:
        """Whether Home Assistant answered us the last time it was asked. Never waits.

        This is what the two registered services report as their health. It is read on every
        /v1/system/health poll, on every context build, and by the service registry before it hands a
        provider out, so it returns the last answer at once; an answer older than
        CONNECTION_CHECK_INTERVAL_S is asked again in the background (one question in flight at a time).
        Until Home Assistant has answered once, the answer is no.
        """
        if not self.ha_token:
            return False
        checked = self._connection_checked_at
        stale = checked is None or time.monotonic() - checked >= CONNECTION_CHECK_INTERVAL_S
        if stale and (self._connection_check is None or self._connection_check.done()):
            try:
                self._connection_check = asyncio.get_running_loop().create_task(self.check_connection())
            except RuntimeError:  # no running loop: nothing can ask, so the last answer stands
                pass
        return self._connected

    async def check_connection(self) -> bool:
        """Ask Home Assistant now, and remember the answer. Bounded: 1 s to reach the host, 3 s for the reply.

        Read-only: one GET of /api/ with the token we hold. It never renews a token: a health poll must
        not rotate credentials under a tool call. So a 401 is read for what it means here. Access tokens
        are short-lived and renewed on the next use, so a rejected token with a refresh token behind it is
        the normal idle state and counts as connected; a rejected token that cannot be renewed (no refresh
        token, or the refresh was refused and re-authentication is needed) does not.
        """
        connected, why = False, ""
        if not self.ha_token:
            why = "no token configured"
        elif not await self._check_host_reachable(timeout_seconds=1.0):
            why = f"{self.ha_url} is unreachable"
        else:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{self.ha_url}/api/",
                        headers=self._get_headers(),
                        timeout=aiohttp.ClientTimeout(total=3),
                    ) as response:
                        status = response.status
                if status == 200:
                    connected = True
                elif status == 401:
                    renewable = bool(os.getenv("HOME_ASSISTANT_REFRESH_TOKEN")) and not self._needs_reauth
                    connected = renewable
                    why = "" if renewable else "the token was rejected (401) and cannot be renewed"
                else:
                    why = f"{self.ha_url}/api/ answered HTTP {status}"
            except asyncio.TimeoutError:
                why = f"no reply from {self.ha_url} within 3 s"
            except Exception as e:  # noqa: BLE001 - any failure to ask is "not connected", never a raised health check
                why = f"{type(e).__name__}: {e}"
        self._note_connection(connected, why)
        return connected

    def _note_connection(self, connected: bool, why: str) -> None:
        """Record an answer. Logged when the answer CHANGES, not on every poll (#935)."""
        first = self._connection_checked_at is None
        changed = connected != self._connected
        self._connected = connected
        self._connection_checked_at = time.monotonic()
        if connected and (first or changed):
            logger.info(f"[HA HEALTH] Home Assistant answers at {self.ha_url}: its services report healthy")
        elif not connected and changed:
            logger.warning(f"[HA HEALTH] Home Assistant connection lost ({why}): its services report unhealthy")
        elif not connected and first:
            logger.info(f"[HA HEALTH] Home Assistant is not connected ({why}): its services report unhealthy")

    def _get_headers(self) -> Dict[str, str]:
        """Get HTTP headers for HA API calls."""
        return {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"}

    # ========== Entity Resolution ==========

    async def resolve_entity_by_name(self, name_or_id: str) -> Optional[str]:
        """Resolve an entity by friendly name or entity_id.

        If name_or_id contains a dot and exists as entity_id, returns it directly.
        Otherwise, searches all entities for a matching friendly_name.

        Returns:
            The resolved entity_id, or None if not found.
        """
        # If it looks like an entity_id and exists, use it directly
        if "." in name_or_id:
            state = await self.get_device_state(name_or_id)
            if state and state.state not in ("unavailable", "unknown"):
                return name_or_id

        # Search by friendly name (case-insensitive)
        entities = await self.get_all_entities()
        name_lower = name_or_id.lower().strip()

        # Try exact match first
        for entity in entities:
            if entity.friendly_name and entity.friendly_name.lower() == name_lower:
                logger.info(f"[HA RESOLVE] Resolved friendly name '{name_or_id}' -> '{entity.entity_id}'")
                return entity.entity_id

        # Try partial match (friendly name contains the search term)
        for entity in entities:
            if entity.friendly_name and name_lower in entity.friendly_name.lower():
                logger.info(
                    f"[HA RESOLVE] Partial match '{name_or_id}' -> '{entity.entity_id}' (name: {entity.friendly_name})"
                )
                return entity.entity_id

        # Try if entity_id contains the search term (e.g., "bedroom" -> "light.bedroom_lamp")
        for entity in entities:
            if name_lower in entity.entity_id.lower():
                logger.info(f"[HA RESOLVE] Entity ID contains '{name_or_id}' -> '{entity.entity_id}'")
                return entity.entity_id

        logger.warning(f"[HA RESOLVE] Could not resolve '{name_or_id}' to any entity")
        return None

    # ========== Device Control ==========

    async def get_device_state(self, entity_id: str, _retry: bool = True) -> Optional[HADeviceState]:
        """Read the current state of a Home Assistant entity.

        Up to 3.1.4 it could come from a cache whose one timestamp every other read renewed: the assistant said
        "currently 20.5" of a thermometer that had long been at 14, and a player that had begun to play stayed "idle"
        for the five seconds in which ``ma_play`` looks whether it does.
        """
        if not self.ha_token:
            return None
        await self._ensure_initialized()

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.ha_url}/api/states/{entity_id}",
                    headers=self._get_headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        state = HADeviceState(
                            entity_id=data.get("entity_id", entity_id),
                            state=data.get("state", "unknown"),
                            friendly_name=data.get("attributes", {}).get("friendly_name", entity_id),
                            last_changed=(
                                datetime.fromisoformat(data["last_changed"].replace("Z", "+00:00"))
                                if "last_changed" in data
                                else None
                            ),
                            last_updated=(
                                datetime.fromisoformat(data["last_updated"].replace("Z", "+00:00"))
                                if "last_updated" in data
                                else None
                            ),
                            attributes=data.get("attributes", {}),
                            domain=entity_id.split(".")[0] if "." in entity_id else "",
                        )
                        return state
                    elif response.status == 401 and _retry:
                        logger.warning(f"[HA] get_device_state: 401 for {entity_id} - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.get_device_state(entity_id, _retry=False)
                        logger.error("[HA] get_device_state: Token refresh failed")
                    else:
                        logger.warning(f"Failed to get state for {entity_id}: status {response.status}")
        except Exception as e:
            logger.error(f"Error getting device state: {e}")

        return None

    #: The actions whose requested state can be read back, and the state each asks for.
    _TARGET_STATES = {
        "turn_on": "on",
        "turn_off": "off",
        "open_cover": "open",
        "close_cover": "closed",
        "lock": "locked",
        "unlock": "unlocked",
    }

    #: These ask for the value they are given, whatever state the entity is in.
    _TARGET_VALUES = frozenset({"volume_set", "volume_mute", "set_temperature", "set_percentage"})

    #: A lamp keeps some values in steps of its own: what it says afterwards can be a little beside what was asked.
    _STEPS = {"brightness_pct": 1, "color_temp_kelvin": 50}

    async def _read_back(self, entity_id: str) -> Optional[HAResultingState]:
        """The entity's state after an action; None when it cannot be read."""
        current = await self.get_device_state(entity_id)
        if current is None:
            return None
        return await self._with_unit(HAResultingState.from_state(current.state, current.attributes or {}))

    async def _comes_to(self, entity_id: str, action: str, kwargs: Dict[str, Any]) -> Optional[HAResultingState]:
        """The entity's state once it is what was asked for; None when it doesn't come to that.

        Some say so a moment after the call: a player's volume was right, and the person was told that it had failed.
        """
        if action not in self._TARGET_STATES and action not in self._TARGET_VALUES and action != "set_hvac_mode":
            return None
        for wait in (0.0, 0.3, 0.7, 1.0):
            await asyncio.sleep(wait)
            current = await self._read_back(entity_id)
            if current is None or self._is_requested_state(current, action, kwargs):
                return current
        return None

    async def _with_unit(self, state: HAResultingState) -> HAResultingState:
        if state.temperature is not None:
            state.temperature_unit = await self.temperature_unit()
        return state

    async def temperature_unit(self) -> Optional[str]:
        """The unit Home Assistant is set to, "°C" or "°F": a thermostat says a number and not in which."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.ha_url}/api/config", headers=self._get_headers(), timeout=aiohttp.ClientTimeout(total=10)
                ) as response:
                    said = await response.json() if response.status == 200 else {}
            unit = (said.get("unit_system") or {}).get("temperature")
        except Exception as e:
            logger.warning(f"[HA] The unit of temperatures could not be read: {e}")
            return None
        return unit if isinstance(unit, str) else None

    def _is_requested_state(self, current: HAResultingState, action: str, kwargs: Dict[str, Any]) -> bool:
        """Whether ``current`` already is what ``action`` with ``kwargs`` asks for. An action with no readable target
        (toggle, media, ...) or any requested attribute that differs is False: the call stays a failure."""
        asked = in_our_units(kwargs)
        target = asked.pop("hvac_mode", None) if action == "set_hvac_mode" else self._TARGET_STATES.get(action)
        if current.state != target and not (asked and action in self._TARGET_VALUES):
            return False
        shown = current.model_dump()

        def is_there(key: str, wanted: Any) -> bool:
            now, step = shown.get(key), self._STEPS.get(key)
            if step is None or now is None or not isinstance(wanted, (int, float)):
                return key in shown and now == wanted
            return bool(abs(now - wanted) <= step)

        return all(is_there(key, wanted) for key, wanted in asked.items())

    async def control_device(
        self, entity_id: str, action: str, _retry: bool = True, **kwargs: Any
    ) -> HAAutomationResult:
        """Control a Home Assistant device."""
        logger.info("=" * 60)
        logger.info("[HA DEVICE CONTROL] Starting device control request")
        logger.info(f"  entity_id: {entity_id}")
        logger.info(f"  action: {action}")
        logger.info(f"  kwargs: {kwargs}")
        logger.info(f"  ha_url: {self.ha_url}")

        # Ensure initialized (lazy init if token appeared after startup)
        await self._ensure_initialized()

        token = self.ha_token
        if not token:
            logger.error("[HA DEVICE CONTROL] NO TOKEN AVAILABLE!")
            logger.error(f"  HOME_ASSISTANT_TOKEN env: {'set' if os.getenv('HOME_ASSISTANT_TOKEN') else 'not set'}")
            logger.info("=" * 60)
            return HAAutomationResult(
                entity_id=entity_id,
                action=action,
                success=False,
                error="Home Assistant not configured - no token available",
            )

        logger.info(f"  token: {len(token)} characters")

        # Map actions to HA services
        domain = entity_id.split(".")[0] if "." in entity_id else "homeassistant"
        service_map = {
            "turn_on": f"{domain}/turn_on",
            "turn_off": f"{domain}/turn_off",
            "toggle": f"{domain}/toggle",
            "trigger": "automation/trigger",
        }

        service = service_map.get(action, f"{domain}/{action}")
        url = f"{self.ha_url}/api/services/{service}"
        logger.info(f"  service: {service}")
        logger.info(f"  full URL: {url}")

        try:
            payload: Dict[str, Any] = {"entity_id": entity_id}
            payload.update(kwargs)
            logger.info(f"  payload: {payload}")

            headers = self._get_headers()
            logger.info("  headers: Authorization=Bearer (not shown), Content-Type=application/json")

            async with aiohttp.ClientSession() as session:
                logger.info(f"[HA DEVICE CONTROL] Sending POST request to {url}")
                async with session.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    status = response.status
                    response_text = await response.text()
                    logger.info(f"[HA DEVICE CONTROL] Response status: {status}")
                    logger.info(
                        f"[HA DEVICE CONTROL] Response body: {response_text[:500]}"
                        if len(response_text) > 500
                        else f"[HA DEVICE CONTROL] Response body: {response_text}"
                    )

                    # HA returns 200 even for non-existent entities!
                    # Check if response body contains any state changes
                    # Empty array [] means the entity wasn't found/controlled
                    response_data = None
                    try:
                        import json

                        response_data = json.loads(response_text) if response_text else []
                    except json.JSONDecodeError:
                        response_data = []

                    # Success only if HTTP 200 AND entity was actually affected
                    success = status == 200 and (isinstance(response_data, list) and len(response_data) > 0)
                    resulting: Optional[HAResultingState] = None
                    if success:
                        # The state HA reports back for this entity: what the call actually left it at (phone run 3:
                        # the judges had no way to see that brightness 3 of 255 is 1%).
                        for changed in response_data:
                            if isinstance(changed, dict) and changed.get("entity_id") == entity_id:
                                said = str(changed.get("state", "unknown")), changed.get("attributes") or {}
                                resulting = await self._with_unit(HAResultingState.from_state(*said))
                                break
                        if resulting is None or not self._is_requested_state(resulting, action, kwargs):
                            came = await self._comes_to(entity_id, action, kwargs)
                            resulting = came or resulting or await self._read_back(entity_id)
                    if status == 200 and not response_data:
                        # Nothing changed. An entity already in the requested state is not a failure (phone run 2,
                        # 2026-12-14: the lamp already on at 128 read as "had no effect", the task failed and deferred).
                        current = await self._comes_to(entity_id, action, kwargs)
                        if current is not None:
                            logger.info(f"[HA DEVICE CONTROL] '{entity_id}' is at {current.summary()}, as asked")
                            logger.info("=" * 60)
                            return HAAutomationResult(
                                entity_id=entity_id,
                                action=action,
                                success=True,
                                note=f"now at {current.summary()}",
                                resulting_state=current,
                            )

                    if not success:
                        if status == 200 and (not response_data or len(response_data) == 0):
                            # HA returned success but no entities were affected
                            # This can mean: entity doesn't exist, entity doesn't support action,
                            # or action had no effect (e.g., media_play with nothing paused)
                            if action in ("media_play", "media_pause", "media_stop"):
                                logger.error(
                                    f"[HA DEVICE CONTROL] FAILED! Action '{action}' had no effect on '{entity_id}'. "
                                    f"For media_play: ensure something is paused/queued. "
                                    f"To play new music, use Music Assistant tools (ma_search, ma_play)."
                                )
                            else:
                                logger.error(
                                    f"[HA DEVICE CONTROL] FAILED! Action '{action}' had no effect on '{entity_id}' "
                                    f"(entity may not exist or doesn't support this action)"
                                )
                        else:
                            logger.error(f"[HA DEVICE CONTROL] FAILED! Status {status}")
                        if status == 401:
                            logger.error("[HA DEVICE CONTROL] 401 Unauthorized - Token expired, attempting refresh")
                            if _retry and await self._try_refresh_token():
                                logger.info("[HA DEVICE CONTROL] Token refreshed, retrying...")
                                return await self.control_device(entity_id, action, _retry=False, **kwargs)
                            logger.error("[HA DEVICE CONTROL] Token refresh failed or retry exhausted")
                        elif status == 403:
                            logger.error("[HA DEVICE CONTROL] 403 Forbidden - Token lacks required permissions")
                        elif status == 404:
                            logger.error(f"[HA DEVICE CONTROL] 404 Not Found - Service {service} not found")

                    # Build appropriate error message
                    error_msg = None
                    if not success:
                        if status == 200 and (not response_data or len(response_data) == 0):
                            # More specific error based on action type
                            if action in ("media_play", "media_pause", "media_stop"):
                                error_msg = (
                                    f"Action '{action}' had no effect on '{entity_id}'. "
                                    f"media_play resumes paused content; to play NEW music, use Music Assistant tools (ma_search, ma_play)."
                                )
                            else:
                                error_msg = (
                                    f"Action '{action}' had no effect on '{entity_id}'. "
                                    f"Entity may not exist or doesn't support this action. "
                                    f"Use ha_list_entities to verify entity availability."
                                )
                        else:
                            error_msg = f"Status {status}: {response_text[:200]}"

                    logger.info("=" * 60)
                    return HAAutomationResult(
                        entity_id=entity_id,
                        action=action,
                        success=success,
                        error=error_msg,
                        resulting_state=resulting,
                    )
        except Exception as e:
            logger.error(f"[HA DEVICE CONTROL] Exception: {e}")
            import traceback

            logger.error(f"[HA DEVICE CONTROL] Traceback: {traceback.format_exc()}")
            logger.info("=" * 60)
            return HAAutomationResult(
                entity_id=entity_id,
                action=action,
                success=False,
                error=str(e),
            )

    async def trigger_automation(self, automation_id: str) -> HAAutomationResult:
        """Trigger a Home Assistant automation."""
        return await self.control_device(automation_id, "trigger")

    # ========== Notifications ==========

    async def send_notification(self, notification: HANotification, _retry: bool = True) -> bool:
        """Send a notification via Home Assistant."""
        if not self.ha_token:
            return False

        try:
            payload: Dict[str, Any] = {
                "title": notification.title,
                "message": notification.message,
            }
            if notification.data:
                payload["data"] = notification.data

            service = "notify/notify"
            if notification.target:
                service = f"notify/{notification.target}"

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.ha_url}/api/services/{service}",
                    headers=self._get_headers(),
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        return True
                    elif response.status == 401 and _retry:
                        logger.warning("[HA] send_notification: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.send_notification(notification, _retry=False)
                    return False
        except Exception as e:
            logger.error(f"Error sending notification: {e}")
            return False

    # ========== Token Refresh ==========

    async def _try_refresh_token(self, force: bool = False) -> bool:
        """Attempt to refresh the HA access token using the refresh token.

        Uses a lock to prevent concurrent refresh attempts and respects a minimum
        interval between refreshes to avoid hammering the auth endpoint.

        Home Assistant OAuth2 token refresh requires:
        - POST to /auth/token
        - Content-Type: application/x-www-form-urlencoded
        - Payload: client_id, grant_type=refresh_token, refresh_token

        Args:
            force: If True, skip the minimum interval check

        Returns:
            True if refresh succeeded, False otherwise
        """
        # Use lock to prevent concurrent refresh attempts
        async with self._token_refresh_lock:
            # Check if we refreshed recently (unless forced)
            if not force and self._last_token_refresh:
                elapsed = (datetime.now(timezone.utc) - self._last_token_refresh).total_seconds()
                if elapsed < self._token_refresh_min_interval:
                    logger.debug(f"[HA] Token refresh skipped - refreshed {elapsed:.1f}s ago")
                    return True  # Assume recent refresh is still valid

            refresh_token = os.getenv("HOME_ASSISTANT_REFRESH_TOKEN")
            client_id = os.getenv("HOME_ASSISTANT_CLIENT_ID")

            if not refresh_token:
                logger.warning("[HA] Token refresh: No refresh_token available")
                return False
            if not client_id:
                logger.warning("[HA] Token refresh: No client_id available")
                return False

            try:
                logger.info("[HA] Attempting token refresh...")
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        f"{self.ha_url}/auth/token",
                        data={
                            "grant_type": "refresh_token",
                            "refresh_token": refresh_token,
                            "client_id": client_id,
                        },
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as response:
                        if response.status == 200:
                            token_data = await response.json()
                            new_access_token = token_data.get("access_token")
                            new_refresh_token = token_data.get("refresh_token")

                            if new_access_token:
                                # Update environment variable and cached token
                                os.environ["HOME_ASSISTANT_TOKEN"] = new_access_token
                                self._ha_token = new_access_token
                                self._last_token_refresh = datetime.now(timezone.utc)

                                # Handle refresh token rotation (some OAuth servers rotate on each use)
                                if new_refresh_token and new_refresh_token != refresh_token:
                                    os.environ["HOME_ASSISTANT_REFRESH_TOKEN"] = new_refresh_token
                                    logger.info("[HA] Refresh token rotated and updated")
                                    # Try to persist to .env file for next restart
                                    self._persist_token_to_env("HOME_ASSISTANT_REFRESH_TOKEN", new_refresh_token)

                                logger.info("[HA] Token refreshed successfully!")
                                return True
                            logger.error("[HA] Token refresh response missing access_token")
                        elif response.status == 400:
                            body = await response.text()
                            logger.error(f"[HA] Token refresh failed (invalid grant): {body[:200]}")
                            # Refresh token may be revoked - clear it to prevent retry loops
                            if "invalid_grant" in body.lower():
                                logger.warning("[HA] Refresh token appears revoked - re-authentication required")
                                self._needs_reauth = True
                                self._reauth_reason = "Refresh token revoked or expired. Please re-authenticate."
                        else:
                            body = await response.text()
                            logger.error(f"[HA] Token refresh failed: HTTP {response.status} - {body[:200]}")
            except Exception as e:
                logger.error(f"[HA] Token refresh exception: {e}")
            return False

    def _persist_token_to_env(self, key: str, value: str) -> None:
        """Attempt to persist a token to the .env file for next restart.

        This is a best-effort operation - failure is logged but not fatal.
        """
        try:
            from ciris_engine.logic.utils.env_file import set_env_values
            from ciris_engine.logic.utils.path_resolution import get_env_file_path

            env_path = get_env_file_path()
            if env_path and env_path.exists():
                set_env_values(env_path, {key: value})
                logger.debug(f"[HA] Persisted {key} to .env file")
        except Exception as e:
            logger.debug(f"[HA] Could not persist {key} to .env: {e}")

    # ========== Sensor Data ==========

    async def _ensure_initialized(self) -> bool:
        """Lazy initialization - retry if token has become available since startup."""
        if self._initialized:
            return True
        if self._init_failures >= self._max_init_retries:
            return False
        if self.ha_token:
            logger.info("[HA] Token now available, attempting lazy initialization...")
            result = await self.initialize()
            if not result:
                self._init_failures += 1
                if self._init_failures >= self._max_init_retries:
                    logger.warning(
                        f"[HA] Initialization failed {self._init_failures} times, giving up. "
                        "Will not retry until adapter restart."
                    )
            return result
        return False

    async def get_all_entities(self, fresh: bool = False, _retry: bool = True) -> List[HADeviceState]:
        """Get all Home Assistant entities. From the cache where their names are enough.

        With ``fresh`` their states are wanted: they are read now, and where they cannot be, that is an error."""
        if not self.ha_token:
            # Set re-auth flag when called without token (e.g., during context enrichment)
            self._needs_reauth = True
            self._reauth_reason = "No Home Assistant token configured. Please authenticate."
            return []

        if not fresh and self._list_cache_timestamp and self._entity_list_cache:
            age = (datetime.now(timezone.utc) - self._list_cache_timestamp).total_seconds()
            if age < self._cache_ttl:
                return self._entity_list_cache

        # Ensure we're initialized (respects max retry limit)
        if not await self._ensure_initialized():
            return self._what_there_was(fresh)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.ha_url}/api/states",
                    headers=self._get_headers(),
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status == 200:
                        entities = await response.json()
                        result = []
                        for entity in entities:
                            attrs = entity.get("attributes", {})
                            state = HADeviceState(
                                entity_id=entity.get("entity_id", ""),
                                state=entity.get("state", "unknown"),
                                friendly_name=attrs.get("friendly_name", ""),
                                attributes=attrs,
                                domain=entity.get("entity_id", "").split(".")[0],
                            )
                            result.append(state)
                        self._list_cache_timestamp = datetime.now(timezone.utc)
                        self._entity_list_cache = result
                        logger.info(f"[HA] get_all_entities: Retrieved {len(result)} entities")
                        return result
                    elif response.status == 401 and _retry:
                        logger.warning("[HA] get_all_entities: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.get_all_entities(fresh, _retry=False)
                        logger.error("[HA] get_all_entities: Token refresh failed")
                    else:
                        body = await response.text()
                        logger.error(f"[HA] get_all_entities: HTTP {response.status} - {body[:200]}")
        except Exception as e:
            logger.error(f"[HA] get_all_entities: Exception - {e}")

        return self._what_there_was(fresh)

    def _what_there_was(self, fresh: bool) -> List[HADeviceState]:
        """Home Assistant gave no list. An old one is good for names, and says nothing about how things stand."""
        if fresh:
            raise ConnectionError("Home Assistant did not answer, so the states of its devices are not known")
        return self._entity_list_cache

    async def get_sensors_by_domain(self, domain: str, fresh: bool = False) -> List[HADeviceState]:
        """Get all entities in a specific domain (sensor, light, switch, etc.)."""
        entities = await self.get_all_entities(fresh)
        return [e for e in entities if e.domain == domain]

    # ========== Music Assistant Functionality ==========
    # These methods use HA service calls to interact with Music Assistant.
    # MA must be installed as an HA integration (music_assistant.* services).

    async def _get_ma_config_entry_id(self, _retry: bool = True) -> Optional[str]:
        """Get the Music Assistant config entry ID from Home Assistant."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.ha_url}/api/config/config_entries/entry",
                    headers=self._get_headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        entries = await response.json()
                        for entry in entries:
                            if entry.get("domain") == "music_assistant":
                                entry_id: str | None = entry.get("entry_id")
                                logger.info(f"[MA] Found config_entry_id: {entry_id}")
                                return entry_id
                    elif response.status == 401 and _retry:
                        logger.warning("[MA] _get_ma_config_entry_id: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self._get_ma_config_entry_id(_retry=False)
                    logger.warning("[MA] Could not find music_assistant config entry")
                    return None
        except Exception as e:
            logger.error(f"[MA] Error getting config entry: {e}")
            return None

    async def ma_search(
        self,
        query: str,
        media_types: Optional[List[str]] = None,
        limit: int = 10,
        _retry: bool = True,
    ) -> Dict[str, Any]:
        """Search Music Assistant library via HA service call.

        Uses music_assistant.search service through HA API.

        Args:
            query: Search query string
            media_types: Optional list of types to search (artist, album, track, playlist, radio)
            limit: Maximum results per type (default 10)

        Returns:
            Dict with search results
        """
        try:
            # Get MA config entry ID (required for search)
            config_entry_id = await self._get_ma_config_entry_id()

            # Use HA service call for MA search
            # Service: music_assistant.search
            service_data: Dict[str, Any] = {
                "name": query,
                "limit": limit,
            }
            if config_entry_id:
                service_data["config_entry_id"] = config_entry_id
            if media_types:
                service_data["media_type"] = media_types

            logger.info(f"[MA] Search request: {service_data}")

            async with aiohttp.ClientSession() as session:
                # Use ?return_response to get search results back
                async with session.post(
                    f"{self.ha_url}/api/services/music_assistant/search?return_response",
                    json=service_data,
                    headers={
                        "Authorization": f"Bearer {self.ha_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    response_body = await response.text()
                    logger.info(f"[MA] Search response: HTTP {response.status}, body: {response_body[:500]}")

                    if response.status == 200:
                        # Try to parse as JSON
                        try:
                            data = await response.json() if response_body else []
                        except Exception:
                            data = []

                        # HA service calls often return `[]` on success
                        # The actual results may be delivered via events
                        if not data or data == []:
                            logger.info(f"[MA] Search '{query}': service accepted (async results via events)")
                            return {
                                "success": True,
                                "query": query,
                                "results": [],
                                "note": "Search request accepted. Results may be async via events.",
                            }

                        logger.info(f"[MA] Search '{query}' via HA: got {len(data)} results")
                        return {"success": True, "query": query, "results": data}
                    elif response.status == 401 and _retry:
                        logger.warning("[MA] ma_search: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.ma_search(query, media_types, limit, _retry=False)
                        return {"success": False, "error": "Token refresh failed"}
                    elif response.status == 404:
                        return {
                            "success": False,
                            "error": "Music Assistant integration not found in Home Assistant",
                        }
                    else:
                        logger.error(f"[MA] Search failed: HTTP {response.status} - {response_body[:200]}")
                        return {
                            "success": False,
                            "error": f"MA search failed: HTTP {response.status}",
                        }
        except Exception as e:
            logger.error(f"[MA] Search exception: {e}")
            return {"error": str(e)}

    async def ma_play(
        self,
        media_id: str,
        player_id: Optional[str] = None,
        media_type: str = "track",
        enqueue: str = "play",
        _retry: bool = True,
    ) -> Dict[str, Any]:
        """Play media on Music Assistant via HA service call.

        Uses music_assistant.play_media service through HA API.

        Args:
            media_id: Media name, URI, or ID to play
            player_id: Target player entity ID (e.g., media_player.mass_living_room)
            media_type: Type of media (track, album, artist, playlist)
            enqueue: Queue behavior - play, next, add, replace

        Returns:
            Dict with play result including verification status
        """
        try:
            # Build service data - config_entry_id is NOT required and causes 400 if invalid
            service_data: Dict[str, Any] = {
                "media_id": media_id,
                "media_type": media_type,
                "enqueue": enqueue,
            }
            if player_id:
                service_data["entity_id"] = player_id

            logger.info(f"[MA] Play request: {service_data}")

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.ha_url}/api/services/music_assistant/play_media",
                    json=service_data,
                    headers={
                        "Authorization": f"Bearer {self.ha_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    response_body = await response.text()
                    logger.info(f"[MA] Play response: HTTP {response.status}, body: {response_body[:500]}")

                    if response.status == 401 and _retry:
                        logger.warning("[MA] ma_play: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.ma_play(media_id, player_id, media_type, enqueue, _retry=False)
                        return {"success": False, "error": "Token refresh failed"}
                    elif response.status == 404:
                        return {
                            "success": False,
                            "error": "Music Assistant integration not found in Home Assistant",
                        }
                    elif response.status != 200:
                        logger.error(f"[MA] Play failed: HTTP {response.status} - {response_body[:200]}")
                        return {
                            "success": False,
                            "error": f"MA play failed: HTTP {response.status}",
                            "details": response_body[:200],
                        }

                    # HTTP 200 received - but we need to verify playback actually started
                    # HA returns 200 for any valid service call even if media wasn't found

                    # Verify playback if we have a player_id - poll for state change
                    if player_id:
                        # Get initial state before play command took effect
                        # We need this to detect media_title changes for HA 2025.7.0 idle bug
                        initial_state = await self.get_device_state(player_id)
                        initial_media_title = ""
                        if initial_state:
                            initial_media_title = initial_state.attributes.get("media_title", "")

                        # Poll for up to 5 seconds for playback to start
                        max_wait = 5.0
                        check_interval = 0.5
                        elapsed = 0.0

                        while elapsed < max_wait:
                            await asyncio.sleep(check_interval)
                            elapsed += check_interval

                            player_state = await self.get_device_state(player_id)
                            if not player_state:
                                continue

                            current_state = player_state.state
                            media_title = player_state.attributes.get("media_title", "")
                            media_artist = player_state.attributes.get("media_artist", "")

                            # Accept "playing" or "buffering" as success indicators
                            if current_state in ("playing", "buffering"):
                                logger.info(
                                    f"[MA] Player state after {elapsed:.1f}s: {current_state}, "
                                    f"title='{media_title}', artist='{media_artist}'"
                                )
                                return {
                                    "success": True,
                                    "media_id": media_id,
                                    "player": player_id,
                                    "verified": True,
                                    "now_playing": {
                                        "title": media_title,
                                        "artist": media_artist,
                                    },
                                }

                            # Handle HA 2025.7.0 bug: state stays "idle" but media_title changes
                            # If media_title changed and we have a title, consider it a success
                            if current_state == "idle" and media_title and media_title != initial_media_title:
                                logger.info(
                                    f"[MA] Detected HA 2025.7.0 idle bug: state=idle but media changed. "
                                    f"title='{media_title}', artist='{media_artist}' (was '{initial_media_title}')"
                                )
                                return {
                                    "success": True,
                                    "media_id": media_id,
                                    "player": player_id,
                                    "verified": True,
                                    "now_playing": {
                                        "title": media_title,
                                        "artist": media_artist,
                                    },
                                    "note": "HA 2025.7.0 idle state bug detected - media_title changed indicating playback",
                                }

                        # Timeout - get final state for error message
                        player_state = await self.get_device_state(player_id)
                        if player_state:
                            current_state = player_state.state
                            media_title = player_state.attributes.get("media_title", "")
                            logger.warning(
                                f"[MA] Player state after {max_wait}s timeout: {current_state}, title='{media_title}'"
                            )
                            # Player exists but not playing after timeout
                            return {
                                "success": False,
                                "error": f"Playback did not start within {max_wait}s. Player state: {current_state}",
                                "player": player_id,
                                "suggestion": (
                                    "The track may not exist in Music Assistant, or the player "
                                    "may not be available. Try ma_search first to verify the track exists, "
                                    "and ma_players to list available players."
                                ),
                            }
                        else:
                            return {
                                "success": False,
                                "error": f"Could not verify player state for '{player_id}'",
                                "suggestion": "The player entity may not exist. Use ma_players to list available players.",
                            }

                    # No player_id specified - can't verify, return cautious response
                    return {
                        "success": True,
                        "media_id": media_id,
                        "verified": False,
                        "warning": "No player specified - could not verify playback started",
                    }

        except Exception as e:
            logger.error(f"[MA] Play exception: {e}")
            return {"success": False, "error": str(e)}

    async def ma_get_players(self, fresh: bool = True) -> Dict[str, Any]:
        """Get all Music Assistant players via HA entity query.

        Finds all media_player entities that belong to Music Assistant.

        Returns:
            Dict with player list and states
        """
        try:
            # Get all media_player entities and filter for MA players
            entities = await self.get_all_entities(fresh)
            ma_players = [
                {
                    "entity_id": e.entity_id,
                    "name": e.friendly_name,
                    "state": e.state,
                    "attributes": in_our_units(e.attributes),
                }
                for e in entities
                if e.domain == "media_player"
                and (
                    e.entity_id.startswith("media_player.mass_")
                    or e.attributes.get("mass_player_id")
                    or e.attributes.get("mass_player_type")  # MA-managed player
                    or e.attributes.get("app_id") == "music_assistant"  # Currently using MA
                    or "music_assistant" in str(e.attributes.get("friendly_name", "")).lower()
                )
            ]

            if not ma_players:
                # Fall back to all media players if no MA-specific ones found
                logger.warning("[MA] No Music Assistant players found, returning all media players")
                ma_players = [
                    {
                        "entity_id": e.entity_id,
                        "name": e.friendly_name,
                        "state": e.state,
                    }
                    for e in entities
                    if e.domain == "media_player"
                ]

            logger.info(f"[MA] Get players: found {len(ma_players)} (MA-controlled)")
            return {"success": True, "players": ma_players}
        except Exception as e:
            logger.error(f"[MA] Get players exception: {e}")
            return {"error": str(e)}

    async def ma_get_queue(self, player_id: str) -> Dict[str, Any]:
        """Get the queue for a Music Assistant player.

        Queries player attributes for queue info.

        Args:
            player_id: Player entity ID

        Returns:
            Dict with queue info from player attributes
        """
        try:
            state = await self.get_device_state(player_id)
            if not state:
                return {"error": f"Player not found: {player_id}"}

            # Extract queue info from player attributes
            attrs = state.attributes
            queue_info = {
                "player_id": player_id,
                "state": state.state,
                "current_track": attrs.get("media_title"),
                "current_artist": attrs.get("media_artist"),
                "current_album": attrs.get("media_album_name"),
                "queue_position": attrs.get("queue_position"),
                "queue_size": attrs.get("queue_size"),
                "shuffle": attrs.get("shuffle"),
                "repeat": attrs.get("repeat"),
            }

            logger.info(
                f"[MA] Get queue for {player_id}: position {queue_info.get('queue_position')}/{queue_info.get('queue_size')}"
            )
            return {"success": True, "queue": queue_info}
        except Exception as e:
            logger.error(f"[MA] Get queue exception: {e}")
            return {"error": str(e)}

    async def ma_browse(self, media_type: str = "artists", limit: int = 25, _retry: bool = True) -> Dict[str, Any]:
        """Browse Music Assistant library via HA service call.

        Uses music_assistant.get_library service.

        Args:
            media_type: Category to browse (artists, albums, tracks, playlists)
            limit: Maximum results

        Returns:
            Dict with browsable items
        """
        try:
            # Get MA config entry ID (may be required)
            config_entry_id = await self._get_ma_config_entry_id()

            service_data: Dict[str, Any] = {
                "media_type": media_type,
                "limit": limit,
            }
            if config_entry_id:
                service_data["config_entry_id"] = config_entry_id

            logger.info(f"[MA] Browse request: {service_data}")

            async with aiohttp.ClientSession() as session:
                # Note: ?return_response required for HA 2024.3+ to get response data
                async with session.post(
                    f"{self.ha_url}/api/services/music_assistant/get_library?return_response",
                    json=service_data,
                    headers={
                        "Authorization": f"Bearer {self.ha_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    response_body = await response.text()
                    logger.info(f"[MA] Browse response: HTTP {response.status}, body: {response_body[:500]}")

                    if response.status == 200:
                        try:
                            data = await response.json() if response_body else []
                        except Exception:
                            data = []
                        logger.info(f"[MA] Browse '{media_type}' via HA: success")
                        return {"success": True, "media_type": media_type, "items": data}
                    elif response.status == 401 and _retry:
                        logger.warning("[MA] ma_browse: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self.ma_browse(media_type, limit, _retry=False)
                        return {"success": False, "error": "Token refresh failed"}
                    elif response.status == 404:
                        return {"success": False, "error": "Music Assistant integration not found in Home Assistant"}
                    else:
                        logger.error(f"[MA] Browse failed: HTTP {response.status} - {response_body[:200]}")
                        return {"success": False, "error": f"MA browse failed: HTTP {response.status}"}
        except Exception as e:
            logger.error(f"[MA] Browse exception: {e}")
            return {"error": str(e)}

    # ========== Camera Functionality ==========

    async def get_available_cameras(self) -> List[str]:
        """Get list of available camera names."""
        return list(self.camera_urls.keys())

    async def get_camera_stream_url(self, camera_name: str) -> Optional[str]:
        """Get RTSP stream URL for a camera."""
        return self.camera_urls.get(camera_name)

    async def get_camera_status(
        self, camera_name: Optional[str] = None
    ) -> Union[CameraStatus, Dict[str, CameraStatus]]:
        """Get status of camera(s)."""
        if not OPENCV_AVAILABLE:
            if camera_name:
                return CameraStatus(
                    camera_name=camera_name,
                    stream_url=self.camera_urls.get(camera_name, ""),
                    is_online=False,
                    last_check=datetime.now(timezone.utc),
                )
            return {}

        if camera_name:
            url = self.camera_urls.get(camera_name, "")
            is_online = False
            if url:
                cap = cv2.VideoCapture(url)
                is_online = cap.isOpened()
                cap.release()
            return CameraStatus(
                camera_name=camera_name,
                stream_url=url,
                is_online=is_online,
                last_check=datetime.now(timezone.utc),
            )

        # Get all camera statuses
        results: Dict[str, CameraStatus] = {}
        for name, url in self.camera_urls.items():
            cap = cv2.VideoCapture(url)
            is_online = cap.isOpened()
            cap.release()
            results[name] = CameraStatus(
                camera_name=name,
                stream_url=url,
                is_online=is_online,
                last_check=datetime.now(timezone.utc),
            )
        return results

    async def extract_camera_frames(
        self, camera_name: str, num_frames: int = 5, interval_ms: int = 200
    ) -> List[CameraFrame]:
        """
        Extract frames from a camera stream.

        Returns frame metadata (not raw image data) for type safety.
        Use with vision pipeline for analysis.
        """
        if not OPENCV_AVAILABLE:
            logger.warning("OpenCV not available for frame extraction")
            return []

        url = self.camera_urls.get(camera_name)
        if not url:
            logger.error(f"Camera {camera_name} not configured")
            return []

        frames: List[CameraFrame] = []
        try:
            cap = cv2.VideoCapture(url)
            if not cap.isOpened():
                logger.error(f"Could not open stream for {camera_name}")
                return []

            for i in range(num_frames):
                ret, frame = cap.read()
                if ret:
                    height, width = frame.shape[:2]
                    channels = frame.shape[2] if len(frame.shape) > 2 else 1
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    brightness = float(np.mean(gray))

                    frames.append(
                        CameraFrame(
                            camera_name=camera_name,
                            timestamp=datetime.now(timezone.utc),
                            width=width,
                            height=height,
                            channels=channels,
                            brightness=brightness,
                            motion_detected=False,  # Set by detection loop
                            frame_index=i,
                        )
                    )
                    await asyncio.sleep(interval_ms / 1000.0)
                else:
                    break

            cap.release()
            logger.info(f"Extracted {len(frames)} frames from {camera_name}")

        except Exception as e:
            logger.error(f"Error extracting frames from {camera_name}: {e}")

        return frames

    async def analyze_camera_feed(self, camera_name: str, duration_seconds: int = 10) -> CameraAnalysisResult:
        """
        Analyze camera feed for motion detection.

        Returns analysis result with motion detection and brightness metrics.
        """
        if not OPENCV_AVAILABLE:
            return CameraAnalysisResult(
                camera_name=camera_name,
                duration_seconds=duration_seconds,
                error="OpenCV not available",
            )

        url = self.camera_urls.get(camera_name)
        if not url:
            return CameraAnalysisResult(
                camera_name=camera_name,
                duration_seconds=duration_seconds,
                error=f"Camera {camera_name} not configured",
            )

        try:
            cap = cv2.VideoCapture(url)
            if not cap.isOpened():
                return CameraAnalysisResult(
                    camera_name=camera_name,
                    duration_seconds=duration_seconds,
                    error=f"Could not open stream for {camera_name}",
                )

            frame_count = 0
            brightness_sum = 0.0
            motion_detected = False
            previous_frame: Optional[Any] = None
            motion_threshold = 5000

            start_time = asyncio.get_event_loop().time()
            while (asyncio.get_event_loop().time() - start_time) < duration_seconds:
                ret, frame = cap.read()
                if not ret:
                    break

                frame_count += 1
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                brightness_sum += float(np.mean(gray))

                if previous_frame is not None:
                    diff = cv2.absdiff(previous_frame, gray)
                    non_zero_count = int(np.count_nonzero(diff > 30))
                    if non_zero_count > motion_threshold:
                        motion_detected = True

                previous_frame = gray.copy()
                await asyncio.sleep(0.1)

            cap.release()

            return CameraAnalysisResult(
                camera_name=camera_name,
                duration_seconds=duration_seconds,
                frames_analyzed=frame_count,
                motion_detected=motion_detected,
                average_brightness=brightness_sum / frame_count if frame_count > 0 else 0.0,
            )

        except Exception as e:
            logger.error(f"Error analyzing camera {camera_name}: {e}")
            return CameraAnalysisResult(
                camera_name=camera_name,
                duration_seconds=duration_seconds,
                error=str(e),
            )

    # ========== Event Detection ==========

    async def detect_motion(self, camera_name: str, sensitivity: float = 0.5) -> bool:
        """Quick motion detection on camera feed."""
        result = await self.analyze_camera_feed(camera_name, duration_seconds=3)
        return result.motion_detected

    async def start_event_detection(self, camera_name: str) -> bool:
        """Start continuous event detection for a camera."""
        if camera_name in self._detection_tasks:
            logger.warning(f"Detection already running for {camera_name}")
            return False

        if not OPENCV_AVAILABLE:
            logger.error("OpenCV not available for event detection")
            return False

        task = asyncio.create_task(self._detection_loop(camera_name))
        self._detection_tasks[camera_name] = task
        logger.info(f"Started event detection for {camera_name}")
        return True

    async def stop_event_detection(self, camera_name: str) -> bool:
        """Stop event detection for a camera."""
        if camera_name in self._detection_tasks:
            self._detection_tasks[camera_name].cancel()
            del self._detection_tasks[camera_name]
            logger.info(f"Stopped event detection for {camera_name}")
            return True
        return False

    async def _detection_loop(self, camera_name: str) -> None:
        """Main detection loop for a camera."""
        url = self.camera_urls.get(camera_name)
        if not url:
            return

        previous_frame: Optional[Any] = None
        last_event_time: Dict[str, datetime] = {}
        cooldown_seconds = 10

        try:
            while True:
                # CC 4.2.1.1: the loop fires Home Assistant events on its own
                # schedule, outside the act gate, so it holds itself under a halt.
                # The baseline frame is dropped so motion is not measured across it.
                if (await read_halt_latch()).halted:
                    previous_frame = None
                    await hold_tick()
                    continue
                try:
                    cap = cv2.VideoCapture(url)
                    if not cap.isOpened():
                        await asyncio.sleep(5)
                        continue

                    ret, frame = cap.read()
                    cap.release()

                    if not ret:
                        await asyncio.sleep(5)
                        continue

                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

                    # Motion detection
                    if previous_frame is not None:
                        diff = cv2.absdiff(previous_frame, gray)
                        _, thresh = cv2.threshold(diff, 30, 255, cv2.THRESH_BINARY)
                        changed_pixels = int(np.count_nonzero(thresh))
                        total_pixels = int(thresh.shape[0] * thresh.shape[1])
                        change_pct = float(changed_pixels) / float(total_pixels)

                        if change_pct > 0.02:  # 2% threshold
                            now = datetime.now(timezone.utc)
                            last_motion = last_event_time.get("motion", datetime.min.replace(tzinfo=timezone.utc))
                            if (now - last_motion).total_seconds() > cooldown_seconds:
                                event = DetectionEvent(
                                    event_type=EventType.MOTION,
                                    camera_name=camera_name,
                                    confidence=min(change_pct * 10, 1.0),
                                    timestamp=now,
                                    zones=[],
                                    description=f"Motion detected ({change_pct:.1%} change)",
                                    ha_event_type=HAEventType.CAMERA_MOTION,
                                )
                                self._event_history.append(event)
                                await self._send_ha_event(event)
                                last_event_time["motion"] = now

                    previous_frame = gray.copy()
                    await asyncio.sleep(3)

                except asyncio.CancelledError:
                    raise  # Re-raise to exit loop cleanly
                except Exception as e:
                    logger.error(f"Detection loop error for {camera_name}: {e}")
                    await asyncio.sleep(5)
        except asyncio.CancelledError:
            logger.debug(f"Detection loop cancelled for {camera_name}")

    async def _send_ha_event(self, event: DetectionEvent, _retry: bool = True) -> bool:
        """Send detection event to Home Assistant."""
        if not self.ha_token:
            return False

        try:
            payload = {
                "type": "camera_event",
                "event_type": event.ha_event_type,
                "camera": event.camera_name,
                "confidence": event.confidence,
                "description": event.description,
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.ha_url}/api/events/ciris_camera_event",
                    headers=self._get_headers(),
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        return True
                    elif response.status == 401 and _retry:
                        logger.warning("[HA] _send_ha_event: 401 - attempting token refresh")
                        if await self._try_refresh_token():
                            return await self._send_ha_event(event, _retry=False)
                    return False
        except Exception as e:
            logger.error(f"Failed to send HA event: {e}")
            return False

    def get_event_history(self, limit: int = 100) -> List[DetectionEvent]:
        """Get recent detection events."""
        return self._event_history[-limit:]

    async def cleanup(self) -> None:
        """Clean up resources."""
        for camera_name in list(self._detection_tasks.keys()):
            await self.stop_event_detection(camera_name)
        self._entity_list_cache.clear()
        logger.info("HAIntegrationService cleaned up")
