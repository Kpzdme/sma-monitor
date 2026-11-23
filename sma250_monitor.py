#!/usr/bin/env python3
"""
SMA250-Monitor für MSCI World
Prüft den aktuellen Kurs gegen die 250-Tage-Linie und sendet bei Statuswechsel
eine Benachrichtigung über ntfy.

Author: Kpzdme
"""

import base64
import json
import logging
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

# ============================================================
# KONFIGURATION
# ============================================================
# Ticker: ^990100-USD-STRD = MSCI World Index direkt in USD (ohne ETF-Wrapper, ohne FX-Rauschen)
# Alternativen:
#   URTH    = iShares MSCI World ETF (NYSE, USD)
#   IWDA.AS = iShares Core MSCI World (Amsterdam, USD)
#   EUNL.DE = iShares Core MSCI World (Xetra, EUR – Achtung: Wechselkurs-Verzerrung)
TICKER = "^990100-USD-STRD"

# ntfy-Konfiguration
# Bei self-hosted ntfy: eigene URL eintragen, z.B. "https://ntfy.dein-domain.de"
NTFY_SERVER = "https://ntfy.sh"
NTFY_TOPIC = "sma-msci-world-DEIN-GEHEIMER-STRING"  # unbedingt anpassen!
NTFY_TOKEN = ""  # nur bei Auth nötig, sonst leer lassen

# SMA-Parameter
SMA_PERIOD = 250          # Anzahl Handelstage für den gleitenden Durchschnitt
HYSTERESIS_PCT = 1.0      # Pufferzone: ±1 % um den SMA → kein Trigger (gegen Whipsaws)

# Datenabruf
# Achtung: yfinance-Perioden sind KALENDER-Zeiträume, keine Handelstage.
# Erlaubt: 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max
FETCH_PERIOD = "2y"

# Lokale Kurshistorie
# Es werden SMA_PERIOD + HISTORY_BUFFER Handelstage vorgehalten. Der Puffer sichert ab,
# dass auch bei Lücken oder einem kürzeren Yahoo-Fenster genug Daten vorhanden sind.
HISTORY_BUFFER = 10

# Persistenz
DATA_DIR = Path("/var/lib/sma200-monitor")
STATE_FILE = DATA_DIR / "state.json"
HISTORY_FILE = DATA_DIR / "history.csv"

# Logging
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)


# ============================================================
# HILFSFUNKTIONEN
# ============================================================
def atomic_write_text(path: Path, content: str) -> None:
    """Schreibt eine Datei atomar (tmp-Datei + rename), damit bei Abbruch nichts korrupt wird."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


# ============================================================
# STATE-HANDLING
# ============================================================
def load_state() -> dict:
    """Lädt den letzten bekannten Status aus der State-Datei."""
    default = {"last_status": "UNKNOWN", "last_check": None, "last_price": None, "last_sma": None}
    if not STATE_FILE.exists():
        return default
    try:
        with STATE_FILE.open("r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log.warning(f"State-Datei konnte nicht gelesen werden: {e}. Starte mit UNKNOWN.")
        return default


def save_state(state: dict) -> None:
    """Speichert den aktuellen Status persistent."""
    atomic_write_text(STATE_FILE, json.dumps(state, indent=2))


# ============================================================
# KURSHISTORIE
# ============================================================
def load_history() -> pd.Series:
    """
    Lädt die lokal gespeicherte Kurshistorie.
    Returns: Series mit Datum (tz-naiv, normalisiert) als Index und Schlusskurs als Wert.
    """
    if not HISTORY_FILE.exists():
        log.info("Keine lokale Kurshistorie vorhanden – wird neu angelegt.")
        return pd.Series(dtype="float64", name="Close")

    try:
        df = pd.read_csv(HISTORY_FILE, parse_dates=["Date"])
        if df.empty:
            return pd.Series(dtype="float64", name="Close")
        series = pd.Series(df["Close"].astype("float64").values,
                           index=pd.DatetimeIndex(df["Date"]), name="Close")
        log.info(f"Lokale Historie geladen: {len(series)} Handelstage "
                 f"({series.index.min().date()} bis {series.index.max().date()})")
        return series
    except Exception as e:
        log.warning(f"Kurshistorie konnte nicht gelesen werden: {e}. Starte mit leerer Historie.")
        return pd.Series(dtype="float64", name="Close")


def save_history(series: pd.Series) -> None:
    """Speichert die Kurshistorie als CSV (Date, Close)."""
    df = pd.DataFrame({"Date": series.index.strftime("%Y-%m-%d"), "Close": series.values})
    atomic_write_text(HISTORY_FILE, df.to_csv(index=False, float_format="%.4f"))


def fetch_from_yahoo(ticker: str) -> pd.Series:
    """
    Ruft die Schlusskurse von Yahoo Finance ab.
    Returns: Series mit tz-naivem, auf den Tag normalisiertem Datumsindex.
    """
    log.info(f"Rufe Kursdaten für {ticker} ab (Zeitraum: {FETCH_PERIOD})...")
    data = yf.Ticker(ticker).history(period=FETCH_PERIOD, interval="1d")

    if data.empty:
        raise RuntimeError(f"Keine Daten für Ticker {ticker} erhalten.")

    closes = data["Close"].dropna()
    # Zeitzonen entfernen und auf reines Datum normalisieren, damit der Abgleich
    # mit der lokalen Historie unabhängig von der Börsen-Zeitzone funktioniert.
    closes.index = pd.DatetimeIndex([ts.date() for ts in closes.index])
    closes = closes[~closes.index.duplicated(keep="last")].sort_index()
    closes.name = "Close"

    log.info(f"Yahoo lieferte {len(closes)} Handelstage "
             f"({closes.index.min().date()} bis {closes.index.max().date()})")
    return closes


def merge_history(stored: pd.Series, fresh: pd.Series, keep: int) -> pd.Series:
    """
    Führt lokale Historie und frische Yahoo-Daten zusammen.
    - Bei überlappenden Tagen gewinnt Yahoo (Korrekturen, finaler Schlusskurs statt Intraday-Wert).
    - Tage, die Yahoo nicht mehr liefert, bleiben aus der lokalen Historie erhalten.
    - Es werden nur die jüngsten `keep` Handelstage behalten.
    """
    if stored.empty:
        merged = fresh.copy()
    else:
        merged = fresh.combine_first(stored)

    merged = merged.dropna().sort_index().tail(keep)
    merged.name = "Close"

    only_local = len(merged.index.difference(fresh.index))
    if only_local:
        log.info(f"{only_local} ältere Handelstage stammen aus der lokalen Historie.")
    return merged


# ============================================================
# BERECHNUNG
# ============================================================
def determine_status(price: float, sma: float, hysteresis_pct: float) -> str:
    """
    Ermittelt den Status unter Berücksichtigung einer Hysteresezone.
    Returns: "ABOVE", "BELOW" oder "NEUTRAL" (innerhalb der Pufferzone)
    """
    upper_bound = sma * (1 + hysteresis_pct / 100)
    lower_bound = sma * (1 - hysteresis_pct / 100)

    if price > upper_bound:
        return "ABOVE"
    elif price < lower_bound:
        return "BELOW"
    else:
        return "NEUTRAL"


# ============================================================
# BENACHRICHTIGUNG
# ============================================================
def send_ntfy_notification(title: str, message: str, priority: str = "default", tags: str = "") -> None:
    """Sendet eine Push-Notification über ntfy."""
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}"

    # HTTP-Header müssen latin-1-kompatibel sein. Für Unicode-Titel (z.B. Emojis)
    # nutzt ntfy RFC 2047 Encoded-Word-Syntax: =?UTF-8?B?<base64>?=
    title_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
    encoded_title = f"=?UTF-8?B?{title_b64}?="

    headers = {
        "Title": encoded_title,
        "Priority": priority,
        "Tags": tags,
    }
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"

    try:
        response = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=10)
        response.raise_for_status()
        log.info(f"ntfy-Benachrichtigung gesendet: {title}")
    except requests.RequestException as e:
        log.error(f"ntfy-Benachrichtigung fehlgeschlagen: {e}")


# ============================================================
# HAUPTLOGIK
# ============================================================
def main() -> int:
    label = f"SMA{SMA_PERIOD}"
    keep = SMA_PERIOD + HISTORY_BUFFER

    # 1. Daten abrufen
    try:
        fresh = fetch_from_yahoo(TICKER)
    except Exception as e:
        log.error(f"Datenabruf fehlgeschlagen: {e}")
        send_ntfy_notification(
            title=f"⚠️ {label}-Monitor: Fehler",
            message=f"Datenabruf für {TICKER} fehlgeschlagen:\n{e}",
            priority="high",
            tags="warning",
        )
        return 1

    # 2. Mit lokaler Historie zusammenführen und speichern
    stored = load_history()
    closes = merge_history(stored, fresh, keep)
    try:
        save_history(closes)
    except OSError as e:
        log.error(f"Kurshistorie konnte nicht gespeichert werden: {e}")

    state = load_state()

    # 3. Aufbauphase: noch nicht genug Handelstage für den SMA
    if len(closes) < SMA_PERIOD:
        missing = SMA_PERIOD - len(closes)
        log.warning(f"Aufbauphase: {len(closes)}/{SMA_PERIOD} Handelstage vorhanden, "
                    f"es fehlen noch {missing}. Kein Signal berechnet.")
        if not state.get("bootstrap_notified"):
            send_ntfy_notification(
                title=f"ℹ️ {label}-Monitor: Aufbauphase",
                message=(
                    f"Für den {label} werden {SMA_PERIOD} Handelstage benötigt, "
                    f"aktuell liegen {len(closes)} vor.\n"
                    f"Die Historie wird täglich ergänzt – Signale voraussichtlich "
                    f"in ca. {missing} Handelstagen."
                ),
                priority="low",
                tags="hourglass",
            )
            state["bootstrap_notified"] = True
            save_state(state)
        return 0

    # 4. SMA berechnen (Simple Moving Average über die letzten SMA_PERIOD Handelstage)
    price = float(closes.iloc[-1])
    sma = float(closes.rolling(window=SMA_PERIOD).mean().iloc[-1])
    log.info(f"Aktueller Kurs: {price:.2f} | {label}: {sma:.2f} | Basis: {len(closes)} Handelstage")

    current_status = determine_status(price, sma, HYSTERESIS_PCT)
    deviation_pct = (price - sma) / sma * 100
    last_status = state.get("last_status", "UNKNOWN")

    log.info(f"Status: aktuell={current_status} | vorher={last_status} | Abweichung={deviation_pct:+.2f}%")

    # 5. Statuswechsel-Logik:
    # Trigger nur bei Wechsel ABOVE <-> BELOW (bzw. erstmalig aus UNKNOWN)
    # NEUTRAL wird als Zwischenzustand ignoriert (keine Benachrichtigung, kein State-Update)
    status_changed = current_status in ("ABOVE", "BELOW") and current_status != last_status

    if status_changed:
        if current_status == "ABOVE":
            title = f"📈 MSCI World: {label} ÜBERSCHRITTEN"
            direction = "überschritten"
            action = "Einstieg in Leverage-ETF erwägen."
            tags = "chart_with_upwards_trend,green_circle"
        else:
            title = f"📉 MSCI World: {label} UNTERSCHRITTEN"
            direction = "unterschritten"
            action = "Ausstieg aus Leverage-ETF erwägen."
            tags = "chart_with_downwards_trend,red_circle"

        message = (
            f"Der MSCI World hat die {SMA_PERIOD}-Tage-Linie {direction}.\n\n"
            f"Kurs: {price:.2f}\n"
            f"{label}: {sma:.2f}\n"
            f"Abweichung: {deviation_pct:+.2f} %\n\n"
            f"→ Signal: {action}"
        )
        send_ntfy_notification(title=title, message=message, priority="high", tags=tags)

    # 6. State aktualisieren (nur bei klaren Zuständen, NEUTRAL ignorieren)
    if current_status in ("ABOVE", "BELOW"):
        state.update({
            "last_status": current_status,
            "last_check": datetime.now(timezone.utc).isoformat(),
            "last_price": round(price, 2),
            "last_sma": round(sma, 2),
            "last_deviation_pct": round(deviation_pct, 2),
            "sma_period": SMA_PERIOD,
        })
        save_state(state)

    return 0


if __name__ == "__main__":
    sys.exit(main())
