import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time
import paho.mqtt.client as mqtt

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
DELTA_TOPIC = "main/vessels/self/delta"
SOURCE_LABEL = "batterystate"

# MPPT Charge States (VE.Direct)
MPPT_STATE_ABSORPTION = 4
MPPT_STATE_FLOAT = 5

# >>> LOGLEVEL DIREKT IM SKRIPT ÄNDERN (0 = Fehler/Start, 1 = Summary, 2 = Debug) — per --verbosity überschreibbar <<<
DEFAULT_VERBOSITY = 2

LOOP_INTERVAL_SEC = 30.0
EMPTY_DEBOUNCE_SEC = 30.0
FLOAT_CATCHUP_SEC = 90.0
EMPTY_VOLTAGE_THRESHOLD = 11.50
FULL_MIN_VOLTAGE = 13.75
FULL_MAX_CHARGE_CURRENT = 1.5

DEFAULT_LOG_FILE = Path(__file__).resolve().with_name("batterystate.log")
STATE_FILE = Path(__file__).resolve().with_name("batterystate_state.json")

INPUT_PATH_TO_TELEMETRY_KEY = {
    "electric.battery.voltage": "battery_voltage",
    "electric.battery.current": "battery_current",
    "electric.battery.power": "battery_power",
    "electric.load.current": "load_current",
    "electric.load.power": "load_power",
    "electric.battery.chargestate": "mppt_chargestate",
    "electric.load.state": "load_state",
    "electric.meter.yield.today": "yield_today",
    "electric.meter.consumption.today": "load_today",
}


@dataclass(frozen=True)
class AppConfig:
  log_file: Path
  console_log: bool
  verbosity: int


def setup_logging(
    log_file: Path, verbosity: int, console_log: bool
) -> logging.Logger:
  log_file.parent.mkdir(parents=True, exist_ok=True)
  logger = logging.getLogger("batterystate")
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


def load_state(logger: logging.Logger) -> dict:
  default_state = {
      "chargestate": 1,  # 0 = leer, 1 = anwesend/zwischen, 2 = voll
      "diff_wh": 0.0,  # akkumulierte Wh seit letztem State-Wechsel
      "chargecapacity": None,  # gemessene Ladekapazität in Wh (leer -> voll)
      "loadcapacity": None,  # gemessene Entladekapazität in Wh (voll -> leer)
      "prev_yield_today": None,  # letzter gesehener Tagesertrag (yield.today)
      "prev_load_today": None,  # letzter gesehener Tagesverbrauch (consumption.today)
      "empty_since": None,
      "float_since": None,
      "prev_mppt_chargestate": None,
      "saw_absorption": False,
  }
  if not STATE_FILE.exists():
    return default_state
  try:
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    default_state.update(data)
    return default_state
  except Exception as exc:
    logger.warning(
        "Konnte State-Datei nicht lesen (%s), nutze Defaults", exc
    )
    return default_state


def save_state(state: dict, logger: logging.Logger) -> None:
  try:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
  except Exception as exc:
    logger.warning("Konnte State-Datei nicht speichern: %s", exc)


def update_counter_delta(
    curr_val: object, prev_key: str, state: dict, label: str, logger: logging.Logger
) -> float | None:
  """
    Berechnet das Delta eines Tageszählers mit Mitternachtserkennung:
    War der Wert vorher > 0 und fällt schlagartig auf 0 (oder sinkt), wird der
    bisherige Stand als Reset verbucht und ab dem neuen Wert weitergezählt.
    """
  if not isinstance(curr_val, (int, float)):
    return None

  curr = float(curr_val)
  prev = state.get(prev_key)

  if not isinstance(prev, (int, float)):
    state[prev_key] = curr
    return 0.0

  prev_f = float(prev)
  if curr < prev_f:
    if prev_f > 0.0 and curr == 0.0:
      logger.info(
          "Mitternachts-Reset erkannt bei %s (%.1f Wh -> 0.0 Wh)",
          label,
          prev_f,
      )
    else:
      logger.info(
          "Zähler-Rücksprung erkannt bei %s (%.1f Wh -> %.1f Wh)",
          label,
          prev_f,
          curr,
      )
    state[prev_key] = curr
    return curr

  delta = max(0.0, curr - prev_f)
  state[prev_key] = curr
  return delta


def compute_soc_decimal(state: dict, telemetry: dict) -> float | None:
  i_bat = telemetry.get("battery_current")
  i_load = telemetry.get("load_current")
  diff_wh = float(state.get("diff_wh", 0.0))
  charge_cap = state.get("chargecapacity")
  load_cap = state.get("loadcapacity")
  cstate = state.get("chargestate", 1)

  if cstate == 2:
    return 100.0
  if cstate == 0:
    return 0.0

  is_charging = isinstance(i_bat, (int, float)) and i_bat > 0.05
  is_discharging = (isinstance(i_bat, (int, float)) and i_bat < -0.05) or (
      isinstance(i_load, (int, float)) and i_load > 0.05
  )

  if is_charging:
    ref = (
        charge_cap
        if isinstance(charge_cap, (int, float)) and charge_cap > 0
        else load_cap
    )
    if not isinstance(ref, (int, float)) or ref <= 0:
      return None
    remaining_wh = max(0.0, float(ref) - max(0.0, diff_wh))
    soc = (1.0 - (remaining_wh / float(ref))) * 100.0
    return round(max(0.0, min(100.0, soc)), 2)

  if is_discharging:
    ref = (
        load_cap
        if isinstance(load_cap, (int, float)) and load_cap > 0
        else charge_cap
    )
    if not isinstance(ref, (int, float)) or ref <= 0:
      return None
    used_wh = max(0.0, abs(diff_wh))
    soc = ((float(ref) - min(float(ref), used_wh)) / float(ref)) * 100.0
    return round(max(0.0, min(100.0, soc)), 2)

  if isinstance(load_cap, (int, float)) and load_cap > 0 and diff_wh < 0:
    used_wh = min(float(load_cap), abs(diff_wh))
    return round(
        ((float(load_cap) - used_wh) / float(load_cap)) * 100.0, 2
    )
  if isinstance(charge_cap, (int, float)) and charge_cap > 0 and diff_wh > 0:
    rem_wh = max(0.0, float(charge_cap) - diff_wh)
    return round((1.0 - (rem_wh / float(charge_cap))) * 100.0, 2)

  return None


def detect_new_chargestate(
    state: dict, telemetry: dict, now_mono: float
) -> int:
  v_bat = telemetry.get("battery_voltage")
  i_bat = telemetry.get("battery_current")
  mppt_state = telemetry.get("mppt_chargestate")
  load_state = telemetry.get("load_state")
  current_state = int(state.get("chargestate", 1))

  prev_mppt = state.get("prev_mppt_chargestate")
  saw_absorption = bool(state.get("saw_absorption", False))

  if isinstance(mppt_state, (int, float)):
    mppt_int = int(mppt_state)
    if mppt_int == MPPT_STATE_ABSORPTION:
      saw_absorption = True
  else:
    mppt_int = None

  # Regulärer Übergang von Absorption (4) auf Float (5)
  transition_abs_to_float = mppt_int == MPPT_STATE_FLOAT and (
      prev_mppt == MPPT_STATE_ABSORPTION or saw_absorption
  )

  # Merker nach erkanntem Übergang aus Absorption auf Float verbrauchen,
  # damit ein späterer Sprung ohne vorherige Absorption nicht fälschlich triggert.
  if mppt_int == MPPT_STATE_FLOAT and saw_absorption:
    saw_absorption = False
  elif mppt_int is not None and mppt_int not in (
      MPPT_STATE_ABSORPTION,
      MPPT_STATE_FLOAT,
  ):
    saw_absorption = False

  if mppt_int is not None:
    state["prev_mppt_chargestate"] = mppt_int
  state["saw_absorption"] = saw_absorption

  voltage_ok = isinstance(v_bat, (int, float)) and v_bat >= FULL_MIN_VOLTAGE
  current_ok = (
      not isinstance(i_bat, (int, float)) or i_bat <= FULL_MAX_CHARGE_CURRENT
  )

  # Nachträglicher Catch-up, falls das Skript beim Wechsel 4 -> 5 aus war,
  # der Regler jetzt aber stabil im Float (5) bei voller Batterie läuft.
  float_catchup_reached = False
  if (
      mppt_int == MPPT_STATE_FLOAT
      and voltage_ok
      and current_ok
      and current_state != 0
  ):
    if state.get("float_since") is None:
      state["float_since"] = now_mono
    elif (now_mono - float(state["float_since"])) >= FLOAT_CATCHUP_SEC:
      float_catchup_reached = True
  else:
    state["float_since"] = None

  if (transition_abs_to_float or float_catchup_reached) and voltage_ok and current_ok:
    state["empty_since"] = None
    state["float_since"] = None
    return 2

  low_voltage = (
      isinstance(v_bat, (int, float)) and v_bat <= EMPTY_VOLTAGE_THRESHOLD
  )
  load_cut_off = load_state == 0
  if low_voltage or load_cut_off:
    state["saw_absorption"] = False
    state["float_since"] = None
    if state.get("empty_since") is None:
      state["empty_since"] = now_mono
    elif (now_mono - float(state["empty_since"])) >= EMPTY_DEBOUNCE_SEC:
      return 0
  else:
    state["empty_since"] = None

  if (
      current_state == 2
      and isinstance(v_bat, (int, float))
      and v_bat < (FULL_MIN_VOLTAGE - 0.25)
  ):
    return 1

  if (
      current_state == 0
      and isinstance(v_bat, (int, float))
      and v_bat > 12.50
  ):
    return 1

  if current_state in (0, 2):
    return current_state
  return 1


def step_energy_and_state(
    state: dict,
    telemetry: dict,
    dt_sec: float,
    now_mono: float,
    verbosity: int,
    logger: logging.Logger,
) -> dict:
  old_state = int(state.get("chargestate", 1))
  diff_wh = float(state.get("diff_wh", 0.0))

  d_yield = update_counter_delta(
      telemetry.get("yield_today"),
      "prev_yield_today",
      state,
      "electric.meter.yield.today",
      logger,
  )
  d_load = update_counter_delta(
      telemetry.get("load_today"),
      "prev_load_today",
      state,
      "electric.meter.consumption.today",
      logger,
  )

  if d_yield is not None or d_load is not None:
    diff_wh += float(d_yield or 0.0) - float(d_load or 0.0)
  elif dt_sec > 0:
    p_bat = telemetry.get("battery_power")
    p_load = telemetry.get("load_power")
    if isinstance(p_bat, (int, float)):
      diff_wh += float(p_bat) * (dt_sec / 3600.0)
    elif isinstance(p_load, (int, float)) and float(p_load) > 0:
      diff_wh -= float(p_load) * (dt_sec / 3600.0)

  state["diff_wh"] = round(diff_wh, 3)

  new_state = detect_new_chargestate(state, telemetry, now_mono)
  state["chargestate"] = new_state

  if new_state != old_state:
    logger.info(
        "Battery State Wechsel: %d -> %d (diff_wh=%.2f)",
        old_state,
        new_state,
        state["diff_wh"],
    )
    if old_state == 0 and new_state == 2 and state["diff_wh"] > 0:
      state["chargecapacity"] = round(state["diff_wh"], 2)
      logger.info(
          "Neue chargecapacity gesetzt: %.2f Wh", state["chargecapacity"]
      )
    elif old_state == 2 and new_state == 0 and state["diff_wh"] < 0:
      state["loadcapacity"] = round(abs(state["diff_wh"]), 2)
      logger.info("Neue loadcapacity gesetzt: %.2f Wh", state["loadcapacity"])

    state["diff_wh"] = 0.0

  out_values = [
      {"path": "electric.battery.state", "value": state["chargestate"]},
      {
          "path": "electric.battery.diff",
          "value": round(float(state["diff_wh"]), 2),
      },
  ]

  if isinstance(state.get("chargecapacity"), (int, float)):
    out_values.append({
        "path": "electric.battery.chargecapacity",
        "value": state["chargecapacity"],
    })

  if isinstance(state.get("loadcapacity"), (int, float)):
    out_values.append({
        "path": "electric.battery.loadcapacity",
        "value": state["loadcapacity"],
    })

  soc = compute_soc_decimal(state, telemetry)
  if soc is not None:
    out_values.append({"path": "electric.battery.soc", "value": soc})

  if verbosity >= 1:
    logger.info(
        "State=%d | input=%s | diff=%.2fWh | chg_cap=%s | load_cap=%s |"
        " soc=%s",
        state["chargestate"],
        telemetry.get("input_mode", "unknown"),
        state["diff_wh"],
        state.get("chargecapacity"),
        state.get("loadcapacity"),
        f"{soc:.2f}%" if soc is not None else "N/A",
    )

  return {
      "updates": [{
          "source": {"label": SOURCE_LABEL, "type": "calculated"},
          "timestamp": iso_now(),
          "values": out_values,
      }]
  }


def parse_args() -> AppConfig:
  parser = argparse.ArgumentParser(
      description="Battery State, Kapazitäts- und SoC-Rechner über MQTT"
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
      default=DEFAULT_VERBOSITY,
      help=(
          "Log-Stufe: 0 = Fehler/Start, 1 = Zyklus-Summary, 2 = Debug"
          f" (Standard: {DEFAULT_VERBOSITY})"
      ),
  )
  args = parser.parse_args()
  return AppConfig(
      log_file=args.logfile,
      console_log=args.console,
      verbosity=args.verbosity,
  )


def main() -> None:
  config = parse_args()
  logger = setup_logging(config.log_file, config.verbosity, config.console_log)
  logger.info(
      "Starte %s -> MQTT %s:%d [%s] | Log=%s",
      SOURCE_LABEL,
      MQTT_HOST,
      MQTT_PORT,
      DELTA_TOPIC,
      config.log_file,
  )

  state = load_state(logger)
  telemetry: dict = {}
  last_tick = time.monotonic()

  client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
  client.reconnect_delay_set(min_delay=1, max_delay=15)

  def on_connect(_client, _userdata, _flags, reason_code, _properties=None):
    logger.info(
        "MQTT verbunden (%s:%s), rc=%s; abonniere %s",
        MQTT_HOST,
        MQTT_PORT,
        reason_code,
        DELTA_TOPIC,
    )
    _client.subscribe(DELTA_TOPIC)

  def on_disconnect(
      _client, _userdata, _disconnect_flags, reason_code, _properties=None
  ):
    logger.warning("MQTT getrennt, rc=%s", reason_code)

  def on_message(_client, _userdata, msg):
    try:
      payload = json.loads(msg.payload.decode("utf-8"))
    except Exception:
      return
    for upd in payload.get("updates", []):
      src = upd.get("source", {})
      if src.get("label") == SOURCE_LABEL:
        continue
      input_mode = src.get("inputMode")
      for item in upd.get("values", []):
        path = item.get("path")
        val = item.get("value")
        if not isinstance(path, str):
          continue
        telem_key = INPUT_PATH_TO_TELEMETRY_KEY.get(path)
        if telem_key is None:
          continue
        if input_mode:
          telemetry["input_mode"] = input_mode
        telemetry[telem_key] = val
        logger.debug("Delta übernommen: %s = %s", path, val)

  client.on_connect = on_connect
  client.on_disconnect = on_disconnect
  client.on_message = on_message
  client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
  client.loop_start()

  try:
    while True:
      time.sleep(LOOP_INTERVAL_SEC)
      now_mono = time.monotonic()
      dt_sec = now_mono - last_tick
      last_tick = now_mono

      delta_msg = step_energy_and_state(
          state, telemetry, dt_sec, now_mono, config.verbosity, logger
      )
      client.publish(DELTA_TOPIC, json.dumps(delta_msg), qos=0, retain=False)
      save_state(state, logger)
  except KeyboardInterrupt:
    logger.info("Beendet durch Benutzer (Strg+C).")
  finally:
    time.sleep(0.3)
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
  main()