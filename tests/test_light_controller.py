import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _ensure_optional_agent_deps_stubbed():
    try:
        import azure.iot.device  # noqa: F401
        import azure.storage.blob  # noqa: F401
        import requests  # noqa: F401
        return
    except ImportError:
        pass

    class _FakeMethodResponse:
        def __init__(self, request_id, status, payload):
            self.request_id = request_id
            self.status = status
            self.payload = payload

        @classmethod
        def create_from_method_request(cls, request, status, payload):
            return cls(getattr(request, "request_id", "1"), status, payload)

    azure_mod = sys.modules.setdefault("azure", types.ModuleType("azure"))
    iot_mod = sys.modules.setdefault("azure.iot", types.ModuleType("azure.iot"))
    iot_device_mod = types.ModuleType("azure.iot.device")
    iot_device_mod.IoTHubDeviceClient = MagicMock()
    iot_device_mod.MethodResponse = _FakeMethodResponse
    iot_device_mod.Message = MagicMock()
    storage_mod = sys.modules.setdefault("azure.storage", types.ModuleType("azure.storage"))
    blob_mod = types.ModuleType("azure.storage.blob")
    blob_mod.BlobServiceClient = MagicMock()

    azure_mod.iot = iot_mod
    iot_mod.device = iot_device_mod
    azure_mod.storage = storage_mod
    storage_mod.blob = blob_mod

    sys.modules.setdefault("azure.iot.device", iot_device_mod)
    sys.modules.setdefault("azure.storage.blob", blob_mod)
    sys.modules.setdefault("requests", types.ModuleType("requests"))


_ensure_optional_agent_deps_stubbed()

from agent import light_controller  # noqa: E402
from agent import printer_agent  # noqa: E402


class FakeGPIO:
    BCM = 11
    OUT = 0
    LOW = 0
    HIGH = 1

    def __init__(self):
        self.pins = {}
        self.cleaned = []

    def setwarnings(self, flag):
        pass

    def setmode(self, mode):
        pass

    def setup(self, pin, mode, initial=LOW):
        self.pins[pin] = initial

    def output(self, pin, value):
        self.pins[pin] = value

    def input(self, pin):
        return self.pins[pin]

    def cleanup(self, pin):
        self.cleaned.append(pin)


class FakeRequest:
    def __init__(self, name, payload=None, request_id="req-1"):
        self.name = name
        self.payload = payload
        self.request_id = request_id


class TestLightController(unittest.TestCase):
    def test_active_low_default_maps_on_to_low_and_off_to_high(self):
        fake_gpio = FakeGPIO()
        with patch.object(light_controller, "GPIO", fake_gpio), patch.object(
            light_controller, "_GPIO_IMPORT_OK", True
        ):
            ctrl = light_controller.LightController(pin=18)
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.HIGH)
            self.assertFalse(ctrl.is_on)

            self.assertTrue(ctrl.set_state(True))
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.LOW)
            self.assertTrue(ctrl.is_on)

            self.assertFalse(ctrl.toggle())
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.HIGH)
            self.assertFalse(ctrl.is_on)

            ctrl.set_state(True)
            ctrl.cleanup()
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.HIGH)
            self.assertEqual(fake_gpio.cleaned, [18])

    def test_active_high_maps_on_to_high_and_off_to_low(self):
        fake_gpio = FakeGPIO()
        with patch.object(light_controller, "GPIO", fake_gpio), patch.object(
            light_controller, "_GPIO_IMPORT_OK", True
        ):
            ctrl = light_controller.LightController(pin=18, active_low=False)
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.LOW)
            self.assertFalse(ctrl.is_on)

            self.assertTrue(ctrl.set_state(True))
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.HIGH)
            self.assertTrue(ctrl.is_on)

            ctrl.cleanup()
            self.assertEqual(fake_gpio.pins[18], FakeGPIO.LOW)

    def test_refresh_and_check_auto_off_respect_deadline(self):
        fake_gpio = FakeGPIO()
        now = [1000.0]
        with patch.object(light_controller, "GPIO", fake_gpio), patch.object(
            light_controller, "_GPIO_IMPORT_OK", True
        ), patch.object(light_controller.time, "time", side_effect=lambda: now[0]):
            ctrl = light_controller.LightController(pin=18)
            self.assertFalse(ctrl.refresh_auto_off(300.0))
            self.assertFalse(ctrl.has_auto_off_scheduled)

            ctrl.set_state(True)
            self.assertTrue(ctrl.refresh_auto_off(300.0))
            self.assertTrue(ctrl.has_auto_off_scheduled)

            now[0] = 1200.0
            self.assertFalse(ctrl.check_auto_off())
            self.assertTrue(ctrl.is_on)

            # Viewer activity at t=1200 extends deadline to t=1500
            self.assertTrue(ctrl.refresh_auto_off(300.0))
            now[0] = 1400.0
            self.assertFalse(ctrl.check_auto_off())
            self.assertTrue(ctrl.is_on)

            now[0] = 1500.0
            self.assertTrue(ctrl.check_auto_off())
            self.assertFalse(ctrl.is_on)
            self.assertFalse(ctrl.has_auto_off_scheduled)


class TestPrinterAgentLightActivity(unittest.TestCase):
    def _make_agent(self, fake_gpio):
        with patch.object(light_controller, "GPIO", fake_gpio), patch.object(
            light_controller, "_GPIO_IMPORT_OK", True
        ), patch.object(
            printer_agent.IoTHubDeviceClient, "create_from_connection_string", return_value=MagicMock()
        ), patch.object(
            printer_agent.BlobServiceClient, "from_connection_string", return_value=MagicMock()
        ):
            agent = printer_agent.PrinterAgent(
                device_connection_string="HostName=test;DeviceId=pi;SharedAccessKey=abc",
                storage_connection_string="DefaultEndpointsProtocol=https;AccountName=test;AccountKey=abc",
                octoprint_url="http://localhost:5000",
                octoprint_api_key="key",
            )
        agent.octoprint = MagicMock()
        agent.octoprint.get_connection_status.return_value = {"is_connected": True, "connection_state": "Operational"}
        agent.octoprint.get_printer_state.return_value = {
            "state": {"text": "Operational"},
            "temperature": {"tool0": {"actual": 22.0}, "bed": {"actual": 21.0}},
        }
        agent.octoprint.get_job_info.return_value = {"progress": {"completion": 0.0}}
        agent.octoprint.cancel_print.return_value = True
        agent.light_auto_off_seconds = 300.0
        return agent

    def test_set_light_and_viewer_status_manage_idle_auto_off(self):
        fake_gpio = FakeGPIO()
        now = [2000.0]
        with patch.object(light_controller, "GPIO", fake_gpio), patch.object(
            light_controller, "_GPIO_IMPORT_OK", True
        ), patch.object(light_controller.time, "time", side_effect=lambda: now[0]):
            agent = self._make_agent(fake_gpio)

            # 1. Turning lamp ON when not printing schedules auto-off
            resp = agent.handle_set_light_method(FakeRequest("setLight", json.dumps({"enabled": True})))
            self.assertEqual(resp.status, 200)
            self.assertTrue(agent.light.is_on)
            self.assertTrue(agent.light.has_auto_off_scheduled)
            first_deadline = agent.light._auto_off_at

            # 2. Viewer getStatus refreshes/extends auto-off deadline
            now[0] = 2100.0
            agent.handle_get_status_method(FakeRequest("getStatus", json.dumps({"source": "viewer"})))
            self.assertGreater(agent.light._auto_off_at, first_deadline)
            extended_deadline = agent.light._auto_off_at

            # Empty payload defaults to viewer for backwards compatibility
            now[0] = 2150.0
            agent.handle_get_status_method(FakeRequest("getStatus", {}))
            self.assertGreater(agent.light._auto_off_at, extended_deadline)
            viewer_deadline = agent.light._auto_off_at

            # 3. Monitor getStatus does NOT extend auto-off deadline
            now[0] = 2250.0
            agent.handle_get_status_method(FakeRequest("getStatus", json.dumps({"source": "monitor"})))
            self.assertEqual(agent.light._auto_off_at, viewer_deadline)

            # 4. While printing, setLight and getStatus do NOT schedule auto-off
            agent.is_printing = True
            agent.light.cancel_auto_off()
            agent.handle_set_light_method(FakeRequest("setLight", json.dumps({"enabled": True})))
            agent.handle_get_status_method(FakeRequest("getStatus", json.dumps({"source": "viewer"})))
            self.assertFalse(agent.light.has_auto_off_scheduled)

            # 5. Cancelling print schedules auto-off if lamp is ON
            agent.current_job_id = "job-1"
            agent.current_file_id = "file-1"
            cancel_resp = agent.handle_cancel_print_method(FakeRequest("cancelPrint"))
            self.assertEqual(cancel_resp.status, 200)
            self.assertFalse(agent.is_printing)
            self.assertTrue(agent.light.has_auto_off_scheduled)


if __name__ == "__main__":
    unittest.main()
