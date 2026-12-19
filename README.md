# elsys2mqtt

Polls an **Elsys Amplimax Ultra** 4G/5G modem's internal JSON API and publishes the
data to MQTT with **Home Assistant MQTT discovery**, so every metric shows up
automatically as a single HA device — no YAML editing required.

Built against firmware `AU0QA_3.18.4`. The modem exposes an unauthenticated JSON
API on its management IP (default `192.168.10.254`); this reads four endpoints:

| Endpoint | Used for |
|---|---|
| `/data/get-status` | connection status, technology, signal %, carrier, rating |
| `/data/get-info` | RSRP/RSRQ/SINR, band, cell, data counters, uptime, voltage, IDs |
| `/data/get-connection-settings` | LAN link mode |
| `/data/get-sim1-carrier-settings` | APN, bridge mode |

## Entities exposed (37)

**Primary:** Network (connectivity), Network Technology, Signal Level %, RSRP,
RSRQ, SINR, Band, Carrier Aggregation (e.g. `n41 + n25`), Data Received, Data
Sent, Registered.

**Diagnostic:** Aggregated Carriers, Cell/Center Frequency, DL Bandwidth, PCID,
Cell ID, PLMN, Carrier, Signal Rating, Uptime, Supply Voltage, SIM Slot, ICCID,
IMSI, Active IMEI, Hardware IMEI, MAC, WAN IP, WAN IPv6, IPv6 Prefix, APN, Bridge
Mode, LAN Link Mode, Module Region, Firmware, Serial Number.

The **Carrier Aggregation** sensor also carries the full per-carrier breakdown
(primary + secondary cells) as entity attributes.

> Signal Rating comes straight from the modem in Portuguese (Elsys is Brazilian):
> `Excelente` / `Bom` / `Regular` / `Ruim`.

## Configuration

All config is via environment variables (see `.env.example`):

| Var | Default | Notes |
|---|---|---|
| `MQTT_HOST` | `localhost` | broker address |
| `MQTT_PORT` | `1883` | |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | – | optional |
| `MODEM_HOST` | `192.168.10.254` | modem management IP |
| `POLL_INTERVAL` | `30` | seconds |
| `DISCOVERY_PREFIX` | `homeassistant` | HA discovery prefix |
| `BASE_TOPIC` | `elsys2mqtt` | state/availability topic root |
| `LOG_LEVEL` | `INFO` | |

## Run

### Docker Compose (recommended)

```bash
cp .env.example .env     # edit MQTT_HOST etc.
docker compose up -d --build
```

> **Routing:** the container must reach **both** the MQTT broker **and** the
> modem IP (`192.168.10.254`). If your Docker host already routes to the modem's
> subnet, the default bridge network works. Otherwise uncomment `network_mode:
> host` in `docker-compose.yml`.

### Standalone

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
MQTT_HOST=192.168.1.10 MODEM_HOST=192.168.10.254 python elsys2mqtt.py
```

### Dry run (no MQTT — just prints what it would publish)

```bash
MODEM_HOST=192.168.10.254 python elsys2mqtt.py --dry-run
```

## Home Assistant

With the [MQTT integration](https://www.home-assistant.io/integrations/mqtt/)
configured and discovery enabled (the default), the device **Amplimax Ultra**
appears under Settings → Devices automatically once the service connects. An LWT
availability topic marks every entity *unavailable* if the service or modem drops.

## MQTT topics

```
elsys2mqtt/<serial>/state                              # consolidated JSON state
elsys2mqtt/<serial>/availability                       # online / offline (LWT)
elsys2mqtt/<serial>/carrier_aggregation/attributes     # per-carrier detail
homeassistant/<component>/elsys_<serial>/<key>/config  # retained discovery
```

## Notes

- The modem API is **unauthenticated** over plain HTTP, so no credentials are
  needed and nothing sensitive is sent to it. The service only issues GETs.
- Data counters are reported as `total_increasing`; HA handles the reset when you
  hit **RESET** in the modem UI or the modem reboots.
