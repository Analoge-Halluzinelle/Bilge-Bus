import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import struct
import time
import paho.mqtt.client as mqtt
import serial

DEFAULT_SERIAL_PORT = "COM3"
BAUDRATE = 19200
SERIAL_READ_TIMEOUT = 0.1
HEX_RESPONSE_TIMEOUT = 2.5
MAX_RETRIES = 3

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
DELTA_TOPIC = "main/vessels/self/delta"
BASE_SOURCE_LABEL = "vedirect-hex-mppt-75-15"

# Je nach aktivem --input Modus werden die jeweils inaktiven Eingangspfade hart
# auf diesen Wert gesetzt (0.0 für numerische Kurven; auf None ändern, falls NULL gewünscht).
INACTIVE_INPUT_VALUE: float | None = 0.0

LOOP_DELAY_SEC = 5.0
DEFAULT_LOG_FILE = Path(__file__).resolve().with_name("vedirecthex.log")


@dataclass(frozen=True)
class AppConfig:
  serial_port: str
  input_mode: str
  log_file: Path
  console_log: bool
  verbosity: int

  @property
  def source_label(self) -> str:
    if self.input_mode == "mains":
      return f"{BASE_SOURCE_LABEL}-mains"
    return BASE_SOURCE_LABEL


def setup_logging(
    log_file: Path, verbosity: int, console_log: bool
) -> logging.Logger:
  log_file.parent.mkdir(parents=True, exist_ok=True)
  logger = logging.getLogger("vedirecthex")
  logger.setLevel(logging.DEBUG if verbosity >= 2 else logging.INFO)
  logger.handlers.clear()
  logger.propagate = False

  formatter = logging.Formatter(
      fmt="%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s",
      datefmt="%Y-%m-%d %H:%M:%S",
  )

  file_handler = RotatingFileHandler(
      log_file,
      maxBytes=2 * 1024 * 1024,
      backupCount=3,
      encoding="utf-8",
  )
  file_handler.setFormatter(formatter)
  logger.addHandler(file_handler)

  if console_log:
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

  return logger


def iso_now() -> str:
  return (
      datetime.now(timezone.utc)
      .isoformat(timespec="milliseconds")
      .replace("+00:00", "Z")
  )


def make_cmd(reg_id: int) -> bytes:
  """Erstellt den VE.Direct HEX GET-Befehl (0x07) inklusive Prüfsumme."""
  reg_low = reg_id & 0xFF
  reg_high = (reg_id >> 8) & 0xFF
  data = [reg_low, reg_high, 0x00]
  chk = (0x55 - 0x07 - sum(data)) & 0xFF
  return f":7{reg_low:02X}{reg_high:02X}00{chk:02X}\n".encode("ascii")


def verify_checksum(line: str) -> bool:
  """Überprüft die VE.Direct HEX-Prüfsumme ((sum(bytes) & 0xFF) == 0x55)."""
  try:
    if not line.startswith(":") or len(line) < 4:
      return False
    cmd_nibble = int(line[1], 16)
    rest = line[2:]
    if len(rest) % 2 != 0:
      return False
    data_bytes = bytes.fromhex(rest)
    return ((cmd_nibble + sum(data_bytes)) & 0xFF) == 0x55
  except ValueError:
    return False


def read_register_raw(
    ser: serial.Serial,
    reg_id: int,
    logger: logging.Logger,
    min_payload_bytes: int = 2,
) -> bytes | None:
  """Liest die Nutzdaten eines Registers über VE.Direct HEX mit Retry und Timeout."""
  cmd = make_cmd(reg_id)
  expected_header = f":7{reg_id & 0xFF:02X}{(reg_id >> 8) & 0xFF:02X}"

  for attempt in range(1, MAX_RETRIES + 1):
    try:
      ser.reset_input_buffer()
      ser.write(cmd)
      ser.flush()

      deadline = time.monotonic() + HEX_RESPONSE_TIMEOUT
      while time.monotonic() < deadline:
        raw_line = ser.readline()
        if not raw_line:
          continue
        line = raw_line.decode("ascii", errors="ignore").strip()
        if not line.startswith(expected_header):
          continue
        if not verify_checksum(line):
          logger.debug(
              "Reg 0x%04X Versuch %d: Checksumme ungültig (%s)",
              reg_id,
              attempt,
              line,
          )
          break

        flags = int(line[6:8], 16)
        if flags != 0x00:
          logger.debug(
              "Reg 0x%04X Versuch %d: Flags=0x%02X", reg_id, attempt, flags
          )
          return None

        payload_hex = line[8:-2]
        if len(payload_hex) >= min_payload_bytes * 2:
          payload = bytes.fromhex(payload_hex[: min_payload_bytes * 2])
          logger.debug(
              "Reg 0x%04X OK (Versuch %d): %s",
              reg_id,
              attempt,
              payload.hex().upper(),
          )
          return payload
    except serial.SerialException as exc:
      logger.error("SerialException bei Reg 0x%04X: %s", reg_id, exc)
      raise

    time.sleep(0.05)

  logger.debug("Reg 0x%04X: Timeout nach %d Versuchen", reg_id, MAX_RETRIES)
  return None


def read_u8_register(
    ser: serial.Serial, reg_id: int, label: str, logger: logging.Logger
) -> int | None:
  raw = read_register_raw(ser, reg_id, logger, min_payload_bytes=1)
  if not raw:
    return None
  val = raw[0]
  logger.debug("  -> %s: %d (0x%02X)", label, val, val)
  return val


def read_i16_scaled(
    ser: serial.Serial,
    reg_id: int,
    scale: float,
    label: str,
    logger: logging.Logger,
) -> float | None:
  raw = read_register_raw(ser, reg_id, logger, min_payload_bytes=2)
  if not raw:
    return None
  val = round(struct.unpack("<h", raw[:2])[0] * scale, 2)
  logger.debug("  -> %s: %s", label, val)
  return val


def read_u16_scaled(
    ser: serial.Serial,
    reg_id: int,
    scale: float,
    label: str,
    logger: logging.Logger,
) -> float | None:
  raw = read_register_raw(ser, reg_id, logger, min_payload_bytes=2)
  if not raw:
    return None
  val = round(struct.unpack("<H", raw[:2])[0] * scale, 2)
  logger.debug("  -> %s: %s", label, val)
  return val


def map_input_path(path: str, input_mode: str) -> str:
  """Biegt bei --input mains die Eingangspfade auf electric.mains.* um."""
  if input_mode != "mains":
    return path

  mapping = {
      "electric.solar.voltage": "electric.mains.voltage",
      "electric.solar.current": "electric.mains.current",
      "electric.solar.power": "electric.mains.power",
      "electric.solar.power.estimated": "electric.mains.power.estimated",
  }
  return mapping.get(path, path)


def poll_cycle(
    ser: serial.Serial, input_mode: str, logger: logging.Logger
) -> dict[str, object]:
  raw_readings: dict[str, object] = {}

  # 1. Vbat
  v_bat = read_i16_scaled(ser, 0xEDD5, 0.01, "batteryVoltage", logger)
  if v_bat is None:
    v_bat = read_u16_scaled(
        ser, 0xED8F, 0.01, "batteryVoltage_fallback", logger
    )
  if v_bat is not None:
    raw_readings["electric.battery.voltage"] = v_bat

  # 2. Ibat & Iload (0xEDD7 enthält bei aktivem Load-Ausgang oft Batterie- + Laststrom)
  i_bat_raw = read_i16_scaled(ser, 0xEDD7, 0.1, "batteryCurrent_raw", logger)
  i_load = read_i16_scaled(ser, 0xEDAD, 0.1, "loadCurrent", logger)
  if i_load is None:
    i_load = read_i16_scaled(ser, 0xED8D, 0.1, "loadCurrent_alt", logger)

  i_bat: float | None = i_bat_raw
  if (
      (i_bat is None or i_bat == 0.0)
      and isinstance(i_load, (int, float))
      and float(i_load) != 0.0
  ):
    i_bat = round(-abs(float(i_load)), 2)
    logger.debug(
        "  -> batteryCurrent_effective (aus loadCurrent): %s", i_bat
    )
  elif (
      isinstance(i_bat_raw, (int, float))
      and float(i_bat_raw) > 0.0
      and isinstance(i_load, (int, float))
  ):
    load_pos = max(0.0, float(i_load))
    i_bat = round(max(0.0, float(i_bat_raw) - load_pos), 2)
    logger.debug(
        "  -> batteryCurrent_net (raw=%.2fA - load=%.2fA): %.2fA",
        float(i_bat_raw),
        load_pos,
        i_bat,
    )

  if i_bat is not None:
    raw_readings["electric.battery.current"] = i_bat

  # 3. Pbat
  if isinstance(v_bat, (int, float)) and isinstance(i_bat, (int, float)):
    raw_readings["electric.battery.power"] = round(
        float(v_bat) * float(i_bat), 2
    )

  # 4. Vin
  v_pv = read_u16_scaled(ser, 0xEDBB, 0.01, "panelVoltage", logger)
  if v_pv is not None:
    raw_readings["electric.solar.voltage"] = v_pv

  # 6. Pin (vor Iin berechnen, damit Iin direkt aus Pin / Vin abgeleitet werden kann)
  p_pv = read_u16_scaled(ser, 0xEDBC, 0.01, "panelPower", logger)
  p_pv_eff: float | None = None
  if p_pv is not None:
    p_pv_eff = float(p_pv)
    raw_readings["electric.solar.power"] = p_pv
  elif isinstance(v_pv, (int, float)) and isinstance(i_bat_raw, (int, float)):
    p_pv_eff = round(max(0.0, float(v_pv) * float(i_bat_raw)), 2)
    raw_readings["electric.solar.power.estimated"] = p_pv_eff

  # 5. Iin (berechnet aus Pin / Vin)
  if (
      isinstance(v_pv, (int, float))
      and float(v_pv) > 0.0
      and isinstance(p_pv_eff, (int, float))
  ):
    i_pv_calc = round(float(p_pv_eff) / float(v_pv), 2)
    raw_readings["electric.solar.current"] = i_pv_calc
    logger.debug(
        "  -> panelCurrent_calculated (Pin/Vin): %s", i_pv_calc
    )

  # 7. Ild
  if i_load is not None:
    raw_readings["electric.load.current"] = i_load

  # 8. Pld
  if isinstance(v_bat, (int, float)) and isinstance(i_load, (int, float)):
    raw_readings["electric.load.power"] = round(
        float(v_bat) * float(i_load), 2
    )

  # Tageszähler & Statuswerte
  raw_hist = read_register_raw(ser, 0x1050, logger, min_payload_bytes=9)
  if raw_hist and len(raw_hist) >= 9:
    yield_raw, consumed_raw = struct.unpack("<xII", raw_hist[:9])
    if yield_raw != 0xFFFFFFFF:
      raw_readings["electric.meter.yield.today"] = round(
          yield_raw * 10.0, 1
      )
    if consumed_raw != 0xFFFFFFFF:
      raw_readings["electric.meter.consumption.today"] = round(
          consumed_raw * 10.0, 1
      )

  charge_state = read_u8_register(ser, 0x0201, "chargeState", logger)
  if charge_state is not None:
    raw_readings["electric.battery.chargestate"] = charge_state

  load_state = read_u8_register(ser, 0xEDA8, "loadOutputState", logger)
  if load_state is not None:
    raw_readings["electric.load.state"] = load_state

  mapped: dict[str, object] = {
      map_input_path(k, input_mode).lower(): v for k, v in raw_readings.items()
  }

  # Je nach input_mode die jeweils inaktiven Eingangspfade hart auf
  # INACTIVE_INPUT_VALUE setzen, damit nur ein Eingang aktiv erscheint und keine
  # diagonalen Verbindungslinien im Graphen entstehen.
  if input_mode == "mains":
    for solar_path in (
        "electric.solar.voltage",
        "electric.solar.current",
        "electric.solar.power",
    ):
      mapped[solar_path] = INACTIVE_INPUT_VALUE
    if "electric.solar.power.estimated" in mapped:
      mapped["electric.solar.power.estimated"] = INACTIVE_INPUT_VALUE
    logger.debug(
        "  -> input_mode=mains: Solar-Eingänge auf %s gesetzt",
        INACTIVE_INPUT_VALUE,
    )
  elif input_mode == "solar":
    for mains_path in (
        "electric.mains.voltage",
        "electric.mains.current",
        "electric.mains.power",
    ):
      mapped[mains_path] = INACTIVE_INPUT_VALUE
    if "electric.mains.power.estimated" in mapped:
      mapped["electric.mains.power.estimated"] = INACTIVE_INPUT_VALUE
    logger.debug(
        "  -> input_mode=solar: Mains-Eingänge auf %s gesetzt",
        INACTIVE_INPUT_VALUE,
    )

  return mapped


def publish_delta(
    client: mqtt.Client,
    readings: dict[str, object],
    config: AppConfig,
    logger: logging.Logger,
) -> None:
  delta = {
      "updates": [{
          "source": {
              "label": config.source_label,
              "type": "VE.Direct-HEX",
              "src": config.serial_port,
              "inputMode": config.input_mode,
          },
          "timestamp": iso_now(),
          "values": [{"path": k, "value": v} for k, v in readings.items()],
      }]
  }
  info = client.publish(DELTA_TOPIC, json.dumps(delta), qos=0, retain=False)
  if info.rc != mqtt.MQTT_ERR_SUCCESS:
    logger.warning("MQTT publish rc=%s", info.rc)


def format_cycle_summary(
    cycle: int, elapsed: float, readings: dict[str, object], input_mode: str
) -> str:
  if not readings:
    return f"Zyklus #{cycle}: 0 HEX-Werte erhalten ({elapsed:.2f}s)"

  pv_volt_key = (
      "electric.mains.voltage"
      if input_mode == "mains"
      else "electric.solar.voltage"
  )
  pv_curr_key = (
      "electric.mains.current"
      if input_mode == "mains"
      else "electric.solar.current"
  )
  pv_power_key = (
      "electric.mains.power"
      if input_mode == "mains"
      else "electric.solar.power"
  )
  if pv_power_key not in readings:
    pv_power_key = (
        "electric.mains.power.estimated"
        if input_mode == "mains"
        else "electric.solar.power.estimated"
    )

  summary = [
      ("V_bat", "electric.battery.voltage", "V"),
      ("I_bat", "electric.battery.current", "A"),
      ("P_bat", "electric.battery.power", "W"),
      ("V_in", pv_volt_key, "V"),
      ("I_in", pv_curr_key, "A"),
      ("P_in", pv_power_key, "W"),
      ("I_ld", "electric.load.current", "A"),
      ("P_ld", "electric.load.power", "W"),
      ("E_tdy", "electric.meter.yield.today", "Wh"),
      ("L_tdy", "electric.meter.consumption.today", "Wh"),
  ]
  parts = [
      f"{lbl}={readings[path]}{unit}"
      for lbl, path, unit in summary
      if path in readings
  ]
  if "electric.battery.chargestate" in readings:
    parts.append(f"CS={readings['electric.battery.chargestate']}")
  if "electric.load.state" in readings:
    parts.append(f"LS={readings['electric.load.state']}")

  extra = f" | {', '.join(parts)}" if parts else ""
  return (
      f"Zyklus #{cycle}: {len(readings)} HEX-Werte gesendet in"
      f" {elapsed:.2f}s{extra}"
  )


def parse_args() -> AppConfig:
  parser = argparse.ArgumentParser(
      description="VE.Direct HEX zu Signal K MQTT Delta Publisher"
  )
  parser.add_argument(
      "--input",
      choices=["solar", "mains"],
      default="solar",
      help=(
          "Quelle am Reglereingang: 'solar' (Standard) oder 'mains' für"
          " Netzteil-Einspeisung"
      ),
  )
  parser.add_argument(
      "--port",
      default=DEFAULT_SERIAL_PORT,
      help=f"Serieller Port (Standard: {DEFAULT_SERIAL_PORT})",
  )
  parser.add_argument(
      "--logfile",
      type=Path,
      default=DEFAULT_LOG_FILE,
      help=f"Pfad zur Logdatei (Standard: {DEFAULT_LOG_FILE})",
  )
  parser.add_argument(
      "--console",
      action="store_true",
      help=(
          "Zusätzlich zur Logdatei auf Konsole ausgeben (für Hintergrundbetrieb"
          " weglassen)"
      ),
  )
  parser.add_argument(
      "--verbosity",
      type=int,
      choices=[0, 1, 2],
      default=1,
      help="Log-Stufe: 0 = Fehler/Start, 1 = Zyklus-Summary, 2 = Debug/Register",
  )
  args = parser.parse_args()
  return AppConfig(
      serial_port=args.port,
      input_mode=args.input,
      log_file=args.logfile,
      console_log=args.console,
      verbosity=args.verbosity,
  )


def create_mqtt_client(logger: logging.Logger) -> mqtt.Client:
  client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
  client.reconnect_delay_set(min_delay=1, max_delay=15)

  def on_connect(
      _client: mqtt.Client,
      _userdata: object,
      _flags: object,
      reason_code: object,
      _properties: object = None,
  ) -> None:
    logger.info(
        "MQTT verbunden (%s:%s), rc=%s", MQTT_HOST, MQTT_PORT, reason_code
    )

  def on_disconnect(
      _client: mqtt.Client,
      _userdata: object,
      _disconnect_flags: object,
      reason_code: object,
      _properties: object = None,
  ) -> None:
    logger.warning("MQTT getrennt, rc=%s", reason_code)

  client.on_connect = on_connect
  client.on_disconnect = on_disconnect
  client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
  client.loop_start()
  return client


def run_poll_loop(
    config: AppConfig, mqtt_client: mqtt.Client, logger: logging.Logger
) -> None:
  cycle = 0
  while True:
    try:
      with serial.Serial(
          config.serial_port, BAUDRATE, timeout=SERIAL_READ_TIMEOUT
      ) as ser:
        logger.info(
            "Serieller Port %s geöffnet (%d Baud)", config.serial_port, BAUDRATE
        )
        while True:
          cycle += 1
          t0 = time.monotonic()
          readings = poll_cycle(ser, config.input_mode, logger)
          elapsed = time.monotonic() - t0

          if readings:
            publish_delta(mqtt_client, readings, config, logger)

          if config.verbosity >= 1:
            logger.info(
                format_cycle_summary(cycle, elapsed, readings, config.input_mode)
            )

          time.sleep(LOOP_DELAY_SEC)
    except serial.SerialException as exc:
      logger.error(
          "Port %s nicht verfügbar (%s) – neuer Versuch in 5s",
          config.serial_port,
          exc,
      )
      time.sleep(5.0)


def main() -> None:
  config = parse_args()
  logger = setup_logging(config.log_file, config.verbosity, config.console_log)

  logger.info(
      "Starte %s [input=%s] auf %s (%d Baud, Timeout=%.1fs) -> MQTT %s:%d"
      " [%s] | Log=%s",
      config.source_label,
      config.input_mode,
      config.serial_port,
      BAUDRATE,
      HEX_RESPONSE_TIMEOUT,
      MQTT_HOST,
      MQTT_PORT,
      DELTA_TOPIC,
      config.log_file,
  )

  mqtt_client = create_mqtt_client(logger)
  try:
    run_poll_loop(config, mqtt_client, logger)
  except KeyboardInterrupt:
    logger.info("Beendet durch Benutzer (Strg+C).")
  finally:
    time.sleep(0.3)
    mqtt_client.loop_stop()
    mqtt_client.disconnect()


if __name__ == "__main__":
  main()