# EMS ISO 50001 (IIoT & IA) pour une usine textile

Démonstrateur d'un **système de management de l'énergie** (Energy Management System, EMS) dans l'esprit de la norme **ISO 50001**, pour une usine textile (filature, tissage, teinture, utilités).

La chaîne IIoT complète tourne sous **Docker Compose** :

```mermaid
flowchart LR
  S[Capteurs / simulateur Python] -- MQTT --> M[Mosquitto]
  M --> T[Telegraf]
  T --> I[(InfluxDB 2)]
  I --> G[Grafana]
```

## Fonctionnalités

- **Supervision temps réel** : puissance, cos φ, THD, énergie, coût (tarif modifiable), synoptique par atelier et par machine.
- **ISO 50001** : usages énergétiques significatifs (UES), indicateur **EnPI** (kWh/kg de fil), **ligne de base** par régression (production + DJU) et suivi **CUSUM**.
- **IA et maintenance** : détection d'anomalies (Isolation Forest) sur un moteur qui s'use, détection d'une **fuite d'air comprimé**, détection des **dépassements de puissance souscrite** (450 kW).
- **Aide à la décision** : actions chiffrées en kWh et en DH.

## Données

Les mesures viennent d'un **simulateur réaliste** (`simulateur/simulateur.py`) : 3×8 du lundi au samedi, arrêt le dimanche, appels de puissance au démarrage des postes, bruit de mesure. Il reconstitue **90 jours d'historique**, puis publie en temps réel sur MQTT (`usine/<zone>/<equipement>`) toutes les 5 s.

Événements simulés : rénovation LED (J−30), fuite d'air comprimé (J−20), usure du moteur `continu02` (à partir de J−15).

Pour passer sur une vraie usine, il suffit de remplacer le simulateur par de vrais compteurs (Modbus, modules Tasmota…) qui publient en MQTT.

## Installation

Prérequis : Docker Engine et Docker Compose (testé sur Debian 13).

```bash
git clone https://github.com/zidnidigitalstudio-cmyk/ems-iso50001-textile.git
cd ems-iso50001-textile
cp .env.example .env        # remplacer les valeurs par des secrets aléatoires
docker compose up -d
set -a; . ./.env; set +a
docker compose exec influxdb influx setup --force --username admin \
  --password "$INFLUX_PASSWORD" --org usine --bucket ems --token "$INFLUX_TOKEN"
docker compose restart telegraf grafana simulateur
```

Grafana : http://localhost:3000 (utilisateur `admin`, mot de passe `GRAFANA_PASSWORD` du fichier `.env`). Le tableau de bord **« EMS Usine textile - ISO 50001 »** se charge automatiquement.

## Structure

```
docker-compose.yml              Mosquitto, Telegraf, InfluxDB, Grafana, simulateur
mosquitto/config/               configuration du broker MQTT
telegraf/telegraf.conf          MQTT -> InfluxDB
grafana/provisioning/           source de données et tableaux de bord
simulateur/simulateur.py        générateur de mesures
```

## Limites

Données simulées ; tarif de 1,10 DH/kWh (hypothèse) ; broker MQTT sans authentification (démonstrateur local). En production, il faudrait ajouter TLS et l'authentification MQTT, et valider les modèles sur des données réelles.
