import os
import requests
from typing import Dict, Any, Optional
from utils.logger import get_logger


logger = get_logger(__name__)

CONNECTED_STATES = {
    'operational',
    'ready',
    'printing',
    'pausing',
    'paused',
    'cancelling',
    'resuming',
    'finishing',
    'starting',
    'printing from sd',
    'sending file to sd',
    'transferring file to sd',
}

CONNECTING_STATES = {
    'opening serial port',
    'detecting serial port',
    'detecting serial connection',
    'detecting baudrate',
    'connecting',
}


class OctoPrintClient:
    """Klient do komunikacji z OctoPrint"""
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.headers = {
            'X-Api-Key': api_key,
            'Content-Type': 'application/json'
        }

    def get_connection_info(self) -> Dict[str, Any]:
        """Pobiera szczegóły połączenia szeregowego z OctoPrint (/api/connection)"""
        try:
            response = requests.get(
                f'{self.base_url}/api/connection',
                headers=self.headers,
                timeout=5
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f'Błąd pobierania informacji o połączeniu OctoPrint: {e}')
            return {}

    def get_connection_status(self) -> Dict[str, Any]:
        """Zwraca ustrukturyzowany stan połączenia OctoPrint z drukarką"""
        info = self.get_connection_info()
        if not info:
            return {
                'octoprint_reachable': False,
                'connection_state': 'Unreachable',
                'state_lower': 'unreachable',
                'is_connected': False,
                'is_connecting': False,
                'available_ports': None,
                'preferred_port': None,
                'preferred_baudrate': None,
            }

        current = info.get('current') or {}
        options = info.get('options') or {}
        connection_state = str(current.get('state') or 'Unknown')
        state_lower = connection_state.strip().lower()

        is_connected = state_lower in CONNECTED_STATES
        is_connecting = (
            state_lower in CONNECTING_STATES
            or 'detecting' in state_lower
            or 'connecting' in state_lower
            or 'opening serial' in state_lower
        )

        return {
            'octoprint_reachable': True,
            'connection_state': connection_state,
            'state_lower': state_lower,
            'is_connected': is_connected,
            'is_connecting': is_connecting,
            'available_ports': options.get('ports'),
            'preferred_port': options.get('portPreference'),
            'preferred_baudrate': options.get('baudratePreference'),
        }

    def connect_printer(
        self,
        port: Optional[str] = None,
        baudrate: Optional[int] = None,
        conn_status: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Wysyła komendę połączenia OctoPrinta z drukarką (/api/connection)"""
        try:
            payload: Dict[str, Any] = {'command': 'connect'}

            resolved_port = port or os.getenv('OCTOPRINT_SERIAL_PORT')
            resolved_baud = baudrate
            if resolved_baud is None and os.getenv('OCTOPRINT_BAUDRATE'):
                try:
                    resolved_baud = int(os.getenv('OCTOPRINT_BAUDRATE', ''))
                except ValueError:
                    logger.warning('Nieprawidłowa wartość OCTOPRINT_BAUDRATE — pomijam')

            if resolved_port:
                payload['port'] = resolved_port
            else:
                status = conn_status or self.get_connection_status()
                preferred_port = status.get('preferred_port')
                available_ports = status.get('available_ports')
                # Jeśli zapisany w OctoPrint port (np. /dev/ttyACM0) zmienił nazwę po resecie USB
                # (np. na /dev/ttyACM1), wymuś AUTO aby OctoPrint wykrył aktywny port
                if (
                    preferred_port
                    and preferred_port != 'AUTO'
                    and isinstance(available_ports, list)
                    and len(available_ports) > 0
                    and preferred_port not in available_ports
                ):
                    logger.info(
                        f'Zapisany port {preferred_port} nie znajduje się na liście {available_ports} — używam AUTO'
                    )
                    payload['port'] = 'AUTO'

            if resolved_baud:
                payload['baudrate'] = resolved_baud

            response = requests.post(
                f'{self.base_url}/api/connection',
                headers=self.headers,
                json=payload,
                timeout=10
            )
            response.raise_for_status()
            logger.info(f'Wysłano żądanie połączenia do OctoPrint: {payload}')
            return True
        except Exception as e:
            logger.error(f'Błąd wysyłania komendy connect do OctoPrint: {e}')
            return False

    def get_printer_state(self) -> Dict[str, Any]:
        """Pobiera aktualny stan drukarki"""
        try:
            response = requests.get(
                f'{self.base_url}/api/printer',
                headers=self.headers,
                timeout=5
            )
            if response.status_code == 409:
                # HTTP 409 oznacza, że OctoPrint działa, ale nie ma aktywnego połączenia z drukarką
                conn = self.get_connection_status()
                if conn.get('is_connecting'):
                    return {'state': {'text': 'Connecting'}}
                if 'error' in conn.get('state_lower', ''):
                    return {'state': {'text': 'Error'}}
                return {'state': {'text': 'Offline'}}

            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f'Błąd pobierania stanu drukarki: {e}')
            return {'state': {'text': 'Error'}}

    def is_printer_ready(self) -> bool:
        """Sprawdza czy drukarka jest gotowa do druku"""
        state = self.get_printer_state()
        state_text = state.get('state', {}).get('text', '').lower()
        return state_text in ['operational', 'ready']

    def upload_and_select_file(self, file_path: str, filename: str) -> bool:
        """Uploaduje plik do OctoPrint i go wybiera"""
        try:
            with open(file_path, 'rb') as f:
                files = {'file': (filename, f, 'application/octet-stream')}
                data = {'select': 'true', 'print': 'false'}

                response = requests.post(
                    f'{self.base_url}/api/files/local',
                    headers={'X-Api-Key': self.api_key},
                    files=files,
                    data=data,
                    timeout=30
                )
                response.raise_for_status()
                logger.info(f'Plik {filename} uploadowany do OctoPrint')
                return True
        except Exception as e:
            logger.error(f'Błąd uploadowania pliku do OctoPrint: {e}')
            return False

    def start_print(self) -> bool:
        """Rozpoczyna drukowanie wybranego pliku"""
        try:
            response = requests.post(
                f'{self.base_url}/api/job',
                headers=self.headers,
                json={'command': 'start'},
                timeout=5
            )
            response.raise_for_status()
            logger.info('Drukowanie rozpoczęte w OctoPrint')
            return True
        except Exception as e:
            logger.error(f'Błąd rozpoczynania druku: {e}')
            return False

    def get_job_info(self) -> Dict[str, Any]:
        """Pobiera informacje o aktualnym zadaniu"""
        try:
            response = requests.get(
                f'{self.base_url}/api/job',
                headers=self.headers,
                timeout=5
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f'Błąd pobierania info o zadaniu: {e}')
            return {}

    def cancel_print(self) -> bool:
        """Anuluje bieżący wydruk"""
        try:
            response = requests.post(
                f'{self.base_url}/api/job',
                headers=self.headers,
                json={'command': 'cancel'},
                timeout=5
            )
            response.raise_for_status()
            logger.info('Drukowanie anulowane w OctoPrint')
            return True
        except Exception as e:
            logger.error(f'Błąd anulowania druku: {e}')
            return False
