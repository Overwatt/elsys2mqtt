#!/usr/bin/env python3
"""elsys2mqtt — poll an Elsys Amplimax modem's JSON API and publish to MQTT
with Home Assistant MQTT discovery.

Polls four endpoints on the modem:
    /data/get-status
    /data/get-info
    /data/get-connection-settings
    /data/get-sim1-carrier-settings

Publishes one consolidated JSON state message plus retained HA discovery
configs so every sensor shows up automatically under a single device.
"""
import json
import logging
import os
import re
import signal
import sys
import time

import requests
import paho.mqtt.client as mqtt

# --------------------------------------------------------------------------- #
# Config (all via environment variables)
# --------------------------------------------------------------------------- #
def _env(key, default=None):
    v = os.environ.get(key)
    return v if v not in (None, "") else default


CFG = {
    "mqtt_host": _env("MQTT_HOST", "localhost"),
    "mqtt_port": int(_env("MQTT_PORT", "1883")),
    "mqtt_user": _env("MQTT_USERNAME"),
    "mqtt_pass": _env("MQTT_PASSWORD"),
    "client_id": _env("MQTT_CLIENT_ID", "elsys2mqtt"),
    "modem_host": _env("MODEM_HOST", "192.168.10.254"),
    "poll": int(_env("POLL_INTERVAL", "30")),
    "disc_prefix": _env("DISCOVERY_PREFIX", "homeassistant"),
    "base_topic": _env("BASE_TOPIC", "elsys2mqtt"),
    "timeout": float(_env("HTTP_TIMEOUT", "8")),
    "log_level": _env("LOG_LEVEL", "INFO").upper(),
}

logging.basicConfig(
    level=getattr(logging, CFG["log_level"], logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("elsys2mqtt")

ENDPOINTS = [
    "get-status",
    "get-info",
    "get-connection-settings",
    "get-sim1-carrier-settings",
]

# --------------------------------------------------------------------------- #
# Parsing helpers — the modem embeds units in strings, e.g. "-72 dBm (RSRP)"
# --------------------------------------------------------------------------- #
_FLOAT_RE = re.compile(r"-?\d+(?:\.\d+)?")
_INT_RE = re.compile(r"-?\d+")


def fnum(s):
    """First float found in the string, or None."""
    if s is None:
        return None
    m = _FLOAT_RE.search(str(s))
    return float(m.group()) if m else None


def inum(s):
    """First integer found (preserves big ints — don't route through float)."""
    if s is None:
        return None
    m = _INT_RE.search(str(s))
    return int(m.group()) if m else None


def onoff(v, true_val):
    return "ON" if str(v) == true_val else "OFF"


def parse_uptime(s):
    """Modem reports uptime as 'D,H,M,S' -> total seconds."""
    if not s:
        return None
    try:
        nums = [int(p) for p in str(s).split(",")]
    except ValueError:
        return None
    while len(nums) < 4:
        nums.insert(0, 0)
    d, h, m, sec = nums[-4:]
    return d * 86400 + h * 3600 + m * 60 + sec


def parse_aggregate(s):
    try:
        v = json.loads(s) if s else []
        return v if isinstance(v, list) else []
    except (ValueError, TypeError):
        return []


def sanitize(s):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(s)) if s else s


# --------------------------------------------------------------------------- #
# Sensor table.  Tuple: (key, name, component, device_class, state_class,
#                        unit, icon, entity_category)
# `key` matches a field produced by normalize() and the value_json template.
# --------------------------------------------------------------------------- #
D = "diagnostic"
SENSORS = [
    # ---- primary / default entities ----
    ("network_online",       "Network",               "binary_sensor", "connectivity", None,               None,  None,                       None),
    ("technology",           "Network Technology",    "sensor",        None,           None,               None,  "mdi:radio-tower",          None),
    ("signal_level_pct",     "Signal Level",          "sensor",        None,           "measurement",      "%",   "mdi:signal",               None),
    ("rsrp",                 "RSRP",                  "sensor",        "signal_strength", "measurement",   "dBm", None,                       None),
    ("rsrq",                 "RSRQ",                  "sensor",        None,           "measurement",      "dB",  "mdi:signal",               None),
    ("sinr",                 "SINR",                  "sensor",        None,           "measurement",      "dB",  "mdi:signal",               None),
    ("band",                 "Band",                  "sensor",        None,           None,               None,  "mdi:sine-wave",            None),
    ("carrier_aggregation",  "Carrier Aggregation",   "sensor",        None,           None,               None,  "mdi:sine-wave",            None),
    ("data_received_gb",     "Data Received",         "sensor",        "data_size",    "total_increasing", "GB",  "mdi:download",             None),
    ("data_sent_gb",         "Data Sent",             "sensor",        "data_size",    "total_increasing", "GB",  "mdi:upload",               None),
    ("registered",           "Registered",            "binary_sensor", None,           None,               None,  None,                       None),
    # ---- diagnostic entities ----
    ("num_carriers",         "Aggregated Carriers",   "sensor",        None,           "measurement",      None,  "mdi:counter",              D),
    ("cell_frequency_mhz",   "Cell Frequency",        "sensor",        "frequency",    "measurement",      "MHz", None,                       D),
    ("center_frequency_mhz", "Center Frequency",      "sensor",        "frequency",    "measurement",      "MHz", None,                       D),
    ("dl_bandwidth_mhz",     "DL Bandwidth",          "sensor",        None,           "measurement",      "MHz", "mdi:transmission-tower",   D),
    ("pcid",                 "PCID",                  "sensor",        None,           None,               None,  "mdi:identifier",           D),
    ("cell_id",              "Cell ID",               "sensor",        None,           None,               None,  "mdi:identifier",           D),
    ("plmn",                 "PLMN",                  "sensor",        None,           None,               None,  "mdi:identifier",           D),
    ("carrier",              "Carrier",               "sensor",        None,           None,               None,  "mdi:sim",                  D),
    ("signal_classify",      "Signal Rating",         "sensor",        None,           None,               None,  "mdi:signal-cellular-3",    D),
    ("uptime_seconds",       "Uptime",                "sensor",        "duration",     None,               "s",   None,                       D),
    ("supply_voltage",       "Supply Voltage",        "sensor",        "voltage",      "measurement",      "V",   None,                       D),
    ("sim_slot",             "SIM Slot",              "sensor",        None,           None,               None,  "mdi:sim",                  D),
    ("iccid",                "ICCID",                 "sensor",        None,           None,               None,  "mdi:sim",                  D),
    ("imsi",                 "IMSI",                  "sensor",        None,           None,               None,  "mdi:sim",                  D),
    ("active_imei",          "Active IMEI",           "sensor",        None,           None,               None,  "mdi:identifier",           D),
    ("elsys_imei",           "Hardware IMEI",         "sensor",        None,           None,               None,  "mdi:identifier",           D),
    ("mac",                  "MAC Address",           "sensor",        None,           None,               None,  "mdi:network",              D),
    ("wan_ip",               "WAN IP",                "sensor",        None,           None,               None,  "mdi:ip-network",           D),
    ("ip6_wan",              "WAN IPv6",              "sensor",        None,           None,               None,  "mdi:ip-network",           D),
    ("ip6_prefix",           "IPv6 Prefix",           "sensor",        None,           None,               None,  "mdi:ip-network",           D),
    ("apn",                  "APN",                   "sensor",        None,           None,               None,  "mdi:web",                  D),
    ("bridge_mode",          "Bridge Mode",           "binary_sensor", None,           None,               None,  None,                       D),
    ("lan_link_mode",        "LAN Link Mode",         "sensor",        None,           None,               None,  "mdi:ethernet",             D),
    ("region",               "Module Region",         "sensor",        None,           None,               None,  "mdi:earth",                D),
    ("sw_version",           "Firmware",              "sensor",        None,           None,               None,  "mdi:chip",                 D),
    ("serial",               "Serial Number",         "sensor",        None,           None,               None,  "mdi:identifier",           D),
]


# --------------------------------------------------------------------------- #
# Fetch + normalize
# --------------------------------------------------------------------------- #
class Modem:
    def __init__(self, host, timeout):
        self.base = f"http://{host}/data"
        self.timeout = timeout
        self.session = requests.Session()

    def _get(self, ep):
        r = self.session.get(f"{self.base}/{ep}", timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def fetch(self):
        """Return {endpoint: inner_dict}. Raises on any failure."""
        out = {}
        for ep in ENDPOINTS:
            j = self._get(ep)
            inner = None
            for k in ("device_status", "device_info", "device_settings"):
                if isinstance(j, dict) and k in j:
                    inner = j[k]
                    break
            out[ep] = inner if inner is not None else j
        return out


def normalize(raw):
    status = raw.get("get-status") or {}
    info = raw.get("get-info") or {}
    conn = raw.get("get-connection-settings") or {}
    sim = raw.get("get-sim1-carrier-settings") or {}

    def s(d, k):
        v = d.get(k)
        return v if v not in ("",) else None

    st = {}
    # --- status ---
    st["network_status"] = s(status, "info_carrier_network_status")
    st["network_online"] = onoff(s(status, "info_carrier_network_status"), "connected")
    st["technology"] = s(status, "info_carrier_network_technology") or s(info, "info_carrier_network_technology")
    st["signal_level_pct"] = inum(s(status, "info_carrier_signal_level"))
    st["carrier"] = s(status, "info_carrier_mobile_carrier")
    st["signal_classify"] = s(status, "info_carrier_signal_classify")
    st["sim_slot"] = s(status, "info_sim_card_slot") or s(info, "info_sim_card_slot")

    # --- info ---
    st["rsrp"] = fnum(s(info, "info_carrier_signal_level_raw"))
    st["rsrq"] = fnum(s(info, "info_carrier_signal_quality"))
    st["sinr"] = fnum(s(info, "info_carrier_sinr"))
    st["band"] = s(info, "info_carrier_cell_band")
    st["cell_frequency_mhz"] = fnum(s(info, "info_carrier_cell_frequency"))
    st["center_frequency_mhz"] = fnum(s(info, "info_carrier_frequency_center"))
    st["dl_bandwidth_mhz"] = fnum(s(info, "info_carrier_dl_bandwidth"))
    st["pcid"] = inum(s(info, "info_carrier_pcid"))
    st["cell_id"] = s(info, "info_carrier_cellid")
    st["plmn"] = s(info, "info_carrier_plmn")
    st["registered"] = onoff(s(info, "info_device_registered"), "1")
    st["uptime_seconds"] = parse_uptime(s(info, "info_up_time"))
    st["supply_voltage"] = fnum(s(info, "info_input_supply_voltage"))

    rx = inum(s(info, "info_data_counter_bytes_received"))
    tx = inum(s(info, "info_data_counter_bytes_sent"))
    st["data_received_gb"] = round(rx / 1e9, 3) if rx is not None else None
    st["data_sent_gb"] = round(tx / 1e9, 3) if tx is not None else None

    st["active_imei"] = s(info, "info_active_imei")
    st["elsys_imei"] = s(info, "info_elsys_imei")
    st["iccid"] = s(info, "info_carrier_iccid_sim1")
    st["imsi"] = s(info, "info_carrier_imsi_sim1")
    st["sw_version"] = s(info, "info_sw_version")
    st["mac"] = s(info, "info_mac_address")
    st["wan_ip"] = s(info, "info_carrier_ip_wan")
    st["ip6_wan"] = s(info, "info_carrier_ip6_wan")
    st["ip6_prefix"] = s(info, "info_carrier_ip6_wan_prefix")
    st["region"] = s(info, "info_module_region")
    st["serial"] = s(info, "info_elsys_serial_number")

    # --- carrier aggregation ---
    agg = parse_aggregate(s(info, "info_carrier_cell_aggregate"))
    sec_bands = [a.get("band") for a in agg if a.get("band")]
    bands = [b for b in ([st["band"]] + sec_bands) if b]
    st["carrier_aggregation"] = " + ".join(bands) if bands else st["band"]
    st["num_carriers"] = len(bands) if bands else (1 if st["band"] else None)

    # --- settings ---
    st["bridge_mode"] = onoff(s(sim, "bridge_mode"), "on")
    st["apn"] = s(sim, "apn_name")
    st["lan_link_mode"] = s(conn, "ethernet_port_link_mode")

    attrs = {
        "primary": {
            "band": st["band"],
            "pcid": st["pcid"],
            "rsrp": st["rsrp"],
            "rsrq": st["rsrq"],
            "sinr": st["sinr"],
            "frequency_mhz": st["cell_frequency_mhz"],
            "type": "PCC",
        },
        "secondary": agg,
    }
    return st, attrs


# --------------------------------------------------------------------------- #
# MQTT app
# --------------------------------------------------------------------------- #
class App:
    def __init__(self):
        self.modem = Modem(CFG["modem_host"], CFG["timeout"])
        self.node = None
        self.device = None
        self.state_topic = None
        self.attr_topic = None
        self.avail_topic = None
        self.client = None
        self.running = True

    # ---- topic / device setup from first good poll ----
    def _setup_identity(self, st):
        serial = sanitize(st.get("serial")) or "amplimax"
        self.node = f"elsys_{serial}"
        self.state_topic = f"{CFG['base_topic']}/{serial}/state"
        self.attr_topic = f"{CFG['base_topic']}/{serial}/carrier_aggregation/attributes"
        self.avail_topic = f"{CFG['base_topic']}/{serial}/availability"
        self.device = {
            "identifiers": [self.node],
            "name": "Amplimax Ultra",
            "manufacturer": "Elsys",
            "model": "Amplimax Ultra (AU0QA)",
            "sw_version": st.get("sw_version"),
            "configuration_url": f"http://{CFG['modem_host']}",
        }

    # ---- HA discovery ----
    def _publish_discovery(self):
        origin = {"name": "elsys2mqtt"}
        for key, name, comp, dclass, sclass, unit, icon, cat in SENSORS:
            cfg = {
                "name": name,
                "unique_id": f"{self.node}_{key}",
                "object_id": f"amplimax_{key}",
                "state_topic": self.state_topic,
                "value_template": f"{{{{ value_json.{key} }}}}",
                "availability_topic": self.avail_topic,
                "device": self.device,
                "origin": origin,
            }
            if dclass:
                cfg["device_class"] = dclass
            if sclass:
                cfg["state_class"] = sclass
            if unit:
                cfg["unit_of_measurement"] = unit
            if icon:
                cfg["icon"] = icon
            if cat:
                cfg["entity_category"] = cat
            if comp == "binary_sensor":
                cfg["payload_on"] = "ON"
                cfg["payload_off"] = "OFF"
            if key == "carrier_aggregation":
                cfg["json_attributes_topic"] = self.attr_topic
            topic = f"{CFG['disc_prefix']}/{comp}/{self.node}/{key}/config"
            self.client.publish(topic, json.dumps(cfg), qos=1, retain=True)
        log.info("Published HA discovery for %d entities", len(SENSORS))

    # ---- MQTT callbacks (paho v2) ----
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            log.error("MQTT connect failed: %s", reason_code)
            return
        log.info("Connected to MQTT %s:%s", CFG["mqtt_host"], CFG["mqtt_port"])
        self._publish_discovery()
        client.publish(self.avail_topic, "online", qos=1, retain=True)

    def _on_disconnect(self, client, userdata, *args):
        log.warning("MQTT disconnected; will auto-reconnect")

    # ---- publish one reading ----
    def _publish_state(self, st, attrs):
        self.client.publish(self.state_topic, json.dumps(st), qos=0, retain=True)
        self.client.publish(self.attr_topic, json.dumps(attrs), qos=0, retain=True)
        self.client.publish(self.avail_topic, "online", qos=0, retain=True)

    def _first_poll(self):
        while self.running:
            try:
                raw = self.modem.fetch()
                st, attrs = normalize(raw)
                self._setup_identity(st)
                log.info("Modem reachable — serial=%s fw=%s", st.get("serial"), st.get("sw_version"))
                return st, attrs
            except Exception as e:  # noqa: BLE001
                log.warning("Waiting for modem at %s: %s", CFG["modem_host"], e)
                time.sleep(CFG["poll"])
        return None, None

    def run(self):
        st, attrs = self._first_poll()
        if not self.running:
            return

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=CFG["client_id"])
        if CFG["mqtt_user"]:
            self.client.username_pw_set(CFG["mqtt_user"], CFG["mqtt_pass"])
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.will_set(self.avail_topic, "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)

        log.info("Connecting to MQTT %s:%s", CFG["mqtt_host"], CFG["mqtt_port"])
        self.client.connect(CFG["mqtt_host"], CFG["mqtt_port"], keepalive=60)
        self.client.loop_start()

        # publish the reading we already have
        self._publish_state(st, attrs)

        while self.running:
            time.sleep(CFG["poll"])
            if not self.running:
                break
            try:
                raw = self.modem.fetch()
                st, attrs = normalize(raw)
                self._publish_state(st, attrs)
                log.debug("Published state (rsrp=%s sinr=%s)", st.get("rsrp"), st.get("sinr"))
            except Exception as e:  # noqa: BLE001
                log.warning("Poll failed: %s", e)
                self.client.publish(self.avail_topic, "offline", qos=0, retain=True)

        self._shutdown()

    def _shutdown(self):
        log.info("Shutting down")
        if self.client:
            try:
                self.client.publish(self.avail_topic, "offline", qos=1, retain=True)
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def stop(self, *_):
        self.running = False


# --------------------------------------------------------------------------- #
def dry_run():
    """Fetch + normalize once, print the state and a sample discovery config."""
    modem = Modem(CFG["modem_host"], CFG["timeout"])
    raw = modem.fetch()
    st, attrs = normalize(raw)
    print("=== normalized state ===")
    print(json.dumps(st, indent=2))
    print("\n=== carrier_aggregation attributes ===")
    print(json.dumps(attrs, indent=2))
    print(f"\n=== {len(SENSORS)} entities would be created ===")
    missing = [k for (k, *_ ) in SENSORS if k not in st]
    if missing:
        print("WARNING: sensor keys with no state field:", missing)
    else:
        print("All sensor keys map to a state field. OK.")


def main():
    if "--dry-run" in sys.argv or _env("DRY_RUN"):
        dry_run()
        return
    app = App()
    signal.signal(signal.SIGTERM, app.stop)
    signal.signal(signal.SIGINT, app.stop)
    app.run()


if __name__ == "__main__":
    main()
