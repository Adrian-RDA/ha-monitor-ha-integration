"""Constants for HA Monitor's outbound agent."""

DOMAIN = "ha_monitor_agent"
VERSION = "0.13.0"
CONF_SERVER_URL = "server_url"
CONF_PAIRING_CODE = "pairing_code"
CONF_AGENT_TOKEN = "agent_token"
CONF_INSTANCE_ID = "instance_id"
CONF_ENABLED = "enabled"
CONF_HEARTBEAT_INTERVAL = "heartbeat_interval_seconds"
CONF_MAX_BATCH_EVENTS = "max_batch_events"
CONF_MAX_BODY_BYTES = "max_body_bytes"

SCHEMA_VERSION = 1
MAX_BUFFER_EVENTS = 100
MAX_BODY_BYTES = 65_536
REQUEST_TIMEOUT = 10
MAX_RESPONSE_BYTES = 65_536
BACKOFF_BASE = 5
BACKOFF_CAP = 900
MAX_RETRY_AFTER = 86_400

CONF_MONITORING_ENABLED = "monitoring_enabled"
CONF_EXPORT_METRICS = "export_metrics"
CONF_SYSTEM_UPDATES = "system_updates"
CONF_UPDATE_ENTITIES = "update_entities"
CONF_DISCOVER_UPDATES = "discover_updates"
CONF_EXPORT_ALL_UPDATES = "export_all_updates"
MONITORING_SCHEMA_VERSION = 2
MAX_MONITORING_BODY_BYTES = 2_097_152
MONITORING_INTERVAL = 60
METRIC_KEYS = ("cpu_percent", "memory_percent", "storage_percent")
INVENTORY_KEYS = ("entities", "devices", "automations", "scenes", "integrations")

CONF_HEALTH_ENABLED = "health_enabled"
CONF_HEALTH_SECTIONS = "health_sections"
CONF_HEALTH_ALL_ENTITIES = "health_all_entities"
CONF_HEALTH_ENTITIES = "health_entities"
CONF_HEALTH_DEVICES = "health_devices"
CONF_HEALTH_NAMES = "health_names"
CONF_HEALTH_REPAIR_TEXTS = "health_repair_texts"
HEALTH_SECTIONS = ("repairs", "config_entries", "unavailable_entities", "backup")
HEALTH_INTERVAL = 300
MAX_HEALTH_BODY_BYTES = 262_144

CONF_SECURITY_SECTIONS = "security_sections"
CONF_SECURITY_NAMES = "security_names"
SECURITY_SECTIONS = ("failed_logins", "ip_bans", "tokens", "users", "configuration")
SECURITY_INTERVAL = 300
MAX_SECURITY_BODY_BYTES = 262_144

CONF_CONNECTIONS_ENABLED = "connections_enabled"
CONNECTIONS_INTERVAL = 300
CONNECTIONS_PROCESS_INTERVAL = 60
MAX_CONNECTIONS_BODY_BYTES = 262_144

CONF_REMOTE_ACCESS = "remote_access"

CONF_PATCH_CATEGORIES = "patch_categories"
CONF_PATCH_LARGE = "patch_large"
CONF_PATCH_RESTART = "patch_restart"
CONF_ACTIONS = "actions"
# Independent of updates. Each one is a separate consent.
ACTIONS = ("backup", "restart", "reload")
# The Supervisor updates itself and is left out on purpose.
PATCH_CATEGORIES = ("core", "os", "addon", "hacs", "firmware", "other")
PATCH_INTERVAL = 60
MAX_PATCH_BODY_BYTES = 262_144
