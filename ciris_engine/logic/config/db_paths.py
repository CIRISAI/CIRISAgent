"""
Database path utilities for the new config system.

Provides compatibility functions for getting database paths.
"""

from pathlib import Path
from typing import Optional

from ciris_engine.schemas.config.essential import EssentialConfig


def _get_config_from_registry() -> Optional[EssentialConfig]:
    """Get EssentialConfig from the service registry.

    Returns:
        EssentialConfig instance or None if not available
    """
    try:
        from ciris_engine.logic.registries.base import ServiceRegistry
        from ciris_engine.schemas.runtime.enums import ServiceType

        registry = ServiceRegistry()
        config_services = registry.get_services_by_type(ServiceType.CONFIG)

        if config_services:
            config_service = config_services[0]
            if hasattr(config_service, "essential_config"):
                config: Optional[EssentialConfig] = getattr(config_service, "essential_config", None)
                return config
            elif hasattr(config_service, "_config"):
                config = getattr(config_service, "_config", None)
                return config

        return None
    except (ImportError, AttributeError):
        return None


#: What somebody reads who still names a database by its address, in CIRIS_DB_URL or as `database_url`. The address
#: itself is not in it: there is a password in one.
NO_DATABASE_BY_ADDRESS = (
    "CIRIS_DB_URL names a database by its address, and this version doesn't read one any more: it keeps its data in a "
    "folder of its own. Nothing was changed. CIRIS 3.1 is the last version that reads a PostgreSQL database. To begin "
    "anew without it, take CIRIS_DB_URL out of the settings."
)


def get_sqlite_db_full_path(config: Optional[EssentialConfig] = None) -> str:
    """
    Get the full path to the main SQLite database.

    Args:
        config: Optional EssentialConfig instance. If not provided, will attempt
                to get from the config service via ServiceRegistry.

    Returns:
        Full path to the SQLite database file

    Raises:
        RuntimeError: If no config is available from any source
    """
    if config is None:
        # Try to get config from the service registry
        try:
            from ciris_engine.logic.registries.base import get_global_registry
            from ciris_engine.schemas.runtime.enums import ServiceType

            # Use the global registry singleton
            registry = get_global_registry()
            config_services = registry.get_services_by_type(ServiceType.CONFIG)

            if config_services:
                config_service = config_services[0]
                if hasattr(config_service, "essential_config"):
                    config = config_service.essential_config
                elif hasattr(config_service, "_config"):
                    config = config_service._config

            if config is None:
                # FAIL FAST AND LOUD - no fallback to defaults
                raise RuntimeError(
                    "No configuration available from config service. "
                    "The system must be properly initialized with configuration."
                )
        except (ImportError, AttributeError) as e:
            # FAIL FAST AND LOUD - no fallback to defaults
            raise RuntimeError(
                f"Cannot access config service: {e}. " "The system must be properly initialized with configuration."
            )

    # Never passed over in silence: the agent would begin anew, and look as if it had forgotten everything.
    if config.database.database_url:
        raise RuntimeError(NO_DATABASE_BY_ADDRESS)

    db_path = Path(config.database.main_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return str(db_path.resolve())


def get_secrets_db_full_path(config: Optional[EssentialConfig] = None) -> str:
    """
    Get the full path to the secrets database.

    Args:
        config: Optional EssentialConfig instance. If not provided, will attempt
                to get from the config service via ServiceRegistry.

    Returns:
        Full path to the secrets database file
    """
    if config is None:
        config = _get_config_from_registry()
        if config is None:
            # For secrets db, we can fall back to defaults as it's less critical
            config = EssentialConfig()

    db_path = Path(config.database.secrets_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return str(db_path.resolve())


def get_audit_db_full_path(config: Optional[EssentialConfig] = None) -> str:
    """
    Get the full path to the audit database.

    Args:
        config: Optional EssentialConfig instance. If not provided, will attempt
                to get from the config service via ServiceRegistry.

    Returns:
        Full path to the audit database file
    """
    if config is None:
        config = _get_config_from_registry()
        if config is None:
            # For audit db, we can fall back to defaults as it's less critical
            config = EssentialConfig()

    db_path = Path(config.database.audit_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return str(db_path.resolve())


# For backward compatibility - uses defaults
def get_graph_memory_full_path() -> str:
    """Legacy function - graph memory is now in the main database."""
    return get_sqlite_db_full_path()
