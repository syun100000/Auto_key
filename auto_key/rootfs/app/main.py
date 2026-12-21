"""Home Assistant app entry point. MQTT commands are never retained or replayed."""

import json
import logging
import os
import queue
import signal
import threading
import time
import urllib.request

import paho.mqtt.client as mqtt

from bridge import Arduino, Bridge, REPORTED_TIMES, TIMES

LOG = logging.getLogger("auto_key")
BASE = "auto_key/entrance"
AVAIL = BASE + "/availability"
TIME_AVAIL = BASE + "/time_available"
LOCK_STATE = BASE + "/lock_state"
TIME_STATE = BASE + "/time_state"
LOCK_COMMAND = BASE + "/lock/set"
TIME_COMMAND = BASE + "/time/set"
DEVICE = {"identifiers": ["auto_key_entrance"], "name": "Auto Key"}


def mqtt_service():
    token = os.environ["SUPERVISOR_TOKEN"]
    request = urllib.request.Request(
        "http://supervisor/services/mqtt", headers={"Authorization": "Bearer " + token}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        result = json.load(response)
    if result.get("result") != "ok" or not result.get("data", {}).get("host"):
        raise RuntimeError("Supervisor did not provide an MQTT service")
    return result["data"]


def discovery():
    common = {"device": DEVICE, "availability_topic": AVAIL}
    time_common = {
        "device": DEVICE,
        "availability": [{"topic": AVAIL}, {"topic": TIME_AVAIL}],
        "availability_mode": "all",
    }
    return {
        "homeassistant/lock/auto_key/entrance/config": dict(
            common, name="電気錠", unique_id="auto_key_entrance_lock",
            state_topic=LOCK_STATE, command_topic=LOCK_COMMAND, optimistic=False,
        ),
        "homeassistant/select/auto_key/auto_lock_time/config": dict(
            time_common, name="自動施錠時間", unique_id="auto_key_auto_lock_select",
            state_topic=TIME_STATE, command_topic=TIME_COMMAND,
            options=list(TIMES), optimistic=False,
        ),
        "homeassistant/sensor/auto_key/auto_lock_setting/config": dict(
            time_common, name="自動施錠設定値", unique_id="auto_key_auto_lock_setting",
            state_topic=BASE + "/setting_state",
        ),
    }


class App:
    def __init__(self, device, service):
        self.service = service
        self.connected = threading.Event()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.commands = queue.Queue(maxsize=16)
        self.generation = 0
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id="auto-key-ha-bridge",
            clean_session=True, protocol=mqtt.MQTTv311,
        )
        if service.get("username"):
            self.client.username_pw_set(service["username"], service.get("password"))
        if service.get("ssl"):
            self.client.tls_set()
        self.client.will_set(AVAIL, "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.bridge = Bridge(device, self.publish_state, self.offline, time.sleep)

    def publish(self, topic, value):
        self.client.publish(topic, value, qos=1, retain=True)

    def publish_discovery(self):
        for topic, config in discovery().items():
            self.publish(topic, json.dumps(config, ensure_ascii=False))

    def offline(self):
        self.bridge.ready = False
        if self.connected.is_set():
            self.publish(AVAIL, "offline")
            self.publish(TIME_AVAIL, "offline")

    def publish_state(self, state):
        if not self.connected.is_set():
            return
        self.publish(LOCK_STATE, "LOCKED" if state.locked else "UNLOCKED")
        if state.auto_time is None:
            self.publish(TIME_AVAIL, "offline")
        else:
            self.publish(TIME_STATE, TIMES[state.auto_time] if state.auto_time < len(TIMES) else "None")
            self.publish(BASE + "/setting_state", REPORTED_TIMES[state.auto_time])
            self.publish(TIME_AVAIL, "online")
        self.publish(AVAIL, "online")

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            LOG.error("MQTT connection rejected")
            return
        self.generation += 1
        self.bridge.ready = False
        self.connected.set()
        self.offline()
        self.publish_discovery()
        client.subscribe([(LOCK_COMMAND, 0), (TIME_COMMAND, 0), ("homeassistant/status", 0)])
        self.wake.set()
        LOG.info("MQTT connected")

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.generation += 1
        self.connected.clear()
        self.bridge.ready = False
        self.wake.set()
        LOG.warning("MQTT disconnected")

    def on_message(self, client, userdata, message):
        if message.topic == "homeassistant/status":
            if message.payload == b"online":
                self.publish_discovery()
                self.wake.set()
            return
        if message.retain or not self.connected.is_set() or not self.bridge.ready:
            LOG.warning("Ignored retained or unavailable command")
            return
        try:
            value = message.payload.decode("utf-8")
            if message.topic == LOCK_COMMAND and value in ("LOCK", "UNLOCK"):
                command = ("lock", value == "LOCK")
            elif message.topic == TIME_COMMAND and value in TIMES:
                command = ("time", TIMES.index(value))
            else:
                LOG.warning("Ignored invalid command")
                return
            self.commands.put_nowait((self.generation, command))
        except (UnicodeError, queue.Full):
            LOG.warning("Ignored invalid or excess command")

    def run(self, interval):
        self.client.connect_async(self.service["host"], int(self.service.get("port", 1883)), 60)
        self.client.loop_start()
        next_poll = 0.0
        try:
            while not self.stop.is_set():
                if self.wake.is_set():
                    self.wake.clear()
                    next_poll = 0.0
                if self.connected.is_set() and time.monotonic() >= next_poll:
                    self.bridge.refresh()
                    next_poll = time.monotonic() + interval
                try:
                    generation, (kind, value) = self.commands.get(timeout=1)
                except queue.Empty:
                    continue
                def allowed():
                    return self.connected.is_set() and self.generation == generation
                if allowed():
                    self.bridge.handle(kind, value, allowed)
        finally:
            if self.connected.is_set():
                try:
                    self.client.publish(AVAIL, "offline", qos=1, retain=True).wait_for_publish(timeout=3)
                except (RuntimeError, ValueError):
                    pass
            self.client.disconnect()
            self.client.loop_stop()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open("/data/options.json", encoding="utf-8") as stream:
        options = json.load(stream)
    interval = int(options.get("poll_seconds", 10))
    if not 5 <= interval <= 300:
        raise ValueError("poll_seconds must be between 5 and 300")
    app = App(Arduino(options["device_url"]), mqtt_service())
    signal.signal(signal.SIGTERM, lambda *_: app.stop.set())
    signal.signal(signal.SIGINT, lambda *_: app.stop.set())
    app.run(interval)


if __name__ == "__main__":
    main()
