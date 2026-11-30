# crypto_taxes_germany

Berechnet aus einem Bitpanda-Transaktionsexport (CSV) die steuerlich relevanten Krypto-Werte pro Jahr (Deutschland):

- **Private Veräußerungsgeschäfte (§23 EStG)**: FIFO, steuerfrei nach mehr als 1 Jahr Haltedauer, Freigrenze 600 € (bis 2023) bzw. 1.000 € (ab 2024)
- **Staking-Rewards (§22 Nr. 3 EStG)**: Zufluss zum Marktwert, Freigrenze 256 €
- **Boni/Airdrops**: Zufluss zum Marktwert, separat je Coin ausgewiesen
- **Gebühren in Krypto** (VSN): als Veräußerung zum Marktwert behandelt
- **Token-Migration BEST → VSN**: Anschaffungsdatum und -kosten werden übernommen
- Fiat-Gutschriften (z. B. Zinsen) als Hinweis für Anlage KAP

Keine Steuerberatung, die Ergebnisse bitte plausibilisieren.

## Einrichtung (einmalig)

Voraussetzung: Python 3.10 oder neuer.

```powershell
cd C:\source\crypto_taxes_germany
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Ausführung

1. Bitpanda-Export (Transaktionshistorie als CSV) in den Ordner `daten/` legen. Dort darf **genau eine** CSV liegen. Ältere Exporte nach `daten/archiv/` verschieben, oder die Datei mit `--csv` direkt angeben.
2. Das Skript starten. Das funktioniert in PowerShell, cmd, Windows Terminal oder im VS-Code-Terminal und aus jedem Verzeichnis, weil alle Pfade relativ zum Skript aufgelöst werden.

**Im Projektordner:**

```powershell
cd C:\source\crypto_taxes_germany
.venv\Scripts\python main.py
```

**Aus einem beliebigen Verzeichnis** (absolute Pfade):

```powershell
C:\source\crypto_taxes_germany\.venv\Scripts\python.exe C:\source\crypto_taxes_germany\main.py
```

**Mit aktivierter virtueller Umgebung:**

```powershell
.venv\Scripts\Activate.ps1      # PowerShell (cmd: .venv\Scripts\activate.bat)
python main.py
```

> Falls PowerShell `Activate.ps1` blockiert: einmalig `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` ausführen, oder ohne Aktivierung wie oben direkt `.venv\Scripts\python` verwenden.

**In VS Code:** Der „Run“-Button funktioniert weiterhin, sofern als Interpreter `.venv` ausgewählt ist (`Strg+Shift+P` → „Python: Select Interpreter“).

### Beispiele

```powershell
.venv\Scripts\python main.py                         # alle Jahre, einzige CSV in daten/
.venv\Scripts\python main.py --jahr 2025             # nur ein Steuerjahr
.venv\Scripts\python main.py --csv pfad\zur.csv      # andere CSV-Datei
.venv\Scripts\python main.py -v                      # Details (Lot-Zuordnungen) und Warnungen auf der Konsole
.venv\Scripts\python main.py --export verkaeufe.csv  # Einzelaufstellung für Anlage SO
.venv\Scripts\python main.py --help                  # alle Optionen anzeigen
```

### Optionen

| Option | Bedeutung |
|---|---|
| `--csv` | CSV-Datei. Standard: genau eine CSV im Ordner `daten/` |
| `--jahr` | Nur dieses Steuerjahr ausgeben |
| `--log` | Logfile. Standard: `logs/steuer_<Zeitstempel>.log` |
| `--export` | Alle Veräußerungen mit Lot-Zuordnung als CSV (Semikolon-getrennt) |
| `-v` | Ausführliche Konsolenausgabe |

### Ausgabe und Logfile

- **Konsole:** ein Jahresbericht pro Steuerjahr mit §23-Saldo inkl. Freigrenzen-Prüfung, Staking, Boni/Airdrops je Coin, Krypto-Gebühren und Fiat-Gutschriften. Warnungen werden ohne `-v` nur gezählt.
- **Logfile** (`logs/steuer_<Zeitstempel>.log`): Hier stehen immer alle Details, nämlich jede Lot-Zuordnung, alle Warnungen und der Bestand pro Coin zum Jahresende. Der Pfad wird am Ende der Ausgabe angezeigt. Der Ordner `logs/` wird bei Bedarf angelegt.
- **Exit-Code:** `0` bei Erfolg, `1` bei Fehler (z. B. keine/mehrere CSVs, unbekanntes Jahr). Damit lässt sich das Skript auch in Skripten/Batchdateien verwenden.

Ein *Lot* ist ein einzelner Zugang eines Coins (Kauf, Reward, Airdrop, Einzahlung) mit Menge, Anschaffungsdatum und Anschaffungskosten. Verkäufe verbrauchen nach FIFO immer zuerst das älteste Lot.

## CSV

Bitpanda-Export (Transaktionshistorie). Infozeilen über dem Header werden automatisch übersprungen.

## Bekannte Einschränkungen

- Einzahlungen von externen Wallets/Börsen werden mit dem Marktwert zum Einzahlungszeitpunkt angesetzt, da die echten Anschaffungsdaten fehlen (Warnung im Log).
- Konfiguration (Gebühren-Assets, Migrationen, ignorierte Assets) steht oben in `main.py`.
