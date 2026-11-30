"""Krypto-Steuerrechner (Deutschland) für Bitpanda-Transaktions-CSVs.

- Private Veräußerungsgeschäfte (§23 EStG) nach FIFO, steuerfrei nach > 1 Jahr Haltedauer
- Staking-Rewards als sonstige Einkünfte (§22 Nr. 3 EStG)
- Boni/Airdrops als Zufluss zum Marktwert (separat ausgewiesen)
- Fiat-Gutschriften (z.B. Zinsen) als Hinweis für Anlage KAP

Aufruf:  python main.py [--csv DATEI] [--jahr JJJJ] [--log DATEI] [--export DATEI] [-v]
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------
BASIS_ORDNER = Path(__file__).resolve().parent
DATEN_ORDNER = BASIS_ORDNER / "daten"
LOG_ORDNER = BASIS_ORDNER / "logs"
ZEITZONE = "Europe/Berlin"

ZERO = Decimal("0")
CENT = Decimal("0.01")

# Assets, die wie Fiat behandelt und komplett ignoriert werden (Bitpanda Cash Plus)
IGNORIERTE_ASSETS = {"BCPEUR"}
# Ausgehende Transfers dieser Assets ohne Staking-Partner sind Gebühren
# (Bezahlen mit Krypto = Veräußerung zum Marktwert)
GEBUEHREN_ASSETS = {"VSN"}
# Token-Migrationen (alt -> neu): Anschaffungsdatum und -kosten werden übernommen
MIGRATIONEN = {"BEST": "VSN"}
# Max. Zeitabstand zwischen zusammengehörigen Buchungen (Stake, Migration)
PAAR_TOLERANZ = pd.Timedelta(seconds=5)

FREIGRENZE_22 = Decimal("256")

# Freigrenze für private Veräußerungsgeschäfte (wurden im laufe der Jahre angepasst)
def freigrenze_23(jahr: int) -> Decimal:
    return Decimal("600") if jahr <= 2023 else Decimal("1000")


logger = logging.getLogger("krypto_steuer")


# ---------------------------------------------------------------------------
# Datenstrukturen
# ---------------------------------------------------------------------------
@dataclass
class Lot:
    asset: str
    timestamp: pd.Timestamp
    qty: Decimal
    kosten: Decimal          # Anschaffungskosten des (Rest-)Lots in EUR
    herkunft: str            # z.B. "buy T1ee...", "reward", "airdrop"


@dataclass
class Teilentnahme:
    qty: Decimal
    kosten: Decimal
    lot: Lot | None          # None = Fehlbestand (kein Lot vorhanden)


@dataclass
class Jahresergebnis:
    gewinn_stpfl: Decimal = ZERO
    verlust_stpfl: Decimal = ZERO
    gewinn_frei: Decimal = ZERO
    verlust_frei: Decimal = ZERO
    staking: Decimal = ZERO
    boni: Decimal = ZERO
    boni_je_asset: dict = field(default_factory=lambda: defaultdict(Decimal)) # Python eigene Logik um sicherzustellen, dass jeder neue Key automatisch auf Decimal(0) gesetzt wird
    gebuehren_krypto: Decimal = ZERO
    fiat_gutschriften: Decimal = ZERO
    warnungen: int = 0


# ---------------------------------------------------------------------------
# Einlesen
# ---------------------------------------------------------------------------
def to_decimal_or_zero(x) -> Decimal:
    if pd.isna(x):
        return ZERO
    s = str(x).strip()
    if s == "" or s in {"-", "--"}:
        return ZERO
    return Decimal(s.replace(",", "."))


def finde_csv(pfad: str | None) -> Path:
    if pfad:
        p = Path(pfad)
        if not p.is_file():
            raise FileNotFoundError(f"CSV-Datei '{p}' nicht gefunden.")
        return p
    dateien = sorted(DATEN_ORDNER.glob("*.csv"))
    if not dateien:
        raise FileNotFoundError(f"Keine CSV-Datei im Ordner '{DATEN_ORDNER}' gefunden.")
    if len(dateien) > 1:
        namen = ", ".join(d.name for d in dateien)
        raise ValueError(f"Mehr als eine CSV-Datei in '{DATEN_ORDNER}': {namen}. Bitte --csv angeben.")
    return dateien[0]


def lade_transaktionen(csv_datei: Path) -> pd.DataFrame:
    logger.info("Lade Datei: %s", csv_datei)
    # Original-Exporte von Bitpanda haben Infozeilen über dem Header -> überspringen
    with open(csv_datei, encoding="utf-8-sig") as f:
        zeilen = f.readlines()
    header_idx = next((i for i, z in enumerate(zeilen) if "Transaction ID" in z), None)
    if header_idx is None:
        raise ValueError("Keine Headerzeile mit 'Transaction ID' in der CSV gefunden.")

    dec_spalten = ["Amount Asset", "Asset market price", "Amount Fiat", "Fee"]
    df = pd.read_csv(
        csv_datei,
        encoding="utf-8-sig",
        skiprows=header_idx,
        converters={s: to_decimal_or_zero for s in dec_spalten},
    )
    return df


def prepare_daten(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [col.strip().lower().replace(" ", "_") for col in df.columns]
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert(ZEITZONE)
    df["asset_class"] = df["asset_class"].fillna("")
    df = df.sort_values("timestamp", kind="stable").reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# Paarbildung (Staking-Umbuchungen, Migrationen)
# ---------------------------------------------------------------------------
def finde_paare(df: pd.DataFrame) -> tuple[set[int], dict[int, int]]:
    """Liefert (neutrale Zeilen-Indizes, Migrationen {out_idx: in_idx})."""
    neutral: set[int] = set()
    migrationen: dict[int, int] = {}

    ist_out = (df["transaction_type"] == "transfer") & (df["in/out"] == "outgoing")
    stakes = df[df["transaction_type"] == "transfer(stake)"]
    transfers_in = df[(df["transaction_type"] == "transfer") & (df["in/out"] == "incoming")]

    for idx, row in df[ist_out].iterrows():
        # 1) Umbuchung ins Staking: gleiches Asset, gleiche Menge, ~gleicher Zeitpunkt
        kandidaten = stakes[
            (stakes["asset"] == row["asset"])
            & (stakes["amount_asset"] == row["amount_asset"])
            & ((stakes["timestamp"] - row["timestamp"]).abs() <= PAAR_TOLERANZ)
            & (~stakes.index.isin(neutral))
        ]
        if not kandidaten.empty:
            neutral.update({idx, kandidaten.index[0]})
            continue
        # 2) Token-Migration
        ziel = MIGRATIONEN.get(row["asset"])
        if ziel:
            kandidaten = transfers_in[
                (transfers_in["asset"] == ziel)
                & ((transfers_in["timestamp"] - row["timestamp"]).abs() <= PAAR_TOLERANZ)
                & (~transfers_in.index.isin(migrationen.values()))
            ]
            if not kandidaten.empty:
                migrationen[idx] = kandidaten.index[0]
    return neutral, migrationen


# ---------------------------------------------------------------------------
# Berechnung
# ---------------------------------------------------------------------------
class Rechner:
    def __init__(self) -> None:
        self.queues: dict[str, deque[Lot]] = defaultdict(deque) # Queue pro Asset (FIFO)
        self.ergebnisse: dict[int, Jahresergebnis] = defaultdict(Jahresergebnis) # ein Eintrag pro Jahr
        self.zuordnungen: list[dict] = []   # Einzelaufstellung aller Einzelbuchungen für Export

    # -- Hilfsfunktionen ----------------------------------------------------
    def warnung(self, jahr: int, text: str) -> None:
        self.ergebnisse[jahr].warnungen += 1
        logger.warning(text)

    def zugang(self, row: dict, herkunft: str) -> None:
        lot = Lot(row["asset"], row["timestamp"], row["amount_asset"], row["amount_fiat"], herkunft)
        if lot.qty <= ZERO:
            return
        self.queues[lot.asset].append(lot)
        logger.debug("  Zugang %s %s (%s EUR) [%s]", lot.qty, lot.asset, lot.kosten, herkunft)

    def entnehme(self, asset: str, qty: Decimal) -> list[Teilentnahme]:
        """FIFO-Entnahme. Fehlbestand wird als Teilentnahme mit lot=None zurückgegeben."""
        teile: list[Teilentnahme] = []
        queue = self.queues[asset]
        while qty > ZERO and queue:
            lot = queue[0]
            # wenn lot kleiner als qty, dann ganze Lot entnehmen, Rest qty weiter entnehmen
            if lot.qty <= qty:
                teile.append(Teilentnahme(lot.qty, lot.kosten, lot))
                qty -= lot.qty
                queue.popleft()
            # wenn lot größer als qty, dann nur Teilentnahme, Rest bleibt im Lot
            else:
                kosten = lot.kosten * qty / lot.qty
                teile.append(Teilentnahme(qty, kosten, lot))
                lot.qty -= qty
                lot.kosten -= kosten
                qty = ZERO
        if qty > ZERO:
            teile.append(Teilentnahme(qty, ZERO, None))
        return teile

    @staticmethod
    def ist_steuerfrei(kauf: pd.Timestamp, verkauf: pd.Timestamp) -> bool:
        # Haltefrist nach Kalendertagen: frei, wenn Verkaufstag > Kauftag + 1 Jahr
        return verkauf.normalize() > kauf.normalize() + pd.DateOffset(years=1)

    def veraeussere(self, row: dict, art: str) -> None:
        """Verkauf oder Bezahlen mit Krypto: Gewinn = anteiliger Erlös - anteilige Kosten."""
        asset, menge, erloes = row["asset"], row["amount_asset"], row["amount_fiat"]
        ts = row["timestamp"]
        jahr = ts.year
        erg = self.ergebnisse[jahr]
        logger.debug("%s %s: %s %s fuer %s EUR [%s]", art, ts.date(), menge, asset, erloes,
                     row["transaction_id"])
        if menge <= ZERO:
            return

        # kriegt die einzelnen Teilentnahmen-Objekte
        for teil in self.entnehme(asset, menge):
            # gesamterlös mal anteiliger Menge / Gesamtmenge = anteiliger Erlös
            erloes_teil = erloes * teil.qty / menge
            # Gewinn = anteiliger Erlös - anteilige Kosten
            gewinn = erloes_teil - teil.kosten
            if teil.lot is None:
                self.warnung(jahr, f"Fehlbestand: {teil.qty} {asset} am {ts.date()} ohne "
                                   f"Anschaffung -> Kosten 0, steuerpflichtig gebucht")
                frei = False
                kauf_datum = ""
            else:
                frei = self.ist_steuerfrei(teil.lot.timestamp, ts)
                kauf_datum = teil.lot.timestamp.date().isoformat()

            # Gewinne/Verluste in die Jahresergebnisse eintragen
            if frei:
                if gewinn >= ZERO:
                    erg.gewinn_frei += gewinn
                else:
                    erg.verlust_frei -= gewinn
            else:
                if gewinn >= ZERO:
                    erg.gewinn_stpfl += gewinn
                else:
                    erg.verlust_stpfl -= gewinn

            logger.debug("  Lot %s (%s): %s %s, Erloes %.2f, Kosten %.2f, Ergebnis %.2f, %s",
                         kauf_datum or "-", teil.lot.herkunft if teil.lot else "Fehlbestand",
                         teil.qty, asset, erloes_teil, teil.kosten, gewinn,
                         "steuerfrei" if frei else "steuerpflichtig")
            self.zuordnungen.append({
                "jahr": jahr,
                "art": art,
                "transaction_id": row["transaction_id"],
                "asset": asset,
                "menge": teil.qty,
                "kaufdatum": kauf_datum,
                "verkaufsdatum": ts.date().isoformat(),
                "erloes_eur": round(erloes_teil, 2),
                "kosten_eur": round(teil.kosten, 2),
                "gewinn_eur": round(gewinn, 2),
                "steuerfrei": "ja" if frei else "nein",
                "herkunft_lot": teil.lot.herkunft if teil.lot else "Fehlbestand",
            })

    def abgang_neutral(self, asset: str, qty: Decimal, ts: pd.Timestamp, grund: str) -> None:
        if qty <= ZERO:
            return
        teile = self.entnehme(asset, qty)
        logger.debug("  Neutraler Abgang %s %s (%s)", qty, asset, grund)
        fehl = sum((t.qty for t in teile if t.lot is None), ZERO)
        if fehl > ZERO:
            self.warnung(ts.year, f"Fehlbestand bei neutralem Abgang: {fehl} {asset} am {ts.date()} ({grund})")

    def migriere(self, out_row: dict, in_row: dict) -> None:
        alt, neu = out_row["asset"], in_row["asset"]
        menge_alt, menge_neu = out_row["amount_asset"], in_row["amount_asset"]
        ts = out_row["timestamp"]
        faktor = menge_neu / menge_alt
        logger.info("Token-Migration %s: %s %s -> %s %s (Faktor %.6f), Anschaffungsdaten werden uebernommen",
                    ts.date(), menge_alt, alt, menge_neu, neu, faktor)
        neue_lots = []
        for teil in self.entnehme(alt, menge_alt):
            if teil.lot is None:
                self.warnung(ts.year, f"Migration: Fehlbestand {teil.qty} {alt} -> mit Kosten 0 uebernommen")
                neue_lots.append(Lot(neu, ts, teil.qty * faktor, ZERO, f"Migration {alt} (Fehlbestand)"))
            else:
                neue_lots.append(Lot(neu, teil.lot.timestamp, teil.qty * faktor, teil.kosten,
                                     f"Migration {alt} ({teil.lot.herkunft})"))
        # chronologisch einsortieren, damit FIFO nach Anschaffungsdatum stimmt
        alle = list(self.queues[neu]) + neue_lots
        self.queues[neu] = deque(sorted(alle, key=lambda l: l.timestamp))

    # -- Hauptschleife ------------------------------------------------------
    def verarbeite(self, df: pd.DataFrame) -> None:
        # Staking und Migrationen finden und als neutral markieren, damit sie nicht doppelt verbucht werden
        neutral, migrationen = finde_paare(df)
        migration_ziele = set(migrationen.values())
        aktuelles_jahr = None

        for idx, row in zip(df.index, df.to_dict("records")): # durch records wird pro Zeile ein dict erzeugt, das die Spaltennamen als Keys hat 
            ts = row["timestamp"]
            if aktuelles_jahr is not None and ts.year != aktuelles_jahr:
                self.log_bestand(aktuelles_jahr)
            aktuelles_jahr = ts.year

            typ, richtung = row["transaction_type"], row["in/out"]
            asset, klasse = row["asset"], row["asset_class"]
            erg = self.ergebnisse[ts.year] # jahresergebnis für das aktuelle Jahr laden oder anlegen wenn nicht vorhanden

            # vorher ermittelte neutrale Zeilen und Migrationen überspringen
            if asset in IGNORIERTE_ASSETS or idx in neutral or idx in migration_ziele:
                continue

            if klasse == "Fiat":
                if typ == "transfer" and richtung == "incoming":
                    erg.fiat_gutschriften += row["amount_fiat"]
                continue  # Fiat-Ein-/Auszahlungen sind steuerlich irrelevant

            if klasse != "Cryptocurrency":
                self.warnung(ts.year, f"Unbekannte Assetklasse '{klasse}' ({typ}, {asset}) ignoriert")
                continue

            herkunft = f"{typ} {row['transaction_id']}"
            if typ == "buy":
                self.zugang(row, herkunft)
            elif typ == "sell":
                self.veraeussere(row, "Verkauf")
            # Staking-Rewards und Airdrops werden als Zufluss zum Marktwert behandelt, aber nicht als Gewinn/Verlust gebucht
            elif typ == "reward":
                erg.staking += row["amount_fiat"]
                self.zugang(row, "reward")
            elif typ == "deposit":
                self.warnung(ts.year, f"Einzahlung {row['amount_asset']} {asset} am {ts.date()}: "
                                      f"Anschaffung mit Marktwert {row['amount_fiat']} EUR angesetzt "
                                      f"(echte Anschaffungsdaten der Herkunft fehlen)")
                self.zugang(row, herkunft)
            elif typ == "withdrawal":
                self.abgang_neutral(asset, row["amount_asset"] + row["fee"], ts, "Auszahlung inkl. Gebuehr")
            elif typ == "transfer" and richtung == "incoming":
                erg.boni += row["amount_fiat"]
                erg.boni_je_asset[asset] += row["amount_fiat"]
                self.zugang(row, "Bonus/Airdrop")
            elif typ == "transfer" and richtung == "outgoing":
                # Token-Migration (aus x wird y): Anschaffungsdatum und -kosten werden übernommen
                if idx in migrationen:
                    self.migriere(row, df.loc[migrationen[idx]].to_dict())
                # Gebühren in Krypto werden als Veräußerung zum Marktwert behandelt, aber nicht als Gewinn/Verlust gebucht
                elif asset in GEBUEHREN_ASSETS:
                    erg.gebuehren_krypto += row["amount_fiat"]
                    self.veraeussere(row, f"Gebuehr ({asset})")
                else:
                    self.warnung(ts.year, f"Ausgehender Transfer ohne Zuordnung: {row['amount_asset']} "
                                          f"{asset} am {ts.date()} ({row['amount_fiat']} EUR) -> neutral ausgebucht")
                    self.abgang_neutral(asset, row["amount_asset"], ts, "Transfer ohne Zuordnung")
            # Staking-Umbuchungen ohne Gegenbuchung (z.B. bei Staking-Partnern, die nicht Bitpanda sind) werden ignoriert
            elif typ == "transfer(stake)":
                self.warnung(ts.year, f"Staking-Umbuchung ohne Gegenbuchung: {row['amount_asset']} {asset} "
                                      f"am {ts.date()} ignoriert")
            else:
                self.warnung(ts.year, f"Unbekannter Transaktionstyp '{typ}/{richtung}' ({asset}) ignoriert")

        if aktuelles_jahr is not None:
            self.log_bestand(aktuelles_jahr)

    def log_bestand(self, jahr: int) -> None:
        logger.debug("Bestand zum Jahresende %s:", jahr)
        for asset in sorted(self.queues):
            qty = sum((l.qty for l in self.queues[asset]), ZERO)
            kosten = sum((l.kosten for l in self.queues[asset]), ZERO)
            if qty > ZERO:
                logger.debug("  %-10s %20s  Kosten %10.2f EUR", asset, qty, kosten)


# ---------------------------------------------------------------------------
# Bericht
# ---------------------------------------------------------------------------

# Schreibweise formatieren
def eur(d: Decimal) -> str:
    return f"{d.quantize(CENT):>12,.2f} EUR".replace(",", "X").replace(".", ",").replace("X", ".")


def bericht(jahr: int, e: Jahresergebnis) -> None:
    netto = e.gewinn_stpfl - e.verlust_stpfl
    fg23 = freigrenze_23(jahr)
    summe22 = e.staking + e.boni
    zeilen = [
        "",
        "=" * 64,
        f" Steuerjahr {jahr}",
        "=" * 64,
        " Private Veraeusserungsgeschaefte (§23 EStG, Anlage SO)",
        f"   Gewinne steuerpflichtig       {eur(e.gewinn_stpfl)}",
        f"   Verluste steuerpflichtig      {eur(e.verlust_stpfl)}",
        f"   => Saldo                      {eur(netto)}",
    ]
    if netto < ZERO:
        zeilen.append("      Verlust: nur mit §23-Gewinnen verrechenbar (Ruecktrag/Vortrag)")
    elif netto > ZERO:
        status = "UEBERSCHRITTEN -> voll steuerpflichtig" if netto >= fg23 else "nicht erreicht -> steuerfrei"
        zeilen.append(f"      Freigrenze {fg23:.0f} EUR {status}")
    zeilen += [
        f"   (steuerfrei >1 Jahr: Gewinne {eur(e.gewinn_frei).strip()}, Verluste {eur(e.verlust_frei).strip()})",
        "",
        " Sonstige Einkuenfte (§22 Nr. 3 EStG, Anlage SO)",
        f"   Staking-Rewards               {eur(e.staking)}",
        f"   Boni/Airdrops (Marktwert)     {eur(e.boni)}",
    ]
    # sortiert nach Wert absteigend, damit die größten Boni zuerst angezeigt werden
    for asset, wert in sorted(e.boni_je_asset.items(), key=lambda x: -x[1]):
        if wert >= CENT:
            zeilen.append(f"      davon {asset:<10}             {eur(wert)}")
    status = "UEBERSCHRITTEN -> voll steuerpflichtig" if summe22 >= FREIGRENZE_22 else "nicht erreicht -> steuerfrei"
    zeilen += [
        f"   => Summe                      {eur(summe22)}",
        f"      Freigrenze {FREIGRENZE_22:.0f} EUR {status}",
        "      (Freigrenze gilt fuer ALLE Einkuenfte nach §22 Nr. 3, nicht nur Krypto)",
        "",
        " Sonstiges",
        f"   Gebuehren in Krypto bezahlt   {eur(e.gebuehren_krypto)}  (als Veraeusserung in §23 enthalten)",
        f"   Fiat-Gutschriften (Zinsen?)   {eur(e.fiat_gutschriften)}  (ggf. Anlage KAP)",
    ]
    if e.warnungen:
        zeilen.append(f"   ! {e.warnungen} Warnung(en) in diesem Jahr - Details im Logfile")
    for z in zeilen:
        logger.info(z)


def exportiere(pfad: Path, zuordnungen: list[dict]) -> None:
    pfad.parent.mkdir(parents=True, exist_ok=True)
    felder = list(zuordnungen[0].keys()) if zuordnungen else ["jahr"]
    with open(pfad, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=felder, delimiter=";")
        w.writeheader()
        for z in zuordnungen:
            w.writerow({k: str(v).replace(".", ",") if isinstance(v, Decimal) else v for k, v in z.items()})
    logger.info("Einzelaufstellung exportiert: %s", pfad)


# ---------------------------------------------------------------------------
# CLI / Logging
# ---------------------------------------------------------------------------
def richte_logging_ein(logdatei: Path, verbose: bool) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    konsole = logging.StreamHandler(sys.stdout)
    konsole.setLevel(logging.DEBUG if verbose else logging.INFO)
    konsole.setFormatter(logging.Formatter("%(message)s"))
    konsole.addFilter(lambda r: r.levelno != logging.WARNING or verbose or r.__dict__.get("immer", False))
    logger.addHandler(konsole)

    logdatei.parent.mkdir(parents=True, exist_ok=True)
    datei = logging.FileHandler(logdatei, encoding="utf-8")
    datei.setLevel(logging.DEBUG)
    datei.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    logger.addHandler(datei)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Krypto-Steuerrechner (DE) fuer Bitpanda-CSV-Exporte")
    p.add_argument("--csv", help=f"Pfad zur CSV (Standard: einzige CSV in {DATEN_ORDNER})")
    p.add_argument("--jahr", type=int, help="Nur dieses Steuerjahr ausgeben")
    p.add_argument("--log", help=f"Pfad zum Logfile (Standard: {LOG_ORDNER}\\steuer_<Zeitstempel>.log)")
    p.add_argument("--export", help="Einzelaufstellung aller Veraeusserungen als CSV schreiben")
    p.add_argument("-v", "--verbose", action="store_true", help="Details und Warnungen auf der Konsole")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logdatei = Path(args.log) if args.log else LOG_ORDNER / f"steuer_{datetime.now():%Y-%m-%d_%H-%M-%S}.log"
    richte_logging_ein(logdatei, args.verbose)

    try:
        df = prepare_daten(lade_transaktionen(finde_csv(args.csv)))
        rechner = Rechner()
        rechner.verarbeite(df) # es werden immer alle Jahre verarbeitet

        jahre = range(df["timestamp"].min().year, df["timestamp"].max().year + 1)
        # Bericht kann auf ein bestimmtes Jahr eingeschränkt werden
        if args.jahr:
            if args.jahr not in jahre:
                logger.error("Keine Transaktionen fuer %s (Daten: %s-%s)", args.jahr, jahre.start, jahre.stop - 1)
                return 1
            jahre = [args.jahr]
        for jahr in jahre:
            # bericht wird via logger ausgegeben
            bericht(jahr, rechner.ergebnisse[jahr])

        # Export der Einzelaufstellung, falls gewünscht
        if args.export:
            exportiere(Path(args.export), [z for z in rechner.zuordnungen
                                           if not args.jahr or z["jahr"] == args.jahr])

        anzahl_warnungen = sum(rechner.ergebnisse[j].warnungen for j in jahre)
        logger.info("")
        if anzahl_warnungen and not args.verbose:
            logger.info("%d Warnung(en) - Details mit -v oder im Logfile.", anzahl_warnungen)
        logger.info("Logfile: %s", logdatei)
        logger.info("Hinweis: Keine Steuerberatung. Ergebnisse bitte plausibilisieren.")
        return 0
    except Exception as e:
        logger.error("Fehler: %s", e)
        logger.debug("Details:", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
