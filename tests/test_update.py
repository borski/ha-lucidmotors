"""Exercise the update dialog without connecting to Lucid or a vehicle."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.exceptions import HomeAssistantError
from httpx import Request, Response
from lucidmotors import (
    APIError,
    DocumentType,
    GetDocumentInfoResponse,
    LucidAPI,
    Model,
    StatusCode,
    UpdateState,
    Vehicle,
)

from custom_components.lucidmotors.update import LucidUpdateEntity


class TestReleaseNotes(IsolatedAsyncioTestCase):
    """Check the actual document requests and the result Home Assistant sees."""

    def setUp(self):
        """Reproduce a Gravity installing 3.7.3 at 45 percent."""
        self.vehicle = Vehicle(vehicle_id="test-vehicle")
        self.vehicle.config.model = Model.MODEL_GRAVITY
        self.vehicle.state.chassis.software_version = "3.6.4"
        update = self.vehicle.state.software_update
        update.version_available_raw = 1
        update.version_available = "3.7.3"
        update.state = UpdateState.UPDATE_STATE_IN_PROGRESS
        update.percent_complete = 45

        # Keep the real client request builder and replace only the transport.
        api = LucidAPI.__new__(LucidAPI)
        self.fetch = AsyncMock()
        api._vehicle_service = Mock(GetDocumentInfo=self.fetch)
        coordinator = Mock(api=api)
        coordinator.get_vehicle.return_value = self.vehicle
        self.entity = LucidUpdateEntity(coordinator, self.vehicle)
        self.entity.hass = Mock()
        with patch.object(self.entity, "async_write_ha_state"):
            self.entity._handle_coordinator_update()
        self.http = self.enterContext(
            patch("custom_components.lucidmotors.update.get_async_client")
        ).return_value
        self.http.get = AsyncMock()

    async def test_gravity_notes(self):
        """Use Gravity's document and convert its HTML to Markdown."""
        url = "https://example.org/notes"
        self.fetch.return_value = GetDocumentInfoResponse(url=url)
        self.http.get.return_value = Response(
            200, text="<strong>New features</strong>", request=Request("GET", url)
        )
        self.assertEqual(await self.entity.async_release_notes(), "**New features**")
        self.fetch.assert_awaited_once()
        request = self.fetch.await_args.args[0]
        self.assertEqual(
            request.document_type, DocumentType.DOCUMENT_TYPE_GTY_RELEASE_NOTES_POST
        )
        self.assertEqual(request.vehicle_id, "test-vehicle")
        self.assertEqual(request.version, "3.7.3")

    async def test_missing_notes_during_install(self):
        """A wrapped missing document must not look like a failed update."""
        self.fetch.side_effect = APIError(
            StatusCode.INTERNAL,
            "rpc error: code = Internal desc = "
            "rpc error: code = NotFound desc = document info not found"
            "rpc error: code = NotFound desc = document info not found",
            "",
        )
        self.entity._attr_release_url = "https://example.org/previous"
        self.entity._attr_release_summary = "Previous release"
        self.assertIsNone(await self.entity.async_release_notes())
        self.assertIsNone(self.entity.release_url)
        self.assertIsNone(self.entity.release_summary)
        self.http.get.assert_not_awaited()
        self.assertTrue(self.entity.in_progress)
        self.assertEqual(self.entity.update_percentage, 45)
        self.assertEqual(self.entity.installed_version, "3.6.4")
        self.assertEqual(self.entity.latest_version, "3.7.3")

    async def test_pre_install_summary(self):
        """Try the same model's pre-install notes if full notes are missing."""
        notes = GetDocumentInfoResponse()
        notes.info.description = "What's new"
        self.fetch.side_effect = [APIError(StatusCode.NOT_FOUND, None, ""), notes]
        self.assertEqual(await self.entity.async_release_notes(), "What's new")
        self.assertEqual(self.fetch.await_count, 2)
        self.assertEqual(
            self.fetch.await_args.args[0].document_type,
            DocumentType.DOCUMENT_TYPE_GTY_RELEASE_NOTES_PRE,
        )
        self.http.get.assert_not_awaited()

    async def test_air_installed_version(self):
        """An installed Air release only needs the original post-install lookup."""
        self.vehicle.config.model = Model.MODEL_AIR
        self.vehicle.state.software_update.version_available_raw = 0
        self.fetch.side_effect = APIError(StatusCode.NOT_FOUND, None, "")
        self.assertIsNone(await self.entity.async_release_notes())
        self.fetch.assert_awaited_once()
        request = self.fetch.await_args.args[0]
        self.assertEqual(
            request.document_type, DocumentType.DOCUMENT_TYPE_RELEASE_NOTES_POST
        )
        self.assertEqual(request.version, "3.6.4")

    async def test_air_pending_update(self):
        """Keep both requests specific to Air when the full document is empty."""
        self.vehicle.config.model = Model.MODEL_AIR
        self.fetch.return_value = GetDocumentInfoResponse()
        self.assertIsNone(await self.entity.async_release_notes())
        self.assertEqual(
            [call.args[0].document_type for call in self.fetch.await_args_list],
            [
                DocumentType.DOCUMENT_TYPE_RELEASE_NOTES_POST,
                DocumentType.DOCUMENT_TYPE_RELEASE_NOTES_PRE,
            ],
        )
        self.http.get.assert_not_awaited()

    async def test_missing_page(self):
        """Keep the summary when the linked document is gone."""
        url = "https://example.org/notes"
        notes = GetDocumentInfoResponse(url=url)
        notes.info.description = "What's new"
        self.fetch.return_value = notes
        for status in (404, 410):
            with self.subTest(status=status):
                self.http.get.return_value = Response(status, request=Request("GET", url))
                self.assertEqual(await self.entity.async_release_notes(), "What's new")
                self.assertIsNone(self.entity.release_url)
                self.assertEqual(self.entity.release_summary, "What's new")

    async def test_other_api_errors(self):
        """Do not suppress unrelated failures or show raw RPC details."""
        for code in (StatusCode.INTERNAL, StatusCode.PERMISSION_DENIED):
            with self.subTest(code=code):
                self.fetch.reset_mock()
                error = APIError(code, "rpc error: vehicle not found", "")
                self.fetch.side_effect = error
                with self.assertRaises(HomeAssistantError) as raised:
                    await self.entity.async_release_notes()
                self.assertIs(raised.exception.__cause__, error)
                self.assertNotIn("rpc error", str(raised.exception))
                self.fetch.assert_awaited_once()

    async def test_page_error(self):
        """Do not expose the document URL on an HTTP failure."""
        url = "https://example.org/notes?token=private"
        self.fetch.return_value = GetDocumentInfoResponse(url=url)
        self.http.get.return_value = Response(503, request=Request("GET", url))
        with self.assertRaises(HomeAssistantError) as raised:
            await self.entity.async_release_notes()
        self.assertIn("3.7.3", str(raised.exception))
        self.assertNotIn(url, str(raised.exception))
