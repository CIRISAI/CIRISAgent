"""Interactive setup wizard for first-run CIRIS configuration.

Mirrors the functionality of scripts/install.sh env creation (lines 673-849).
"""

import logging
import secrets
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from ciris_engine.config.ciris_services import get_billing_url
from ciris_engine.constants import CIRIS_VERSION

logger = logging.getLogger(__name__)


def generate_encryption_key() -> str:
    """Generate a secure 32-byte base64-encoded encryption key.

    Equivalent to: openssl rand -base64 32

    Returns:
        Base64-encoded random key
    """
    random_bytes = secrets.token_bytes(32)
    import base64

    return base64.b64encode(random_bytes).decode("utf-8")


def prompt_llm_configuration() -> tuple[str, str, str, str]:
    """Interactively prompt for LLM configuration.

    Returns:
        Tuple of (provider, api_key, base_url, model)
    """
    print("\n" + "=" * 70)
    print("LLM CONFIGURATION")
    print("=" * 70)
    print()
    print("CIRIS can work with OpenAI or any OpenAI-compatible LLM provider.")
    print()
    print("Options:")
    print("  1) OpenAI (requires API key)")
    print("  2) Local LLM (Ollama, LM Studio, vLLM, etc.)")
    print("  3) Other provider (Together AI, Groq, Fireworks, etc.)")
    print()

    choice = input("Select option [1-3] (default: 1): ").strip() or "1"

    if choice == "1":
        # OpenAI
        print()
        api_key = input("Enter your OpenAI API key (or press Enter to skip): ").strip()
        if not api_key:
            print("[WARN] No API key provided. You'll need to add it to .env later.")
            api_key = "your_openai_api_key_here"
        return ("openai", api_key, "", "")

    elif choice == "2":
        # Local LLM
        print()
        print("Local LLM Setup")
        print("Popular options:")
        print("  - Ollama:    http://localhost:11434")
        print("  - LM Studio: http://localhost:1234/v1")
        print("  - vLLM:      http://localhost:8000/v1")
        print("  - LocalAI:   http://localhost:8080/v1")
        print()

        base_url = input("Enter LLM base URL (default: http://localhost:11434): ").strip()
        base_url = base_url or "http://localhost:11434"

        model = input("Enter model name (default: llama3): ").strip()
        model = model or "llama3"

        api_key = input("Enter API key (or 'local' if no auth) (default: local): ").strip()
        api_key = api_key or "local"

        return ("local", api_key, base_url, model)

    else:
        # Other provider
        print()
        print("Other OpenAI-Compatible Provider")
        print()
        print("Popular providers:")
        print("  - Together AI: https://api.together.xyz/v1")
        print("  - Groq:        https://api.groq.com/openai/v1")
        print("  - Fireworks:   https://api.fireworks.ai/inference/v1")
        print("  - Anyscale:    https://api.endpoints.anyscale.com/v1")
        print()

        base_url = input("Enter API base URL: ").strip()
        if not base_url:
            print("[FAIL] Base URL required for custom providers")
            sys.exit(1)

        model = input("Enter model name: ").strip()
        if not model:
            print("[FAIL] Model name required")
            sys.exit(1)

        api_key = input("Enter API key: ").strip()
        if not api_key:
            print("[FAIL] API key required for commercial providers")
            sys.exit(1)

        return ("other", api_key, base_url, model)



from ciris_engine.logic.utils.env_file import env_path_value, write_env_file


def _env_quoted(value: str) -> str:
    """Escape a value for a DOUBLE-QUOTED `.env` line.

    python-dotenv applies POSIX escape processing inside double quotes, so a
    Windows path is silently rewritten on read. This is not theoretical — it
    took down a real install:

        CIRIS_HOME: C:\\Users\\franc\\ciris          <- written correctly
        OSError: [WinError 123] … 'C:\\Users\\x0cranc\\ciris\\data'

    `\\f` + `ranc` became a FORM FEED. The agent then tried to mkdir a path
    containing a control character and died before reaching the first service.

    It hits any Windows user whose path has a backslash followed by one of
    `a b f n r t v 0-7 x u U N` — franc, frank, nancy, nate, tom, tim, rachel,
    rob, bob, ben, alice, adam, victor. That is a large share of Windows home
    directories, and the failure is total: the agent cannot start at all.

    Escaping backslashes (and any embedded quote) makes the value survive the
    round-trip. Verified against dotenv both ways, since the whole defect is
    that writing and reading disagreed about escapes.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"')

def create_env_file(
    llm_provider: str,
    llm_api_key: str,
    llm_base_url: str,
    llm_model: str,
    agent_port: int = 8080,
    *,
    configured: bool = False,
) -> Path:
    """Create the .env configuration file at the default config location.

    See ``render_env_file`` for the content; this publishes it atomically.
    """
    save_path, content = render_env_file(
        llm_provider, llm_api_key, llm_base_url, llm_model, agent_port, configured=configured
    )
    write_env_file(save_path, content)
    return save_path


def render_env_file(
    llm_provider: str,
    llm_api_key: str,
    llm_base_url: str,
    llm_model: str,
    agent_port: int = 8080,
    *,
    configured: bool = False,
) -> Tuple[Path, str]:
    """Build the .env content and the path it belongs at, without writing it.

    ``configured``: write ``CIRIS_CONFIGURED="true"``. Pass True only on the answer of
    ``node_ownership.binding_in_place`` (Eric, 2026-12-04: the agent comes out of setup only after a binding is in
    place). Left False, the file holds the settings and the agent is still in first-run setup.

    Uses get_default_config_path() to determine save location based on
    environment (development, production, Android, etc.). This ensures
    paths are constructed from known-safe bases, not user input.

    Args:
        llm_provider: LLM provider type (openai, local, other)
        llm_api_key: API key for LLM
        llm_base_url: Base URL for OpenAI-compatible endpoint
        llm_model: Model name
        agent_port: Port for agent API (default: 8080)

    Returns:
        Path where the .env file was saved
    """
    from ciris_engine.logic.setup.first_run import get_default_config_path
    from ciris_engine.logic.utils.path_resolution import get_ciris_home, is_android, is_ios

    # Get safe path from environment-aware path resolution (not user input)
    save_path = get_default_config_path()

    # Get the correct data directory for this platform
    # On Android/iOS, this will be the app's files directory (absolute path)
    # On desktop, this will be ~/ciris (which gets expanded by the OS)
    if is_android() or is_ios():
        # Absolute path for mobile (tilde doesn't expand). It is <home>/data, the
        # directory ensure_ciris_home_env() exports and the node keeps its store
        # and keyring in. Writing <home> here split a no-AI iOS node from its own
        # sealed seed on the next launch: the keyring opened <home>/keyring while
        # the seed sat in <home>/data/keyring, and persist refused to re-mint.
        from ciris_engine.logic.utils.path_resolution import get_data_dir

        data_dir = _env_quoted(env_path_value(get_data_dir()))
    else:
        # Desktop: honor CIRIS_HOME via get_data_dir() instead of
        # hardcoding ~/ciris/data. Previously this was literal
        # `Path.home() / "ciris" / "data"`, which baked
        # CIRIS_DB_PATH=~/ciris/data/... into the wizard-generated
        # .env regardless of CIRIS_HOME. A multi-process test harness
        # (qa_runner desktop module) pinning CIRIS_HOME=<project_root>
        # would see runtime paths honor that, but the SAME wizard
        # would write a .env that overrode it on the next run —
        # splitting auth WAs across two SQLite databases and leaving
        # setup_required=true forever. Rust FFI treats "~" as literal
        # so we still want an absolute expanded path; get_data_dir()
        # gives that, anchored at get_ciris_home().
        from ciris_engine.logic.utils.path_resolution import get_data_dir

        data_dir = _env_quoted(env_path_value(get_data_dir()))

    # Log what we received for debugging
    logger.info(f"[create_env_file] Received llm_provider='{llm_provider}', llm_base_url='{llm_base_url}'")

    # Generate encryption keys
    secrets_key = generate_encryption_key()
    telemetry_key = generate_encryption_key()

    # Build .env content with version marker
    content = f"""# ENV GENERATED BY CIRIS AGENT VERSION {CIRIS_VERSION}
# Generated on {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
# LLM Provider: {llm_provider}

# ============================================================================
# LLM Configuration
# ============================================================================

"""

    # THE DECLARED PROVIDER ID MUST SURVIVE SETUP (#1186).
    #
    # It used to be written only for google/anthropic; for local,
    # local_inference, groq, ... it lived only in the comment above, so the
    # runtime had to guess from the URL whether the model was on the desk or
    # in a datacenter — and a local server behind a tunnel or on a hostname
    # got a cloud time budget. LLM_PROVIDER is the variable the settings
    # screen rewrites (routes/setup/config.py), so writing the same name here
    # keeps a later settings change from being shadowed.
    #
    # It must not change which client is built. The SDK selector
    # (_detect_provider_from_env) maps groq/together/openrouter/
    # openai_compatible to OPENAI_COMPATIBLE — what OPENAI_API_BASE already
    # selects on this branch — and lets ids it does not know (local,
    # local_inference, mobile_local, ...) fall through to key-based detection.
    # google/anthropic write their own line; "openai" is left out because it
    # would flip an openai + custom-base setup from OPENAI_COMPATIBLE to OPENAI,
    # and it is remote by URL anyway.
    provider_id = llm_provider.strip()
    provider_declaration = (
        f'LLM_PROVIDER="{_env_quoted(provider_id)}"\n'
        if provider_id and provider_id not in ("openai", "google", "anthropic")
        else ""
    )

    if llm_provider == "openai":
        content += f"""# OpenAI Configuration
OPENAI_API_KEY="{llm_api_key}"
"""
        # Write custom base URL if provided (for OpenAI-compatible providers like OpenRouter)
        if llm_base_url:
            content += f'OPENAI_API_BASE="{llm_base_url}"\n'
        else:
            content += """
# Optional: Use OpenAI-compatible endpoint
# OPENAI_API_BASE="https://api.openai.com/v1"
"""
        # Write model if provided
        if llm_model:
            content += f'OPENAI_MODEL="{llm_model}"\n'
        else:
            content += """
# Optional: Use a different OpenAI model
# OPENAI_MODEL="gpt-4"
"""
        content += "\n"
    elif llm_provider == "google":
        content += f"""# Google (Gemini) Configuration
GOOGLE_API_KEY="{llm_api_key}"
LLM_PROVIDER="google"
"""
        if llm_model:
            content += f'OPENAI_MODEL="{llm_model}"\n'
        content += "\n"
    elif llm_provider == "anthropic":
        content += f"""# Anthropic (Claude) Configuration
ANTHROPIC_API_KEY="{llm_api_key}"
LLM_PROVIDER="anthropic"
"""
        if llm_model:
            content += f'OPENAI_MODEL="{llm_model}"\n'
        content += "\n"
    else:
        content += f"""# OpenAI-Compatible LLM Configuration
OPENAI_API_KEY="{llm_api_key}"
OPENAI_API_BASE="{llm_base_url}"
OPENAI_MODEL="{llm_model}"
{provider_declaration}
"""
        # If using CIRIS LLM proxy, also set billing token and instructor mode
        if "ciris.ai" in llm_base_url.lower() or "ciris-services" in llm_base_url.lower():
            # Determine billing URL based on LLM proxy URL (match region)
            use_eu_fallback = "ciris-services-2" in llm_base_url.lower()
            billing_url = get_billing_url(use_fallback=use_eu_fallback)

            content += f"""# CIRIS Billing Configuration (Android - uses Google ID token for JWT auth)
CIRIS_BILLING_GOOGLE_ID_TOKEN="{llm_api_key}"
CIRIS_BILLING_API_URL="{billing_url}"

# CIRIS Proxy uses JSON mode for Maverick (native structured output support)
INSTRUCTOR_MODE="JSON"

"""

        content += """# Popular OpenAI-compatible providers:
#
# Local Models:
#   Ollama:    http://localhost:11434
#   LM Studio: http://localhost:1234/v1
#   vLLM:      http://localhost:8000/v1
#   LocalAI:   http://localhost:8080/v1
#
# Commercial Providers:
#   Together AI: https://api.together.xyz/v1
#   Groq:        https://api.groq.com/openai/v1
#   Fireworks:   https://api.fireworks.ai/inference/v1
#   Anyscale:    https://api.endpoints.anyscale.com/v1

"""

    content += f"""# ============================================================================
# Security Keys (auto-generated)
# ============================================================================

SECRETS_MASTER_KEY="{secrets_key}"
TELEMETRY_ENCRYPTION_KEY="{telemetry_key}"

# ============================================================================
# Application Configuration
# ============================================================================

# Log Level
LOG_LEVEL="INFO"

# Ports
CIRIS_AGENT_PORT={agent_port}
CIRIS_API_PORT={agent_port}
NEXT_PUBLIC_API_BASE_URL="http://localhost:{agent_port}"

# Database Paths
CIRIS_DB_PATH="{data_dir}/ciris_engine.db"
CIRIS_DATA_DIR="{data_dir}"
SECRETS_DB_PATH="{data_dir}/secrets.db"
AUDIT_LOG_PATH="{data_dir}/audit_logs.jsonl"
"""
    if configured:
        content += '\n# Mark as configured\nCIRIS_CONFIGURED="true"\n'

    # Add Android-specific platform capabilities
    if is_android():
        content += """
# ============================================================================
# Android Platform Capabilities
# ============================================================================

# Enable Google Play Services integration (Play Integrity, etc.)
GOOGLE_PLAY_SERVICES_AVAILABLE="true"
"""

    content += """
# ============================================================================
# Optional: Discord Integration
# ============================================================================

# Uncomment and configure if using Discord adapter
# DISCORD_BOT_TOKEN="your_discord_bot_token_here"
# DISCORD_CHANNEL_ID="your_channel_id_here"

# ============================================================================
# Optional: Reddit Integration
# ============================================================================

# Uncomment and configure if using Reddit adapter
# CIRIS_REDDIT_CLIENT_ID="your_client_id"
# CIRIS_REDDIT_CLIENT_SECRET="your_client_secret"
# CIRIS_REDDIT_USERNAME="your_username"
# CIRIS_REDDIT_PASSWORD="your_password"

# ============================================================================
# Optional: Production Settings
# ============================================================================

# CIRISNode Configuration
# CIRISNODE_BASE_URL="https://your-cirisnode.com:8001"
# CIRISNODE_AGENT_SECRET_JWT="your_jwt_token"
"""

    # Path is from get_default_config_path() - constructed from known-safe bases.
    # lgtm[py/clear-text-storage-of-sensitive-information]
    # codeql[py/clear-text-storage-of-sensitive-information]
    # The agent's `.env` file is the only place these credentials can live:
    # the CIRIS process needs to read them at startup, and the file is the
    # conventional persistence surface on every supported platform.
    # write_env_file creates it 0600 (owner only). Encrypting the blob would
    # just push the problem to storing the decryption key.
    return save_path, content


def prompt_language_and_location() -> tuple[str, Optional[str], Optional[str], Optional[str]]:
    """Interactively prompt for language and location preferences.

    Users choose their own level of location granularity.

    Returns:
        Tuple of (language_code, country, region, city) - any location part may be None
    """
    print("\n" + "=" * 70)
    print("LANGUAGE & LOCATION")
    print("=" * 70)
    print()
    print("Help CIRIS respond in your preferred language and understand your context.")
    print()

    # Language selection
    languages = [
        ("en", "English"),
        ("am", "Amharic (አማርኛ)"),
        ("ar", "Arabic (العربية)"),
        ("de", "German (Deutsch)"),
        ("es", "Spanish (Español)"),
        ("fr", "French (Français)"),
        ("hi", "Hindi (हिन्दी)"),
        ("it", "Italian (Italiano)"),
        ("ja", "Japanese (日本語)"),
        ("ko", "Korean (한국어)"),
        ("pt", "Portuguese (Português)"),
        ("ru", "Russian (Русский)"),
        ("sw", "Swahili (Kiswahili)"),
        ("tr", "Turkish (Türkçe)"),
        ("zh", "Chinese (中文)"),
    ]
    print("Preferred language:")
    for i, (code, name) in enumerate(languages, 1):
        print(f"  {i:2d}) {name}")
    print(f"  {len(languages) + 1:2d}) Other (enter ISO 639-1 code)")
    print()

    choice = input(f"Select language [1-{len(languages) + 1}] (default: 1 - English): ").strip() or "1"
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(languages):
            language = languages[idx][0]
            print(f"  Selected: {languages[idx][1]}")
        else:
            language = input("Enter ISO 639-1 language code (e.g., 'nl', 'vi'): ").strip().lower() or "en"
    except ValueError:
        language = "en"

    # Location - user chooses granularity
    print()
    print("Location (optional - share as much or as little as you like):")
    print("  1) Country only")
    print("  2) Country + Region/State")
    print("  3) Country + Region + City")
    print("  4) Prefer not to say")
    print()

    loc_choice = input("Select [1-4] (default: 4): ").strip() or "4"
    country: Optional[str] = None
    region: Optional[str] = None
    city: Optional[str] = None

    if loc_choice in ("1", "2", "3"):
        country = input("Country (e.g., Ethiopia, US, Japan): ").strip() or None
        if loc_choice in ("2", "3") and country:
            region = input("Region/State (e.g., Amhara, California, Tokyo): ").strip() or None
            if loc_choice == "3" and region:
                city = input("City (e.g., Addis Ababa, San Francisco): ").strip() or None

    return (language, country, region, city)


def run_setup_wizard() -> Path:
    """Run the interactive setup wizard.

    Returns:
        Path where .env was saved
    """
    from ciris_engine.logic.setup.first_run import get_default_config_path

    # Get the default config path (constructed from known-safe bases)
    config_path = get_default_config_path()

    print()
    print("=" * 70)
    print(" " * 20 + "CIRIS AGENT SETUP")
    print("=" * 70)
    print()
    print("Welcome to CIRIS! This wizard will help you configure your agent.")
    print()

    # Check if config already exists
    if config_path.exists():
        print(f"[WARN] Configuration already exists at: {config_path}")
        overwrite = input("Overwrite? [y/N] ").strip().lower()
        if overwrite not in ("y", "yes"):
            print("Setup cancelled. Using existing configuration.")
            return config_path

    # Get language and location preferences
    language, country, region, city = prompt_language_and_location()

    # Get LLM configuration
    llm_provider, llm_api_key, llm_base_url, llm_model = prompt_llm_configuration()

    # Create .env file (uses get_default_config_path() internally)
    print()
    print(f"Creating configuration at: {config_path}")
    # The agent comes out of setup only after a binding is in place: the one decision, asked of the node.
    from ciris_engine.logic.utils.node_ownership import binding_in_place_blocking

    binding = binding_in_place_blocking()
    configured = binding.verifiable is True
    save_path, content = render_env_file(
        llm_provider=llm_provider,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        configured=configured,
    )

    # Language/location preferences, then the whole file is published at once
    content += "\n# User Preferences (from setup wizard)\n"
    content += f'CIRIS_PREFERRED_LANGUAGE="{language}"\n'
    if country:
        location_parts = [country]
        if region:
            location_parts.append(region)
        if city:
            location_parts.append(city)
        content += f'CIRIS_USER_LOCATION="{", ".join(location_parts)}"\n'
    write_env_file(save_path, content)

    print()
    print("=" * 70)
    if configured:
        print("[OK] SETUP COMPLETE")
    else:
        print("[..] SETTINGS SAVED - SETUP IS STILL OPEN")
    print("=" * 70)
    print()
    print(f"Configuration saved to: {save_path}")
    print()
    if not configured:
        print("The agent comes out of setup only after its node has an owner whose signature verifies.")
        print(f"  {binding.refusal_message()}")
        print("Claim the node, then finish setup in the app or with POST /v1/setup/complete.")
        print()

    if llm_api_key in ("your_openai_api_key_here", ""):
        print("[WARN] Remember to add your LLM API key to the .env file!")
        print()

    print("Starting CIRIS Agent...")
    print()
    print("Once started, you can access:")
    print(" Web Interface: http://localhost:8080")
    print(" API Endpoint: http://localhost:8080/v1/")
    print(" API Docs: http://localhost:8080/docs")
    print()
    print("Log in with the credentials you set during setup.")
    print()

    return save_path
