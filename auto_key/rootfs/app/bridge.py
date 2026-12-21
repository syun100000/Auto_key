"""HTTP adapter for the existing Auto_key sketch. No write is ever retried."""

import http.client
import json
import logging
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)
TIMES = ("30秒", "1分", "2分", "3分")
REPORTED_TIMES = TIMES + ("無効（機器設定値）",)
MAX_RESPONSE = 65536


@dataclass(frozen=True)
class Snapshot:
    locked: bool
    auto_time: Optional[int]


class SettingsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title = ""
        self.in_time_select = False
        self.selected = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "select":
            self.in_time_select = attrs.get("name") == "autoLockTime"
        elif tag == "option" and self.in_time_select and "selected" in attrs:
            self.selected.append(attrs.get("value"))

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "select":
            self.in_time_select = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data

    def time_value(self):
        if self.title.strip() != "電気錠操作システム" or len(self.selected) != 1:
            return None
        if self.selected[0] not in ("0", "1", "2", "3", "4"):
            return None
        return int(self.selected[0])


def parse_status(body):
    # The sketch appends a second HTTP response and HTML after its JSON.
    payload, _ = json.JSONDecoder().raw_decode(body.lstrip())
    if not isinstance(payload, dict) or type(payload.get("locked")) is not bool:
        raise ValueError("invalid lock status")
    parser = SettingsParser()
    parser.feed(body)
    return Snapshot(payload["locked"], parser.time_value())


def parse_time_page(body):
    parser = SettingsParser()
    parser.feed(body)
    return parser.time_value()


class Arduino:
    def __init__(self, url, timeout=7):
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or not parsed.hostname or parsed.username
                or parsed.password or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            raise ValueError("device_url must be an HTTP origin")
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.timeout = timeout

    def _get(self, path):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            response = conn.getresponse()
            if response.status != 200:
                raise OSError("device returned HTTP %s" % response.status)
            data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise ValueError("device response too large")
            return data.decode("utf-8", errors="strict")
        finally:
            conn.close()

    def read(self):
        snapshot = parse_status(self._get("/?status"))
        if snapshot.auto_time is None:
            try:
                return Snapshot(snapshot.locked, parse_time_page(self._get("/")))
            except (OSError, ValueError, http.client.HTTPException):
                LOG.warning("Could not read auto-lock setting")
        return snapshot

    def set_lock(self, locked):
        self._get("/?action=" + ("1" if locked else "0"))

    def set_time(self, index):
        if type(index) is not int or not 0 <= index < len(TIMES):
            raise ValueError("unsupported auto-lock time")
        self._get("/?autoLockTime=" + str(index))


class Bridge:
    def __init__(self, device, publish_snapshot, publish_offline, sleep):
        self.device = device
        self.publish_snapshot = publish_snapshot
        self.publish_offline = publish_offline
        self.sleep = sleep
        self.ready = False

    def refresh(self):
        try:
            state = self.device.read()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.ready = False
            self.publish_offline()
            LOG.warning("Device read failed: %s", type(exc).__name__)
            return None
        self.publish_snapshot(state)
        self.ready = True
        return state

    def handle(self, kind, value, allowed=lambda: True):
        # Always confirm fresh state before sending a single write.
        if not self.ready:
            LOG.warning("Ignoring command while device is unavailable")
            return False
        if kind == "lock" and type(value) is bool:
            target = value
        elif kind == "time" and type(value) is int and 0 <= value < len(TIMES):
            target = value
        else:
            LOG.warning("Ignoring invalid command")
            return False
        state = self.refresh()
        if state is None:
            return False
        current = state.locked if kind == "lock" else state.auto_time
        if current == target:
            return True
        if kind == "time" and current is None:
            LOG.warning("Cannot change time without a readable setting")
            return False
        if not allowed() or state.auto_time is None:
            LOG.warning("Command cancelled because the connection or device identity is uncertain")
            return False
        try:
            if kind == "lock":
                self.device.set_lock(target)
            else:
                self.device.set_time(target)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # The request may have reached the device. Never resend it.
            LOG.warning("Command response failed (%s); checking state", type(exc).__name__)
        for _ in range(3):
            self.sleep(1)
            state = self.refresh()
            if state is not None and (state.locked if kind == "lock" else state.auto_time) == target:
                return True
        LOG.error("Command was not confirmed by the device")
        return False
