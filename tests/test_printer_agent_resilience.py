import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _install_optional_stubs() -> None:
    """Provide lightweight stubs only when third-party deps are absent (e.g. CI)."""
    try:
        import azure.iot.device  # noqa: F401
    except ModuleNotFoundError:
        azure_pkg = sys.modules.setdefault("azure", types.ModuleType("azure"))
        iot_pkg = sys.modules.setdefault("azure.iot", types.ModuleType("azure.iot"))
        device_mod = types.ModuleType("azure.iot.device")

        class _FakeMethodResponse:
            def __init__(self, request_id, status, payload):
                self.request_id = request_id
                self.status = status
                self.payload = payload

            @classmethod
            def create_from_method_request(cls, request, status, payload=None):
                return cls(request.request_id, status, payload)

        class _FakeMessage:
            def __init__(self, data):
                self.data = data

        device_mod.IoTHubDeviceClient = MagicMock()
        device_mod.MethodResponse = _FakeMethodResponse
        device_mod.Message = _FakeMessage
        iot_pkg.device = device_mod
        azure_pkg.iot = iot_pkg
        sys.modules["azure.iot.device"] = device_mod

    try:
        import azure.storage.blob  # noqa: F401
    except ModuleNotFoundError:
        azure_pkg = sys.modules.setdefault("azure", types.ModuleType("azure"))
        storage_pkg = sys.modules.setdefault("azure.storage", types.ModuleType("azure.storage"))
        blob_mod = types.ModuleType("azure.storage.blob")
        blob_mod.BlobServiceClient = MagicMock()
        storage_pkg.blob = blob_mod
        azure_pkg.storage = storage_pkg
        sys.modules["azure.storage.blob"] = blob_mod

    try:
        import requests  # noqa: F401
    except ModuleNotFoundError:
        requests_mod = types.ModuleType("requests")
        requests_mod.get = MagicMock()
        requests_mod.post = MagicMock()
        sys.modules["requests"] = requests_mod


_install_optional_stubs()

from agent.printer_agent import PrinterAgent  # noqa: E402


def _make_agent() -> PrinterAgent:
    agent = PrinterAgent.__new__(PrinterAgent)
    agent.octoprint = MagicMock()
    agent.iot_client = MagicMock()
    agent.light = MagicMock()
    agent.light_auto_off_seconds = 300.0
    agent.current_job_id = "job-123"
    agent.current_file_id = "file-123.gcode"
    agent.is_printing = True
    agent.print_start_time = 100.0
    agent.last_progress_report = 10**12
    agent.send_telemetry = MagicMock()
    return agent


class TestPrinterAgentResilience(unittest.TestCase):
    def test_monitor_print_progress_handles_none_values(self):
        agent = _make_agent()
        agent.octoprint.get_job_info.return_value = {
            "state": None,
            "progress": {
                "completion": None,
                "printTime": None,
                "printTimeLeft": None,
            },
        }

        agent.monitor_print_progress()

        self.assertTrue(agent.is_printing)
        agent.send_telemetry.assert_not_called()

    def test_monitor_print_progress_treats_offline_error_string_as_failure(self):
        agent = _make_agent()
        agent.octoprint.get_job_info.return_value = {
            "state": "Offline (Error: serial port disconnected)",
            "progress": {"completion": 42.5, "printTime": 120, "printTimeLeft": 60},
        }

        agent.monitor_print_progress()

        self.assertFalse(agent.is_printing)
        self.assertIsNone(agent.current_job_id)
        self.assertIsNone(agent.current_file_id)
        self.assertIsNone(agent.print_start_time)
        agent.send_telemetry.assert_called_once()
        event_name, payload = agent.send_telemetry.call_args.args
        self.assertEqual(event_name, "print_failed")
        self.assertFalse(payload["success"])

    def test_handle_method_request_returns_json_string_for_404(self):
        agent = _make_agent()
        req = SimpleNamespace(request_id="req-404", name="unknownMethod", payload="{}")

        response = agent.handle_method_request(req)

        self.assertEqual(response.status, 404)
        self.assertIsInstance(response.payload, str)
        self.assertIn("unknownMethod", json.loads(response.payload)["error"])
        agent.iot_client.send_method_response.assert_called_once_with(response)

    def test_handle_method_request_sends_500_response_on_handler_exception(self):
        agent = _make_agent()
        agent.handle_get_status_method = MagicMock(side_effect=RuntimeError("boom"))
        req = SimpleNamespace(request_id="req-500", name="getStatus", payload="{}")

        response = agent.handle_method_request(req)

        self.assertEqual(response.status, 500)
        self.assertIsInstance(response.payload, str)
        self.assertEqual(json.loads(response.payload), {"error": "boom"})
        agent.iot_client.send_method_response.assert_called_once_with(response)

    def test_start_print_job_cleans_up_temp_file_on_success_and_upload_failure(self):
        for upload_ok in (True, False):
            with self.subTest(upload_ok=upload_ok):
                fd, temp_path = tempfile.mkstemp(suffix=".gcode")
                os.write(fd, b"G28\n")
                os.close(fd)

                agent = _make_agent()
                agent._ensure_printer_ready_for_job = MagicMock(return_value=True)
                agent.download_file_from_blob = MagicMock(return_value=temp_path)
                agent.octoprint.upload_and_select_file.return_value = upload_ok
                agent.octoprint.start_print.return_value = True

                result = agent.start_print_job("sample.gcode", "job-99")

                self.assertEqual(result, upload_ok)
                self.assertFalse(os.path.exists(temp_path))


if __name__ == "__main__":
    unittest.main()
