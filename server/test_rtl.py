"""Device listing and index/serial settings. Run from server/:  python3 -m unittest test_rtl"""
import unittest

import rtl


class FakeLib:
    """Stands in for librtlsdr: two dongles, the second with a text serial."""
    SERIALS = [b"00000001", b"KRB3LPDA"]

    def rtlsdr_get_device_count(self):
        return len(self.SERIALS)

    def rtlsdr_get_device_name(self, i):
        return b"Generic RTL2832U OEM"

    def rtlsdr_get_device_usb_strings(self, i, manufacturer, product, serial):
        manufacturer.value, product.value, serial.value = b"Realtek", b"RTL2838UHIDIR", self.SERIALS[i]
        return 0


class RtlTests(unittest.TestCase):
    def test_list_devices(self):
        self.assertEqual(rtl.list_devices(FakeLib()), [
            {"index": 0, "name": "Generic RTL2832U OEM", "serial": "00000001"},
            {"index": 1, "name": "Generic RTL2832U OEM", "serial": "KRB3LPDA"}])

    def test_clean_device(self):
        self.assertEqual([rtl.clean_device(v) for v in (0, "2", " 3 ", None, "KRB3LPDA", "sdr-1.a_b")],
                         [0, 2, 3, 0, "KRB3LPDA", "sdr-1.a_b"])
        for bad in ("", "a b", "x" * 33, "-1;rm"):
            with self.assertRaises(ValueError, msg=bad):
                rtl.clean_device(bad)

    def test_dsd_device(self):
        devs = rtl.list_devices(FakeLib())
        self.assertEqual(rtl.dsd_device(1, devs), "1")
        self.assertEqual(rtl.dsd_device("KRB3LPDA", devs), "1")
        with self.assertRaises(LookupError):
            rtl.dsd_device("KRB3OTHR", devs)


if __name__ == "__main__":
    unittest.main()
