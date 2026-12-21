import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rootfs" / "app"))
from bridge import Arduino, Bridge, Snapshot, parse_status, parse_time_page


def page(index=0):
    options = "".join(
        "<option value=%d%s>%s</option>" % (i, " selected" if i == index else "", name)
        for i, name in enumerate(("30秒", "1分", "2分", "3分", "無効"))
    )
    return ("<html><head><title>電気錠操作システム</title></head><body>"
            "<select name=autoLockTime onchange='this.form.submit()'>" + options + "</select></body></html>")


class ParsingTests(unittest.TestCase):
    def test_real_response_shape(self):
        body = '{"locked":true}\r\n HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n' + page(2)
        self.assertEqual(parse_status(body), Snapshot(True, 2))

    def test_false_and_disabled(self):
        self.assertEqual(parse_status('{"locked":false}' + page(4)), Snapshot(False, 4))

    def test_json_without_page(self):
        self.assertEqual(parse_status('{"locked":true}'), Snapshot(True, None))

    def test_invalid_status(self):
        for body in ('{"locked":1}', '{"locked":"false"}', '{}', 'not json'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_status(body)

    def test_only_correct_selected_option(self):
        self.assertEqual(parse_time_page(page(3)), 3)
        self.assertIsNone(parse_time_page(page(3).replace("電気錠操作システム", "other")))
        self.assertIsNone(parse_time_page(page(3).replace(" selected", "")))
        self.assertIsNone(parse_time_page(page(3).replace("value=3 selected", "value=99 selected")))

    def test_http_paths_and_fallback(self):
        device = Arduino("http://192.168.1.19")
        device._get = Mock(side_effect=['{"locked":true}', page(1), "", ""])
        self.assertEqual(device.read(), Snapshot(True, 1))
        device.set_lock(False)
        device.set_time(3)
        self.assertEqual(device._get.call_args_list, [
            call("/?status"), call("/"), call("/?action=0"), call("/?autoLockTime=3")])

    def test_invalid_url_and_time(self):
        for url in ("https://example.org", "http://user:pass@example.org", "http://example.org/?action=0"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                Arduino(url)
        device = Arduino("http://example.org")
        device._get = Mock()
        for value in (-1, 4, 100, True, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                device.set_time(value)
        device._get.assert_not_called()


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.device = Mock()
        self.device.read.return_value = Snapshot(True, 0)
        self.publish = Mock()
        self.offline = Mock()
        self.bridge = Bridge(self.device, self.publish, self.offline, Mock())

    def test_startup_only_reads(self):
        self.assertEqual(self.bridge.refresh(), Snapshot(True, 0))
        self.device.set_lock.assert_not_called()
        self.device.set_time.assert_not_called()

    def test_one_unlock_then_confirmation(self):
        self.bridge.refresh()
        self.device.read.side_effect = [Snapshot(True, 0), Snapshot(False, 0)]
        self.assertTrue(self.bridge.handle("lock", False))
        self.device.set_lock.assert_called_once_with(False)

    def test_no_duplicate_if_already_in_state(self):
        self.bridge.refresh()
        self.assertTrue(self.bridge.handle("lock", True))
        self.device.set_lock.assert_not_called()

    def test_no_retry_when_response_lost(self):
        self.bridge.refresh()
        self.device.set_lock.side_effect = TimeoutError()
        self.assertFalse(self.bridge.handle("lock", False))
        self.device.set_lock.assert_called_once_with(False)

    def test_write_is_not_sent_after_connection_loss(self):
        self.bridge.refresh()
        self.assertFalse(self.bridge.handle("lock", False, lambda: False))
        self.device.set_lock.assert_not_called()

    def test_unavailable_and_unidentified_device(self):
        self.device.read.side_effect = OSError()
        self.assertIsNone(self.bridge.refresh())
        self.assertFalse(self.bridge.handle("lock", False))
        self.offline.assert_called()
        self.device.read.side_effect = None
        self.device.read.return_value = Snapshot(True, None)
        self.bridge.refresh()
        self.assertFalse(self.bridge.handle("lock", False))
        self.device.set_lock.assert_not_called()

    def test_time_write_and_physical_setting_readback(self):
        self.bridge.refresh()
        self.device.read.side_effect = [Snapshot(True, 0), Snapshot(True, 2)]
        self.assertTrue(self.bridge.handle("time", 2))
        self.device.set_time.assert_called_once_with(2)
        self.assertFalse(self.bridge.handle("time", 4))


if __name__ == "__main__":
    unittest.main()
