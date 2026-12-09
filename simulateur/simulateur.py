"""
Simulateur d'usine textile pour le démonstrateur EMS ISO 50001.

- 4 zones : filature, tissage, teinture, utilites (+ meteo).
- Équipes 3x8 du lundi au samedi, arrêt le dimanche.
- Historique (BACKFILL_DAYS jours, pas de 15 min) écrit directement dans InfluxDB.
- Ensuite, flux temps réel publié en MQTT sur usine/<zone>/<equipement> (JSON).

Événements volontaires (pour l'ISO 50001 et l'IA) :
- J-30 : rénovation LED de l'éclairage (économie, visible dans le CUSUM).
- J-20 : fuite d'air comprimé (+9 kW permanents, visible la nuit et le dimanche).
- J-15 : usure du moteur de continu02 (puissance et vibrations en hausse).
- Chaque début d'équipe : démarrage simultané des machines (pic de puissance).
"""
import json
import math
import os
import random
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import paho.mqtt.client as mqtt

TZ = ZoneInfo(os.getenv("TZ_USINE", "Africa/Casablanca"))
MQTT_HOST = os.getenv("MQTT_HOST", "mosquitto")
INFLUX_URL = os.getenv("INFLUX_URL", "http://influxdb:8086")
INFLUX_TOKEN = os.getenv("INFLUX_TOKEN", "")
BACKFILL_DAYS = int(os.getenv("BACKFILL_DAYS", "90"))
PERIODE_S = float(os.getenv("PERIODE_S", "5"))
MARQUEUR = os.getenv("MARQUEUR", "/data/historique_ok")
U_NOM = 400.0  # tension composée (V)

# zone, equipement, P nominale (kW), fraction à vide, cos phi en charge
MACHINES = [
    ("filature", "continu01", 45.0, 0.15, 0.86),
    ("filature", "continu02", 45.0, 0.15, 0.86),
    ("filature", "carde01", 30.0, 0.20, 0.84),
    ("tissage", "metier01", 7.5, 0.10, 0.82),
    ("tissage", "metier02", 7.5, 0.10, 0.82),
    ("tissage", "metier03", 7.5, 0.10, 0.82),
    ("tissage", "metier04", 7.5, 0.10, 0.82),
    ("teinture", "autoclave01", 22.0, 0.10, 0.85),
    ("teinture", "rameuse01", 60.0, 0.12, 0.87),
]


def activite(t: datetime) -> float:
    """Taux d'activité de l'usine (0 = arrêt, 1 = pleine production)."""
    loc = t.astimezone(TZ)
    jour, h = loc.weekday(), loc.hour  # lundi = 0, dimanche = 6
    if jour == 6 and h >= 6:
        return 0.0  # dimanche : arrêt
    if jour == 0 and h < 6:
        return 0.0  # lundi avant 6 h : encore à l'arrêt
    if 6 <= h < 22:
        return 1.0  # équipes du matin et du soir
    return 0.85  # équipe de nuit


def pic_demarrage(t: datetime) -> float:
    """Surcharge au démarrage simultané des machines en début d'équipe."""
    loc = t.astimezone(TZ)
    if activite(t) > 0 and loc.hour in (6, 14) and loc.minute < 15:
        return 1.35
    return 1.0


def bruit(rng: random.Random, x: float, pct: float = 0.03) -> float:
    return x * (1 + rng.gauss(0, pct))


def jours_depuis(t: datetime, maintenant: datetime) -> float:
    return (t - maintenant).total_seconds() / 86400  # négatif dans le passé


def meteo(t: datetime, rng: random.Random) -> dict:
    loc = t.astimezone(TZ)
    jour_annee = loc.timetuple().tm_yday
    saison = 19 - 6 * math.cos(2 * math.pi * (jour_annee - 15) / 365)
    journee = 5 * math.sin(2 * math.pi * (loc.hour + loc.minute / 60 - 9) / 24)
    t_ext = saison + journee + rng.gauss(0, 0.8)
    return {"temperature_c": round(t_ext, 2), "humidite_pct": round(min(95, max(30, 70 - 1.5 * journee + rng.gauss(0, 3))), 1)}


def etat_usine(t: datetime, maintenant: datetime, rng: random.Random) -> list:
    """Renvoie la liste (zone, equipement, champs) à l'instant t."""
    a = activite(t)
    pic = pic_demarrage(t)
    j = jours_depuis(t, maintenant)
    mesures = []
    p_tot, q_tot = 0.0, 0.0

    def ajouter_elec(zone, equip, p_kw, cos_phi, extra=None):
        nonlocal p_tot, q_tot
        p_kw = max(0.0, p_kw)
        cos_phi = min(0.99, max(0.5, cos_phi))
        q = p_kw * math.tan(math.acos(cos_phi))
        p_tot += p_kw
        q_tot += q
        champs = {
            "puissance_kw": round(p_kw, 3),
            "cos_phi": round(cos_phi, 3),
            "courant_a": round(p_kw * 1000 / (math.sqrt(3) * U_NOM * cos_phi), 2) if p_kw > 0 else 0.0,
        }
        champs.update(extra or {})
        mesures.append((zone, equip, champs))

    for zone, equip, p_nom, vide, cos_nom in MACHINES:
        charge = vide + (1 - vide) * a
        p = bruit(rng, p_nom * charge) * (pic if a > 0 else 1)
        extra = {}
        if equip == "continu02":
            usure = min(1.3, max(0.0, (j + 15) / 15))  # 0 avant J-15, 1 aujourd'hui
            p *= 1 + 0.08 * usure
            extra["vibration_mm_s"] = round(max(0.3, bruit(rng, 2.0 + 5.0 * usure, 0.08)), 2)
        elif equip in ("continu01", "carde01", "rameuse01"):
            extra["vibration_mm_s"] = round(max(0.3, bruit(rng, 2.0, 0.08)), 2)
        if equip == "rameuse01":
            extra["gaz_m3_h"] = round(max(0, bruit(rng, 4 + 31 * a)), 2)
        if equip == "autoclave01":
            cycle = (t.timestamp() / 3600) % 4  # cycle de teinture de 4 h
            chauffe = 1.0 if cycle < 1.5 else 0.35
            extra["vapeur_kg_h"] = round(max(0, bruit(rng, 1200 * chauffe * a + 50)), 1)
        cos = cos_nom - 0.25 * (1 - charge) + rng.gauss(0, 0.005)
        ajouter_elec(zone, equip, p, cos, extra)

    # Utilités : air comprimé (fuite à partir de J-20)
    air = 4 * 95 * a + 20  # Nm3/h consommés par les métiers à jet d'air
    fuite = 9.0 if j >= -20 else 0.0
    p_comp = 12 + air * 0.13 + fuite
    ajouter_elec("utilites", "compresseur01", bruit(rng, p_comp), 0.88 + rng.gauss(0, 0.005),
                 {"debit_air_nm3h": round(bruit(rng, air + fuite * 7.5), 1), "pression_bar": round(bruit(rng, 6.8, 0.01), 2)})

    # Chaudière : gaz pour la vapeur de l'autoclave
    vapeur = next(c["vapeur_kg_h"] for z, e, c in mesures if e == "autoclave01")
    ajouter_elec("utilites", "chaudiere01", bruit(rng, 6 + 0.004 * vapeur), 0.83,
                 {"gaz_m3_h": round(max(0, bruit(rng, vapeur / 12)), 2), "vapeur_kg_h": round(vapeur, 1)})

    # CVC : dépend de la température extérieure (sert à la régression ISO 50001)
    m = meteo(t, rng)
    t_ext = m["temperature_c"]
    p_cvc = 18 + 3.0 * max(0, t_ext - 22) + 2.0 * max(0, 16 - t_ext) + 10 * a
    ajouter_elec("utilites", "cvc01", bruit(rng, p_cvc), 0.86)

    # Éclairage : rénovation LED à J-30
    p_ecl = (15.0 if j >= -30 else 25.0) * (1.0 if a > 0 else 0.3)
    ajouter_elec("utilites", "eclairage", bruit(rng, p_ecl, 0.01), 0.95)

    # TGBT : bilan général
    p_tgbt = p_tot + bruit(rng, 8)
    s = math.hypot(p_tgbt, q_tot)
    mesures.append(("utilites", "tgbt", {
        "puissance_kw": round(p_tgbt, 2), "puissance_kvar": round(q_tot, 2), "puissance_kva": round(s, 2),
        "cos_phi": round(p_tgbt / s, 3), "tension_v": round(bruit(rng, U_NOM, 0.008), 1),
        "thd_i_pct": round(max(1, bruit(rng, 6 + 4 * a, 0.1)), 2),
    }))

    # Ambiance (filature : humidité importante pour éviter la casse des fils)
    for zone, consigne in (("filature", 58), ("tissage", 62)):
        mesures.append((zone, "ambiance", {
            "temperature_c": round(bruit(rng, 25 + 2 * a, 0.02), 2),
            "humidite_pct": round(bruit(rng, consigne, 0.03), 1),
        }))

    # Production (débits horaires)
    mesures.append(("filature", "production", {"kg_fil_h": round(max(0, bruit(rng, 180 * a)), 1)}))
    mesures.append(("tissage", "production", {"metres_h": round(max(0, bruit(rng, 4 * 30 * a)), 1)}))
    mesures.append(("teinture", "production", {"kg_teint_h": round(max(0, bruit(rng, 250 * a)), 1)}))
    mesures.append(("meteo", "station", m))
    return mesures


def ligne_protocole(zone, equip, champs, t: datetime) -> str:
    valeurs = ",".join(f"{k}={float(v)}" for k, v in champs.items())
    return f"mesures,zone={zone},equipement={equip} {valeurs} {int(t.timestamp())}"


def ecrire_influx(lignes: list) -> None:
    url = f"{INFLUX_URL}/api/v2/write?org=usine&bucket=ems&precision=s"
    req = urllib.request.Request(url, data="\n".join(lignes).encode(), method="POST",
                                 headers={"Authorization": f"Token {INFLUX_TOKEN}", "Content-Type": "text/plain"})
    urllib.request.urlopen(req, timeout=60).read()


def historique(maintenant: datetime) -> None:
    if BACKFILL_DAYS <= 0 or os.path.exists(MARQUEUR):
        print("Historique déjà présent : rien à faire.", flush=True)
        return
    rng = random.Random(42)
    t = (maintenant - timedelta(days=BACKFILL_DAYS)).replace(second=0, microsecond=0)
    t -= timedelta(minutes=t.minute % 15)
    lot, total = [], 0
    while t < maintenant:
        for zone, equip, champs in etat_usine(t, maintenant, rng):
            lot.append(ligne_protocole(zone, equip, champs, t))
        if len(lot) >= 5000:
            ecrire_influx(lot)
            total += len(lot)
            lot = []
        t += timedelta(minutes=15)
    if lot:
        ecrire_influx(lot)
        total += len(lot)
    os.makedirs(os.path.dirname(MARQUEUR), exist_ok=True)
    with open(MARQUEUR, "w") as f:
        f.write(maintenant.isoformat())
    print(f"Historique écrit : {total} lignes sur {BACKFILL_DAYS} jours.", flush=True)


def temps_reel(debut: datetime) -> None:
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="simulateur-usine")
    client.connect(MQTT_HOST, 1883, keepalive=60)
    client.loop_start()
    rng = random.Random()
    print(f"Flux temps réel MQTT toutes les {PERIODE_S} s.", flush=True)
    while True:
        maintenant = datetime.now(timezone.utc)
        for zone, equip, champs in etat_usine(maintenant, debut, rng):
            client.publish(f"usine/{zone}/{equip}", json.dumps(champs), qos=0)
        time.sleep(PERIODE_S)


def attendre_influx() -> None:
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{INFLUX_URL}/health", timeout=5).read()
            return
        except Exception:
            time.sleep(5)
    raise RuntimeError("InfluxDB injoignable")


if __name__ == "__main__":
    debut = datetime.now(timezone.utc)
    attendre_influx()
    historique(debut)
    temps_reel(debut)
