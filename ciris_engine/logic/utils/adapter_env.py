"""What an adapter's part of the setup form may set in `.env`.

The form comes from outside, and `.env` also says which model answers, at which address, and with whose key. Those
have fields of their own. An adapter sets what its manifest declares, Discord what its configuration reads, and nothing
else. tests/ciris_engine/logic/utils/test_adapter_env.py holds this list against both.
"""

import logging
from typing import Any, Dict, Mapping

logger = logging.getLogger(__name__)

#: An adapter's own fields, where the form names the field and not the setting.
SETTING_BY_FIELD: Dict[str, str] = {
    "access_token": "HOME_ASSISTANT_TOKEN",
    "refresh_token": "HOME_ASSISTANT_REFRESH_TOKEN",
    "base_url": "HOME_ASSISTANT_URL",
    "client_id": "HOME_ASSISTANT_CLIENT_ID",
}

SETTINGS_OF_ADAPTERS = frozenset(
    {
        "CIRIS_A2A_HOST",
        "CIRIS_A2A_PORT",
        "CIRIS_A2A_TIMEOUT",
        "CIRIS_ACCORD_METRICS_CONSENT",
        "CIRIS_ACCORD_METRICS_TRACE_LEVEL",
        "CIRIS_NOAA_USER_AGENT",
        "CIRIS_OPENWEATHERMAP_API_KEY",
        "CIRIS_OSM_USER_AGENT",
        "CIRIS_REDDIT_CLIENT_ID",
        "CIRIS_REDDIT_CLIENT_SECRET",
        "CIRIS_REDDIT_PASSWORD",
        "CIRIS_REDDIT_SUBREDDIT",
        "CIRIS_REDDIT_USERNAME",
        "CIRIS_REDDIT_USER_AGENT",
        "CIRIS_SAMPLE_TOKEN",
        "CIRIS_SAMPLE_URL",
        "CIRIS_SQL_EXTERNAL_DATA_CONFIG",
        "CIRIS_WEATHER_DEFAULT_LOCATION",
        "CIRIS_WEATHER_UNITS",
        "CIRIS_WEATHER_UPDATE_INTERVAL",
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_CHANNEL_IDS",
        "DISCORD_DEFERRAL_CHANNEL_ID",
        "DISCORD_HOME_CHANNEL_ID",
        "ELEVENLABS_API_KEY",
        "EVENT_DETECTION_SENSITIVITY",
        "GEMINI_API_KEY",
        "GO2RTC_SERVER_URL",
        "GOOGLE_PLACES_API_KEY",
        "HOME_ASSISTANT_CLIENT_ID",
        "HOME_ASSISTANT_REFRESH_TOKEN",
        "HOME_ASSISTANT_TOKEN",
        "HOME_ASSISTANT_URL",
        "NOTION_API_KEY",
        "PUBLIC_API_CONTACT_EMAIL",  # weather and navigation read it; the wizard asks for it itself
        "SHERPA_ONNX_MODEL_DIR",
        "SHERPA_ONNX_RUNTIME_DIR",
        "TRELLO_API_KEY",
        "TRELLO_TOKEN",
        "WA_USER_IDS",  # Discord's: which of its users are Wise Authorities there
        "WEATHER_API_KEY",
        "WEBRTC_CAMERA_URLS",
    }
)


def settings_from_form(form: Mapping[str, Any]) -> Dict[str, str]:
    """The settings an adapter's part of the form may write, by their names in `.env`.

    A field that is no setting stays with the adapter, which stores its own configuration.
    """
    settings: Dict[str, str] = {}
    for field, value in form.items():
        name = SETTING_BY_FIELD.get(field, field)
        if name not in SETTINGS_OF_ADAPTERS:
            level = logging.WARNING if name.isupper() else logging.DEBUG
            logger.log(level, "[SETUP] %r is not an adapter's setting: not written to .env", str(name)[:64])
        elif value is not None:
            settings[name] = ("true" if value else "false") if isinstance(value, bool) else str(value)
    return settings
