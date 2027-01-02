"""Home Assistant lifecycle for the HA Monitor outbound agent."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import AgentClient
from .connections import ConnectionsCoordinator
from .const import CONF_SERVER_URL, DOMAIN
from .health import HealthCoordinator
from .health_history import backup_history_store
from .monitoring import MonitoringCoordinator
from .patches import PatchCoordinator, patch_store
from .remote import RemoteAccess
from .security import SecurityCoordinator
from .sender import HeartbeatSender

type AgentConfigEntry = ConfigEntry[HeartbeatSender]

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: AgentConfigEntry) -> bool:
    """Create an isolated sender using HA's shared, verifying HTTP session."""
    if "monitoring_schema_version" in entry.options:
        hass.config_entries.async_update_entry(
            entry,
            options={
                key: value
                for key, value in entry.options.items()
                if key != "monitoring_schema_version"
            },
        )
    sender = HeartbeatSender(
        hass,
        entry,
        AgentClient(async_get_clientsession(hass), entry.data[CONF_SERVER_URL]),
    )
    entry.runtime_data = sender
    # First, so that connections made during the remaining setup are observed too.
    sender.connections = ConnectionsCoordinator(hass, entry, sender)
    sender.connections.async_start()
    sender.monitoring = MonitoringCoordinator(hass, entry, sender)
    sender.health = HealthCoordinator(hass, entry, sender)
    sender.health.async_start()
    sender.security = SecurityCoordinator(hass, entry, sender)
    sender.security.async_start()
    sender.patches = PatchCoordinator(hass, entry, sender)
    sender.patches.async_start()
    # After the patches: their consent decides whether a connection is needed.
    sender.remote = RemoteAccess(hass, entry, sender)
    sender.remote.async_start()
    # Neither local I/O nor the receiver's initial response gates the other task.
    sender.monitoring.async_start()
    # Local collection must also work with a revoked/unreachable credential.
    try:
        await sender.async_setup()
    except ConfigEntryAuthFailed:
        sender.async_auth_failed()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    sender.async_start()
    sender.monitoring.uploader.async_start()
    # Boolean lifecycle results also support HA 2026.10 (HACS).
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AgentConfigEntry) -> bool:
    """Unload entities and cancel all pending network activity."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: AgentConfigEntry) -> None:
    """Remove stale local Repairs; backend revocation remains an operator action."""
    from homeassistant.helpers import issue_registry as ir

    ir.async_delete_issue(hass, DOMAIN, f"upload_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"monitoring_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"health_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"security_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"connections_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"remote_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"patch_blocked_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"update_export_incomplete_{entry.entry_id}")
    await backup_history_store(hass, entry.entry_id).async_remove()
    await patch_store(hass, entry.entry_id).async_remove()
