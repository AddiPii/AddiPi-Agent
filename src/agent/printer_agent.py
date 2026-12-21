from utils.logger import get_logger
from utils.time_utils import utc_iso as _utc_iso
from azure.iot.device import IoTHubDeviceClient, MethodResponse, Message
from azure.storage.blob import BlobServiceClient
from .octoprint_client import OctoPrintClient
from .light_controller import LightController
import os
import threading
from typing import Optional, Dict, Any
import json
import time


logger = get_logger(__name__)


class PrinterAgent:
    """Główny agent drukarki"""

    def __init__(
        self,
        device_connection_string: str,
        storage_connection_string: str,
        octoprint_url: str,
        octoprint_api_key: str
    ):
        # IoT Hub Client
        self.iot_client = IoTHubDeviceClient.create_from_connection_string(
            device_connection_string
        )

        # Azure Blob Storage Client
        self.blob_service = BlobServiceClient.from_connection_string(
            storage_connection_string
        )
        self.container_name = 'gcode'

        # OctoPrint Client
        self.octoprint = OctoPrintClient(octoprint_url, octoprint_api_key)

        # Sterownik lampki LED (domyślnie GPIO 18 BCM)
        self.light = LightController(pin=int(os.getenv('LIGHT_GPIO_PIN', '18')))
        self.light_auto_off_seconds = float(
            os.getenv('LIGHT_AUTO_OFF_SECONDS', str(LightController.DEFAULT_AUTO_OFF_SECONDS))
        )

        # Lokalny katalog na pliki
        self.local_files_dir = '/tmp/addipi_files'
        os.makedirs(self.local_files_dir, exist_ok=True)

        # Status
        self.current_job_id: Optional[str] = None
        self.current_file_id: Optional[str] = None
        self.is_printing = False
        self.print_start_time: Optional[float] = None
        self.last_progress_report: float = 0

        # Auto-reconnect OctoPrint -> Drukarka
        self._connect_lock = threading.Lock()
        self.auto_reconnect_interval = int(os.getenv('OCTOPRINT_RECONNECT_INTERVAL', '30'))
        self.last_reconnect_attempt: float = 0.0
        self._logged_no_ports = False

        logger.info('PrinterAgent zainicjalizowany')

    @staticmethod
    def _connection_result(
        status: str,
        is_connected: bool,
        is_connecting: bool,
        connection_state: str
    ) -> Dict[str, Any]:
        return {
            'status': status,
            'isConnected': is_connected,
            'isConnecting': is_connecting,
            'connectionState': connection_state,
        }

    @staticmethod
    def _has_no_available_ports(available_ports: Any, force_attempt: bool) -> bool:
        if force_attempt or os.getenv('OCTOPRINT_SERIAL_PORT'):
            return False
        return isinstance(available_ports, list) and len(available_ports) == 0

    def _initiate_printer_connection(
        self,
        conn: Dict[str, Any],
        force_attempt: bool
    ) -> Optional[Dict[str, Any]]:
        available_ports = conn.get('available_ports')
        if self._has_no_available_ports(available_ports, force_attempt):
            if not self._logged_no_ports:
                logger.info(
                    'OctoPrint rozłączony, brak wykrytych portów USB — oczekiwanie na włączenie drukarki...'
                )
                self._logged_no_ports = True
            return self._connection_result(
                'no_ports', False, False, conn.get('connection_state', 'Closed')
            )

        now = time.time()
        if not force_attempt and (now - self.last_reconnect_attempt) < self.auto_reconnect_interval:
            return self._connection_result(
                'cooldown', False, False, conn.get('connection_state', 'Closed')
            )

        self._logged_no_ports = False
        self.last_reconnect_attempt = now
        logger.info(
            f"Próba połączenia OctoPrint z drukarką (stan: {conn.get('connection_state')}, "
            f"porty: {available_ports})..."
        )
        if not self.octoprint.connect_printer(conn_status=conn):
            return self._connection_result(
                'failed', False, False, conn.get('connection_state', 'Error')
            )
        return None

    def _wait_for_printer_connection(self, wait_timeout: float) -> Dict[str, Any]:
        attempt_started = time.time()
        deadline = attempt_started + wait_timeout
        while time.time() < deadline:
            time.sleep(1.5)
            conn = self.octoprint.get_connection_status()
            if conn.get('is_connected'):
                self._logged_no_ports = False
                logger.info(
                    f"Połączono OctoPrint z drukarką (stan: {conn.get('connection_state')})"
                )
                return self._connection_result(
                    'connected', True, False, conn.get('connection_state', 'Operational')
                )
            if not conn.get('is_connecting') and (time.time() - attempt_started) > 4.0:
                logger.warning(
                    f"OctoPrint zakończył próbę połączenia bez powodzenia (stan: {conn.get('connection_state')})"
                )
                return self._connection_result(
                    'failed', False, False, conn.get('connection_state', 'Offline')
                )

        conn = self.octoprint.get_connection_status()
        if conn.get('is_connected'):
            return self._connection_result(
                'connected', True, False, conn.get('connection_state', 'Operational')
            )
        if conn.get('is_connecting'):
            return self._connection_result(
                'connecting', False, True, conn.get('connection_state', 'Connecting')
            )
        return self._connection_result(
            'failed', False, False, conn.get('connection_state', 'Offline')
        )

    def ensure_printer_connected(
        self,
        wait_timeout: float = 0.0,
        force_attempt: bool = False
    ) -> Dict[str, Any]:
        """Sprawdza połączenie OctoPrint z drukarką i w razie potrzeby inicjuje połączenie."""
        conn = self.octoprint.get_connection_status()
        if conn.get('is_connected'):
            self._logged_no_ports = False
            return self._connection_result(
                'connected', True, False, conn.get('connection_state', 'Operational')
            )

        if not conn.get('octoprint_reachable'):
            return self._connection_result('failed', False, False, 'Unreachable')

        blocking = force_attempt or wait_timeout > 0
        if not self._connect_lock.acquire(blocking=blocking):
            return self._connection_result(
                'connecting', False, True, conn.get('connection_state', 'Connecting')
            )

        try:
            conn = self.octoprint.get_connection_status()
            if conn.get('is_connected'):
                self._logged_no_ports = False
                return self._connection_result(
                    'connected', True, False, conn.get('connection_state', 'Operational')
                )

            if not conn.get('is_connecting'):
                early_result = self._initiate_printer_connection(conn, force_attempt)
                if early_result is not None:
                    return early_result

            if wait_timeout <= 0:
                return self._connection_result(
                    'connecting', False, True, conn.get('connection_state', 'Connecting')
                )

            return self._wait_for_printer_connection(wait_timeout)
        finally:
            self._connect_lock.release()

    def download_file_from_blob(self, file_id: str) -> Optional[str]:
        """Pobiera plik z Azure Blob Storage"""
        try:
            container_client = self.blob_service.get_container_client(
                self.container_name
            )
            blob_client = container_client.get_blob_client(file_id)

            local_path = os.path.join(self.local_files_dir, file_id)

            logger.info(f'Pobieranie pliku {file_id} z Blob Storage...')
            with open(local_path, 'wb') as f:
                blob_data = blob_client.download_blob()
                blob_data.readinto(f)

            logger.info(f'Plik {file_id} pobrany do {local_path}')
            return local_path
        except Exception as e:
            logger.error(f'Błąd pobierania pliku z Blob Storage: {e}')
            return None

    def send_telemetry(self, event_type: str, data: Dict[str, Any]):
        """Wysyła telemetrię do IoT Hub (Device-to-Cloud message)"""
        try:
            message_data = {
                'event': event_type,
                'timestamp': _utc_iso(),
                'deviceId': 'raspberry-pi-mkt-01',
                **data
            }

            message = Message(json.dumps(message_data))
            message.content_encoding = "utf-8"
            message.content_type = "application/json"

            # Dodaj properties dla łatwiejszego routingu w IoT Hub
            message.custom_properties["eventType"] = event_type
            if self.current_job_id:
                message.custom_properties["jobId"] = self.current_job_id

            self.iot_client.send_message(message)
            logger.info(f'Wysłano telemetrię: {event_type}')

        except Exception as e:
            logger.error(f'Błąd wysyłania telemetrii: {e}')

    def _report_print_failed(self, job_id: str, file_id: str, reason: str) -> bool:
        self.send_telemetry('print_failed', {
            'jobId': job_id,
            'fileId': file_id,
            'reason': reason
        })
        return False

    def _ensure_printer_ready_for_job(self, job_id: str) -> bool:
        if self.octoprint.is_printer_ready():
            return True

        logger.warning(
            f'Drukarka nie jest gotowa przed zadaniem {job_id} — próba połączenia z OctoPrint...'
        )
        connect_result = self.ensure_printer_connected(
            wait_timeout=20.0,
            force_attempt=True
        )
        if not connect_result.get('isConnected'):
            return self.octoprint.is_printer_ready()

        if self.octoprint.is_printer_ready():
            return True

        for _ in range(5):
            time.sleep(1)
            if self.octoprint.is_printer_ready():
                return True

        return False

    def start_print_job(self, file_id: str, job_id: str) -> bool:
        """Rozpoczyna zadanie drukowania"""
        local_path: Optional[str] = None
        try:
            # Sprawdź stan drukarki; jeśli rozłączona, spróbuj najpierw połączyć w OctoPrint
            if not self._ensure_printer_ready_for_job(job_id):
                logger.error('Drukarka nie jest gotowa')
                return self._report_print_failed(job_id, file_id, 'printer_not_ready')

            # Pobierz plik z Blob Storage
            local_path = self.download_file_from_blob(file_id)
            if not local_path:
                return self._report_print_failed(job_id, file_id, 'download_failed')

            # Upload do OctoPrint
            if not self.octoprint.upload_and_select_file(local_path, file_id):
                return self._report_print_failed(job_id, file_id, 'upload_to_octoprint_failed')

            # Rozpocznij druk
            if not self.octoprint.start_print():
                return self._report_print_failed(job_id, file_id, 'start_print_failed')

            self.current_job_id = job_id
            self.current_file_id = file_id
            self.is_printing = True
            self.print_start_time = time.time()
            self.light.cancel_auto_off()

            # Wyślij telemetrię o rozpoczęciu druku
            self.send_telemetry('print_started', {
                'jobId': job_id,
                'fileId': file_id
            })

            logger.info(f'Zadanie {job_id} rozpoczęte pomyślnie')
            return True

        except Exception as e:
            logger.error(f'Błąd w start_print_job: {e}')
            return self._report_print_failed(job_id, file_id, str(e))
        finally:
            if local_path:
                try:
                    os.remove(local_path)
                except OSError as cleanup_err:
                    logger.warning(f'Nie udało się usunąć tymczasowego pliku {local_path}: {cleanup_err}')

    def handle_start_print_method(self, request) -> MethodResponse:
        """Obsługuje metodę startPrint z IoT Hub"""
        try:
            payload = json.loads(request.payload)
            file_id = payload.get('fileId')
            job_id = payload.get('jobId')

            logger.info(f'Otrzymano komendę startPrint: {payload}')

            if not file_id or not job_id:
                return MethodResponse.create_from_method_request(
                    request,
                    400,
                    json.dumps({'error': 'Missing fileId or jobId'})
                )

            # Rozpocznij drukowanie
            success = self.start_print_job(file_id, job_id)

            if success:
                return MethodResponse.create_from_method_request(
                    request,
                    200,
                    json.dumps({'status': 'printing_started', 'jobId': job_id})
                )
            else:
                return MethodResponse.create_from_method_request(
                    request,
                    500,
                    json.dumps({'error': 'Failed to start printing'})
                )

        except Exception as e:
            logger.error(f'Błąd obsługi startPrint: {e}')
            return MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )

    def handle_cancel_print_method(self, request) -> MethodResponse:
        """Obsługuje metodę cancelPrint z IoT Hub"""
        try:
            if not self.is_printing:
                return MethodResponse.create_from_method_request(
                    request,
                    400,
                    json.dumps({'error': 'No active print job'})
                )

            if self.octoprint.cancel_print():
                self.send_telemetry('print_cancelled', {
                    'jobId': self.current_job_id,
                    'fileId': self.current_file_id
                })

                self.is_printing = False
                job_id = self.current_job_id
                self.current_job_id = None
                self.current_file_id = None
                self.print_start_time = None
                self.light.schedule_auto_off(self.light_auto_off_seconds)

                return MethodResponse.create_from_method_request(
                    request,
                    200,
                    json.dumps({'status': 'print_cancelled', 'jobId': job_id})
                )
            else:
                return MethodResponse.create_from_method_request(
                    request,
                    500,
                    json.dumps({'error': 'Failed to cancel print'})
                )

        except Exception as e:
            logger.error(f'Błąd obsługi cancelPrint: {e}')
            return MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )

    def monitor_print_progress(self):
        """Monitoruje postęp drukowania"""
        if not self.is_printing:
            return

        job_info = self.octoprint.get_job_info() or {}
        progress = job_info.get('progress') or {}
        raw_state = job_info.get('state')
        state = raw_state if isinstance(raw_state, str) and raw_state else 'Unknown'

        raw_completion = progress.get('completion')
        completion = float(raw_completion) if isinstance(raw_completion, (int, float)) else 0.0
        raw_print_time = progress.get('printTime')
        print_time = raw_print_time if isinstance(raw_print_time, (int, float)) else 0
        raw_print_time_left = progress.get('printTimeLeft')
        print_time_left = raw_print_time_left if isinstance(raw_print_time_left, (int, float)) else 0

        logger.info(
            f'Stan druku: {state}, Postęp: {completion:.1f}%, '
            f'Czas: {print_time}s, Pozostało: {print_time_left}s'
        )

        # Wysyłaj raport postępu co 30 sekund
        current_time = time.time()
        if current_time - self.last_progress_report > 30:
            self.send_telemetry('print_progress', {
                'jobId': self.current_job_id,
                'fileId': self.current_file_id,
                'progress': completion,
                'printTime': print_time,
                'printTimeLeft': print_time_left,
                'state': state
            })
            self.last_progress_report = current_time

        state_lower = state.lower()
        # Sprawdź czy druk się zakończył
        if state_lower in ['operational', 'ready'] and self.is_printing:
            # Druk zakończony pomyślnie
            print_duration = time.time() - self.print_start_time if self.print_start_time else 0
            self.send_telemetry('print_completed', {
                'jobId': self.current_job_id,
                'fileId': self.current_file_id,
                'printDuration': print_duration,
                'success': True
            })

            logger.info(f'Druk zadania {self.current_job_id} zakończony pomyślnie')

            self.is_printing = False
            self.current_job_id = None
            self.current_file_id = None
            self.print_start_time = None

            # Automatycznie wyłącz lampkę po okresie bezczynności od zakończenia druku
            self.light.schedule_auto_off(self.light_auto_off_seconds)

        elif (
            state_lower in ['error', 'offline', 'closed']
            or state_lower.startswith('offline')
            or state_lower.startswith('error')
        ) and self.is_printing:
            # Druk zakończony błędem
            self.send_telemetry('print_failed', {
                'jobId': self.current_job_id,
                'fileId': self.current_file_id,
                'reason': f'printer_error: {state}',
                'success': False
            })

            logger.error(f'Druk zadania {self.current_job_id} zakończony błędem: {state}')

            self.is_printing = False
            self.current_job_id = None
            self.current_file_id = None
            self.print_start_time = None
            self.light.schedule_auto_off(self.light_auto_off_seconds)

    def start(self):
        """Uruchamia agenta"""
        try:
            # Połącz z IoT Hub
            self.iot_client.connect()
            logger.info('Połączono z IoT Hub')

            # Zarejestruj handler dla metod (MUSI BYĆ PO connect())
            self.iot_client.on_method_request_received = self.handle_method_request

            logger.info('Agent gotowy do odbierania komend')
            logger.info('Zarejestrowane metody: startPrint, cancelPrint, getStatus, setLight, connectPrinter')

            # Wysłij wiadomość o starcie
            self.send_telemetry('agent_started', {
                'version': '1.0.0'
            })

            # Główna pętla monitorowania
            while True:
                try:
                    if not self.is_printing:
                        self.ensure_printer_connected(wait_timeout=0.0, force_attempt=False)
                    self.monitor_print_progress()
                    if not self.is_printing and self.light.is_on and not self.light.has_auto_off_scheduled:
                        self.light.schedule_auto_off(self.light_auto_off_seconds)
                    self.light.check_auto_off()
                except Exception as loop_err:
                    logger.error(f'Błąd w iteracji pętli monitorowania: {loop_err}', exc_info=True)
                time.sleep(10)  # Sprawdzaj co 10 sekund

        except KeyboardInterrupt:
            logger.info('Zatrzymywanie agenta...')
            self.send_telemetry('agent_stopped', {})
        except Exception as e:
            logger.error(f'Błąd w głównej pętli: {e}')
            self.send_telemetry('agent_error', {'error': str(e)})
        finally:
            self.light.cleanup()
            self.iot_client.disconnect()
            logger.info('Agent zatrzymany')

    def handle_method_request(self, request):
        """Główny router dla Direct Methods"""
        try:
            logger.info(f'📞 Otrzymano metodę: {request.name}')

            if request.name == "startPrint":
                response = self.handle_start_print_method(request)
            elif request.name == "cancelPrint":
                response = self.handle_cancel_print_method(request)
            elif request.name == "getStatus":
                response = self.handle_get_status_method(request)
            elif request.name == "setLight":
                response = self.handle_set_light_method(request)
            elif request.name == "connectPrinter":
                response = self.handle_connect_printer_method(request)
            else:
                response = MethodResponse.create_from_method_request(
                    request,
                    404,
                    json.dumps({'error': f'Method {request.name} not found'})
                )

            self.iot_client.send_method_response(response)
            logger.info(f'✅ Odpowiedź wysłana dla {request.name}: status {response.status}')
            return response

        except Exception as e:
            logger.error(f'❌ Błąd obsługi metody {request.name}: {e}')
            error_response = MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )
            try:
                self.iot_client.send_method_response(error_response)
            except Exception as send_err:
                logger.error(f'❌ Nie udało się wysłać odpowiedzi błędu dla {request.name}: {send_err}')
            return error_response

    def _parse_method_payload(self, raw_payload) -> Dict[str, Any]:
        if isinstance(raw_payload, str) and raw_payload.strip():
            try:
                parsed = json.loads(raw_payload)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
        if isinstance(raw_payload, dict):
            return raw_payload
        return {}

    def _on_viewer_activity(self) -> None:
        if not self.is_printing:
            self.light.refresh_auto_off(self.light_auto_off_seconds)

    def handle_connect_printer_method(self, request) -> MethodResponse:
        """Obsługuje metodę connectPrinter (ręczne wymuszenie połączenia OctoPrint z drukarką)"""
        try:
            self._on_viewer_activity()
            logger.info('🔌 Ręczne łączenie OctoPrint z drukarką (connectPrinter)...')
            result = self.ensure_printer_connected(wait_timeout=18.0, force_attempt=True)
            printer_state = self.octoprint.get_printer_state()
            raw_printer_state = printer_state.get('state', {}).get('text', 'Offline')

            response_payload = {
                'status': result.get('status', 'failed'),
                'isConnected': bool(result.get('isConnected', False)),
                'isConnecting': bool(result.get('isConnecting', False)),
                'connectionState': result.get('connectionState', raw_printer_state),
                'printerState': raw_printer_state,
                'timestamp': _utc_iso(),
            }

            return MethodResponse.create_from_method_request(
                request,
                200,
                json.dumps(response_payload)
            )
        except Exception as e:
            logger.error(f'❌ Błąd obsługi connectPrinter: {e}')
            return MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )

    def handle_set_light_method(self, request) -> MethodResponse:
        """Obsługuje metodę setLight (włączanie / wyłączanie / przełączanie lampki GPIO)"""
        try:
            payload = self._parse_method_payload(request.payload)

            enabled = payload.get('enabled')
            action = str(payload.get('action', '')).lower().strip()

            if isinstance(enabled, bool):
                new_state = self.light.set_state(enabled)
            elif action == 'on':
                new_state = self.light.set_state(True)
            elif action == 'off':
                new_state = self.light.set_state(False)
            else:
                new_state = self.light.toggle()

            if new_state and not self.is_printing:
                self.light.schedule_auto_off(self.light_auto_off_seconds)

            return MethodResponse.create_from_method_request(
                request,
                200,
                json.dumps({
                    'status': 'ok',
                    'lightOn': new_state,
                    'gpioAvailable': self.light.gpio_available,
                })
            )
        except Exception as e:
            logger.error(f'❌ Błąd obsługi setLight: {e}')
            return MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )

    def handle_get_status_method(self, request) -> MethodResponse:
        """Zwraca aktualny status drukarki"""
        try:
            logger.info('🔍 Pobieranie statusu drukarki...')
            payload = self._parse_method_payload(getattr(request, 'payload', None))
            source = str(payload.get('source', 'viewer')).lower().strip() or 'viewer'
            if source != 'monitor':
                self._on_viewer_activity()

            conn_status = self.octoprint.get_connection_status()
            printer_state = self.octoprint.get_printer_state()
            job_info = self.octoprint.get_job_info()

            progress_data = job_info.get('progress', {})
            completion = progress_data.get('completion') if progress_data else None

            # Pobranie temperatur
            temperatures = printer_state.get('temperature', {})
            nozzle_temp = temperatures.get('tool0', {}).get('actual', 0.0)
            bed_temp = temperatures.get('bed', {}).get('actual', 0.0)

            raw_printer_state = printer_state.get('state', {}).get('text', 'Unknown')
            is_connected = bool(conn_status.get('is_connected')) or raw_printer_state.lower() in [
                'operational',
                'ready',
                'printing',
                'paused',
                'pausing',
                'cancelling',
                'resuming',
                'finishing',
            ]
            is_connecting = bool(conn_status.get('is_connecting')) or raw_printer_state.lower() == 'connecting'

            status = {
                'isPrinting': self.is_printing,
                'isConnected': is_connected,
                'isConnecting': is_connecting,
                'connectionState': conn_status.get('connection_state', raw_printer_state),
                'currentJobId': self.current_job_id,
                'currentFileId': self.current_file_id,
                'printerState': raw_printer_state,
                'progress': completion if completion is not None else 0.0,  # <-- Zawsze liczba!
                'lightOn': self.light.is_on,
                'temperature': {
                    'nozzle': nozzle_temp,
                    'bed': bed_temp
                    },
                'timestamp': _utc_iso()
            }

            logger.info(f'✅ Status: {status}')

            return MethodResponse.create_from_method_request(
                request,
                200,
                json.dumps(status)  # <-- To musi być string!
            )
        except Exception as e:
            logger.error(f'❌ Błąd pobierania statusu: {e}')
            return MethodResponse.create_from_method_request(
                request,
                500,
                json.dumps({'error': str(e)})
            )
