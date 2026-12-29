# Folge schneiden

Pro Aufnahme gibt es **eine Arbeitsfassung** unter
`~/Documents/REAPER Media/pp_NN/pp_NN.RPP`. Daneben liegt ab dem ersten Schnitt
`pp_NN_original-ungeschnitten.RPP`. Diese Sicherung bleibt unverändert.
Die Audiodateien liegen relativ zum Projekt unter `Recordings/`.
Vorhördateien, Schnittlisten, Wortzeiten und Analysen gehören in den Pipeline-Workspace.
Es gibt keine weitere RPP-Kopie im Workspace oder im Archiv.

## 1. Kandidaten markieren

Diese Anleitung nutzt eine Beispielaufnahme. Ersetze die ID und die Zeiten.
Verwende ein gespeichertes, ungeschnittenes Ultraschall-Projekt mit einfachen Audio-Items
(ein Take, kein Loop, kein Time-Stretching, Wiedergaberate 1).
Die Spuren dürfen unterschiedlich beginnen und enden. Der Vorschnitt verschiebt
Items, Kapitelmarker und Regionsgrenzen. Er passt keine Spurautomation oder
Tempoänderungen an. Bei erkannten Hüllkurvenpunkten außerhalb von Sekunde null
bricht er ab. Projekte mit Automation oder Tempowechseln manuell schneiden. Für die Audiovorschau
und die Suche nach Stille muss `ffmpeg` mit MP3-Encoder im PATH liegen.

```bash
ws=./workspaces/pp_74
rpp="$HOME/Documents/REAPER Media/pp_74/pp_74.RPP"
```

Nur bei einem neuen Workspace:

```bash
podcast init --episode-id pp_74 --workspace "$ws"
```

Lege `cuts.yaml` in diesem Workspace an. Alternativ liest `--cuts cuts.json`
eine JSON-Datei relativ zum Workspace. Alle Zeiten sind Zahlen in Sekunden
auf der **ungeschnittenen Projektzeitachse**. Die Listen sind optional.
Intervalle dürfen sich auch nach der Suche nach Stille nicht überlappen.

```yaml
candidates:
  - {start: 20, end: 26.5, reason: Exkurs}
cuts:
  - {start: 50, end: 62, reason: Suche nach dem Link}
  - {start: 85.33, end: 91, fixed: start, reason: Versprecher}
pauses:
  - {start: 110, end: 116, keep: 1.2, reason: Denkpause}
chapters:
  - {start: 0, title: Begrüßung}
  - {start: 130, title: Ausblick}
```

- Starte für die erste Hörprobe bei Bedarf allein mit `candidates`.
  Kandidaten bleiben vollständig hörbar.
- `cuts` enthält freigegebene Entfernungen. Standardmäßig sucht die Pipeline
  für jede Grenze im Bereich ±0,35 s die leiseste Stelle über alle beteiligten
  Items (Summe der RMS-Pegel, 10-ms-Schritte, 50-ms-Fenster).
  `fixed: true` fixiert beide Grenzen, `fixed: start` oder `fixed: end` nur eine.
- `pauses` kürzt die Pause symmetrisch auf `keep` Sekunden (Standard 1,2).
- `chapters` ergänzt vorhandene Marker. Ein Marker im entfernten Abschnitt
  rückt auf die Schnittstelle. Bereits vorhandene Kapitel nicht erneut angeben.

## 2. Vorhören und entscheiden

```bash
podcast precut --workspace "$ws" --project "$rpp" --dry-run
podcast precut --workspace "$ws" --project "$rpp"
```

Der Trockenlauf berechnet die Zeiten ohne Dateien zu schreiben. Der zweite Befehl
erzeugt unter `$ws/precut/` die Berichte `vorschnitt.json` und `vorschnitt.md`.
Die Spalte MP3 gibt die Schnittstelle bzw. den Beginn des Kandidaten in Sekunden an.
Jede Hörprobe beginnt mit einem Signalton. Die MP3s enthalten einen einfachen
Mono-Mix der geschnittenen Quellspuren ohne REAPER-Mixer, Mutes, Effekte und Automation.

| Datei | Inhalt |
| --- | --- |
| `kandidaten_vorhoeren.mp3` | Kandidat mit bis zu vier Sekunden Kontext je Seite |
| `schnitte_vorhoeren.mp3` | Schnitt oder Pausenkürzung mit bis zu sechs Sekunden je Seite |

Bei einer leeren Liste entfällt die zugehörige MP3. **Jochen entscheidet**.
Verschiebe nur die freigegebenen Kandidaten nach `cuts`, entferne verworfene
Vorschläge aus der Liste und höre die neue Vorschau auf abgeschnittene Silben ab.
Korrigiere bei Bedarf einzelne Grenzen mit `fixed`. Die RPP entsteht bis hier nur im Speicher.

## 3. Original sichern und Schnitt installieren

Beende REAPER vollständig. Halte Projekt, Medien und Schnittliste während des Laufs unverändert.
Bei einer erkannten Projektsperre, laufendem REAPER oder fehlgeschlagener
Prozessprüfung mit `pgrep -ix reaper` bricht die Installation ab.
Diese Prüfung ist keine dauerhafte Sperre. REAPER erst nach Abschluss wieder starten.

```bash
podcast precut --workspace "$ws" --project "$rpp" --install
```

Der Befehl berechnet die Vorschau erneut. Er sichert das Original einmalig vor dem
ersten Ersetzen und tauscht die Arbeitsfassung atomar aus. Jeder weitere
Lauf liest die Sicherung. Gib immer den Pfad zur Arbeitsfassung an.
**Eine erneute Installation ersetzt auch manuelle Änderungen an der Arbeitsfassung.**
Die Pipeline teilt Items pro Spur, berücksichtigt vorhandene Quellversätze und
setzt 20-ms-Blenden sowie `_SCHNITT n` und `_PAUSE n`. Prüfe Marker, Übergänge
und Medien in REAPER.

## 4. Stems exportieren

Exportiere in REAPER je Sprecher eine FLAC-Datei über denselben Zeitbereich
mit gleicher Länge im Workspace. Importiere die **geschnittenen Stems** mit
[ingest](reaper-ingest.md). Kontrolliere vor der Produktion auch eine eventuell
vorhandene explizite Liste `auphonic.tracks`. Die Rohdateien aus `Recordings/`
enthalten weiterhin die entfernten Passagen.

## Aufnahme-ID und Bestandsprüfung

Die Nummer in `pp_NN` ist die Aufnahme-ID. Die Anzahl der Feed-Einträge ist kein
Zähler für die nächste Aufnahme. Stand 18.12.2026 hatte python-podcast.de
68 Einträge. Zuletzt erschien pp_72 am 16.10.2026 („Was ist neu in Python 3.15?“),
davor pp_67 am 08.12.2025.

**pp_68 bis pp_71 sind verworfen.** Die Aufnahmen werden nicht veröffentlicht.
Die IDs bleiben vergeben. Die DjangoCon-Folge bleibt **pp_73**. Für eine neue
Aufnahme die nächste freie Aufnahme-ID in der laufenden Reihe verwenden,
mit Unterstrich und mindestens zwei Stellen (etwa `pp_04`, `pp_74`).

Im üblichen Dateinamensschema fehlen 2, 16 und 36, die 42 kommt zweimal vor
(`pp_42`, `pp_42_c`). Im selben Feed stehen auch `pp-02.mp3` („PP02 - Django“)
und `python_podcast_35.mp3` („Python 3.10“) zusätzlich zu `pp_35.mp3`.
Diese Sonderfälle separat prüfen, keine automatische Neunummerierung.

```bash
podcast reaper-audit --root "$HOME/Documents/REAPER Media" > "$ws/reaper-audit.json"
```

Das Audit liest ausschließlich lokal und gibt JSON aus. Es gibt keinen Anwenden-Befehl.

- `entries` gruppiert Bytes, Medien, Projekte, Backups, Zielvorschlag und offene Fragen
  je Wurzeleintrag. `files` enthält einzelne Pfade und Größen. `episodes` vergleicht
  lokale Hinweise (Projekt oder Medien, auch Restbestände) mit dem festen Feed-Stand
  `feed_as_of`. `feed_count` zählt die üblichen Namen, `other_filename` die Sonderfälle.
  `discarded` kennzeichnet sowohl bei den Einträgen als auch in der Nummernliste
  die vier verworfenen IDs. Die Kennzeichnung bleibt auch nach dem Archivieren erhalten.
- `references` nennt pro RPP und RPP-Backup die Pfade aus `FILE` und der
  Projektablage (`PROJBAY`, einschließlich `ITEM 1`), Zeilennummern, Ziele
  und fehlende bzw. externe Dateien. Absolute Windows-Pfade bleiben externe Verweise.
  Bei einem unlesbaren Projekt bricht das Audit mit dem Dateinamen ab. Bei Backups im Ordner `backup/` markiert
  `backup_parent` eine Auflösung vom Projektordner aus, wenn die Datei nur dort existiert.
- `conditional_moves` ordnet alte Pfade neuen zu. `replace_with` nennt die
  dazu passenden Pfade im jeweiligen Projekt. Änderungen gehören zusammen.
  `candidate_project` zeigt auch bei Konflikten das gewünschte Schema.
  Nur `conditional_moves` enthält konkrete Vorschläge. Für reine Änderungen der
  Großschreibung wie `PP_12/` → `pp_12/` auf macOS bei der späteren Umsetzung
  einen freien Zwischennamen verwenden. Eine fehlende Quelle
  vor Freigabe prüfen, auch wenn der Plan schon einen Zielpfad ausweist.
  Absolute PROJBAY-Verweise behalten ihr Format und ändern sich nur, wenn die
  referenzierte Datei umzieht. Relative Quellen werden vom neuen RPP-Ort aus berechnet.
- Für pp_68 bis pp_71 sind die Ziele `_verworfen/pp_NN/pp_NN.RPP` mit
  `Recordings/` und einer etwaigen Original-Sicherung daneben. Die historischen
  `.rpp-bak`-Stände gehen wie bei anderen Folgen unter ihrem bisherigen
  relativen Pfad nach `_aufraeumen/`. Bestehende Zielordner der verworfenen
  Aufnahmen werden nicht zusammengeführt. Bei pp_70 die absoluten Verweise
  auf pp_69 in der Projektablage mitziehen, auch in den Backups.
- `pp_73` bleibt unangetastet. Seine Verweise halten auch die Quellordner
  pp67 und pp_72 an Ort und Stelle. Für konkurrierende Fassungen entscheidet Jochen.
- `unreferenced_loose` umfasst lose Medien ohne direkten Treffer. Gleichnamige
  mögliche Ersatzdateien unter `possible_missing_matches` bleiben liegen.
  ZIP-Inhalte, fremde Projekte außerhalb des Baums und Plugin-Daten werden nicht
  durchsucht. Kein Treffer ist keine Löschfreigabe.
- Vor einer späteren Umsetzung fehlende Quellen und Varianten klären, Freigabe
  einholen und alle alten Pfade samt Änderungen für den Rückweg protokollieren.
  Überzähliges nach `_aufraeumen/` verschieben, nichts löschen. Auch Backups müssen
  ihre Medien wiederfinden. Alle Ziele und Verweise anschließend erneut prüfen.
