import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import time
import paho.mqtt.client as mqtt

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
DEFAULT_MQTT_TOPIC = "main/#"
DEFAULT_DB_PATH = Path(r"C:\sk_logger\signalk_main.db")
DEFAULT_LOG_FILE = Path(__file__).resolve().with_name("mqtt_to_sqlite.log")

MIN_WRITE_INTERVAL_SEC = 5.0
MIN_DELTA_THRESHOLDS: dict[str, float] = {
    "electrical.solar.panel.voltage": 0.25,
    "electrical.solar.charger.battery.voltage": 0.15,
    "electrical.solar.panel.power": 10.0,
    "electrical.solar.charger.battery.current": 0.5,
}


@dataclass(frozen=True)
class AppConfig:
    mqtt_host: str
    mqtt_port: int
    mqtt_topic: str
    db_path: Path
    log_file: Path
    console_log: bool
    verbosity: int


@dataclass
class ReadingThrottle:
    min_interval_sec: float = MIN_WRITE_INTERVAL_SEC
    thresholds: dict[str, float] = field(default_factory=lambda: dict(MIN_DELTA_THRESHOLDS))
    last_write_ts: dict[str, float] = field(default_factory=dict)
    last_written_num: dict[str, float] = field(default_factory=dict)

    def should_write(self, sk_path: str, val_num: float | None, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        elapsed = now - self.last_write_ts.get(sk_path, -self.min_interval_sec)

        significant_change = False
        if val_num is not None and sk_path in self.last_written_num and sk_path in self.thresholds:
            if abs(val_num - self.last_written_num[sk_path]) >= self.thresholds[sk_path]:
                significant_change = True

        if elapsed < self.min_interval_sec and not significant_change:
            return False

        self.last_write_ts[sk_path] = now
        if val_num is not None:
            self.last_written_num[sk_path] = val_num
        return True


def setup_logging(log_file: Path, verbosity: int, console_log: bool) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("mqtt_to_sqlite")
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


def init_db(db_path: Path, logger: logging.Logger) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            ts_iso TEXT NOT NULL,
            hour_key TEXT NOT NULL,
            day_key TEXT NOT NULL,
            month_key TEXT NOT NULL,
            topic TEXT NOT NULL,
            sk_path TEXT,
            val_num REAL,
            val_text TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_readings_ts_ms ON readings(ts_ms);")
    conn.commit()
    logger.debug("SQLite bereit: %s", db_path)
    return conn


def build_time_fields(ts_ms: int) -> tuple[str, str, str, str]:
    dt = datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
    ts_iso = dt.isoformat(timespec="seconds")
    hour_key = dt.strftime("%Y-%m-%d %H:00")
    day_key = dt.strftime("%Y-%m-%d")
    month_key = dt.strftime("%Y-%m")
    return ts_iso, hour_key, day_key, month_key


def parse_iso_to_ms(ts_str: str | None) -> int:
    if not ts_str:
        return int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return int(datetime.now(timezone.utc).timestamp() * 1000)


def _to_num_or_text(val: object) -> tuple[float | None, str | None]:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val), None
    return None, json.dumps(val, ensure_ascii=False)


def extract_rows(topic: str, payload_text: str) -> list[tuple[int, str | None, float | None, str | None]]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        data = json.loads(payload_text)
    except json.JSONDecodeError:
        return [(now_ms, None, None, payload_text)]

    if isinstance(data, dict) and isinstance(data.get("updates"), list):
        rows: list[tuple[int, str | None, float | None, str | None]] = []
        for upd in data["updates"]:
            ts_ms = parse_iso_to_ms(upd.get("timestamp"))
            for item in upd.get("values", []):
                path = item.get("path")
                num, txt = _to_num_or_text(item.get("value"))
                rows.append((ts_ms, path, num, txt))
        return rows

    if isinstance(data, dict) and "value" in data:
        ts_ms = int(data["ts_ms"]) if isinstance(data.get("ts_ms"), (int, float)) else now_ms
        num, txt = _to_num_or_text(data["value"])
        path = topic.removeprefix("main/")
        return [(ts_ms, path, num, txt)]

    return [(now_ms, None, None, payload_text)]


def format_value(val_num: float | None, val_text: str | None) -> str:
    if val_num is not None:
        return str(val_num)
    if val_text is not None:
        return val_text
    return "None"


def parse_args() -> AppConfig:
    parser = argparse.ArgumentParser(description="Signal K MQTT zu SQLite Logger")
    parser.add_argument("--host", default=MQTT_HOST, help=f"MQTT Broker Host (Standard: {MQTT_HOST})")
    parser.add_argument("--port", type=int, default=MQTT_PORT, help=f"MQTT Broker Port (Standard: {MQTT_PORT})")
    parser.add_argument("--topic", default=DEFAULT_MQTT_TOPIC, help=f"MQTT Topic (Standard: {DEFAULT_MQTT_TOPIC})")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help=f"SQLite DB-Pfad (Standard: {DEFAULT_DB_PATH})")
    parser.add_argument("--logfile", type=Path, default=DEFAULT_LOG_FILE, help=f"Logdatei (Standard: {DEFAULT_LOG_FILE})")
    parser.add_argument("--console", action="store_true", help="Zusätzlich auf Konsole ausgeben")
    parser.add_argument(
        "--verbosity",
        type=int,
        choices=[0, 1, 2],
        default=1,
        help="Log-Stufe: 0 = Start/Fehler, 1 = DB-Schreibvorgänge, 2 = jedes Paket/Filter",
    )
    args = parser.parse_args()
    return AppConfig(
        mqtt_host=args.host,
        mqtt_port=args.port,
        mqtt_topic=args.topic,
        db_path=args.db,
        log_file=args.logfile,
        console_log=args.console,
        verbosity=args.verbosity,
    )


def main() -> None:
    config = parse_args()
    logger = setup_logging(config.log_file, config.verbosity, config.console_log)
    throttle = ReadingThrottle()

    logger.info(
        "Starte mqtt-to-sqlite -> %s | MQTT %s:%d [%s] | Log=%s (Verbosity=%d)",
        config.db_path,
        config.mqtt_host,
        config.mqtt_port,
        config.mqtt_topic,
        config.log_file,
        config.verbosity,
    )

    conn = init_db(config.db_path, logger)

    def on_connect(
        client: mqtt.Client,
        _userdata: object,
        _flags: object,
        reason_code: object,
        _properties: object = None,
    ) -> None:
        logger.info("MQTT verbunden (%s), abonniere %s", reason_code, config.mqtt_topic)
        client.subscribe(config.mqtt_topic, qos=0)

    def on_disconnect(
        _client: mqtt.Client,
        _userdata: object,
        _disconnect_flags: object,
        reason_code: object,
        _properties: object = None,
    ) -> None:
        logger.warning("MQTT getrennt (%s)", reason_code)

    def on_message(_client: mqtt.Client, _userdata: object, msg: mqtt.MQTTMessage) -> None:
        payload_text = msg.payload.decode("utf-8", errors="replace")
        rows = extract_rows(msg.topic, payload_text)
        logger.debug("MQTT RX [%s]: %d Eintrag/Einträge", msg.topic, len(rows))

        written_items: list[tuple[str, str]] = []
        try:
            for ts_ms, sk_path, val_num, val_text in rows:
                target_path = sk_path or msg.topic
                if not throttle.should_write(target_path, val_num):
                    logger.debug("  übersprungen: %s = %s", target_path, format_value(val_num, val_text))
                    continue

                ts_iso, hour_key, day_key, month_key = build_time_fields(ts_ms)
                conn.execute(
                    """
                    INSERT INTO readings (
                        ts_ms, ts_iso, hour_key, day_key, month_key,
                        topic, sk_path, val_num, val_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ts_ms, ts_iso, hour_key, day_key, month_key, msg.topic, sk_path, val_num, val_text),
                )
                written_items.append((target_path, format_value(val_num, val_text)))

            if written_items:
                conn.commit()
                if config.verbosity >= 1:
                    preview = ", ".join(f"{p}={v}" for p, v in written_items[:6])
                    extra = f" (+{len(written_items) - 6} weitere)" if len(written_items) > 6 else ""
                    logger.info("DB +%d von %s | %s%s", len(written_items), msg.topic, preview, extra)
                for p, v in written_items:
                    logger.debug("  geschrieben: %s = %s", p, v)
        except sqlite3.Error as exc:
            logger.error("SQLite-Fehler bei %s: %s", msg.topic, exc)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.reconnect_delay_set(min_delay=1, max_delay=15)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect(config.mqtt_host, config.mqtt_port, keepalive=60)
    client.loop_start()

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        logger.info("Beendet durch Benutzer (Strg+C).")
    finally:
        client.loop_stop()
        client.disconnect()
        conn.close()


if __name__ == "__main__":
    main()