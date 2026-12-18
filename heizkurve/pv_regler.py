"""Sollwert-Regler für den Komfort-Sollwert der Wärmepumpe.

- Raum-Regelung (optional, `raum_steuerung`): regelt den Sollwert dynamisch auf Raumtemperatur-Ziele –
  nachts auf `raum_nacht_ziel`, morgens sanftes Aufheizen in 0,5-K-Schritten, sodass `raum_ziel` um
  `raum_ab_uhr` erreicht ist, tagsüber Nachregeln auf `raum_ziel`. Immer mit Trendprüfung.
  Voraussetzung: Das Zeitprogramm der Wärmepumpe steht durchgehend auf „Heizen“ – oder, mit
  `raum_eco_sollwert`, nachts auf „Absenken“ (Eco) von `raum_nacht_ab` bis `raum_eco_bis`: Dann regelt der
  Regler nachts den Eco-Sollwert (ab `raum_eco_min`, z. B. 16 °C) und hebt ihn bis zur Umschaltung so in
  0,5-K-Schritten an, dass der Wechsel auf den Komfort-Sollwert nur ein 0,5-K-Schritt ist.
- PV-Teil (optional, `pv_steuerung`): hebt bei Überschuss zusätzlich in 1-K-Stufen an.

Sollwert = Raum-Sollwert (bzw. pv_basis ohne Raum-Regelung) + PV-Stufe, begrenzt auf raum_min…raum_max.
"""
import json
import math
from pathlib import Path

import pandas as pd

import heizkurve as hk

ZUSTAND = Path("/data/pv_regler.json")
STATUS_SENSOR = "sensor.heizkurve_pv_anhebung"


class PVRegler:
    """Der Regler hat das letzte Wort: Weicht der Sollwert der WP von seinem Wert ab (z. B. weil er
    in der App geändert wurde), setzt er ihn zurück."""

    EIN_MIN = 10        # so lange muss der Start-Überschuss anliegen
    HOCH_MIN = 10       # so lange muss der Überschuss für die nächste Stufe anliegen
    RUNTER_MIN = 0.5    # so lange muss Netzbezug / Akku-Entladung anliegen
    SCHRITT_MIN = 15    # Mindestabstand vor der nächsten PV-Anhebung (WP muss reagieren)
    RUNTER_ABSTAND_MIN = 0.5  # Mindestabstand vor dem nächsten Zurücknehmen
    MIN_LAUF_MIN = 30   # Anhebung mindestens so lange halten, bevor zurück auf den Normalwert
    PAUSE_MIN = 30      # nach dem Zurücksetzen frühestens wieder anheben
    SOC_AUS = 85        # Akku darunter → PV-Anhebung sofort zurück
    CLOUD_MIN = 3       # nach einem Befehl so lange warten, bis die Bosch-Cloud den Wert meldet
    RAUM_SCHRITT = 0.5  # Raum-Regelung: Schrittweite des Sollwerts (Auflösung der WP)
    TREND_MIN = 0.05    # K in einem Intervall, ab denen die Raumtemperatur als steigend/fallend gilt

    def __init__(self, o, cfg, session=None, jetzt=None):
        self.o, self.cfg = o, cfg
        self.sess, self.base = session or hk.ha_session(cfg)
        self._jetzt = jetzt or (lambda: pd.Timestamp.now(tz="UTC"))
        z = json.loads(ZUSTAND.read_text()) if ZUSTAND.exists() else {}
        ts = lambda k: pd.Timestamp(z[k]) if z.get(k) else None
        self.stufe = z.get("stufe", 0)                 # PV-Anhebung in K
        self.geaendert, self.aktiv_seit = ts("geaendert"), ts("aktiv_seit")
        self.raum_soll = z.get("raum_soll")            # Raum-Sollwert in °C (None = noch nicht gesetzt)
        self.raum_phase = z.get("raum_phase")          # nacht / aufheizen / tag
        self.raum_eval = ts("raum_eval")               # letzte Raum-Prüfung
        self.raum_log = z.get("raum_log", {})          # Datum → Minuten über dem Ziel (Kurve zu niedrig?)
        self.raum_log_runter = z.get("raum_log_runter", {})  # Datum → Minuten unter dem Ziel (Kurve zu hoch?)
        self.aufheiz_rate = z.get("aufheiz_rate")      # gelerntes Aufheiztempo der Räume in K/h
        self.aufheiz_start = z.get("aufheiz_start")    # [Zeit, Raumtemperatur] beim Start des Aufheizens
        self.eco_soll = z.get("eco_soll")              # Eco-Sollwert (nur mit raum_eco_sollwert)
        self.verlauf = []                              # (Zeit, Raumtemperatur) für die Trendprüfung
        self.ein_seit = self.hoch_seit = self.runter_seit = None
        self.gesendet = self.status_zeit = self.letzter_schritt = None
        self.trend = math.nan
        self.pausiert = False
        self.grund = z.get("grund", "Regler gestartet")

    # ---- Sollwert
    def _raum_an(self):
        return bool(self.o.get("raum_steuerung"))

    def _grenzen(self):
        return float(self.o.get("raum_min", 18.0)), float(self.o.get("raum_max", 24.0))

    def _basis(self):
        if self._raum_an() and self.raum_soll is not None:
            return float(self.raum_soll)
        return float(self.o["pv_basis"])

    def soll_wert(self):
        lo, hi = self._grenzen()
        return min(max(self._basis() + self.stufe, lo), hi)

    def _lokal(self, jetzt):
        return jetzt.tz_convert(self.cfg["homeassistant"]["zeitzone"])

    def _rampe_start(self, raum_t):
        """Startwert und Startzeit (Stunde) des sanften Aufheizens: Der Sollwert steigt immer nur um 0,5 K je
        Intervall, ausgehend vom aktuellen Sollwert – nie ein größerer Sprung (ein Sprung wie 18 → 20 °C treibt den
        Verdichter auf ~75 % und erzeugt morgens eine Leistungsspitze). Gestartet wird so früh, dass die Rampe den
        Ziel-Sollwert erreicht und die Räume bei ihrem (gelernten) Aufheiztempo um raum_ab_uhr am Ziel sind – plus
        raum_vorlauf_min Puffer, frühestens um raum_morgen_ab."""
        o = self.o
        ziel = float(o.get("raum_ziel", 21.0))
        basis = float(o.get("raum_min", 18.0)) if self.raum_soll is None else float(self.raum_soll)
        start = basis + self.RAUM_SCHRITT
        start = min(start, ziel)
        luecke = 2.0 if pd.isna(raum_t) else max(ziel - raum_t, 0.0)
        rate = self.aufheiz_rate or float(o.get("raum_aufheiz_k_h", 0.4))
        rampe_h = math.ceil((ziel - start) / self.RAUM_SCHRITT - 1e-9) * float(o.get("raum_intervall_min", 60)) / 60
        stunden = max(rampe_h, luecke / max(rate, 0.05)) + float(o.get("raum_vorlauf_min", 30)) / 60
        ab = float(o.get("raum_ab_uhr", 10)) - stunden
        return start, max(ab, float(o.get("raum_morgen_ab", 4)))

    def _aufheiz_lernen(self, jetzt, raum_t):
        """Tatsächliches Aufheiztempo merken (gleitend), damit der Start morgen besser passt."""
        if not self.aufheiz_start:
            return
        t0, temp0 = pd.Timestamp(self.aufheiz_start[0]), self.aufheiz_start[1]
        stunden = (jetzt - t0).total_seconds() / 3600
        self.aufheiz_start = None
        if stunden < 0.5 or raum_t - temp0 < 0.3:
            return
        rate = min(max((raum_t - temp0) / stunden, 0.05), 2.0)
        self.aufheiz_rate = rate if self.aufheiz_rate is None else 0.5 * self.aufheiz_rate + 0.5 * rate

    def _nacht_ziel(self):
        """Raumtemperatur-Ziel nachts (älterer Name: raum_absenk)."""
        return float(self.o.get("raum_nacht_ziel", self.o.get("raum_absenk", 19.0)))

    # ---- Eco (Absenkbetrieb der WP nachts)
    ECO_MIN, ECO_MAX = 5.0, 20.5  # Grenzen des Eco-Sollwerts der Bosch

    def _eco_an(self):
        return bool(self.o.get("raum_eco_sollwert"))

    def _eco_grenzen(self):
        return max(float(self.o.get("raum_eco_min", 16.0)), self.ECO_MIN), self.ECO_MAX

    def _eco_uebergabe(self):
        """Komfort-Sollwert beim Wechsel Eco → Komfort (raum_eco_bis); der Eco-Sollwert liegt dann 0,5 K darunter."""
        return max(float(self.o.get("raum_eco_uebergabe", self._grenzen()[0])), self._grenzen()[0])

    def _eco_pflicht(self, jetzt):
        """Mindest-Eco-Sollwert jetzt, damit er bei 0,5 K je Intervall bis raum_eco_bis die Übergabe − 0,5 K erreicht."""
        lokal = self._lokal(jetzt)
        h = lokal.hour + lokal.minute / 60
        bis = float(self.o.get("raum_eco_bis", 7))
        rest_h = (bis - h) % 24
        schritte = math.floor(rest_h * 60 / float(self.o.get("raum_intervall_min", 60)) + 1e-9)
        return self._eco_uebergabe() - self.RAUM_SCHRITT * (1 + schritte)

    def _eco_rampe(self, jetzt, raum_t):
        """Muss die Morgenrampe schon laufen? Rechnet rückwärts von raum_ab_uhr: so viele 0,5-K-Schritte
        (je ein Intervall), wie vom aktuellen Eco-Sollwert bis raum_ziel fehlen, mindestens aber so lange, wie die
        Räume beim (gelernten) Aufheiztempo brauchen – plus raum_vorlauf_min Puffer.
        Gibt (läuft, Stunden bis raum_ab_uhr, benötigte Stunden) zurück."""
        o = self.o
        lokal = self._lokal(jetzt)
        h = lokal.hour + lokal.minute / 60
        rest_h = (float(o.get("raum_ab_uhr", 10)) - h) % 24
        ziel = float(o.get("raum_ziel", 21.0))
        schritte = max(math.ceil((ziel - self.eco_soll) / self.RAUM_SCHRITT - 1e-9), 0)
        rampe_h = schritte * float(o.get("raum_intervall_min", 60)) / 60
        rate = self.aufheiz_rate or float(o.get("raum_aufheiz_k_h", 0.4))
        luecke = 2.0 if pd.isna(raum_t) else max(ziel - raum_t, 0.0)
        noetig_h = max(rampe_h, luecke / max(rate, 0.05)) + float(o.get("raum_vorlauf_min", 30)) / 60
        return rest_h <= noetig_h, rest_h, noetig_h

    def _eco_setzen(self, wert, jetzt, grund, werte):
        """Eco-Sollwert ändern; den Komfort-Sollwert 0,5 K darüber mitführen (für die Umschaltung)."""
        lo, hi = self._eco_grenzen()
        neu = min(max(round(wert * 2) / 2, lo), hi)
        alt = self.eco_soll
        self.eco_soll = neu
        if alt is None or abs(neu - alt) >= 0.05:
            self.sess.post(f"{self.base}/api/services/number/set_value", timeout=30,
                           json={"entity_id": self.o["raum_eco_sollwert"], "value": neu}).raise_for_status()
        self.raum_eval = jetzt
        komfort = max(neu + self.RAUM_SCHRITT, self._eco_uebergabe())
        if self.raum_soll is None or abs(komfort - self.raum_soll) >= 0.05:
            return self._raum_setzen(komfort, jetzt, f"Eco {neu:g} °C: {grund}", werte) or alt != neu
        self._melden(f"Eco {neu:g} °C (Komfort {self.raum_soll:g} °C): {grund}", werte)
        return alt != neu

    def _nacht(self, jetzt, raum_t=math.nan):
        lokal = self._lokal(jetzt)
        h = lokal.hour + lokal.minute / 60
        if h >= float(self.o.get("raum_nacht_ab", 20)):
            return True
        if self._eco_an():  # Eco-Zeitfenster der WP: Nacht bis zur Umschaltung auf Komfort
            return h < float(self.o.get("raum_eco_bis", 7))
        if self.raum_phase in ("aufheizen", "tag"):  # Morgenrampe läuft schon
            return False
        return h < self._rampe_start(raum_t)[1]

    # ---- Home Assistant
    def _wert(self, spec):
        eid, _, attr = spec.partition("#")
        r = self.sess.get(f"{self.base}/api/states/{eid}", timeout=20)
        r.raise_for_status()
        s = r.json()
        return hk.to_value(s["attributes"].get(attr) if attr else s["state"])

    def _senden(self, wert, jetzt):
        self.sess.post(f"{self.base}/api/services/number/set_value", timeout=30,
                       json={"entity_id": self.o["pv_sollwert"], "value": wert}).raise_for_status()
        self.gesendet = jetzt

    def _setzen(self, stufe, jetzt, grund, werte):
        """PV-Stufe ändern."""
        if self.stufe == 0 and stufe > 0:
            self.aktiv_seit = jetzt
        alt = self.soll_wert()
        self.stufe, self.geaendert = stufe, jetzt
        self.ein_seit = self.hoch_seit = self.runter_seit = None
        if abs(self.soll_wert() - alt) >= 0.05:
            self._senden(self.soll_wert(), jetzt)
        self._melden(f"Sollwert {self.soll_wert():g} °C (PV +{stufe} K): {grund}", werte)

    def _raum_setzen(self, wert, jetzt, grund, werte):
        """Raum-Sollwert ändern. Gibt True zurück, wenn sich der Sollwert der WP geändert hat."""
        lo, hi = self._grenzen()
        alt = self.soll_wert()
        self.raum_soll = min(max(round(wert * 2) / 2, lo), hi)
        self.raum_eval = jetzt
        neu = self.soll_wert()
        if abs(neu - alt) >= 0.05:
            self._senden(neu, jetzt)
        zusatz = f", PV +{self.stufe} K" if self.stufe else ""
        self._melden(f"Sollwert {neu:g} °C (Raum {self.raum_soll:g} °C{zusatz}): {grund}", werte)
        return abs(neu - alt) >= 0.05

    def _speichern(self):
        iso = lambda t: t.isoformat() if t is not None else None
        ZUSTAND.write_text(json.dumps({
            "stufe": self.stufe, "geaendert": iso(self.geaendert), "aktiv_seit": iso(self.aktiv_seit),
            "raum_soll": self.raum_soll, "raum_phase": self.raum_phase, "raum_eval": iso(self.raum_eval),
            "raum_log": self.raum_log, "raum_log_runter": self.raum_log_runter, "grund": self.grund,
            "aufheiz_rate": self.aufheiz_rate, "aufheiz_start": self.aufheiz_start, "eco_soll": self.eco_soll}))

    def _melden(self, grund, werte):
        print(f"Sollwert-Regler: {grund}")
        self.grund = grund
        self._speichern()
        self._status(werte)

    def _stunden(self, log, tage=7):
        """Ø Stunden pro Tag über die letzten vollen Tage."""
        heute = self._lokal(self._jetzt()).date()
        tage_liste = [str(heute - pd.Timedelta(days=i)) for i in range(1, tage + 1)]
        return round(sum(log.get(t, 0) for t in tage_liste) / 60 / tage, 1)

    def raum_stunden(self, tage=7):
        return self._stunden(self.raum_log, tage)

    def _status(self, werte):
        """Status-Sensor schreiben – auch regelmäßig, weil HA ihn bei einem Neustart verwirft."""
        iso = lambda t: t.isoformat() if t is not None else None
        self.status_zeit = self._jetzt()
        ziel = float(self.o.get("raum_ziel", 21.0))
        angehoben = self.stufe > 0 or (self._raum_an() and self.raum_soll is not None
                                       and abs(self.raum_soll - ziel) >= 0.05 and self.raum_phase == "tag")
        self.sess.post(f"{self.base}/api/states/{STATUS_SENSOR}", timeout=30, json={
            "state": "pausiert" if self.pausiert else ("an" if angehoben else "aus"),
            "attributes": {"friendly_name": "Heizkurve Sollwert-Regler", "icon": "mdi:thermometer-auto",
                           "sollwert": self.soll_wert(), "stufe_k": self.stufe,
                           "raum_soll": self.raum_soll, "raum_phase": self.raum_phase,
                           "raum_trend_k": None if pd.isna(self.trend) else round(self.trend, 2),
                           "raum_hoch_h_tag_7d": self.raum_stunden(),
                           "raum_runter_h_tag_7d": self._stunden(self.raum_log_runter),
                           "aufheiz_k_h": None if self.aufheiz_rate is None else round(self.aufheiz_rate, 2),
                           "eco_soll": self.eco_soll if self._eco_an() else None,
                           "grund": self.grund, "seit": iso(self.geaendert), **werte}})

    @staticmethod
    def _seit(start, jetzt):
        return (jetzt - start).total_seconds() / 60 if start is not None else 0.0

    # ---- Messwerte
    def _schalter_aus(self):
        """True, wenn der Pause-Schalter in HA auf „aus“ steht (fehlender Schalter = Regler aktiv)."""
        if not self.o.get("pv_schalter"):
            return False
        r = self.sess.get(f"{self.base}/api/states/{self.o['pv_schalter']}", timeout=20)
        return r.status_code == 200 and r.json().get("state") == "off"

    def _raum_temp(self):
        """Mittel der Räume, die für die Regelung zählen (alle außer fuehrend: false)."""
        werte = []
        for r in self.cfg.get("raum", []):
            if r.get("fuehrend") is False:
                continue
            e = r["entity"]
            try:
                v = self._wert(f"{e}#current_temperature" if e.startswith("climate.") else e)
            except Exception:
                continue
            if not pd.isna(v):
                werte.append(v)
        return sum(werte) / len(werte) if werte else math.nan

    def _trend(self, jetzt, raum_t, minuten):
        """Änderung der Raumtemperatur gegenüber vor `minuten` (NaN, wenn noch kein Wert so alt ist)."""
        if pd.isna(raum_t):
            return math.nan
        self.verlauf.append((jetzt, raum_t))
        self.verlauf = [(t, v) for t, v in self.verlauf if self._seit(t, jetzt) <= minuten + 90]
        alt = [v for t, v in self.verlauf if self._seit(t, jetzt) >= minuten]
        return raum_t - alt[-1] if alt else math.nan

    def _protokoll(self, jetzt):
        """Minuten über/unter dem Ziel pro Tag mitzählen (für den Hinweis an die Heizkurve)."""
        if self.letzter_schritt is not None and self._raum_an() and self.raum_soll is not None:
            dt = min(self._seit(self.letzter_schritt, jetzt), 5)
            tag = str(self._lokal(jetzt).date())
            ziel = float(self.o.get("raum_ziel", 21.0))
            if self.raum_phase in ("aufheizen", "tag") and self.raum_soll > ziel + 0.05:
                self.raum_log[tag] = round(self.raum_log.get(tag, 0) + dt, 1)
            if self.raum_phase == "tag" and self.raum_soll < ziel - 0.05:
                self.raum_log_runter[tag] = round(self.raum_log_runter.get(tag, 0) + dt, 1)
            for log in (self.raum_log, self.raum_log_runter):
                for k in sorted(log)[:-40]:
                    del log[k]
        self.letzter_schritt = jetzt

    # ---- Regelung
    def _eco_regeln(self, jetzt, raum_t, werte, band, intervall):
        """Nacht mit Eco: Eco-Sollwert ab raum_eco_min; Räume auf raum_nacht_ziel halten (nur 0,5-K-Schritte),
        und bis raum_eco_bis so anheben, dass die Umschaltung auf Komfort nur ein 0,5-K-Schritt ist."""
        nziel = self._nacht_ziel()
        if self.raum_phase != "nacht":  # Nacht beginnt: Eco ganz runter, die Räume dürfen abkühlen
            self.raum_phase = "nacht"
            return self._eco_setzen(self._eco_grenzen()[0], jetzt, f"Nacht: Räume dürfen auf {nziel:g} °C fallen", werte)
        if self.eco_soll is None:  # Neustart mitten in der Nacht: aktuellen Eco-Wert der WP übernehmen
            v = self._wert(self.o["raum_eco_sollwert"])
            self.eco_soll = self._eco_grenzen()[0] if pd.isna(v) else float(v)
        if pd.isna(raum_t) or pd.isna(self.trend):
            return False  # ohne Trend (z. B. kurz nach einem Neustart) keine Änderung
        if self.raum_eval is not None and self._seit(self.raum_eval, jetzt) < intervall:
            return False
        self.raum_eval = jetzt
        steigt = self.trend > self.TREND_MIN
        faellt = self.trend < -self.TREND_MIN
        pflicht = self._eco_pflicht(jetzt)
        rampe, rest_h, noetig_h = self._eco_rampe(jetzt, raum_t)
        # Morgenrampe: startet so früh, wie die Schritte bis zum Ziel und das Aufheizen der Räume es verlangen.
        # Angehoben wird nur, wenn die Räume nicht steigen.
        if (rampe or self.eco_soll < pflicht - 0.05) and self.eco_soll < self.ECO_MAX - 0.05:
            if steigt:
                self.grund = (f"Morgenrampe: Räume Ø {raum_t:.1f} °C steigen {self.trend:+.1f} K – "
                              f"Eco bleibt {self.eco_soll:g} °C")
                return False
            return self._eco_setzen(self.eco_soll + self.RAUM_SCHRITT, jetzt,
                                    f"Morgenrampe: Räume Ø {raum_t:.1f} °C steigen nicht – +0,5 K "
                                    f"(noch {rest_h:.1f} h bis {int(self.o.get('raum_ab_uhr', 10))} Uhr, "
                                    f"nötig {noetig_h:.1f} h)", werte)
        if raum_t < nziel - band and not steigt:
            return self._eco_setzen(self.eco_soll + self.RAUM_SCHRITT, jetzt,
                                    f"Räume Ø {raum_t:.1f} °C unter {nziel - band:g} °C", werte)
        if raum_t <= nziel + band and faellt:
            return self._eco_setzen(self.eco_soll + self.RAUM_SCHRITT, jetzt,
                                    f"Räume Ø {raum_t:.1f} °C fallen aufs Nachtziel zu – abfangen", werte)
        if raum_t > nziel + 2 * band and not faellt and self.eco_soll - self.RAUM_SCHRITT >= max(
                pflicht, self._eco_grenzen()[0]) - 0.05:
            return self._eco_setzen(self.eco_soll - self.RAUM_SCHRITT, jetzt,
                                    f"Räume Ø {raum_t:.1f} °C fallen nicht", werte)
        return False

    def _raum_regeln(self, jetzt, raum_t, werte, aussen=math.nan):
        """Raum-Regelung. Gibt True zurück, wenn sie den Sollwert der WP geändert hat."""
        o = self.o
        if not self._raum_an():
            if self.raum_soll is not None:
                alt = self.soll_wert()
                self.raum_soll, self.raum_phase = None, None
                if abs(self.soll_wert() - alt) >= 0.05:
                    self._senden(self.soll_wert(), jetzt)
                self._melden("Raum-Regelung ausgeschaltet", werte)
                return True
            return False
        ziel = float(o.get("raum_ziel", 21.0))
        band = float(o.get("raum_abstand", 0.3))
        intervall = float(o.get("raum_intervall_min", 60))

        # Phase 1: Nacht – die Räume dürfen auf raum_nacht_ziel fallen. Zum Start geht der Sollwert auf raum_min,
        # damit sie wirklich abkühlen; nähern sie sich dem Nachtziel, wird er wieder angehoben (abfangen).
        if self._nacht(jetzt, raum_t) and self._eco_an():
            return self._eco_regeln(jetzt, raum_t, werte, band, intervall)
        if self._nacht(jetzt, raum_t):
            nziel = self._nacht_ziel()
            if self.raum_phase != "nacht" or self.raum_soll is None:
                self.raum_phase, self.raum_eval = "nacht", jetzt
                return self._raum_setzen(self._grenzen()[0], jetzt, f"Nacht: Räume dürfen auf {nziel:g} °C fallen", werte)
            if pd.isna(raum_t) or pd.isna(self.trend) or self._seit(self.raum_eval, jetzt) < intervall:
                return False  # ohne Trend (z. B. kurz nach einem Neustart) keine Änderung
            self.raum_eval = jetzt
            steigt = not pd.isna(self.trend) and self.trend > self.TREND_MIN
            faellt = not pd.isna(self.trend) and self.trend < -self.TREND_MIN
            if raum_t < nziel - band and not steigt:
                return self._raum_setzen(self.raum_soll + self.RAUM_SCHRITT, jetzt,
                                         f"Nacht: Räume Ø {raum_t:.1f} °C unter {nziel - band:g} °C", werte)
            if raum_t <= nziel + band and faellt:
                return self._raum_setzen(self.raum_soll + self.RAUM_SCHRITT, jetzt,
                                         f"Nacht: Räume Ø {raum_t:.1f} °C fallen aufs Nachtziel zu – abfangen", werte)
            if raum_t > nziel + 2 * band and not faellt:
                return self._raum_setzen(self.raum_soll - self.RAUM_SCHRITT, jetzt,
                                         f"Nacht: Räume Ø {raum_t:.1f} °C fallen nicht", werte)
            return False

        if self.raum_soll is None:  # Start tagsüber ohne gespeicherten Zustand
            self.raum_phase = "tag"
            return self._raum_setzen(ziel, jetzt, "Regler gestartet", werte)
        if self.raum_phase in (None, "nacht") and self._eco_an():
            # Die WP schaltet selbst von Eco auf Komfort; der Komfort-Sollwert liegt schon 0,5 K über dem Eco-Wert.
            self.raum_phase, self.raum_eval = "aufheizen", jetzt
            self.aufheiz_start = None if pd.isna(raum_t) else [jetzt.isoformat(), float(raum_t)]
            self._melden(f"Eco vorbei: Komfort {self.raum_soll:g} °C, Aufheizen in 0,5-K-Schritten", werte)
            return False
        if self.raum_phase in (None, "nacht"):
            # Phase 2 beginnt mit dem ersten 0,5-K-Schritt über dem aktuellen Sollwert.
            self.raum_phase, self.raum_eval = "aufheizen", None
            start = self._rampe_start(raum_t)[0]
            self.aufheiz_start = None if pd.isna(raum_t) else [jetzt.isoformat(), float(raum_t)]
            if start > self.raum_soll + 0.05:
                self.raum_eval = jetzt
                return self._raum_setzen(start, jetzt, f"Aufheizen beginnt (+0,5 K), Räume Ø {raum_t:.1f} °C", werte)
        if pd.isna(raum_t) or pd.isna(self.trend):
            return False  # ohne Trend (z. B. kurz nach einem Neustart) keine Änderung
        if self.raum_eval is not None and self._seit(self.raum_eval, jetzt) < intervall:
            return False
        steigt = not pd.isna(self.trend) and self.trend > self.TREND_MIN
        faellt = not pd.isna(self.trend) and self.trend < -self.TREND_MIN
        grenze = float(self.cfg["anlage"].get("heizgrenze", 15.0))
        warm = not pd.isna(aussen) and aussen >= grenze  # außerhalb der Heizsaison nicht anheben

        # Phase 2: sanftes Aufheizen in 0,5-K-Schritten je Intervall. Angehoben wird nur, wenn die Räume im
        # letzten Intervall nicht gestiegen sind; steigen sie, bleibt der Sollwert. Notfalls über den
        # Ziel-Sollwert hinaus (höchstens um raum_max_anhebung).
        # Kurz vor dem Ziel geht der Sollwert zurück auf raum_ziel (gegen Überschwingen).
        if self.raum_phase == "aufheizen":
            if raum_t >= ziel - 0.2:
                self.raum_phase, self.raum_eval = "tag", jetzt
                self._aufheiz_lernen(jetzt, raum_t)
                if self.raum_soll > ziel + 0.05:
                    return self._raum_setzen(ziel, jetzt, f"Aufheizen fertig: Räume Ø {raum_t:.1f} °C", werte)
                self._melden(f"Aufheizen fertig: Sollwert {self.raum_soll:g} °C, Räume Ø {raum_t:.1f} °C", werte)
                return False
            self.raum_eval = jetzt
            deckel = ziel + float(o.get("raum_max_anhebung", 2))
            if steigt:
                self.grund = f"Aufheizen: Räume Ø {raum_t:.1f} °C steigen {self.trend:+.1f} K – Sollwert bleibt"
                return False
            if warm or self.raum_soll >= deckel - 0.05:
                return False
            return self._raum_setzen(self.raum_soll + self.RAUM_SCHRITT, jetzt,
                                     f"Aufheizen: Räume Ø {raum_t:.1f} °C steigen nicht – +0,5 K", werte)

        # Phase 3: Regelung tagsüber
        self.raum_eval = jetzt
        if raum_t < ziel - band and not steigt and not warm:
            return self._raum_setzen(self.raum_soll + self.RAUM_SCHRITT, jetzt,
                                     f"Räume Ø {raum_t:.1f} °C unter {ziel - band:g} °C", werte)
        if raum_t > ziel + band and not faellt:
            return self._raum_setzen(self.raum_soll - self.RAUM_SCHRITT, jetzt,
                                     f"Räume Ø {raum_t:.1f} °C über {ziel + band:g} °C", werte)
        return False

    def schritt(self):
        o, sens = self.o, self.cfg["sensoren"]
        jetzt = self._jetzt()
        if self._schalter_aus():
            # Pause: Sollwert gehört dem Nutzer; danach startet der Regler neu nach Uhrzeit
            if not self.pausiert:
                self.pausiert, self.stufe, self.geaendert = True, 0, jetzt
                self.raum_soll, self.raum_phase, self.raum_eval = None, None, None
                self.ein_seit = self.hoch_seit = self.runter_seit = None
                self._melden("pausiert – Sollwert wird nicht verändert", {})
            elif self.status_zeit is None or self._seit(self.status_zeit, jetzt) >= 10:
                self._status({})
            return
        if self.pausiert:
            self.pausiert = False
            self._melden("wieder aktiv", {})
        self._protokoll(jetzt)
        pv_an = bool(o.get("pv_steuerung"))
        stufe_min, stufe_max = int(o["pv_min_anhebung"]), int(o["pv_max_anhebung"])
        soll = self._wert(o["pv_sollwert"])
        phase = self._wert(sens["wp_raum_soll"])  # aktueller Raum-Sollwert der WP: Heizen oder Absenken
        if pd.isna(soll):
            return
        # Heizphase: mit Raum-Regelung nach Uhrzeit (WP steht durchgehend auf Heizen), sonst nach WP
        if self._raum_an():
            heizphase = not self._nacht(jetzt)
        else:
            if pd.isna(phase):
                return
            heizphase = phase >= float(o["pv_basis"]) - 0.05
        soc = netz = ueberschuss = entladung = math.nan
        aussen = self._wert(sens["aussen"])
        if pv_an:
            soc = self._wert(o["pv_akku_soc"])
            netz = self._wert(o["pv_netzleistung"])   # + Bezug, − Einspeisung
            if any(pd.isna(v) for v in (soc, netz)):
                pv_an = False
            else:
                heizstab = self._wert(sens["heizstab_leistung"]) if sens.get("heizstab_leistung") else 0.0
                heizstab = 0.0 if pd.isna(heizstab) else heizstab
                ueberschuss = heizstab - netz  # der Heizstab läuft nur mit Überschuss, zählt also dazu
                entladung = 0.0  # W, die der Akku gerade abgibt
                if o.get("pv_akku_leistung"):
                    akku = self._wert(o["pv_akku_leistung"])
                    if not pd.isna(akku):
                        entladung = max(-akku if o.get("pv_akku_laden_positiv", True) else akku, 0.0)
        raum_t = self._raum_temp() if self._raum_an() else math.nan
        self.trend = self._trend(jetzt, raum_t, float(o.get("raum_intervall_min", 60)))
        rund = lambda v, n=0: None if pd.isna(v) else round(v, n)
        werte = {"ueberschuss_w": rund(ueberschuss), "akku_soc": rund(soc), "netz_w": rund(netz),
                 "akku_entladung_w": rund(entladung), "raum_temp": rund(raum_t, 2)}
        if self.status_zeit is None or self._seit(self.status_zeit, jetzt) >= 10:
            self._status(werte)

        ziel = self.soll_wert()
        unterwegs = self.gesendet is not None and self._seit(self.gesendet, jetzt) < self.CLOUD_MIN
        if abs(soll - ziel) >= 0.05 and not unterwegs:
            # Abweichung (z. B. in der App geändert) → zurück auf den Wert des Reglers
            self._senden(ziel, jetzt)
            self._melden(f"Sollwert {soll:g} °C → {ziel:g} °C korrigiert", werte)
            return

        if self._raum_regeln(jetzt, raum_t, werte, aussen):
            return

        if not pv_an:
            if self.stufe:
                self._setzen(0, jetzt, "PV-Steuerung aus", werte)
            return
        zu_wenig = netz > o["pv_bezug_w"] or entladung > o.get("pv_entladung_w", 100)
        if abs(soll - self.soll_wert()) >= 0.05 and not zu_wenig:
            return  # eigener Befehl noch unterwegs zur Bosch-Cloud – nur fürs Zurücknehmen nicht warten
        seit_aenderung = self._seit(self.geaendert, jetzt) if self.geaendert is not None else float("inf")

        if self.stufe == 0:
            bereit = (heizphase and soc >= o["pv_akku_min"]
                      and ueberschuss >= o["pv_ueberschuss_w"]
                      and not (aussen >= o.get("pv_heizgrenze", self.cfg["anlage"]["heizgrenze"])))
            self.ein_seit = (self.ein_seit or jetzt) if bereit else None
            if bereit and self._seit(self.ein_seit, jetzt) >= self.EIN_MIN and seit_aenderung >= self.PAUSE_MIN:
                self._setzen(stufe_min, jetzt, f"Überschuss {ueberschuss:.0f} W, Akku {soc:.0f} %", werte)
            return

        # angehoben: sofort zurück?
        if not heizphase:
            return self._setzen(0, jetzt, "Absenkbetrieb begonnen", werte)
        if soc < self.SOC_AUS:
            return self._setzen(0, jetzt, f"Akku unter {self.SOC_AUS} %", werte)

        # zurück, sobald Strom aus dem Netz oder aus dem Akku kommt – je größer das Defizit,
        # desto mehr Stufen auf einmal (eine Stufe je pv_schritt_w)
        self.runter_seit = (self.runter_seit or jetzt) if zu_wenig else None
        self.hoch_seit = (self.hoch_seit or jetzt) if ueberschuss >= o["pv_schritt_w"] else None
        if (self.runter_seit is not None and self._seit(self.runter_seit, jetzt) >= self.RUNTER_MIN
                and seit_aenderung >= self.RUNTER_ABSTAND_MIN):
            defizit = max(netz, entladung)
            n = max(1, int(defizit / max(o["pv_schritt_w"], 1) + 0.5))
            neu = self.stufe - n if self.stufe - n >= stufe_min else 0
            if neu == 0 and self._seit(self.aktiv_seit, jetzt) < self.MIN_LAUF_MIN:
                neu = stufe_min if self.stufe > stufe_min else self.stufe
                if neu == self.stufe:
                    return
            grund = f"Netzbezug {netz:.0f} W" if netz > o["pv_bezug_w"] else f"Akku entlädt {entladung:.0f} W"
            self._setzen(neu, jetzt, grund, werte)
        elif (self.hoch_seit is not None and self._seit(self.hoch_seit, jetzt) >= self.HOCH_MIN
              and seit_aenderung >= self.SCHRITT_MIN and self.stufe < stufe_max):
            self._setzen(self.stufe + 1, jetzt, f"weiter Überschuss {ueberschuss:.0f} W", werte)
