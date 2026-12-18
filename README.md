# Heizkurven-Analyse (Buderus-WP + AVM-Thermostate)

Home-Assistant-Add-on, das den Verlauf von Wärmepumpe und Raumthermostaten auswertet und
Vorschläge für **Fußpunkt** und **Endpunkt** der Heizkurve sowie für den **hydraulischen Abgleich** macht.
Außerdem prüft es Takten, Spreizung, Nachtabsenkung und Arbeitszahl, überwacht die Sensoren und schickt
Push-Nachrichten. Optional hebt es bei PV-Überschuss den Komfort-Sollwert der Wärmepumpe an.

Kurve und Ventile stellt man selbst ein – das Add-on gibt nur Empfehlungen. Der einzige Eingriff ist der
optionale PV-Regler (Komfort-Sollwert).

## Funktionen

- Bericht als eigener Menüpunkt **Heizkurve** in der HA-Seitenleiste (Diagramme, Kennzahlen, Empfehlungen)
- Auswertung täglich zur eingestellten Uhrzeit, sofort über „Jetzt neu auswerten“
- Eigener Datenspeicher (Standard 90 Tage), unabhängig von der Recorder-Aufbewahrung von HA
- Kurvenänderungen erst ab 45 Stunden Raumdaten, vorher nur „vorläufiger Trend“
- Nach einer Änderung von Fußpunkt/Endpunkt oder an der Anlage (`anlage_geaendert`) werden nur Raumdaten ab 12 h danach bewertet
- Hydraulik-Check: Abweichung je Raum, Aufheizzeit am Morgen, wie oft das Thermostat abregelt, Vorher/Nachher seit der
  letzten Änderung – und welcher Heizkörper als Nächstes gedrosselt oder geöffnet werden sollte. Sind die Räume
  ungleich versorgt, wird eine Kurvenanhebung zurückgestellt, bis der Abgleich passt.
- Strom nach Zweck: Heizen, Warmwasser (WP), Heizstab und Bereitschaft pro Tag – mit `waerme_energie` auch die Arbeitszahl je Zweck
- Sensor-Wächter: nicht verfügbare oder hängende Werte, Zähler die trotz Verdichterlauf nicht steigen
- Push-Nachrichten: neue Empfehlung/Warnung, Beginn einer Kältephase, Tages- oder Wochenbericht
- Sensoren in HA:
  - `sensor.heizkurve_fusspunkt_vorschlag`, `sensor.heizkurve_endpunkt_vorschlag` (Attribut `aktuell`)
  - `sensor.heizkurve_empfehlungen` – Anzahl offener Empfehlungen, Attribute `liste`, `warnungen`, `zusammenfassung`

## PV-Überschuss (optional, `pv_steuerung: true`)

Hebt den Komfort-Sollwert der Wärmepumpe in 1-K-Stufen an, solange Solarstrom übrig ist – das Haus speichert die Wärme.

- **Start** (`pv_basis` + `pv_min_anhebung`): Akku ≥ `pv_akku_min`, Überschuss ≥ `pv_ueberschuss_w` seit 10 min,
  Wärmepumpe im Heizbetrieb, außen unter `pv_heizgrenze` (Standard 18 °C). Überschuss = Einspeisung + Heizstab-Leistung.
- **Nächste Stufe** (bis `pv_max_anhebung`): weiterhin ≥ `pv_schritt_w` Überschuss seit 10 min.
- **Zurück**: Netzbezug > `pv_bezug_w` oder Akku-Entladung > `pv_entladung_w` seit 30 s
  (Akku-Leistung aus `pv_akku_leistung`, Vorzeichen über `pv_akku_laden_positiv`). Je `pv_schritt_w` Defizit eine Stufe,
  bei großem Defizit also mehrere auf einmal; danach frühestens nach 30 s die nächste (der Regler prüft alle 30 s). Anheben frühestens 15 min nach
  der letzten Änderung, zurück auf den Normalwert frühestens 30 min nach dem Start. Sofort zurück bei Absenkbetrieb oder Akku < 85 %.
- Der Regler hat das letzte Wort: Weicht der Sollwert von seiner Stufe ab (z. B. in der App geändert), setzt er ihn
  zurück. Zum Pausieren einen Schalter (`input_boolean`) in `pv_schalter` eintragen: Steht er auf „aus“, rührt der
  Regler den Sollwert nicht an; nach dem Einschalten startet er beim Normalwert.
- Status: `sensor.heizkurve_pv_anhebung` (`an`/`aus`/`pausiert`, Attribut `grund`). Angehobene Stunden werden
  (samt 3 h Nachlauf) nicht für die Heizkurven-Bewertung verwendet.

## Raum-Regelung (optional, `raum_steuerung: true`)

Steuert den Komfort-Sollwert der Wärmepumpe über den Tag. **Voraussetzung: Das Zeitprogramm der Wärmepumpe
steht durchgehend auf „Heizen“** – Absenkung und Aufheizen übernimmt der Regler.

- Messwert: Mittel aller Räume aus `raeume` außer denen mit `fuehrend: false`.
- Feste Wartezeit nach jeder Sollwertänderung: `raum_intervall_min` (Standard 60 min); Schrittweite 0,5 K.
- **Trend:** Vergleich der Raumtemperatur mit dem Wert von vor einem Intervall.
- **Phase 1 – Nacht** (ab `raum_nacht_ab`, Standard 20 Uhr): Die Räume dürfen auf `raum_nacht_ziel` (Standard
  19 °C) fallen. Der Sollwert geht dafür zuerst auf `raum_min`; nähern sich die Räume fallend dem Nachtziel
  (bis `raum_nacht_ziel` + `raum_abstand`), wird er in 0,5-K-Schritten angehoben, damit sie nicht darunter fallen.
  Darunter wird angehoben, fallen sie nicht (über Nachtziel + 2 × Abstand), wird abgesenkt.
- **Phase 2 – sanftes Aufheizen:** Vom aktuellen Sollwert aus nur in 0,5-K-Schritten je Intervall, nie ein
  größerer Sprung (vermeidet morgens die Leistungsspitze). Gestartet wird so früh, dass die Rampe den Ziel-Sollwert erreicht
  und die Räume bei ihrem Aufheiztempo um `raum_ab_uhr` (Standard 10 Uhr) am Ziel sind, plus `raum_vorlauf_min`
  (Standard 30 min) – frühestens `raum_morgen_ab` (Standard 4 Uhr). Das Aufheiztempo lernt der Regler jeden Morgen
  selbst (Attribut `aufheiz_k_h`; Startwert `raum_aufheiz_k_h`, 0,4 K/h). Angehoben wird nur, wenn die Räume im
  letzten Intervall nicht gestiegen sind; steigen sie, bleibt der Sollwert. Notfalls über den Ziel-Sollwert hinaus – höchstens
  `raum_max_anhebung` (Standard 2 K). Bei Ziel − 0,2 K zurück auf `raum_ziel` → Phase 3.
- **Mit Eco-Zeitprogramm (`raum_eco_sollwert`):** Steht die Wärmepumpe nachts von `raum_nacht_ab` bis
  `raum_eco_bis` (Standard 7 Uhr) auf Absenken, regelt der Regler nachts den Eco-Sollwert statt des
  Komfort-Sollwerts – der darf tiefer als die 18 °C des Komfort-Sollwerts (ab `raum_eco_min`, Standard 16 °C).
  Fallen die Räume aufs Nachtziel zu, wird in 0,5-K-Schritten abgefangen. Die Morgenrampe startet, sobald
  die nötigen 0,5-K-Schritte bis `raum_ziel` (je ein Intervall) bzw. das gelernte Aufheiztempo es bis
  `raum_ab_uhr` verlangen – angehoben wird nur, wenn die Räume nicht steigen. Der Komfort-Sollwert läuft
  0,5 K über dem Eco-Wert mit, sodass die Umschaltung um `raum_eco_bis` nur ein 0,5-K-Schritt ist.
  Das Zeitprogramm selbst wird in der Bosch-App eingestellt.
- **Phase 3 – Regelung tagsüber:** unter `raum_ziel` − `raum_abstand` +0,5 K (nicht, wenn die Räume schon wärmer
  werden), über `raum_ziel` + `raum_abstand` −0,5 K (nicht, wenn sie schon kühler werden). Über der Heizgrenze
  wird nicht angehoben.
- Harte Grenzen für den Sollwert: `raum_min` … `raum_max` (Standard 18–24 °C; 18 °C ist das Minimum des
  Bosch-Komfort-Sollwerts).
- Der PV-Teil hebt zusätzlich an (Sollwert = Raum-Sollwert + PV-Stufe). Gleicher Pause-Schalter (`pv_schalter`) und
  Status-Sensor (`sensor.heizkurve_pv_anhebung`, Attribute `raum_soll`, `raum_phase`, `raum_trend_k`).
- Steht der Sollwert tagsüber im Schnitt 2 h/Tag oder mehr über (unter) dem Ziel, empfiehlt die Auswertung,
  die Heizkurve um 1 K anzuheben (zu senken).

## Installation

Voraussetzung: Home Assistant OS oder Supervised.

1. **Einstellungen → Add-ons → Add-on-Store → ⋮ → Repositories** und
   `https://github.com/CodeChris0406/ha-heizkurve` hinzufügen.
2. **Heizkurven-Analyse** installieren, Reiter **Konfiguration** ausfüllen, starten,
   „In Seitenleiste anzeigen“ und „Automatisch aktualisieren“ aktivieren.

Neue Versionen erscheinen danach unter **Einstellungen → Updates** und werden automatisch installiert.

Wird ein Sensor `aussen` leer gelassen, listet das Protokoll beim Start alle passenden Entitäten auf.

## Optionen

| Option | Bedeutung |
|---|---|
| `auswerten_um` | Stunde der täglichen Auswertung |
| `wochenbericht_tag` | Tag des Wochenberichts (Mo … So) |
| `push_taeglich` | Tagesbericht nach jeder Auswertung (ersetzt dann den Wochenbericht) |
| `benachrichtigung` | Notify-Dienst, z. B. `notify.mobile_app_mein_handy`; leer = keine Push-Nachrichten |
| `auswerten_tage` / `aufbewahren_tage` | Auswertungszeitraum / Speicherdauer |
| `heizsystem` | `heizkoerper` oder `fussboden` (Faustregel 1 K Raum ≈ 3 bzw. 2 K Vorlauf) |
| `raum_soll`, `heizgrenze`, `komfort_von`, `komfort_bis` | Bewertung der Räume |
| `fusspunkt`, `endpunkt`, `norm_aussen`, `max_vorlauf` | aktuelle Reglereinstellung (0 = aus Messdaten schätzen) |
| `sensoren` | Entity-IDs; `entity#attribut` liest ein Attribut statt des Zustands |
| `raeume` | `name`, `entity` (climate oder Temperatursensor), optional `soll`, `fuehrend: false` |
| `anlage_geaendert` | Zeitpunkt der letzten Änderung an Ventilen/Pumpe, z. B. `2026-10-22 18:30` – Bewertung beginnt danach neu |
| `pv_…` | PV-Regler, siehe oben; `pv_schalter` = optionaler Pause-Schalter |
| `raum_…` | Raum-Regelung, siehe oben |

### Sensoren

| Schlüssel | Bedeutung | nötig |
|---|---|---|
| aussen | Außentemperatur | ja |
| vorlauf_soll | Vorlauf-Soll Heizkreis 1 | optional |
| vorlauf / ruecklauf | Vorlauf-/Rücklauftemperatur | empfohlen |
| kompressor | Verdichter an/aus, Frequenz oder Modulation | für Takt-Analyse |
| kompressor_starts | Zähler Verdichterstarts | optional |
| strom_leistung | elektrische Leistung in W (Alternative zu `kompressor`) | optional |
| heizstab_leistung | Leistung eines Heizstabs, den `strom_leistung` mitmisst – wird abgezogen | optional |
| strom_energie / waerme_energie | Zählerstände in kWh | für Arbeitszahl |
| kompressor_status | Betriebsart des Verdichters (z. B. `heating`/`dhw`/`defrost`/`off`) | für „Strom nach Zweck“ |

## So entsteht der Vorschlag

- Ausgewertet werden nur Stunden in der Komfortzeit an Heiztagen.
- **Führungsraum** ist der Raum, der im Mittel am weitesten unter seinem Soll liegt.
- Liegt er insgesamt zu hoch oder zu tief → Parallelverschiebung.
- Hängt die Abweichung von der Außentemperatur ab → Steigung anpassen (erst ab 6 K Spanne).
- Höchstens 2 K pro Schritt; danach 3–5 Tage laufen lassen und erneut auswerten.

## Lokal am PC

```bash
py heizkurve/heizkurve.py demo
```
erzeugt einen Beispielbericht mit simulierten Daten. Mit echten Daten (langlebiges Token in `HA_TOKEN`):
```bash
py heizkurve/heizkurve.py einrichten --url http://homeassistant:8123
py heizkurve/heizkurve.py analyse
```
