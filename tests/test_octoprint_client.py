import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _ensure_requests_stub() -> None:
    try:
        import requests
    except ModuleNotFoundError:
        requests = types.ModuleType("requests")
        sys.modules["requests"] = requests
    if not hasattr(requests, "get"):
        requests.get = MagicMock()
    if not hasattr(requests, "post"):
        requests.post = MagicMock()


_ensure_requests_stub()

from agent.octoprint_client import OctoPrintClient  # noqa: E402


def _mock_response(status_code=200, json_data=None, raise_error=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    if raise_error is not None:
        resp.raise_for_status.side_effect = raise_error
    return resp


class TestOctoPrintClient(unittest.TestCase):
    def setUp(self):
        self.client = OctoPrintClient("http://octoprint.local/", "test-key")

    @patch("agent.octoprint_client.requests.get")
    def test_get_connection_status_operational(self, mock_get):
        mock_get.return_value = _mock_response(
            200,
            {
                "current": {"state": "Operational"},
                "options": {
                    "ports": ["/dev/ttyACM0"],
                    "portPreference": "/dev/ttyACM0",
                    "baudratePreference": 115200,
                },
            },
        )

        status = self.client.get_connection_status()

        self.assertTrue(status["octoprint_reachable"])
        self.assertTrue(status["is_connected"])
        self.assertFalse(status["is_connecting"])
        self.assertEqual(status["connection_state"], "Operational")

    @patch("agent.octoprint_client.requests.get")
    def test_get_connection_status_connecting_and_unreachable(self, mock_get):
        for state in ("Connecting", "Detecting baudrate"):
            mock_get.return_value = _mock_response(200, {"current": {"state": state}})
            status = self.client.get_connection_status()
            self.assertFalse(status["is_connected"])
            self.assertTrue(status["is_connecting"])

        mock_get.side_effect = RuntimeError("timeout")
        status = self.client.get_connection_status()
        self.assertFalse(status["octoprint_reachable"])
        self.assertEqual(status["connection_state"], "Unreachable")

    @patch("agent.octoprint_client.requests.post")
    def test_connect_printer_auto_port_fallback_and_explicit_params(self, mock_post):
        mock_post.return_value = _mock_response(204)

        ok = self.client.connect_printer(
            conn_status={
                "preferred_port": "/dev/ttyACM0",
                "available_ports": ["/dev/ttyACM1"],
            }
        )
        self.assertTrue(ok)
        self.assertEqual(
            mock_post.call_args.kwargs["json"],
            {"command": "connect", "port": "AUTO"},
        )

        self.assertTrue(self.client.connect_printer(port="/dev/ttyUSB0", baudrate=250000))
        self.assertEqual(
            mock_post.call_args.kwargs["json"],
            {"command": "connect", "port": "/dev/ttyUSB0", "baudrate": 250000},
        )

        mock_post.side_effect = RuntimeError("connection refused")
        self.assertFalse(self.client.connect_printer(port="/dev/ttyUSB0"))

    @patch("agent.octoprint_client.requests.get")
    def test_get_printer_state_handles_409_200_and_error(self, mock_get):
        mock_get.return_value = _mock_response(200, {"state": {"text": "Operational"}})
        self.assertEqual(self.client.get_printer_state(), {"state": {"text": "Operational"}})

        for conn_status, expected in (
            ({"is_connecting": True, "state_lower": "connecting"}, "Connecting"),
            ({"is_connecting": False, "state_lower": "error: serial"}, "Error"),
            ({"is_connecting": False, "state_lower": "closed"}, "Offline"),
        ):
            mock_get.return_value = _mock_response(409)
            with patch.object(self.client, "get_connection_status", return_value=conn_status):
                self.assertEqual(self.client.get_printer_state(), {"state": {"text": expected}})

        mock_get.side_effect = RuntimeError("network error")
        self.assertEqual(self.client.get_printer_state(), {"state": {"text": "Error"}})

    def test_is_printer_ready(self):
        for state_text, expected in (
            ("Operational", True),
            ("Ready", True),
            ("Printing", False),
            ("Offline", False),
        ):
            with patch.object(
                self.client,
                "get_printer_state",
                return_value={"state": {"text": state_text}},
            ):
                self.assertEqual(self.client.is_printer_ready(), expected)

    @patch("agent.octoprint_client.requests.get")
    @patch("agent.octoprint_client.requests.post")
    def test_start_cancel_and_get_job_info(self, mock_post, mock_get):
        mock_post.return_value = _mock_response(204)
        self.assertTrue(self.client.start_print())
        self.assertEqual(mock_post.call_args.kwargs["json"], {"command": "start"})
        self.assertTrue(self.client.cancel_print())
        self.assertEqual(mock_post.call_args.kwargs["json"], {"command": "cancel"})

        mock_post.side_effect = RuntimeError("fail")
        self.assertFalse(self.client.start_print())
        self.assertFalse(self.client.cancel_print())

        mock_get.return_value = _mock_response(200, {"state": "Printing", "progress": {"completion": 50.0}})
        self.assertEqual(self.client.get_job_info()["state"], "Printing")

        mock_get.side_effect = RuntimeError("fail")
        self.assertEqual(self.client.get_job_info(), {})


if __name__ == "__main__":
    unittest.main()
