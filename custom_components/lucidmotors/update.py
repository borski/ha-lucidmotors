"""Update entity for Lucid vehicles."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin
from markdownify import MarkdownConverter

from lucidmotors import (
    APIError,
    DocumentType,
    GetDocumentInfoResponse,
    Model,
    StatusCode,
    UpdateState,
    Vehicle,
)

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.httpx_client import get_async_client

from . import LucidBaseEntity
from .const import DOMAIN
from .coordinator import LucidDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


class ReleaseNotesConverter(MarkdownConverter):
    """Convert a release notes page to markdown for the update dialog.

    The page has a script block, a table of contents of in-page links, and
    relative image paths. markdownify renders script contents as text, and
    the links and images do not work outside the page.
    """

    def __init__(self, base_url: str, **options: Any) -> None:
        """Initialize with the page URL that relative paths resolve against."""
        super().__init__(**options)
        self.base_url = base_url

    def convert_soup(self, soup):
        """Convert only the content sections, skipping the table of contents.

        Falls back to the whole page if the page layout changes.
        """
        sections = soup.select("section.contentSection")
        if not sections:
            return super().convert_soup(soup)
        return "\n\n".join(
            self.process_tag(section, convert_as_inline=False, children_only=True)
            for section in sections
        )

    def convert_script(self, el, text, convert_as_inline):
        """Drop script contents."""
        return ""

    def convert_style(self, el, text, convert_as_inline):
        """Drop style contents."""
        return ""

    def convert_img(self, el, text, convert_as_inline):
        """Resolve the image path against the page URL."""
        if el.get("src"):
            el["src"] = urljoin(self.base_url, el["src"])
        return super().convert_img(el, text, convert_as_inline)

    def convert_a(self, el, text, convert_as_inline):
        """Render in-page links as plain text."""
        if el.get("href", "").startswith("#"):
            return text
        return super().convert_a(el, text, convert_as_inline)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lucid update entity from config entry."""
    coordinator: LucidDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[LucidUpdateEntity] = []

    for vehicle in coordinator.api.vehicles:
        entities.append(LucidUpdateEntity(coordinator, vehicle))

    async_add_entities(entities)


class LucidUpdateEntity(LucidBaseEntity, UpdateEntity):
    """Software update entity for Lucid vehicles."""

    _attr_force_update: bool = False
    _attr_icon: str = "mdi:update"
    _attr_supported_features = (
        UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(
        self, coordinator: LucidDataUpdateCoordinator, vehicle: Vehicle
    ) -> None:
        """Initialize the vehicle tracker."""
        super().__init__(coordinator, vehicle)

        self._attr_unique_id = f"{vehicle.config.vin}-update"
        self._attr_name = None
        self.api = coordinator.api

    @property
    def installed_version(self) -> str:
        """Return the current software version of the vehicle."""
        return self.vehicle.state.chassis.software_version

    @property
    def latest_version(self) -> str:
        """Return the latest available software version."""
        # The API reports version 0 if there is no update available.
        if self.vehicle.state.software_update.version_available_raw == 0:
            return self.installed_version
        return self.vehicle.state.software_update.version_available

    async def _async_release_document(
        self, version: str
    ) -> GetDocumentInfoResponse | None:
        """Look up full notes, then pre-install notes for a pending update."""
        vehicle = self.vehicle
        if vehicle.config.model == Model.MODEL_GRAVITY:
            post = DocumentType.DOCUMENT_TYPE_GTY_RELEASE_NOTES_POST
            pre = DocumentType.DOCUMENT_TYPE_GTY_RELEASE_NOTES_PRE
        else:
            post = DocumentType.DOCUMENT_TYPE_RELEASE_NOTES_POST
            pre = DocumentType.DOCUMENT_TYPE_RELEASE_NOTES_PRE

        document_types = (post, pre) if version != self.installed_version else (post,)
        for document_type in document_types:
            try:
                notes = await self.api.get_document_info(vehicle, document_type, version)
            except APIError as ex:
                # Lucid sometimes wraps a missing document in an INTERNAL error.
                if ex.code == StatusCode.NOT_FOUND or (
                    ex.code == StatusCode.INTERNAL
                    and "document info not found" in (ex.message or "").lower()
                ):
                    _LOGGER.debug(
                        "No release notes for %s (%s): %s", version, document_type, ex
                    )
                    continue
                raise HomeAssistantError(
                    f"Could not load release notes for {version}."
                ) from ex
            if notes.url or notes.info.description:
                return notes
        return None

    async def async_release_notes(self) -> str | None:
        """Return the release notes, if Lucid has published them."""
        version = self.latest_version
        notes = await self._async_release_document(version)
        self._attr_release_url = None
        self._attr_release_summary = None
        if notes is None:
            return None
        self._attr_release_url = notes.url or None
        self._attr_release_summary = notes.info.description or None
        if not self._attr_release_url:
            return self._attr_release_summary

        # The shared client avoids loading the CA bundle in the event loop.
        client = get_async_client(self.hass)
        try:
            response = await client.get(
                self._attr_release_url,
                follow_redirects=True,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            )

            if response.status_code in (404, 410):
                self._attr_release_url = None
                return self._attr_release_summary
            response.raise_for_status()
            return ReleaseNotesConverter(str(response.url)).convert(response.text)
        except Exception as ex:
            raise HomeAssistantError(
                f"Could not load release notes for {version}."
            ) from ex

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        _LOGGER.debug(
            "latest_version for %s = %s",
            self.vehicle.config.vin,
            self.latest_version,
        )

        self._attr_in_progress = (
            self.vehicle.state.software_update.state
            == UpdateState.UPDATE_STATE_IN_PROGRESS
        )

        if self._attr_in_progress:
            self._attr_update_percentage = (
                self.vehicle.state.software_update.percent_complete
            )
        else:
            self._attr_update_percentage = None

        super()._handle_coordinator_update()

    async def async_install(self, version, backup: bool, **kwargs: Any) -> None:
        """Install an Update."""

        _LOGGER.debug(
            "Installing update %s on %s",
            self.latest_version,
            self.vehicle.config.nickname,
        )

        try:
            if self.latest_version != self.installed_version:
                await self.api.apply_update(self.vehicle)
                self.async_write_ha_state()
        except APIError as ex:
            raise HomeAssistantError(ex) from ex
