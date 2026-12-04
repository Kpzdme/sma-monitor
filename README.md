# SMA Monitor

Ein leichtgewichtiger Python-Monitor, der die Schlusskurse mehrerer Indizes gegen ihre 250-Tage-Linie (Simple Moving Average, SMA250) prüft und bei einem Trendwechsel eine Push-Benachrichtigung via [ntfy](https://ntfy.sh) versendet. Standardmäßig werden der **MSCI World** und der **S&P 500** überwacht.

Entwickelt für SMA-basierte Trendfolgestrategien (z.B. in Kombination mit Leverage-ETFs), bei denen ein systematisches Signal beim Über- bzw. Unterschreiten der 250-Tage-Linie als Ein- bzw. Ausstiegsindikator dient.

Hinweis vorab: Claude hat bei diesem Projekt stark mitgeholfen (AI was used to create this tool).

## Features

- **Kostenlose Datenquelle:** Yahoo Finance via [`yfinance`](https://github.com/ranaroussi/yfinance), kein API-Key erforderlich
- **Mehrere Indizes:** Standardmäßig MSCI World (`^990100-USD-STRD`) und S&P 500 (`^GSPC`), beliebig erweiterbar – jeweils mit eigener SMA-Periode und Hysterese
- **Unabhängige Prüfung:** Fällt der Datenabruf für einen Index aus, werden die übrigen trotzdem geprüft
- **Lokale Kurshistorie:** Ergänzt das begrenzte Yahoo-Datenfenster dauerhaft, sodass der SMA250 auch bei Tickern mit kurzer Yahoo-Historie berechnet werden kann
- **Zweimal tägliche Prüfung:** Mo–Fr um 09:00 und 17:00 Uhr (lokale Zeit) via systemd-Timer
- **Hysterese-Logik:** Konfigurierbare Pufferzone um den SMA zur Vermeidung von Whipsaw-Signalen
- **State-Persistenz:** Benachrichtigung erfolgt ausschließlich beim tatsächlichen Statuswechsel, nicht bei jedem Check
- **Fehler-Notifications:** Auch Datenabruf-Fehler lösen eine ntfy-Warnung aus
- **Hardened systemd-Service:** Restriktive Sandbox-Konfiguration (`ProtectSystem`, `NoNewPrivileges` etc.)

## Funktionsweise

1. Der Timer triggert das Script um 09:00 und 17:00 Uhr (Mo–Fr).
2. Für jeden konfigurierten Index lädt das Script die Schlusskurse via Yahoo Finance (`FETCH_PERIOD`).
3. Die frischen Daten werden mit der lokalen Kurshistorie des Index (`history_<key>.csv`) zusammengeführt. Tage, die Yahoo nicht mehr liefert, bleiben lokal erhalten.
4. Aus den letzten 250 Schlusskursen wird je Index der SMA250 berechnet.
5. Der aktuelle Kurs wird gegen den SMA verglichen, unter Berücksichtigung einer Hysteresezone.
6. Bei einem Statuswechsel (z.B. von "unter SMA250" zu "über SMA250") wird eine Push-Notification gesendet, z.B. „📉 S&P 500: SMA250 UNTERSCHRITTEN“.
7. Der neue Status wird je Index in einer JSON-Datei (`state_<key>.json`) persistiert, sodass keine Doppelbenachrichtigungen entstehen.

## Voraussetzungen

- Linux-System mit systemd (z.B. Debian 12, Ubuntu 22.04/24.04 – auch in einem LXC-Container)
- Python ≥ 3.10
- Netzwerkzugriff auf `query1.finance.yahoo.com`, `fc.yahoo.com` sowie den ntfy-Server
- Ein ntfy-Topic (entweder auf [ntfy.sh](https://ntfy.sh) oder selbst gehostet)
- ntfy-App auf dem Smartphone ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy) / [iOS](https://apps.apple.com/us/app/ntfy/id1625396347) / [F-Droid](https://f-droid.org/packages/io.heckel.ntfy/))

## Installation

### 1. Repository klonen

```bash
git clone https://github.com/Kpzdme/sma-monitor.git
cd sma-monitor
```

### 2. ntfy-Topic konfigurieren

In `sma250_monitor.py` die folgenden Werte anpassen:

```python
NTFY_SERVER = "https://ntfy.sh"  # oder https://ntfy.deine-domain.de bei self-hosted
NTFY_TOPIC = "DEIN_SECRET"  # unbedingt ändern!
```

> **Sicherheitshinweis:** Auf dem öffentlichen ntfy.sh ist der Topic-Name das einzige Geheimnis. Verwende einen langen, zufälligen String, z.B. via `openssl rand -hex 16`. Wer das Topic kennt, kann mitlesen und Nachrichten senden.

### 3. Installation ausführen

```bash
sudo ./install.sh
```

Das Script führt folgende Schritte aus:
- Installation von Python und `python3-venv`
- Anlegen eines unprivilegierten Service-Users `sma250`
- Anlegen des Installationsverzeichnisses unter `/opt/sma250-monitor/`
- Anlegen des Daten-Verzeichnisses unter `/var/lib/sma250-monitor/` (State und Kurshistorie)
- Einrichtung eines Python-venvs und Installation der Abhängigkeiten
- Installation und Aktivierung der systemd-Units

### 4. ntfy-App einrichten

ntfy-App auf dem Smartphone installieren und das Topic abonnieren (gleicher Name wie in der Config).

### 5. Testlauf

```bash
sudo -u sma250 /opt/sma250-monitor/venv/bin/python /opt/sma250-monitor/sma250_monitor.py
```

Beim ersten Lauf wird je Index der Status (`ABOVE` oder `BELOW`) ermittelt und es erfolgt eine initiale Benachrichtigung. Danach erfolgen weitere Benachrichtigungen ausschließlich bei Statuswechseln.

## Konfiguration

Alle Parameter befinden sich im Konfigurationsblock am Anfang von `sma250_monitor.py`.

### Überwachte Indizes

Alle überwachten Indizes stehen in der Liste `INSTRUMENTS`. Jeder Eintrag wird unabhängig geprüft und hat eigenen State und eigene Kurshistorie.

```python
INSTRUMENTS = [
    {
        "key": "msci_world",          # technischer Name, bestimmt die Dateinamen
        "name": "MSCI World",         # Anzeigename in der Benachrichtigung
        "ticker": "^990100-USD-STRD", # Yahoo-Finance-Ticker
        "sma_period": 250,            # SMA-Periode in Handelstagen
        "hysteresis_pct": 1.0,        # Pufferzone in %
    },
    {
        "key": "sp500",
        "name": "S&P 500",
        "ticker": "^GSPC",
        "sma_period": 250,
        "hysteresis_pct": 1.0,
    },
]
```

Weitere Indizes werden durch einen zusätzlichen Eintrag ergänzt, z.B. NASDAQ 100 mit `"key": "ndx", "name": "NASDAQ 100", "ticker": "^NDX"`. Zum Entfernen den Eintrag löschen und die zugehörigen Dateien `state_<key>.json` und `history_<key>.csv` aufräumen.

> **Wichtig:** Der `key` muss eindeutig sein (nur `a-z`, `0-9`, `_`) und sollte nach dem ersten Lauf nicht mehr geändert werden, da State und Historie daran hängen. Wird der `ticker` eines bestehenden Eintrags geändert, müssen dessen State- und Historie-Datei gelöscht werden.

Beispiele für Ticker:

| Ticker | Beschreibung | Notiert in | Bemerkung |
|---|---|---|---|
| `^990100-USD-STRD` | MSCI World Index | USD | **Standard** – reiner Index ohne ETF-Wrapper, kein FX-Rauschen |
| `^GSPC` | S&P 500 Index (Kursindex) | USD | **Standard** – zweiter überwachter Index |
| `^NDX` | NASDAQ 100 Index | USD | Beispiel für weitere Indizes |

> **Hinweis zu EUR-notierten ETFs:** Für die SMA-Signalgenerierung sollte ein USD-notierter Ticker gewählt werden, auch wenn am Ende ein EUR-ETF gehandelt wird. Andernfalls verfälscht der EUR/USD-Wechselkurs das Signal – in Extremphasen (z.B. EUR/USD-Bewegungen 2022) können dadurch falsche Signale entstehen.

### Hysterese (Schwankungspuffer)

Die Hysterese definiert eine prozentuale Pufferzone um den SMA, innerhalb derer kein Signal ausgelöst wird. Sie reduziert Whipsaw-Signale, wenn der Kurs nahe dem SMA oszilliert. Sie wird je Index über `hysteresis_pct` gesetzt:

```python
"hysteresis_pct": 1.0,  # ±1 % um den SMA
```

Beispiele, es ist jedoch theoretisch jeder Wert möglich:

| Wert | Verhalten |
|---|---|
| `0.0` | Kein Puffer – jede Kreuzung löst ein Signal aus (Whipsaw-Risiko hoch) |
| `0.5` | Geringer Puffer – schnelle Reaktion, gelegentliche Fehlsignale |
| `1.0` | Standard – guter Kompromiss zwischen Reaktionsschnelligkeit und Robustheit |
| `2.0` | Konservativ – sehr robust gegen Rauschen, dafür spätere Trigger |

Die Pufferzone ist symmetrisch: Bei einem Wert von `1.0` wird ein `ABOVE`-Signal nur ausgelöst, wenn der Kurs > SMA × 1.01 ist, ein `BELOW`-Signal nur bei Kurs < SMA × 0.99. Dazwischen liegt der Status `NEUTRAL` und es erfolgt keine Statusänderung.

### SMA-Periode

Die Anzahl der Handelstage, über die der Durchschnitt gebildet wird. Sie wird je Index über `sma_period` gesetzt:

```python
"sma_period": 250,
```

Gängige Werte:

| Periode | Verwendung |
|---|---|
| 50 | Kurzfristiger Trend, sehr reaktiv |
| 100 | Mittelfristiger Trend |
| 150 | Quartalstrend |
| **250** | **Langfristiger Trend (Standard)** – entspricht etwa einem Handelsjahr |

### Zeitraum für den Datenabruf

Der Zeitraum, den Yahoo Finance pro Lauf liefern soll.

```python
FETCH_PERIOD = "2y"
```

> **Achtung:** yfinance-Perioden sind **Kalender**-Zeiträume, keine Handelstage. Ein Kalenderjahr entspricht nur ca. 252 Handelstagen; `350d` ergeben z.B. nur ~245 Handelstage. Erlaubte Werte: `1mo`, `3mo`, `6mo`, `1y`, `2y`, `5y`, `10y`, `ytd`, `max`.

Liefert Yahoo für einen Ticker trotzdem weniger Historie als nötig, gleicht die lokale Kurshistorie das aus (siehe unten).

### Lokale Kurshistorie

Bei jedem Lauf werden die abgerufenen Schlusskurse je Index mit `/var/lib/sma250-monitor/history_<key>.csv` zusammengeführt:

- Bei überlappenden Tagen gewinnt der frische Yahoo-Wert (Korrekturen, finaler Schlusskurs statt Intraday-Wert vom 09:00-Lauf).
- Tage, die aus dem Yahoo-Fenster herausfallen, bleiben lokal erhalten.
- Vorgehalten werden `sma_period + HISTORY_BUFFER` Handelstage, ältere Einträge werden verworfen.

```python
HISTORY_BUFFER = 10  # zusätzliche Handelstage über sma_period hinaus
```

**Aufbauphase:** Liefert Yahoo beim ersten Lauf weniger als `sma_period` Handelstage, wird für diesen Index noch kein Signal berechnet. Es erfolgt einmalig eine Info-Benachrichtigung, danach wächst die Historie mit jedem Handelstag, bis genug Daten vorliegen.

Die Historie darf nicht länger als das Yahoo-Fenster unterbrochen werden (Monitor offline), sonst entstehen Lücken. In dem Fall die betroffene `history_<key>.csv` löschen und die Aufbauphase neu durchlaufen.

### Prüfzeitpunkte

Die Cron-ähnlichen Trigger-Zeiten sind in `sma250-monitor.timer` definiert:

```ini
OnCalendar=Mon..Fri 09:00
OnCalendar=Mon..Fri 17:00
```

Beispiele für andere Zeiten:

```ini
# Nur einmal täglich nach Börsenschluss (Xetra schließt 17:30)
OnCalendar=Mon..Fri 18:00

# Nach US-Börsenschluss (NYSE schließt 22:00 MEZ) – sinnvoll für den S&P 500
OnCalendar=Mon..Fri 22:30

# Stündlich während der Handelszeit
OnCalendar=Mon..Fri 09..17:00
```

Das `Mon..Fri` schränkt auf Werktage ein – an Wochenenden wäre die Prüfung sinnlos, da die Börsen geschlossen sind.

Nach Änderung des Timers:
```bash
sudo systemctl daemon-reload
sudo systemctl restart sma250-monitor.timer
```

### ntfy-Authentifizierung (optional)

Bei einem self-hosted ntfy-Server mit Authentifizierung:

```python
NTFY_TOKEN = "tk_xxxxxxxxxxxx"  # Bearer-Token aus ntfy-Konfig
```

Andernfalls leer lassen.

## Bedienung

```bash
# Manueller Testlauf (als Service-User)
sudo -u sma250 /opt/sma250-monitor/venv/bin/python /opt/sma250-monitor/sma250_monitor.py

# Service einmalig manuell triggern
sudo systemctl start sma250-monitor.service

# Timer-Status und nächste Ausführung anzeigen
systemctl status sma250-monitor.timer
systemctl list-timers sma250-monitor.timer

# Logs in Echtzeit verfolgen
journalctl -u sma250-monitor.service -f

# Aktuellen State aller Indizes anzeigen
cat /var/lib/sma250-monitor/state_*.json

# Lokale Kurshistorie eines Index anzeigen
tail /var/lib/sma250-monitor/history_sp500.csv

# State und Historie eines Index zurücksetzen (z.B. nach Ticker-Wechsel)
sudo rm /var/lib/sma250-monitor/state_sp500.json /var/lib/sma250-monitor/history_sp500.csv
```

## Upgrade von der Einzel-Index-Version

Frühere Versionen haben nur den MSCI World überwacht und `state.json` sowie `history.csv` geschrieben. Beim ersten Lauf der neuen Version werden diese Dateien automatisch in `state_msci_world.json` und `history_msci_world.csv` umbenannt (gesteuert über `LEGACY_KEY`). Der MSCI-World-Status bleibt damit erhalten, es gibt keine erneute Aufbauphase und keine doppelte Benachrichtigung. Für den neu hinzugekommenen S&P 500 erfolgt eine initiale Statusmeldung.

Lagen die alten Dateien noch unter `/var/lib/sma200-monitor/`, vorher verschieben:

```bash
sudo mv /var/lib/sma200-monitor/state.json /var/lib/sma200-monitor/history.csv /var/lib/sma250-monitor/
sudo chown sma250:sma250 /var/lib/sma250-monitor/*
```

## Datenquelle

`yfinance` greift auf öffentliche Yahoo-Finance-Endpunkte zu. Die Bibliothek ist nicht offiziell von Yahoo supportet, aber in der Praxis stabil. Bei API-Änderungen seitens Yahoo kann ein Update nötig werden:

```bash
sudo /opt/sma250-monitor/venv/bin/pip install --upgrade yfinance
```

## Sicherheit

Der systemd-Service läuft als unprivilegierter User `sma250` mit restriktiver Sandbox:

- `NoNewPrivileges=true` – kein Privilege Escalation möglich
- `ProtectSystem=strict` – Dateisystem nahezu vollständig read-only
- `ProtectHome=true` – kein Zugriff auf Home-Verzeichnisse
- `ReadWritePaths=/var/lib/sma250-monitor` – schreibender Zugriff nur auf das Daten-Verzeichnis (State + Historie)
- `RestrictAddressFamilies=AF_INET AF_INET6` – nur IPv4/IPv6, keine Unix-Sockets etc.
- `MemoryDenyWriteExecute=true` – keine W^X-Verletzungen möglich

> `DATA_DIR` im Script und `ReadWritePaths` im Service müssen auf dasselbe Verzeichnis zeigen, sonst kann der Service State und Historie nicht speichern.

## Troubleshooting

### Verbindungsfehler "Failed to connect to fc.yahoo.com"

Häufige Ursachen:
- DNS im Container nicht konfiguriert: `cat /etc/resolv.conf` prüfen
- Default-Gateway fehlt: `ip route` prüfen
- IPv6-only-Auflösung ohne IPv6-Konnektivität – ggf. IPv4 erzwingen

### "Aufbauphase: x/250 Handelstage vorhanden"

Kein Fehler: Yahoo liefert für den Ticker weniger Handelstage als `sma_period`. Die lokale Historie wächst mit jedem Handelstag, bis genug Daten vorliegen. Alternativ `FETCH_PERIOD` erhöhen, falls der Ticker mehr Historie hergibt.

### "Read-only file system" bzw. State wird nicht gespeichert

`DATA_DIR` im Script stimmt nicht mit `ReadWritePaths` im systemd-Service überein. Beide müssen auf `/var/lib/sma250-monitor` zeigen.

### Keine Benachrichtigung trotz Kreuzung

- State-Datei prüfen: `cat /var/lib/sma250-monitor/state_<key>.json`
- Liegt der Kurs in der Hysteresezone (Status `NEUTRAL`)? Dann ist das Verhalten korrekt.
- ntfy-Topic in App und Script identisch?

## Disclaimer

Dieses Tool dient ausschließlich der technischen Signalgenerierung und stellt **keine Anlageberatung** dar. Trendfolge-Strategien wie SMA250 sind keine Garantie für positive Renditen und können in Seitwärtsphasen schlechter abschneiden als Buy-and-Hold. Die Nutzung erfolgt auf eigenes Risiko.

## Lizenz

MIT License – siehe [LICENSE](LICENSE).

## Beiträge

Pull Requests sind willkommen. Für größere Änderungen bitte vorher ein Issue eröffnen, um die Idee zu diskutieren.
