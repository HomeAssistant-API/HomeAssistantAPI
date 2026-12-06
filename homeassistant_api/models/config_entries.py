"""File for models used in responses from config entries."""

from enum import StrEnum
from typing import Any

from .base import BaseModel


class FlowResultType(StrEnum):
    """Result type for a data entry flow."""

    FORM = "form"
    CREATE_ENTRY = "create_entry"
    ABORT = "abort"
    EXTERNAL_STEP = "external"
    EXTERNAL_STEP_DONE = "external_done"
    SHOW_PROGRESS = "progress"
    SHOW_PROGRESS_DONE = "progress_done"
    MENU = "menu"


class DiscoveryKey(BaseModel):
    """Serializable discovery key."""

    domain: str
    key: str | tuple[str, ...]
    version: int


class FlowContext(BaseModel):
    """Base flow context"""

    # No longer sent since Home Assistant 2026.11, only populated by older servers.
    show_advanced_options: bool | None = None
    source: str


class ConfigFlowContext(FlowContext):
    """Context for config flow."""

    alternative_domain: str | None = None
    configuration_url: str | None = None
    # No longer sent since Home Assistant 2026.11, only populated by older servers.
    confirm_only: bool | None = None
    discovery_key: DiscoveryKey | None = None
    dismiss_protected: bool | None = None
    entry_id: str | None = None
    title_placeholders: dict[str, str] | None = None
    unique_id: str | None = None


class FlowResult(BaseModel):
    """Base flow result ."""

    context: ConfigFlowContext
    data_schema: Any | None = None
    data: dict[str, Any] | None = None
    description_placeholders: dict[str, str] | None = None
    description: str | None = None
    errors: dict[str, str] | None = None
    extra: str | None = None
    flow_id: str
    handler: str
    last_step: bool | None = None
    menu_options: list[str] | None = None
    preview: str | None = None
    progress_action: str | None = None
    progress_task: str | None = None
    reason: str | None = None
    required: bool | None = None
    result: Any | None = None
    sort: bool | None = None
    step_id: str | None = None
    title: str | None = None
    translation_domain: str | None = None
    type: FlowResultType | None = None
    url: str | None = None


class DisableEnableResult(BaseModel):
    """Result from a disable/enable config entry call."""

    require_restart: bool


class IntegrationTypes(StrEnum):
    """Types of integrations."""

    ENTITY = "entity"
    DEVICE = "device"
    HARDWARE = "hardware"
    HELPER = "helper"
    HUB = "hub"
    SERVICE = "service"
    SYSTEM = "system"
    VIRTUAL = "virtual"


class ConfigEntryState(StrEnum):
    """Config entry state."""

    LOADED = "loaded"
    SETUP_ERROR = "setup_error"
    MIGRATION_ERROR = "migration_error"
    SETUP_RETRY = "setup_retry"
    NOT_LOADED = "not_loaded"
    FAILED_UNLOAD = "failed_unload"
    SETUP_IN_PROGRESS = "setup_in_progress"
    UNLOAD_IN_PROGRESS = "unload_in_progress"


class ConfigEntryDisabler(StrEnum):
    """What disabled a config entry."""

    USER = "user"


class ConfigEntry(BaseModel):
    """A configuration entry. This is the model that Home Assistant returns, but not what is used internally."""

    created_at: float
    entry_id: str
    domain: str
    modified_at: float
    title: str
    source: str
    state: ConfigEntryState
    supports_options: bool
    supports_remove_device: bool
    supports_unload: bool
    supports_reconfigure: bool
    supported_subentry_types: dict[str, dict[str, bool]]
    pref_disable_new_entities: bool
    pref_disable_polling: bool
    disabled_by: ConfigEntryDisabler | None
    reason: str | None
    error_reason_translation_domain: str | None = None
    error_reason_translation_key: str | None
    error_reason_translation_placeholders: dict[str, Any] | None
    num_subentries: int


class ConfigSubEntry(BaseModel):
    """A configuration sub-entry. This is the model that Home Assistant returns, but not what is used internally."""

    subentry_id: str
    subentry_type: str
    title: str
    unique_id: str | None


class ConfigEntryChange(StrEnum):
    """What was changed in a config entry."""

    ADDED = "added"
    REMOVED = "removed"
    UPDATED = "updated"


class ConfigEntryEvent(BaseModel):
    type: ConfigEntryChange | None
    entry: ConfigEntry
