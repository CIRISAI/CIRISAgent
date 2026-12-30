"""
Pydantic schemas for Home Assistant integration.

Provides type-safe data structures for events, camera frames, and device states.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional

from pydantic import BaseModel, Field


class EventType(str, Enum):
    """Types of events that can be detected."""

    PERSON = "person"
    VEHICLE = "vehicle"
    ANIMAL = "animal"
    PACKAGE = "package"
    MOTION = "motion"
    ACTIVITY = "activity"


class HAEventType(str, Enum):
    """Home Assistant camera event types."""

    CAMERA_PERSON = "camera_person"
    CAMERA_VEHICLE = "camera_vehicle"
    CAMERA_ANIMAL = "camera_animal"
    CAMERA_PACKAGE = "camera_package"
    CAMERA_MOTION = "camera_motion"
    CAMERA_ACTIVITY = "camera_activity"


class DetectionEvent(BaseModel):
    """Represents a detected event from camera analysis."""

    event_type: EventType = Field(..., description="Type of event detected")
    camera_name: str = Field(..., description="Name of the camera that detected the event")
    confidence: float = Field(..., ge=0.0, le=1.0, description="Confidence score 0-1")
    timestamp: datetime = Field(default_factory=datetime.now, description="When the event was detected")
    zones: List[str] = Field(default_factory=list, description="Detection zones triggered")
    description: str = Field("", description="Human-readable description of the event")
    ha_event_type: HAEventType = Field(default=HAEventType.CAMERA_MOTION, description="HA event type mapping")

    class Config:
        """Pydantic configuration."""

        use_enum_values = True


class CameraFrame(BaseModel):
    """Represents extracted camera frame data."""

    camera_name: str = Field(..., description="Name of the camera")
    timestamp: datetime = Field(default_factory=datetime.now, description="When the frame was captured")
    width: int = Field(..., gt=0, description="Frame width in pixels")
    height: int = Field(..., gt=0, description="Frame height in pixels")
    channels: int = Field(default=3, description="Number of color channels")
    brightness: float = Field(default=0.0, ge=0.0, le=255.0, description="Average brightness")
    motion_detected: bool = Field(default=False, description="Whether motion was detected")
    frame_index: int = Field(default=0, ge=0, description="Index of this frame in sequence")

    class Config:
        """Pydantic configuration."""

        arbitrary_types_allowed = True


class CameraStatus(BaseModel):
    """Status of a camera."""

    camera_name: str = Field(..., description="Name of the camera")
    stream_url: str = Field(..., description="RTSP stream URL")
    is_online: bool = Field(default=False, description="Whether camera is accessible")
    last_check: Optional[datetime] = Field(default=None, description="Last status check time")


class CameraAnalysisResult(BaseModel):
    """Result of camera feed analysis."""

    camera_name: str = Field(..., description="Name of the analyzed camera")
    duration_seconds: int = Field(..., ge=0, description="Duration of analysis")
    frames_analyzed: int = Field(default=0, ge=0, description="Number of frames processed")
    motion_detected: bool = Field(default=False, description="Whether motion was detected")
    objects_detected: List[str] = Field(default_factory=list, description="Objects found in frames")
    average_brightness: float = Field(default=0.0, ge=0.0, description="Average frame brightness")
    error: Optional[str] = Field(default=None, description="Error message if analysis failed")


class HADeviceState(BaseModel):
    """Home Assistant device state."""

    entity_id: str = Field(..., description="Home Assistant entity ID")
    state: str = Field(..., description="Current state value")
    friendly_name: str = Field(default="", description="Human-readable name")
    last_changed: Optional[datetime] = Field(default=None, description="When state last changed")
    last_updated: Optional[datetime] = Field(default=None, description="When state was last updated")
    attributes: Dict[str, Any] = Field(default_factory=dict, description="Entity attributes")
    domain: str = Field(default="", description="Entity domain (light, switch, etc.)")


#: What Home Assistant counts on a scale of its own: the name it has with us, in percent, and where that scale ends.
_IN_PERCENT = {"brightness": ("brightness_pct", 255), "volume_level": ("volume_pct", 1)}


def in_our_units(attributes: Mapping[str, Any]) -> Dict[str, Any]:
    """An entity's attributes as people, the model and the judges are told them: percent and kelvin, one number each.

    77 is 30 percent of 255. Told as 77, it was taken for 77 percent, and the lamp ended at 12 (CIRISAgent#1521).
    """
    ours: Dict[str, Any] = {}
    for key, value in attributes.items():
        if key in _IN_PERCENT:
            name, end = _IN_PERCENT[key]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                ours[name] = int(round(value * 100 / end))
        elif key != "color_temp":  # in mireds, beside color_temp_kelvin
            ours[key] = value
    return ours


class HAResultingState(BaseModel):
    """An entity's state after a control call, as Home Assistant reports it (its response, or a fresh read)."""

    state: str = Field(..., description="The entity's state value (on, off, ...)")
    brightness_pct: Optional[int] = Field(default=None, ge=0, le=100, description="Light brightness in percent")
    volume_pct: Optional[int] = Field(default=None, ge=0, le=100, description="A player's volume in percent")
    is_volume_muted: Optional[bool] = Field(default=None, description="Whether a player is muted")
    percentage: Optional[int] = Field(default=None, ge=0, le=100, description="A fan's speed in percent")
    temperature: Optional[float] = Field(default=None, description="What a thermostat is set to")
    temperature_unit: Optional[str] = Field(
        default=None, description="The unit of temperature, as Home Assistant is set"
    )
    color_mode: Optional[str] = Field(default=None, description="The light's colour mode")
    color_temp_kelvin: Optional[int] = Field(default=None, description="Colour temperature in kelvin")
    rgb_color: Optional[List[int]] = Field(default=None, description="RGB colour")
    hs_color: Optional[List[float]] = Field(default=None, description="Hue/saturation colour")
    xy_color: Optional[List[float]] = Field(default=None, description="CIE xy colour")

    @classmethod
    def from_state(cls, state: str, as_kept: Mapping[str, Any]) -> "HAResultingState":
        attributes = in_our_units(as_kept)

        def _ints(key: str) -> Optional[List[int]]:
            value = attributes.get(key)
            return [int(v) for v in value] if isinstance(value, (list, tuple)) else None

        def _floats(key: str) -> Optional[List[float]]:
            value = attributes.get(key)
            return [float(v) for v in value] if isinstance(value, (list, tuple)) else None

        def _int(key: str) -> Optional[int]:
            value = attributes.get(key)
            return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        mode, temperature = attributes.get("color_mode"), attributes.get("temperature")
        muted = attributes.get("is_volume_muted")
        return cls(
            state=state,
            brightness_pct=_int("brightness_pct"),
            volume_pct=_int("volume_pct"),
            is_volume_muted=muted if isinstance(muted, bool) else None,
            percentage=_int("percentage"),
            temperature=float(temperature) if isinstance(temperature, (int, float)) else None,
            color_mode=mode if isinstance(mode, str) else None,
            color_temp_kelvin=_int("color_temp_kelvin"),
            rgb_color=_ints("rgb_color"),
            hs_color=_floats("hs_color"),
            xy_color=_floats("xy_color"),
        )

    def summary(self) -> str:
        """ "on, brightness 1%" -- the state, and beside it what somebody can set."""
        said = [self.state]
        for name, percent in (
            ("brightness", self.brightness_pct),
            ("volume", self.volume_pct),
            ("speed", self.percentage),
        ):
            if percent is not None:
                said.append(f"{name} {percent}%")
        if self.is_volume_muted:
            said.append("muted")
        if self.temperature is not None:
            said.append(f"set to {self.temperature:g} {self.temperature_unit or 'degrees'}")
        return ", ".join(said)


class HAAutomationResult(BaseModel):
    """Result of triggering a Home Assistant automation."""

    entity_id: str = Field(..., description="Entity that was triggered")
    action: str = Field(..., description="Action that was performed")
    success: bool = Field(..., description="Whether the action succeeded")
    timestamp: datetime = Field(default_factory=datetime.now, description="When the action was performed")
    error: Optional[str] = Field(default=None, description="Error message if action failed")
    note: Optional[str] = Field(
        default=None,
        description="What was read when Home Assistant named no change, e.g. 'now at on, brightness 50%'",
    )
    resulting_state: Optional[HAResultingState] = Field(
        default=None, description="The entity's state after the call (HA's response, or a fresh read)"
    )


class HANotification(BaseModel):
    """Home Assistant notification to send."""

    title: str = Field(..., description="Notification title")
    message: str = Field(..., description="Notification message")
    target: Optional[str] = Field(default=None, description="Target device/service")
    data: Dict[str, Any] = Field(default_factory=dict, description="Additional notification data")


class EventSubscription(BaseModel):
    """Subscription to Home Assistant events."""

    event_types: List[EventType] = Field(default_factory=list, description="Event types to subscribe to")
    cameras: List[str] = Field(default_factory=list, description="Cameras to monitor (empty = all)")
    callback_url: Optional[str] = Field(default=None, description="Webhook URL for event delivery")
    sensitivity: float = Field(default=0.7, ge=0.0, le=1.0, description="Detection sensitivity")


# =============================================================================
# Music Assistant Schemas
# =============================================================================


class MAMediaType(str, Enum):
    """Music Assistant media types for search."""

    ARTIST = "artist"
    ALBUM = "album"
    TRACK = "track"
    PLAYLIST = "playlist"
    RADIO = "radio"


class MAMediaItem(BaseModel):
    """A media item from Music Assistant."""

    item_id: str = Field(..., description="Unique item ID")
    name: str = Field(..., description="Item name/title")
    media_type: MAMediaType = Field(..., description="Type of media")
    uri: Optional[str] = Field(None, description="Music Assistant URI")
    artist: Optional[str] = Field(None, description="Artist name (for tracks/albums)")
    album: Optional[str] = Field(None, description="Album name (for tracks)")
    duration: Optional[int] = Field(None, description="Duration in seconds")
    image_url: Optional[str] = Field(None, description="Cover art URL")
    provider: Optional[str] = Field(None, description="Music provider (spotify, tidal, etc.)")


class MASearchResult(BaseModel):
    """Search results from Music Assistant."""

    query: str = Field(..., description="Original search query")
    artists: List[MAMediaItem] = Field(default_factory=list, description="Matching artists")
    albums: List[MAMediaItem] = Field(default_factory=list, description="Matching albums")
    tracks: List[MAMediaItem] = Field(default_factory=list, description="Matching tracks")
    playlists: List[MAMediaItem] = Field(default_factory=list, description="Matching playlists")
    total_results: int = Field(0, description="Total number of results")


class MAQueueItem(BaseModel):
    """An item in a Music Assistant queue."""

    queue_item_id: str = Field(..., description="Queue item ID")
    name: str = Field(..., description="Track name")
    artist: Optional[str] = Field(None, description="Artist name")
    duration: Optional[int] = Field(None, description="Duration in seconds")
    position: int = Field(0, description="Position in queue")
    is_playing: bool = Field(False, description="Whether currently playing")


class MAPlayerState(BaseModel):
    """State of a Music Assistant player."""

    player_id: str = Field(..., description="Player entity ID")
    name: str = Field(..., description="Player friendly name")
    state: str = Field(..., description="Player state (playing, paused, idle, off)")
    current_item: Optional[MAMediaItem] = Field(None, description="Currently playing item")
    volume_level: float = Field(0.0, ge=0.0, le=1.0, description="Volume 0-1")
    queue_size: int = Field(0, description="Number of items in queue")
