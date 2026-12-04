#!/usr/bin/env python3
"""
SMA-Monitor für mehrere Indizes (Standard: MSCI World und S&P 500, jeweils SMA250)
Prüft den aktuellen Kurs jedes konfigurierten Index gegen seinen gleitenden Durchschnitt
und sendet bei Statuswechsel eine Benachrichtigung über ntfy.
 
Da Yahoo Finance für manche Ticker nur eine begrenzte Historie liefert, führt das
Script je Index eine lokale Kurshistorie (CSV) und ergänzt sie bei jedem Lauf um die
frisch abgerufenen Daten. Tage, die aus dem Yahoo-Fenster herausfallen, bleiben lokal erhalten.
 
Author: Dominik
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
# Überwachte Indizes. Jeder Eintrag wird unabhängig geprüft und hat eigenen State
# und eigene Kurshistorie. Ein Fehler bei einem Index blockiert die anderen nicht.
#
#   key             Eindeutiger technischer Name (nur a-z, 0-9, _), bestimmt die Dateinamen
#   name            Anzeigename in den Benachrichtigungen
#   ticker          Yahoo-Finance-Ticker
#   sma_period      Anzahl Handelstage für den gleitenden Durchschnitt
#   hysteresis_pct  Pufferzone in % um den SMA (gegen Whipsaw-Signale)
#
# Ticker-Hinweise:
#   ^990100-USD-STRD = MSCI World Index in USD (ohne ETF-Wrapper, ohne FX-Rauschen)
#   ^GSPC            = S&P 500 Index (Kursindex, USD)
#   ^NDX             = NASDAQ 100 Index (USD)
#   URTH             = iShares MSCI World ETF (NYSE, USD)
INSTRUMENTS = [
    {
        "key": "msci_world",
        "name": "MSCI World",
        "ticker": "^990100-USD-STRD",
        "sma_period": 250,
        "hysteresis_pct": 1.0,
    },
    {
        "key": "sp500",
        "name": "S&P 500",
        "ticker": "^GSPC",
        "sma_period": 250,
        "hysteresis_pct": 1.0,
    },
]
 
# ntfy-Konfiguration
# Bei self-hosted ntfy: eigene URL eintragen, z.B. "https://ntfy.dein-domain.de"
NTFY_SERVER = "https://ntfy.sh"
NTFY_TOPIC = "DEIN_SECRET"  # unbedingt anpassen!
NTFY_TOKEN = ""  # nur bei Auth nötig, sonst leer lassen
 
# Datenabruf
# Achtung: yfinance-Perioden sind KALENDER-Zeiträume, keine Handelstage.
# Erlaubt: 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max
FETCH_PERIOD = "2y"
 
# Lokale Kurshistorie
# Je Index werden sma_period + HISTORY_BUFFER Handelstage vorgehalten.
HISTORY_BUFFER = 10
 
# Persistenz: je Index state_<key>.json und history_<key>.csv
DATA_DIR = Path("/var/lib/sma250-monitor")  # muss zu ReadWritePaths im systemd-Service passen
 
# Migration aus der Einzel-Index-Version: state.json/history.csv gehörten zu diesem Key
# und werden beim ersten Lauf umbenannt, damit keine neue Aufbauphase nötig ist.
LEGACY_KEY = "msci_world"
 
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
 
 
def state_file(key: str) -> Path:
    return DATA_DIR / f"state_{key}.json"
 
 
def history_file(key: str) -> Path:
    return DATA_DIR / f"history_{key}.csv"
 
 
def migrate_legacy_files() -> None:
    """Übernimmt state.json/history.csv der Einzel-Index-Version für LEGACY_KEY."""
    for old, new in (
        (DATA_DIR / "state.json", state_file(LEGACY_KEY)),
        (DATA_DIR / "history.csv", history_file(LEGACY_KEY)),
    ):
        if old.exists() and not new.exists():
            try:
                os.replace(old, new)
                log.info(f"Migration: {old.name} → {new.name}")
            except OSError as e:
                log.warning(f"Migration von {old.name} fehlgeschlagen: {e}")
 
 
# ============================================================
# STATE-HANDLING
# ============================================================
def load_state(key: str) -> dict:
    """Lädt den letzten bekannten Status eines Index."""
    default = {"last_status": "UNKNOWN", "last_check": None, "last_price": None, "last_sma": None}
    path = state_file(key)
    if not path.exists():
        return default
    try:
        with path.open("r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log.warning(f"[{key}] State-Datei konnte nicht gelesen werden: {e}. Starte mit UNKNOWN.")
        return default
 
 
def save_state(key: str, state: dict) -> None:
    """Speichert den aktuellen Status eines Index persistent."""
    atomic_write_text(state_file(key), json.dumps(state, indent=2))
 
 
# ============================================================
# KURSHISTORIE
# ============================================================
def load_history(key: str) -> pd.Series:
    """
    Lädt die lokal gespeicherte Kurshistorie eines Index.
    Returns: Series mit Datum (tz-naiv, normalisiert) als Index und Schlusskurs als Wert.
    """
    path = history_file(key)
    if not path.exists():
        log.info(f"[{key}] Keine lokale Kurshistorie vorhanden – wird neu angelegt.")
        return pd.Series(dtype="float64", name="Close")
 
    try:
        df = pd.read_csv(path, parse_dates=["Date"])
        if df.empty:
            return pd.Series(dtype="float64", name="Close")
        series = pd.Series(df["Close"].astype("float64").values,
                           index=pd.DatetimeIndex(df["Date"]), name="Close")
        log.info(f"[{key}] Lokale Historie geladen: {len(series)} Handelstage "
                 f"({series.index.min().date()} bis {series.index.max().date()})")
        return series
    except Exception as e:
        log.warning(f"[{key}] Kurshistorie konnte nicht gelesen werden: {e}. Starte mit leerer Historie.")
        return pd.Series(dtype="float64", name="Close")
 
 
def save_history(key: str, series: pd.Series) -> None:
    """Speichert die Kurshistorie eines Index als CSV (Date, Close)."""
    df = pd.DataFrame({"Date": series.index.strftime("%Y-%m-%d"), "Close": series.values})
    atomic_write_text(history_file(key), df.to_csv(index=False, float_format="%.4f"))
 
 
def fetch_from_yahoo(key: str, ticker: str) -> pd.Series:
    """
    Ruft die Schlusskurse von Yahoo Finance ab.
    Returns: Series mit tz-naivem, auf den Tag normalisiertem Datumsindex.
    """
    log.info(f"[{key}] Rufe Kursdaten für {ticker} ab (Zeitraum: {FETCH_PERIOD})...")
    data = yf.Ticker(ticker).history(period=FETCH_PERIOD, interval="1d")
 
    if data.empty:
        raise RuntimeError(f"Keine Daten für Ticker {ticker} erhalten.")
 
    closes = data["Close"].dropna()
    # Zeitzonen entfernen und auf reines Datum normalisieren, damit der Abgleich
    # mit der lokalen Historie unabhängig von der Börsen-Zeitzone funktioniert.
    closes.index = pd.DatetimeIndex([ts.date() for ts in closes.index])
    closes = closes[~closes.index.duplicated(keep="last")].sort_index()
    closes.name = "Close"
 
    log.info(f"[{key}] Yahoo lieferte {len(closes)} Handelstage "
             f"({closes.index.min().date()} bis {closes.index.max().date()})")
    return closes
 
 
def merge_history(key: str, stored: pd.Series, fresh: pd.Series, keep: int) -> pd.Series:
    """
    Führt lokale Historie und frische Yahoo-Daten zusammen.
    - Bei überlappenden Tagen gewinnt Yahoo (Korrekturen, finaler Schlusskurs statt Intraday-Wert).
    - Tage, die Yahoo nicht mehr liefert, bleiben aus der lokalen Historie erhalten.
    - Es werden nur die jüngsten `keep` Handelstage behalten.
    """
    merged = fresh.copy() if stored.empty else fresh.combine_first(stored)
    merged = merged.dropna().sort_index().tail(keep)
    merged.name = "Close"
 
    only_local = len(merged.index.difference(fresh.index))
    if only_local:
        log.info(f"[{key}] {only_local} ältere Handelstage stammen aus der lokalen Historie.")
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
# PRÜFUNG EINES INDEX
# ============================================================
def check_instrument(inst: dict) -> bool:
    """
    Prüft einen Index und benachrichtigt bei Statuswechsel.
    Returns: True bei Erfolg (inkl. Aufbauphase), False bei Fehler.
    """
    key = inst["key"]
    name = inst["name"]
    ticker = inst["ticker"]
    period = inst["sma_period"]
    hysteresis = inst["hysteresis_pct"]
    label = f"SMA{period}"
 
    # 1. Daten abrufen
    try:
        fresh = fetch_from_yahoo(key, ticker)
    except Exception as e:
        log.error(f"[{key}] Datenabruf fehlgeschlagen: {e}")
        send_ntfy_notification(
            title=f"⚠️ {name} {label}: Fehler",
            message=f"Datenabruf für {name} ({ticker}) fehlgeschlagen:\n{e}",
            priority="high",
            tags="warning",
        )
        return False
 
    # 2. Mit lokaler Historie zusammenführen und speichern
    closes = merge_history(key, load_history(key), fresh, period + HISTORY_BUFFER)
    try:
        save_history(key, closes)
    except OSError as e:
        log.error(f"[{key}] Kurshistorie konnte nicht gespeichert werden: {e}")
 
    state = load_state(key)
 
    # 3. Aufbauphase: noch nicht genug Handelstage für den SMA
    if len(closes) < period:
        missing = period - len(closes)
        log.warning(f"[{key}] Aufbauphase: {len(closes)}/{period} Handelstage vorhanden, "
                    f"es fehlen noch {missing}. Kein Signal berechnet.")
        if not state.get("bootstrap_notified"):
            send_ntfy_notification(
                title=f"ℹ️ {name} {label}: Aufbauphase",
                message=(
                    f"Für den {label} des {name} werden {period} Handelstage benötigt, "
                    f"aktuell liegen {len(closes)} vor.\n"
                    f"Die Historie wird täglich ergänzt – Signale voraussichtlich "
                    f"in ca. {missing} Handelstagen."
                ),
                priority="low",
                tags="hourglass",
            )
            state["bootstrap_notified"] = True
            save_state(key, state)
        return True
 
    # 4. SMA berechnen (Simple Moving Average über die letzten `period` Handelstage)
    price = float(closes.iloc[-1])
    sma = float(closes.rolling(window=period).mean().iloc[-1])
    current_status = determine_status(price, sma, hysteresis)
    deviation_pct = (price - sma) / sma * 100
    last_status = state.get("last_status", "UNKNOWN")
 
    log.info(f"[{key}] Kurs: {price:.2f} | {label}: {sma:.2f} | Abweichung: {deviation_pct:+.2f}% "
             f"| Status: {current_status} (vorher {last_status})")
 
    # 5. Statuswechsel-Logik:
    # Trigger nur bei Wechsel ABOVE <-> BELOW (bzw. erstmalig aus UNKNOWN)
    # NEUTRAL wird als Zwischenzustand ignoriert (keine Benachrichtigung, kein State-Update)
    if current_status in ("ABOVE", "BELOW") and current_status != last_status:
        if current_status == "ABOVE":
            title = f"📈 {name}: {label} ÜBERSCHRITTEN"
            direction = "überschritten"
            action = "Einstieg in Leverage-ETF erwägen."
            tags = "chart_with_upwards_trend,green_circle"
        else:
            title = f"📉 {name}: {label} UNTERSCHRITTEN"
            direction = "unterschritten"
            action = "Ausstieg aus Leverage-ETF erwägen."
            tags = "chart_with_downwards_trend,red_circle"
 
        message = (
            f"Der {name} hat die {period}-Tage-Linie {direction}.\n\n"
            f"Kurs: {price:.2f}\n"
            f"{label}: {sma:.2f}\n"
            f"Abweichung: {deviation_pct:+.2f} %\n\n"
            f"→ Signal: {action}"
        )
        send_ntfy_notification(title=title, message=message, priority="high", tags=tags)
 
    # 6. State aktualisieren (nur bei klaren Zuständen, NEUTRAL ignorieren)
    if current_status in ("ABOVE", "BELOW"):
        state.update({
            "ticker": ticker,
            "last_status": current_status,
            "last_check": datetime.now(timezone.utc).isoformat(),
            "last_price": round(price, 2),
            "last_sma": round(sma, 2),
            "last_deviation_pct": round(deviation_pct, 2),
            "sma_period": period,
        })
        save_state(key, state)
 
    return True
 
 
# ============================================================
# HAUPTLOGIK
# ============================================================
def main() -> int:
    migrate_legacy_files()
 
    failures = 0
    for inst in INSTRUMENTS:
        try:
            if not check_instrument(inst):
                failures += 1
        except Exception as e:  # unerwarteter Fehler soll die übrigen Indizes nicht blockieren
            failures += 1
            log.exception(f"[{inst.get('key', '?')}] Unerwarteter Fehler: {e}")
 
    return 1 if failures else 0
 
 
if __name__ == "__main__":
    sys.exit(main())
