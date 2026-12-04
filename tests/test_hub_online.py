"""Hub online reporting and network message handling."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from yolink.device import YoLinkDeviceMode
from yolink.devices import create_device
from yolink.endpoint import Endpoints
from yolink.hub_status_checker import HubStatusChecker
from yolink.model import BRDP
from yolink.mqtt_client import YoLinkMqttClient


def make_hub(device_type="Hub", model="YS1603-UC"):
    return create_device(
        YoLinkDeviceMode(
            deviceId="hub", name="Hub", token="token", type=device_type, modelName=model
        ),
        None,
    )


class HubOnlineTest(unittest.IsolatedAsyncioTestCase):
    def test_hubs_report_online_without_state(self):
        for device_type in ("Hub", "SpeakerHub"):
            with self.subTest(device_type=device_type):
                self.assertTrue(make_hub(device_type).is_online())

    async def test_periodic_check_updates_hub_and_notifies_listener(self):
        hub = make_hub()
        hub._client = AsyncMock()
        hub._client.execute.return_value = BRDP(
            code="000000",
            data={"reportAt": "2026-06-26T08:16:37.537Z", "state": {"online": True}},
        )
        checker = HubStatusChecker()
        listener = Mock()
        notified = asyncio.Event()
        listener.on_message.side_effect = lambda *_: notified.set()
        with (
            patch("yolink.hub_status_checker.HUB_STATUS_POLL_INTERVAL_SECONDS", 0.01),
            self.assertLogs("yolink.hub_status_checker", level="DEBUG") as logs,
        ):
            checker.start({hub.id: hub}, listener)
            try:
                await asyncio.wait_for(notified.wait(), timeout=1)
            finally:
                await checker.stop()
        self.assertTrue(hub._hub_online)
        self.assertEqual(
            hub._client.execute.await_args.kwargs["bsdp"]["method"], "Hub.fetchState"
        )
        listener.on_message.assert_called_with(hub, {"online": True})
        self.assertIsNone(checker._task)
        self.assertIn("Hub status polling started: interval=0.01s", logs.output[0])
        self.assertIn("Checking Hub status: device=hub type=Hub", logs.output[1])
        self.assertIn(
            "Hub status check completed: device=hub has_state=True", logs.output[2]
        )
        self.assertIn("Hub status polling stopped", logs.output[-1])

    async def test_get_state_updates_internal_online_state(self):
        hub = make_hub()
        hub._client = AsyncMock()
        response = BRDP(code="000000", data={"online": True})
        hub._client.execute.return_value = response
        self.assertIs(await hub.get_state(), response)
        self.assertTrue(hub._hub_online)
        self.assertEqual(
            hub._client.execute.await_args.kwargs["bsdp"]["method"], "Hub.getState"
        )

    async def test_fetch_preserves_offline_response_and_reports_online(self):
        for device_type in ("Hub", "SpeakerHub"):
            with self.subTest(device_type=device_type):
                hub = make_hub(device_type)
                response = BRDP(
                    code="000000",
                    data={
                        "online": False,
                        "reportAt": "2026-06-26T08:16:37.537Z",
                        "state": {
                            "online": False,
                            "networkInfo": {"ylgmq": {"connected": False}},
                        },
                    },
                )
                hub._client = AsyncMock()
                hub._client.execute.return_value = response
                self.assertIs(await hub.fetch_state(), response)
                self.assertFalse(hub._hub_online)
                self.assertTrue(hub.is_online())
                self.assertEqual(
                    hub.last_report_at,
                    datetime(2026, 6, 26, 8, 16, 37, 537000, tzinfo=timezone.utc),
                )
                self.assertEqual(
                    hub._client.execute.await_args.kwargs["bsdp"]["method"],
                    f"{device_type}.fetchState",
                )

    async def test_speaker_hub_reports_online_after_an_offline_fetch(self):
        hub = make_hub("SpeakerHub", "YS1604-UC")
        hub._client = AsyncMock()
        hub._client.execute.side_effect = [
            BRDP(code="000000", data={"state": {"online": online}})
            for online in (True, False)
        ]

        await hub.fetch_state()
        self.assertTrue(hub._hub_online)
        await hub.fetch_state()
        self.assertFalse(hub._hub_online)
        self.assertTrue(hub.is_online())
        self.assertIsNone(hub._mq_connected)

    def test_report_mq_connection_takes_precedence_over_online_field(self):
        hub = make_hub()
        hub.resolve_message(
            {"online": False, "networkInfo": {"ylgmq": {"connected": True}}},
            "Report",
        )
        self.assertTrue(hub._hub_online)
        hub.resolve_message(
            {"online": True, "networkInfo": {"ylgmq": {"connected": False}}},
            "Report",
        )
        self.assertFalse(hub._hub_online)

    def test_network_info_and_lora_fallback(self):
        hub = make_hub()
        now = datetime(2026, 11, 17, tzinfo=timezone.utc)
        with patch("yolink.devices.hub.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            hub.update_last_report_at(now - timedelta(minutes=130))
            hub.resolve_message(
                {
                    "networkInfo": {
                        "ylgmq": {"connected": False},
                        "lora": {"signal": -60},
                    }
                },
                "Report",
            )
            self.assertFalse(hub._hub_online)
            hub.update_last_report_at(now - timedelta(minutes=129))
            hub.resolve_message({"online": False}, "Report")
            self.assertTrue(hub._hub_online)
            hub.resolve_message(
                {"networkInfo": {"ylgmq": {"connected": False}}}, "Report"
            )
            self.assertTrue(hub._hub_online)
            clock.now.return_value = now + timedelta(minutes=1)
            hub.resolve_message({}, "Report")
            self.assertFalse(hub._hub_online)

    def test_siren_hub_tracks_reports_and_keeps_reporting_online(self):
        siren_hub = make_hub("SpeakerHub", "YS1614-UC")
        siren_hub.resolve_message({}, "Report")
        self.assertFalse(siren_hub._hub_online)
        siren_hub.resolve_message({"online": True}, "Report")
        self.assertTrue(siren_hub._hub_online)
        siren_hub.resolve_message({"online": False}, "StatusChange")
        self.assertFalse(siren_hub._hub_online)
        self.assertTrue(siren_hub.is_online())

    def test_mqtt_updates_internal_hub_state_before_listener(self):
        hub = make_hub()
        seen = []
        mqtt = YoLinkMqttClient(
            None, Endpoints.US.value, "localhost", 1883, {"hub": hub}
        )
        mqtt._message_listener = SimpleNamespace(
            on_message=lambda device, data: seen.append(
                (device._hub_online, device.is_online())
            )
        )
        mqtt._process_message(
            SimpleNamespace(
                topic="yl-home/home/hub/report",
                retain=False,
                payload=b'{"event":"Hub.StatusChange","data":{"online":false}}',
            )
        )
        self.assertEqual(seen, [(False, True)])
        mqtt._process_message(
            SimpleNamespace(
                topic="yl-home/home/hub/report",
                retain=False,
                payload=b'{"event":"Hub.Report","data":{"networkInfo":{"ylgmq":{"connected":true}}}}',
            )
        )
        self.assertEqual(seen, [(False, True), (True, True)])
