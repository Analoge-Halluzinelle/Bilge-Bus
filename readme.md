# Bilge-Bus

**Leichtgewichtiger Telemetrie-Bus aus den Tiefen des Maschinenraums – von VE.Direct HEX über MQTT direkt in die SQLite-Datenbank.**

`Bilge-Bus` ist eine Python-Telemetrie-Pipeline zum Auslesen von Victron-Ladereglern über **VE.Direct HEX**, Veröffentlichen als **Signal K MQTT Deltas** und Speichern in **SQLite** (z. B. für Grafana oder eigene Auswertungen).

Entstanden ist das Ganze in Vorbereitung auf die nächste tour mit meinem 4-m-DDR-Anka-Motorboots *Jule* (mit Victron SmartSolar MPPT 75/15, 12V/24V-LiFePO4-Setup, Mosquitto MQTT, Signal K und Grafana), damit man jederzeit weiß, ob die Elektronen noch fleißig nachladen oder schon Meuterei in der Batteriebank herrscht. Lässt sich natürlich ebenso trockenfüßig für Camper, Tiny Houses oder andere Insel-Setups einsetzen.

## Datenfluss

```
Victron SmartSolar (VE.Direct HEX, 19200 Baud)
   │
   ▼  vedirecthex.py
MQTT Broker (127.0.0.1:1883, Topic: main/vessels/self/delta)
   │
   ▼  mqtt_to_sqlite.py (Zeit- & Delta-Schwellwertfilter)
SQLite Datenbank (signalk_main.db, WAL-Modus)
   │
   ▼
Grafana / eigene Auswertungen

```

## Komponenten

* **`vedirecthex.py`**: Fragt relevante VE.Direct-HEX-Register (Spannungen, Ströme, Leistungen, Tageshistorie `0x1050`, Lade-/Laststatus sowie abgeleitete Werte wie `electrical.test.battery.state`) mit Prüfsumme (`0x55`) und Retries ab und sendet Signal-K-kompatible Delta-JSONs an MQTT. Unterstützt `--input solar` und `--input mains` (für Netzteil-Einspeisung).

* **`mqtt_to_sqlite.py`**: Abonniert MQTT-Topics (Standard `main/#`), extrahiert Signal-K-`updates` sowie einfache Value-Payloads, drosselt Schreibzugriffe über Mindestintervall und Delta-Schwellwerte (`MIN_DELTA_THRESHOLDS`) und schreibt in eine SQLite-Tabelle `readings` (inkl. Zeitspalten wie `ts_ms`, `ts_iso`, `hour_key`, `day_key`, `month_key`).

## Installation

Benötigt Python 3 sowie `pyserial` und `paho-mqtt`:

```
pip install pyserial paho-mqtt

```

## Nutzung

### 1. VE.Direct HEX -> MQTT (`vedirecthex.py`)

```
python vedirecthex.py --port COM3 --input solar --verbosity 1

```

Wichtige Optionen:

* `--port`: Serieller Port (z. B. `COM3` unter Windows oder `/dev/ttyUSB0` unter Linux).

* `--input`: `solar` (Standard) oder `mains` (biegt Eingangs-/Ertragspfade auf `electrical.mains.*` um und hängt `-mains` an das Source-Label).

* `--logfile`: Pfad zur rotierenden Logdatei (Standard: `vedirecthex.log` neben dem Skript).

* `--console`: Gibt Logs zusätzlich auf der Konsole aus.

* `--verbosity`: `0` (Start/Fehler), `1` (Zyklus-Zusammenfassung), `2` (Debug/Registerdetails).

### 2. MQTT -> SQLite (`mqtt_to_sqlite.py`)

```
python mqtt_to_sqlite.py --topic "main/#" --db "C:\sk_logger\signalk_main.db" --verbosity 1

```

Wichtige Optionen:

* `--host` / `--port`: MQTT-Broker (Standard: `127.0.0.1:1883`).

* `--topic`: Abonniertes Topic (Standard: `main/#`).

* `--db`: Pfad zur SQLite-Datenbankdatei.

* `--logfile`: Pfad zur rotierenden Logdatei (Standard: `mqtt_to_sqlite.log` neben dem Skript).

* `--console`: Gibt Logs zusätzlich auf der Konsole aus.

* `--verbosity`: `0`, `1` oder `2`.

## Hintergrundbetrieb ohne Fenster (Windows)

Beide Skripte schreiben standardmäßig in rotierende Logdateien (`maxBytes=2 MB`, `backupCount=3`) und lassen sich unter Windows über `pythonw.exe` ohne Konsolenfenster starten:

```
@echo off
cd /d "C:\pfad\zum\repo"
start "" "C:\pfad\zu\pythonw.exe" "C:\pfad\zum\repo\vedirecthex.py" --port COM3 --input solar --verbosity 1
start "" "C:\pfad\zu\pythonw.exe" "C:\pfad\zum\repo\mqtt_to_sqlite.py" --verbosity 1

```

Für Live-Mitlesen im Testbetrieb einfach `--console --verbosity 2` anhängen und mit `python.exe` starten.

## Hinweise & Anpassungen

* **Pfade & Register:** Signal-K-Pfade (`main/vessels/self/delta`, `electrical.*`), Schwellwerte (`MIN_DELTA_THRESHOLDS`) und Register-Fallbacks sind direkt auf mein Setup abgestimmt und können im oberen Teil der Skripte angepasst werden.

* **Ohne Gewähr:** Privates Bastel-/Telemetrie-Projekt aus dem laufenden Betrieb – vor dem Produktiveinsatz am eigenen System kurz gegen eure Regler-Firmware und Pfade prüfen.