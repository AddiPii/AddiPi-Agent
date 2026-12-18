import os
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


def _create_agent():
    with patch.object(light_controller, "_GPIO_IMPORT_OK", False), patch.object(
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
    agent.light = MagicMock()
    agent.send_telemetry = MagicMock()
    return agent


class TestEnsurePrinterConnected(unittest.TestCase):
    def test_returns_connected_immediately_when_already_connected(self):
        agent = _create_agent()
        agent._logged_no_ports = True
        agent.octoprint.get_connection_status.return_value = {
            "is_connected": True,
            "connection_state": "Operational",
        }

        result = agent.ensure_printer_connected()

        self.assertEqual(
            result,
            {
                "status": "connected",
                "isConnected": True,
                "isConnecting": False,
                "connectionState": "Operational",
            },
        )
        self.assertFalse(agent._logged_no_ports)

    def test_returns_failed_when_octoprint_unreachable(self):
        agent = _create_agent()
        agent.octoprint.get_connection_status.return_value = {
            "is_connected": False,
            "octoprint_reachable": False,
        }

        result = agent.ensure_printer_connected()

        self.assertEqual(
            result,
            {
                "status": "failed",
                "isConnected": False,
                "isConnecting": False,
                "connectionState": "Unreachable",
            },
        )

    def test_returns_connecting_when_non_blocking_lock_busy(self):
        agent = _create_agent()
        agent.octoprint.get_connection_status.return_value = {
            "is_connected": False,
            "octoprint_reachable": True,
            "connection_state": "Connecting",
        }
        agent._connect_lock.acquire()
        try:
            result = agent.ensure_printer_connected(wait_timeout=0.0, force_attempt=False)
        finally:
            agent._connect_lock.release()

        self.assertEqual(
            result,
            {
                "status": "connecting",
                "isConnected": False,
                "isConnecting": True,
                "connectionState": "Connecting",
            },
        )

    def test_no_ports_logs_once_and_respects_env_and_force_attempt(self):
        agent = _create_agent()
        disconnected = {
            "is_connected": False,
            "octoprint_reachable": True,
            "is_connecting": False,
            "available_ports": [],
            "connection_state": "Closed",
        }
        agent.octoprint.get_connection_status.return_value = disconnected
        agent.octoprint.connect_printer.return_value = True

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OCTOPRINT_SERIAL_PORT", None)
            with patch.object(printer_agent.logger, "info") as mock_info:
                first = agent.ensure_printer_connected()
                second = agent.ensure_printer_connected()

        self.assertEqual(first["status"], "no_ports")
        self.assertEqual(second["status"], "no_ports")
        mock_info.assert_called_once()

        with patch.dict(os.environ, {"OCTOPRINT_SERIAL_PORT": "/dev/ttyACM0"}):
            with patch.object(printer_agent.time, "time", return_value=1000.0):
                env_result = agent.ensure_printer_connected(wait_timeout=0.0)
        self.assertEqual(env_result["status"], "connecting")

        agent.last_reconnect_attempt = 1000.0
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OCTOPRINT_SERIAL_PORT", None)
            with patch.object(printer_agent.time, "time", return_value=1005.0):
                forced = agent.ensure_printer_connected(wait_timeout=0.0, force_attempt=True)
        self.assertEqual(forced["status"], "connecting")

    def test_cooldown_blocks_until_elapsed_unless_forced(self):
        agent = _create_agent()
        agent.auto_reconnect_interval = 30
        agent.last_reconnect_attempt = 1000.0
        agent.octoprint.get_connection_status.return_value = {
            "is_connected": False,
            "octoprint_reachable": True,
            "is_connecting": False,
            "available_ports": ["/dev/ttyACM0"],
            "connection_state": "Closed",
        }
        agent.octoprint.connect_printer.return_value = True

        with patch.object(printer_agent.time, "time", return_value=1010.0):
            cooldown_res = agent.ensure_printer_connected()
        self.assertEqual(cooldown_res["status"], "cooldown")
        agent.octoprint.connect_printer.assert_not_called()

        with patch.object(printer_agent.time, "time", return_value=1010.0):
            forced_res = agent.ensure_printer_connected(force_attempt=True)
        self.assertEqual(forced_res["status"], "connecting")
        agent.octoprint.connect_printer.assert_called_once()

    def test_returns_failed_when_connect_printer_fails(self):
        agent = _create_agent()
        agent.octoprint.get_connection_status.return_value = {
            "is_connected": False,
            "octoprint_reachable": True,
            "is_connecting": False,
            "available_ports": ["/dev/ttyACM0"],
            "connection_state": "Error",
        }
        agent.octoprint.connect_printer.return_value = False

        with patch.object(printer_agent.time, "time", return_value=1000.0):
            result = agent.ensure_printer_connected(wait_timeout=0.0, force_attempt=True)

        self.assertEqual(
            result,
            {
                "status": "failed",
                "isConnected": False,
                "isConnecting": False,
                "connectionState": "Error",
            },
        )

    def test_wait_timeout_transitions_to_connected(self):
        agent = _create_agent()
        agent.octoprint.get_connection_status.side_effect = [
            {"is_connected": False, "octoprint_reachable": True, "is_connecting": False, "available_ports": ["/dev/ttyACM0"], "connection_state": "Closed"},
            {"is_connected": False, "octoprint_reachable": True, "is_connecting": False, "available_ports": ["/dev/ttyACM0"], "connection_state": "Closed"},
            {"is_connected": False, "is_connecting": True, "connection_state": "Connecting"},
            {"is_connected": True, "is_connecting": False, "connection_state": "Operational"},
        ]
        agent.octoprint.connect_printer.return_value = True
        now = [100.0]

        def advance_time(seconds):
            now[0] += seconds

        with patch.object(printer_agent.time, "sleep", side_effect=advance_time) as mock_sleep, patch.object(
            printer_agent.time, "time", side_effect=lambda: now[0]
        ):
            result = agent.ensure_printer_connected(wait_timeout=10.0, force_attempt=True)

        self.assertEqual(result["status"], "connected")
        self.assertTrue(result["isConnected"])
        self.assertEqual(mock_sleep.call_count, 2)

    def test_wait_timeout_returns_failed_after_grace_period_when_not_connecting(self):
        agent = _create_agent()
        agent.octoprint.get_connection_status.side_effect = [
            {"is_connected": False, "octoprint_reachable": True, "is_connecting": False, "available_ports": ["/dev/ttyACM0"], "connection_state": "Closed"},
            {"is_connected": False, "octoprint_reachable": True, "is_connecting": False, "available_ports": ["/dev/ttyACM0"], "connection_state": "Closed"},
            {"is_connected": False, "is_connecting": False, "connection_state": "Offline"},
        ]
        agent.octoprint.connect_printer.return_value = True
        now = [100.0]

        def advance_time(_seconds):
            now[0] += 5.0

        with patch.object(printer_agent.time, "sleep", side_effect=advance_time), patch.object(
            printer_agent.time, "time", side_effect=lambda: now[0]
        ):
            result = agent.ensure_printer_connected(wait_timeout=10.0, force_attempt=True)

        self.assertEqual(
            result,
            {
                "status": "failed",
                "isConnected": False,
                "isConnecting": False,
                "connectionState": "Offline",
            },
        )

    def test_wait_timeout_deadline_outcomes(self):
        for final_state, expected_status in [
            ({"is_connected": True, "is_connecting": False, "connection_state": "Operational"}, "connected"),
            ({"is_connected": False, "is_connecting": True, "connection_state": "Connecting"}, "connecting"),
            ({"is_connected": False, "is_connecting": False, "connection_state": "Offline"}, "failed"),
        ]:
            with self.subTest(expected_status=expected_status):
                agent = _create_agent()
                connecting = {
                    "is_connected": False,
                    "octoprint_reachable": True,
                    "is_connecting": True,
                    "connection_state": "Connecting",
                }
                agent.octoprint.get_connection_status.side_effect = [
                    connecting,
                    connecting,
                    connecting,
                    final_state,
                ]
                now = [100.0]

                def advance_time(_seconds, clock=now):
                    clock[0] += 20.0

                with patch.object(printer_agent.time, "sleep", side_effect=advance_time), patch.object(
                    printer_agent.time, "time", side_effect=lambda clock=now: clock[0]
                ):
                    result = agent.ensure_printer_connected(wait_timeout=10.0, force_attempt=True)
                self.assertEqual(result["status"], expected_status)


class TestStartPrintJob(unittest.TestCase):
    def test_starts_print_job_when_printer_already_ready(self):
        agent = _create_agent()
        agent.octoprint.is_printer_ready.return_value = True
        agent.download_file_from_blob = MagicMock(return_value="/tmp/addipi_files/model.gcode")
        agent.octoprint.upload_and_select_file.return_value = True
        agent.octoprint.start_print.return_value = True

        with patch.object(printer_agent.time, "time", return_value=1234.5):
            ok = agent.start_print_job("model.gcode", "job-1")

        self.assertTrue(ok)
        self.assertEqual(agent.current_job_id, "job-1")
        self.assertEqual(agent.current_file_id, "model.gcode")
        self.assertTrue(agent.is_printing)
        self.assertEqual(agent.print_start_time, 1234.5)
        agent.light.cancel_auto_off.assert_called_once()
        agent.send_telemetry.assert_called_once_with(
            "print_started", {"jobId": "job-1", "fileId": "model.gcode"}
        )

    def test_reconnects_and_waits_for_ready_before_starting(self):
        agent = _create_agent()
        agent.octoprint.is_printer_ready.side_effect = [False, False, True]
        agent.ensure_printer_connected = MagicMock(return_value={"isConnected": True})
        agent.download_file_from_blob = MagicMock(return_value="/tmp/addipi_files/model.gcode")
        agent.octoprint.upload_and_select_file.return_value = True
        agent.octoprint.start_print.return_value = True

        with patch.object(printer_agent.time, "sleep") as mock_sleep, patch.object(
            printer_agent.time, "time", return_value=500.0
        ):
            ok = agent.start_print_job("model.gcode", "job-2")

        self.assertTrue(ok)
        agent.ensure_printer_connected.assert_called_once_with(wait_timeout=20.0, force_attempt=True)
        self.assertEqual(mock_sleep.call_count, 1)

    def test_fails_with_telemetry_on_each_error_stage(self):
        cases = [
            (
                "printer_not_ready",
                lambda a: (
                    setattr(a.octoprint.is_printer_ready, "return_value", False),
                    setattr(a, "ensure_printer_connected", MagicMock(return_value={"isConnected": False})),
                ),
            ),
            (
                "download_failed",
                lambda a: (
                    setattr(a.octoprint.is_printer_ready, "return_value", True),
                    setattr(a, "download_file_from_blob", MagicMock(return_value=None)),
                ),
            ),
            (
                "upload_to_octoprint_failed",
                lambda a: (
                    setattr(a.octoprint.is_printer_ready, "return_value", True),
                    setattr(a, "download_file_from_blob", MagicMock(return_value="/tmp/f.gcode")),
                    setattr(a.octoprint.upload_and_select_file, "return_value", False),
                ),
            ),
            (
                "start_print_failed",
                lambda a: (
                    setattr(a.octoprint.is_printer_ready, "return_value", True),
                    setattr(a, "download_file_from_blob", MagicMock(return_value="/tmp/f.gcode")),
                    setattr(a.octoprint.upload_and_select_file, "return_value", True),
                    setattr(a.octoprint.start_print, "return_value", False),
                ),
            ),
            (
                "boom",
                lambda a: setattr(a.octoprint.is_printer_ready, "side_effect", RuntimeError("boom")),
            ),
        ]

        for expected_reason, configure in cases:
            with self.subTest(reason=expected_reason):
                agent = _create_agent()
                configure(agent)

                ok = agent.start_print_job("model.gcode", "job-err")

                self.assertFalse(ok)
                agent.send_telemetry.assert_called_once_with(
                    "print_failed",
                    {"jobId": "job-err", "fileId": "model.gcode", "reason": expected_reason},
                )


if __name__ == "__main__":
    unittest.main()
