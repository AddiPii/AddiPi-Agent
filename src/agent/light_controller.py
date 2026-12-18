import threading
import time
from typing import Optional
from utils.logger import get_logger

logger = get_logger(__name__)

try:
    import RPi.GPIO as GPIO  # type: ignore
    _GPIO_IMPORT_OK = True
except Exception:
    GPIO = None  # type: ignore
    _GPIO_IMPORT_OK = False


class LightController:
    """Sterownik oświetlenia LED (GPIO BCM) z obsługą auto-wyłączania po zakończeniu druku."""

    DEFAULT_AUTO_OFF_SECONDS = 300.0  # 5 minut

    def __init__(self, pin: int = 18, active_low: bool = True):
        self.pin = pin
        self.active_low = active_low
        self._lock = threading.Lock()
        self._state = False
        self._auto_off_at: Optional[float] = None
        self.gpio_available = False

        if _GPIO_IMPORT_OK and GPIO is not None:
            try:
                GPIO.setwarnings(False)
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(self.pin, GPIO.OUT, initial=self._level_for(False))
                self.gpio_available = True
                self._read_gpio_state_locked()
                logger.info(
                    f'💡 LightController zainicjalizowany na GPIO {self.pin} (BCM, '
                    f'{"active-low" if self.active_low else "active-high"})'
                )
            except Exception as e:
                logger.warning(f'⚠️ Nie udało się zainicjalizować GPIO {self.pin}: {e} (tryb symulacji)')
        else:
            logger.warning('⚠️ Moduł RPi.GPIO niedostępny — LightController działa w trybie symulacji')

    def _level_for(self, enabled: bool) -> int:
        is_high = (not enabled) if self.active_low else enabled
        return GPIO.HIGH if is_high else GPIO.LOW

    def _read_gpio_state_locked(self) -> bool:
        if self.gpio_available and GPIO is not None:
            try:
                raw = GPIO.input(self.pin)
                self._state = (raw == GPIO.LOW) if self.active_low else bool(raw)
            except Exception as e:
                logger.error(f'Błąd odczytu stanu GPIO {self.pin}: {e}')
        return self._state

    @property
    def is_on(self) -> bool:
        with self._lock:
            return self._read_gpio_state_locked()

    @property
    def has_auto_off_scheduled(self) -> bool:
        with self._lock:
            return self._auto_off_at is not None

    def _apply_locked(self, enabled: bool) -> bool:
        if self.gpio_available and GPIO is not None:
            GPIO.output(self.pin, self._level_for(enabled))
            return self._read_gpio_state_locked()
        self._state = bool(enabled)
        return self._state

    def set_state(self, enabled: bool, clear_auto_off: bool = True) -> bool:
        """Ustawia stan lampki (True = ON, False = OFF)."""
        with self._lock:
            if clear_auto_off:
                self._auto_off_at = None
            new_state = self._apply_locked(enabled)
            logger.info(f'💡 Lampka GPIO {self.pin}: {"ON" if new_state else "OFF"}')
            return new_state

    def toggle(self) -> bool:
        """Przełącza stan lampki na przeciwny."""
        with self._lock:
            self._auto_off_at = None
            current = self._read_gpio_state_locked()
            new_state = self._apply_locked(not current)
            logger.info(f'💡 Lampka GPIO {self.pin} przełączona: {"ON" if new_state else "OFF"}')
            return new_state

    def _arm_auto_off_locked(self, delay_seconds: float, log_if_already_scheduled: bool) -> bool:
        current = self._read_gpio_state_locked()
        if not current:
            self._auto_off_at = None
            return False
        was_scheduled = self._auto_off_at is not None
        self._auto_off_at = time.time() + delay_seconds
        if log_if_already_scheduled or not was_scheduled:
            logger.info(f'⏲️ Zaplanowano automatyczne wyłączenie lampki za {int(delay_seconds)}s')
        return True

    def schedule_auto_off(self, delay_seconds: float = DEFAULT_AUTO_OFF_SECONDS) -> bool:
        """Planuje automatyczne zgaszenie lampki po określonym czasie (jeśli jest włączona)."""
        with self._lock:
            return self._arm_auto_off_locked(delay_seconds, log_if_already_scheduled=True)

    def refresh_auto_off(self, delay_seconds: float = DEFAULT_AUTO_OFF_SECONDS) -> bool:
        """Przedłuża czas auto-wyłączenia lampki bez logowania przy każdym odświeżeniu."""
        with self._lock:
            return self._arm_auto_off_locked(delay_seconds, log_if_already_scheduled=False)

    def cancel_auto_off(self) -> None:
        """Anuluje zaplanowane automatyczne wyłączenie lampki."""
        with self._lock:
            if self._auto_off_at is not None:
                self._auto_off_at = None
                logger.info('⏲️ Anulowano zaplanowane auto-wyłączenie lampki')

    def check_auto_off(self) -> bool:
        """Sprawdza czy minął czas auto-wyłączenia i gasi lampkę."""
        with self._lock:
            if self._auto_off_at is None:
                return False
            if time.time() < self._auto_off_at:
                return False
            self._auto_off_at = None
            try:
                self._apply_locked(False)
                logger.info('💡 Lampka wyłączona automatycznie po okresie bezczynności')
                return True
            except Exception as e:
                logger.error(f'Błąd podczas auto-wyłączania lampki: {e}')
                return False

    def cleanup(self) -> None:
        """Zwalnia zasoby GPIO przy zamykaniu agenta."""
        with self._lock:
            self._auto_off_at = None
            if self.gpio_available and GPIO is not None:
                try:
                    GPIO.output(self.pin, self._level_for(False))
                    GPIO.cleanup(self.pin)
                except Exception as e:
                    logger.warning(f'Błąd podczas GPIO.cleanup({self.pin}): {e}')
