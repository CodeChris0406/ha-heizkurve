"""Sollwert-Regler: hebt den Komfort-Sollwert der Wärmepumpe an
- bei PV-Überschuss (PV-Teil) und
- wenn die Räume in der Heizzeit unter ihrem Ziel liegen (Raum-Nachregelung).
Es gilt die höhere der beiden Anhebungen.
"""
import json
import math
from pathlib import Path

import pandas as pd

import heizkurve as hk

ZUSTAND = Path("/data/pv_regler.json")
STATUS_SENSOR = "sensor.heizkurve_pv_anhebung"


class PVRegler:
    """Hebt den Komfort-Sollwert in 1-K-Stufen an.

    PV-Teil: solange Überschuss anliegt; zurück bei Netzbezug oder Akku-Entladung (bei großem
    Defizit mehrere Stufen auf einmal).
    Raum-Teil: liegt das Mittel der Räume in der Heizzeit unter Ziel − Abstand, langsam +1 K
    (bis raum_max_anhebung); sobald das Ziel erreicht ist, sofort zurück.

    Der Regler hat das letzte Wort: Weicht der Sollwert von seiner Stufe ab (z. B. weil er in
    der App geändert wurde), setzt er ihn zurück.
    """

    EIN_MIN = 10        # so lange muss der Start-Überschuss anliegen
    HOCH_MIN = 10       # so lange muss der Überschuss für die nächste Stufe anliegen
    RUNTER_MIN = 0.5    # so lange muss Netzbezug / Akku-Entladung anliegen
    SCHRITT_MIN = 15    # Mindestabstand vor der nächsten Anhebung (WP muss reagieren)
    RUNTER_ABSTAND_MIN = 0.5  # Mindestabstand vor dem nächsten Zurücknehmen
    MIN_LAUF_MIN = 30   # Anhebung mindestens so lange halten, bevor zurück auf den Normalwert
    PAUSE_MIN = 30      # nach dem Zurücksetzen frühestens wieder anheben
    SOC_AUS = 85        # Akku darunter → sofort zurück auf den Normalwert
    CLOUD_MIN = 3       # nach einem Befehl so lange warten, bis die Bosch-Cloud den Wert meldet
    RAUM_INTERVALL_MIN = 60  # Standard: höchstens ein Raum-Regelschritt pro Stunde (Heizkörper sind träge)

    def __init__(self, o, cfg, session=None, jetzt=None):
        self.o, self.cfg = o, cfg
        self.sess, self.base = session or hk.ha_session(cfg)
        self._jetzt = jetzt or (lambda: pd.Timestamp.now(tz="UTC"))
        z = json.loads(ZUSTAND.read_text()) if ZUSTAND.exists() else {}
        self.stufe = z.get("stufe", 0)            # PV-Anhebung in K
        self.raum_stufe = z.get("raum_stufe", 0)  # Raum-Anhebung in K
        ts = lambda k: pd.Timestamp(z[k]) if z.get(k) else None
        self.geaendert, self.aktiv_seit = ts("geaendert"), ts("aktiv_seit")
        self.raum_geaendert = ts("raum_geaendert")
        self.raum_log = z.get("raum_log", {})     # Datum → Minuten mit Raum-Anhebung
        self.ein_seit = self.hoch_seit = self.runter_seit = self.kalt_seit = None
        self.gesendet = self.status_zeit = self.letzter_schritt = None
        self.pausiert = False
        self.grund = z.get("grund", "Regler gestartet")

    @property
    def wirksam(self):
        return max(self.stufe, self.raum_stufe)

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
        basis = float(self.o["pv_basis"])
        if self.stufe == 0 and stufe > 0:
            self.aktiv_seit = jetzt
        alt = self.wirksam
        self.stufe, self.geaendert = stufe, jetzt
        self.ein_seit = self.hoch_seit = self.runter_seit = None
        if self.wirksam != alt:
            self._senden(basis + self.wirksam, jetzt)
        zusatz = f", Raum hält +{self.raum_stufe} K" if self.raum_stufe > stufe else ""
        self._melden(f"Sollwert {basis + self.wirksam:g} °C (PV +{stufe} K{zusatz}): {grund}", werte)

    def _raum_setzen(self, stufe, jetzt, grund, werte):
        """Raum-Stufe ändern."""
        basis = float(self.o["pv_basis"])
        alt = self.wirksam
        self.raum_stufe, self.raum_geaendert = stufe, jetzt
        self.kalt_seit = None
        if self.wirksam != alt:
            self._senden(basis + self.wirksam, jetzt)
        zusatz = f", PV hält +{self.stufe} K" if self.stufe > stufe else ""
        self._melden(f"Sollwert {basis + self.wirksam:g} °C (Raum +{stufe} K{zusatz}): {grund}", werte)

    def _speichern(self):
        iso = lambda t: t.isoformat() if t is not None else None
        ZUSTAND.write_text(json.dumps({
            "stufe": self.stufe, "geaendert": iso(self.geaendert), "aktiv_seit": iso(self.aktiv_seit),
            "raum_stufe": self.raum_stufe, "raum_geaendert": iso(self.raum_geaendert),
            "raum_log": self.raum_log, "grund": self.grund}))

    def _melden(self, grund, werte):
        print(f"Sollwert-Regler: {grund}")
        self.grund = grund
        self._speichern()
        self._status(werte)

    def raum_stunden(self, tage=7):
        """Ø Stunden pro Tag mit Raum-Anhebung über die letzten vollen Tage."""
        heute = self._jetzt().tz_convert(self.cfg["homeassistant"]["zeitzone"]).date()
        tage_liste = [str(heute - pd.Timedelta(days=i)) for i in range(1, tage + 1)]
        return round(sum(self.raum_log.get(t, 0) for t in tage_liste) / 60 / tage, 1)

    def _status(self, werte):
        """Status-Sensor schreiben – auch regelmäßig, weil HA ihn bei einem Neustart verwirft."""
        iso = lambda t: t.isoformat() if t is not None else None
        self.status_zeit = self._jetzt()
        self.sess.post(f"{self.base}/api/states/{STATUS_SENSOR}", timeout=30, json={
            "state": "pausiert" if self.pausiert else ("an" if self.wirksam > 0 else "aus"),
            "attributes": {"friendly_name": "Heizkurve Sollwert-Anhebung", "icon": "mdi:thermometer-chevron-up",
                           "stufe_k": self.stufe, "raum_stufe_k": self.raum_stufe,
                           "sollwert": float(self.o["pv_basis"]) + self.wirksam,
                           "raum_anhebung_h_tag_7d": self.raum_stunden(),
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
        """Mittel der Räume, die für die Nachregelung zählen (alle außer fuehrend: false)."""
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

    def _protokoll(self, jetzt):
        """Minuten mit Raum-Anhebung pro Tag mitzählen (für den Hinweis „Kurve zu niedrig“)."""
        if self.letzter_schritt is not None and self.raum_stufe > 0:
            tag = str(jetzt.tz_convert(self.cfg["homeassistant"]["zeitzone"]).date())
            self.raum_log[tag] = round(self.raum_log.get(tag, 0) + min(self._seit(self.letzter_schritt, jetzt), 5), 1)
            if len(self.raum_log) > 40:
                for k in sorted(self.raum_log)[:-40]:
                    del self.raum_log[k]
        self.letzter_schritt = jetzt

    # ---- Regelung
    def _raum_regeln(self, jetzt, phase, basis, raum_t, werte, aussen=math.nan):
        """Raum-Nachregelung. Gibt True zurück, wenn sie den Sollwert geändert hat."""
        o = self.o
        if not o.get("raum_steuerung"):
            if self.raum_stufe:
                self._raum_setzen(0, jetzt, "Raum-Nachregelung ausgeschaltet", werte)
                return True
            return False
        grenze = float(self.cfg["anlage"].get("heizgrenze", 15.0))
        if not pd.isna(aussen) and aussen >= grenze:
            # außerhalb der Heizsaison (über der Heizgrenze) nicht eingreifen
            self.kalt_seit = None
            if self.raum_stufe:
                self._raum_setzen(0, jetzt, f"außen {aussen:.0f} °C ≥ Heizgrenze {grenze:g} °C", werte)
                return True
            return False
        ziel = float(o.get("raum_ziel", 21.0))
        abstand = float(o.get("raum_abstand", 0.3))
        r_max = int(o.get("raum_max_anhebung", 2))
        if phase < basis - 0.05:
            self.kalt_seit = None
            if self.raum_stufe:
                self._raum_setzen(0, jetzt, "Absenkbetrieb begonnen", werte)
                return True
            return False
        if pd.isna(raum_t):
            return False
        intervall = float(o.get("raum_intervall_min", self.RAUM_INTERVALL_MIN))
        seit_raum = self._seit(self.raum_geaendert, jetzt) if self.raum_geaendert is not None else float("inf")
        if raum_t >= ziel - 0.05:
            # Ziel erreicht → sofort zurück auf den Normalwert
            self.kalt_seit = None
            if self.raum_stufe:
                self._raum_setzen(0, jetzt, f"Räume Ø {raum_t:.1f} °C – Ziel {ziel:g} °C erreicht", werte)
                return True
            return False
        zu_kalt = raum_t <= ziel - abstand + 0.01
        self.kalt_seit = (self.kalt_seit or jetzt) if zu_kalt else None
        # morgens nach der Absenkung sind die Räume ohnehin noch kühl → erst ab raum_ab_uhr anheben
        lokal = jetzt.tz_convert(self.cfg["homeassistant"]["zeitzone"])
        ab = float(o.get("raum_ab_uhr", 10))
        if lokal.hour + lokal.minute / 60 < ab:
            return False
        if (zu_kalt and self.raum_stufe < r_max and self._seit(self.kalt_seit, jetzt) >= intervall
                and seit_raum >= intervall):
            self._raum_setzen(self.raum_stufe + 1, jetzt,
                              f"Räume Ø {raum_t:.1f} °C, Ziel {ziel:g} °C", werte)
            return True
        return False

    def schritt(self):
        o, sens = self.o, self.cfg["sensoren"]
        jetzt = self._jetzt()
        if self._schalter_aus():
            # Pause: Sollwert gehört dem Nutzer; nach dem Einschalten startet der Regler beim Normalwert
            if not self.pausiert:
                self.pausiert, self.stufe, self.raum_stufe, self.geaendert = True, 0, 0, jetzt
                self.ein_seit = self.hoch_seit = self.runter_seit = self.kalt_seit = None
                self._melden("pausiert – Sollwert wird nicht verändert", {})
            elif self.status_zeit is None or self._seit(self.status_zeit, jetzt) >= 10:
                self._status({})
            return
        if self.pausiert:
            self.pausiert = False
            self._melden("wieder aktiv", {})
        self._protokoll(jetzt)
        pv_an = bool(o.get("pv_steuerung"))
        basis = float(o["pv_basis"])
        stufe_min, stufe_max = int(o["pv_min_anhebung"]), int(o["pv_max_anhebung"])
        soll = self._wert(o["pv_sollwert"])
        phase = self._wert(sens["wp_raum_soll"])  # aktueller Raum-Sollwert: Heizen oder Absenken
        if any(pd.isna(v) for v in (soll, phase)):
            return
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
        raum_t = self._raum_temp() if o.get("raum_steuerung") else math.nan
        rund = lambda v, n=0: None if pd.isna(v) else round(v, n)
        werte = {"ueberschuss_w": rund(ueberschuss), "akku_soc": rund(soc), "netz_w": rund(netz),
                 "akku_entladung_w": rund(entladung), "raum_temp": rund(raum_t, 2)}
        if self.status_zeit is None or self._seit(self.status_zeit, jetzt) >= 10:
            self._status(werte)

        ziel = basis + self.wirksam
        unterwegs = self.gesendet is not None and self._seit(self.gesendet, jetzt) < self.CLOUD_MIN
        if abs(soll - ziel) >= 0.05 and not unterwegs:
            # Abweichung (z. B. in der App geändert) → zurück auf die Stufe des Reglers
            self._senden(ziel, jetzt)
            self._melden(f"Sollwert {soll:g} °C → {ziel:g} °C korrigiert (+{self.wirksam} K)", werte)
            return

        # Raum-Nachregelung zuerst: zurück, sobald das Ziel erreicht ist, hoch nur langsam
        if self._raum_regeln(jetzt, phase, basis, raum_t, werte, aussen):
            return

        if not pv_an:
            if self.stufe:
                self._setzen(0, jetzt, "PV-Steuerung aus", werte)
            return
        zu_wenig = netz > o["pv_bezug_w"] or entladung > o.get("pv_entladung_w", 100)
        if abs(soll - ziel) >= 0.05 and self.wirksam > 0 and not zu_wenig:
            return  # eigener Befehl noch unterwegs zur Bosch-Cloud – nur fürs Zurücknehmen nicht warten
        seit_aenderung = self._seit(self.geaendert, jetzt) if self.geaendert is not None else float("inf")

        if self.stufe == 0:
            bereit = (phase >= basis - 0.05 and soc >= o["pv_akku_min"]
                      and ueberschuss >= o["pv_ueberschuss_w"]
                      and not (aussen >= o.get("pv_heizgrenze", self.cfg["anlage"]["heizgrenze"])))
            self.ein_seit = (self.ein_seit or jetzt) if bereit else None
            if bereit and self._seit(self.ein_seit, jetzt) >= self.EIN_MIN and seit_aenderung >= self.PAUSE_MIN:
                self._setzen(stufe_min, jetzt, f"Überschuss {ueberschuss:.0f} W, Akku {soc:.0f} %", werte)
            return

        # angehoben: sofort zurück?
        if phase < basis - 0.05:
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
