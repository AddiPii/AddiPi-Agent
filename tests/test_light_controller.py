import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent import light_controller  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
