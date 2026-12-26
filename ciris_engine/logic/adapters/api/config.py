"""Configuration schema for API adapter."""

import os
from typing import Optional

from pydantic import BaseModel, Field

from ciris_engine.constants import DEFAULT_API_HOST, DEFAULT_API_PORT, PHONE_API_BIND_HOST

#: The host in each phone platform's IDENTITY strings (see `APIAdapterConfig.identity_host`). These are the
#: values every existing install already has, written down so that moving the listener cannot rename them.
#: Android listened on all interfaces until 3.0.10 and so has always been `api_0.0.0.0_8080`.
ANDROID_API_IDENTITY_HOST = "0.0.0.0"
IOS_API_IDENTITY_HOST = "127.0.0.1"

#: Sets `identity_host` where no config object is handed over.
API_IDENTITY_HOST_ENV = "CIRIS_API_IDENTITY_HOST"


def _pages_from_elsewhere() -> list[str]:
    """Which web pages under another address may talk to this agent. Its own pages need no leave.

    On a person's own machine none: a page open in any browser there reaches 127.0.0.1, and it could read what the
    agent tells without a session, or finish a setup that is under way. Behind CIRIS Manager all, as it was: the web
    interface may have another name than the API there. CIRIS_API_CORS_ORIGINS names others, a JSON list.

    The Manager says so itself, by its flag or by the token it gives each agent. `is_managed()` also goes by mounted
    folders, and those are there in every Docker installation on somebody's own computer.
    """
    managed = os.getenv("CIRIS_MANAGED", "").lower() == "true" or bool(os.getenv("CIRIS_SERVICE_TOKEN"))
    return ["*"] if managed else []


class APIAdapterConfig(BaseModel):
    """Configuration for the API adapter.

    Security Note:
    - Default host is 127.0.0.1 (localhost only) for security
    - Set host to 0.0.0.0 only when you need external access
    - Always use proper firewall rules when binding to all interfaces
    - Consider using a reverse proxy (nginx, etc.) for production deployments
    """

    host: str = Field(
        default=DEFAULT_API_HOST,
        description="API server host (127.0.0.1 for localhost only, 0.0.0.0 for all interfaces)",
    )
    port: int = Field(default=DEFAULT_API_PORT, description="API server port")

    #: The host in this adapter's IDENTITY: its home channel id and its adapter id, both
    #: `api_{identity host}_{port}`. None means the bind host, which is what every install has had.
    #:
    #: IT IS NOT THE BIND ADDRESS, and must not be derived from it where the two can differ. Stored rows refer
    #: to these strings: a memory is stamped with the room it was learned in (`room:<channel id>`) and recalled
    #: only there, adapter settings are kept under `adapter.{adapter_id}.*`, and the adapter's observer
    #: certificate is issued to the adapter id. Change the string and the agent no longer recalls what it
    #: learned in its home channel, and its adapter settings are orphaned. So a platform that moves its
    #: listener (Android, from all interfaces to loopback) pins this to the value it has always had and
    #: changes only `host`.
    identity_host: Optional[str] = Field(
        default=None,
        description="Host used in the home channel id and adapter id; None means the bind host",
    )

    cors_enabled: bool = Field(default=True, description="Enable CORS support")
    cors_origins: list[str] = Field(
        default_factory=_pages_from_elsewhere,
        description="Web pages under another address that may talk to this agent; none unless CIRIS Manager runs it",
    )
    cors_allow_credentials: bool = Field(
        default=False,
        description="Allow credentialed CORS requests (must not be combined with wildcard origins)",
    )

    max_request_size: int = Field(default=1024 * 1024, description="Maximum request size in bytes")
    request_timeout: float = Field(default=30.0, description="Request timeout in seconds")

    enable_swagger: bool = Field(default=True, description="Enable Swagger/OpenAPI documentation")
    enable_redoc: bool = Field(default=True, description="Enable ReDoc documentation")

    rate_limit_enabled: bool = Field(default=True, description="Enable rate limiting")
    rate_limit_per_minute: int = Field(default=60, description="Requests per minute limit")

    auth_enabled: bool = Field(default=True, description="Enable authentication")

    # Timeout configuration
    #: None means "use the LLM time budget" (#1186): the interact deadline is
    #: `active_budget().interact_deadline_s` — 195s against a hosted model,
    #: 900s against one on the user's own hardware. A number here is an
    #: explicit operator choice and wins over the budget; only the
    #: CIRIS_API_INTERACTION_TIMEOUT env var beats it. There is deliberately
    #: no numeric default: a second default for one knob is how the two
    #: drifted apart before (55s here vs 110s in the resolver, #1013).
    interaction_timeout: Optional[float] = Field(
        default=None,
        description="Timeout for agent interactions in seconds; None uses the LLM budget's interact deadline",
    )

    # Proxy configuration
    proxy_path: str = Field(
        default="", description="Base path when running behind reverse proxy (e.g., /api/sage-2wnuc8)"
    )
    agent_id: str = Field(default="", description="Agent ID when running in managed mode")

    def identity(self) -> str:
        """`api_{identity host}_{port}`: this adapter's home channel id and its adapter id.

        The ONE place the string is built. See `identity_host` for why it is not built from the bind address.
        """
        return f"api_{self.identity_host or self.host}_{self.port}"

    def get_home_channel_id(self, host: Optional[str] = None, port: Optional[int] = None) -> str:
        """The home channel id: `identity()`.

        `host` and `port` are IGNORED. Callers used to pass the config's own bind host and port back in, which
        is how the identity came to follow the bind address. They are still accepted so that an entry point
        written against that signature starts, and gets the same answer as everyone else.
        """
        return self.identity()

    def load_env_vars(self) -> None:
        """Load configuration from environment variables if present."""
        from ciris_engine.logic.config.env_utils import get_env_var

        env_host = get_env_var("CIRIS_API_HOST")
        if env_host:
            self.host = env_host

        env_identity_host = get_env_var(API_IDENTITY_HOST_ENV)
        if env_identity_host:
            self.identity_host = env_identity_host

        env_port = get_env_var("CIRIS_API_PORT")
        if env_port:
            try:
                self.port = int(env_port)
            except ValueError:
                pass

        env_cors = get_env_var("CIRIS_API_CORS_ENABLED")
        if env_cors is not None:
            self.cors_enabled = env_cors.lower() in ("true", "1", "yes", "on")

        env_auth = get_env_var("CIRIS_API_AUTH_ENABLED")
        if env_auth is not None:
            self.auth_enabled = env_auth.lower() in ("true", "1", "yes", "on")

        env_timeout = get_env_var("CIRIS_API_INTERACTION_TIMEOUT")
        if env_timeout:
            try:
                self.interaction_timeout = float(env_timeout)
            except ValueError:
                pass

        # Rate limit overrides. Bursty load-test / model_eval workloads submit
        # 20+ messages in sub-second windows and need the cap raised; a plain
        # boolean opt-out is also useful for testing.
        env_rate_enabled = get_env_var("CIRIS_API_RATE_LIMIT_ENABLED")
        if env_rate_enabled is not None:
            self.rate_limit_enabled = env_rate_enabled.lower() in ("true", "1", "yes", "on")

        env_rate_per_min = get_env_var("CIRIS_API_RATE_LIMIT_PER_MINUTE")
        if env_rate_per_min:
            try:
                self.rate_limit_per_minute = int(env_rate_per_min)
            except ValueError:
                pass

        env_cors_origins = get_env_var("CIRIS_API_CORS_ORIGINS")
        if env_cors_origins:
            try:
                import json

                self.cors_origins = json.loads(env_cors_origins)
            except ValueError:  # JSONDecodeError inherits from ValueError
                pass

        env_cors_credentials = get_env_var("CIRIS_API_CORS_ALLOW_CREDENTIALS")
        if env_cors_credentials is not None:
            self.cors_allow_credentials = env_cors_credentials.lower() in ("true", "1", "yes", "on")

        # Check for proxy/managed mode configuration
        env_agent_id = get_env_var("CIRIS_AGENT_ID")
        if env_agent_id:
            self.agent_id = env_agent_id
            # When agent ID is set, we're likely behind a proxy
            # Set the proxy path to the standard format
            self.proxy_path = f"/api/{env_agent_id}"

        # Allow explicit override of proxy path
        env_proxy_path = get_env_var("CIRIS_PROXY_PATH")
        if env_proxy_path:
            self.proxy_path = env_proxy_path


def phone_api_config(identity_host: str, port: int = DEFAULT_API_PORT) -> APIAdapterConfig:
    """The API adapter config for an app that carries the agent inside it.

    Listens on loopback unless CIRIS_API_HOST says otherwise; keeps the identity the platform has always had.
    Both are also written to the environment, because not every path that builds the adapter is handed this
    object: one that reads the environment must reach the same listener and the same identity.
    """
    import os

    from ciris_engine.logic.config.env_utils import get_env_var

    config = APIAdapterConfig()
    config.host = get_env_var("CIRIS_API_HOST") or PHONE_API_BIND_HOST
    config.identity_host = identity_host
    config.port = port
    os.environ["CIRIS_API_HOST"] = config.host
    os.environ[API_IDENTITY_HOST_ENV] = identity_host
    return config
