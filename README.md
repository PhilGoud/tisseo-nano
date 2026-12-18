# <img src="https://i.imgur.com/QHYgEPL.png" alt="Icône Toustéo" width="32" align="absmiddle" /> Toustéo

Application web et PWA légère permettant de consulter en temps réel les prochains passages, calculer un itinéraire, suivre les véhicules en direct et consulter l'info-trafic du réseau **Toustéo** (Toulouse et sa région).

## Aperçu

| Accueil (Favoris & Récents) | Vue arrêt (Jean Jaurès) |
| :---: | :---: |
| ![Home avec favoris et récents](https://i.imgur.com/POwRXFN.png) | ![Vue arrêt Jean Jaurès](https://i.imgur.com/smm1eMb.png) |

| Suivi de véhicule en direct | Mode panneau (`/display`) |
| :---: | :---: |
| ![Vue tracking de bus](https://i.imgur.com/QXbOo68.png) | ![Vue panneau](https://i.imgur.com/b4RgTJF.png) |

## Fonctionnalités

- **Prochains passages en temps réel** : recherche d'arrêt par nom ou géolocalisation (avec regroupement des arrêts/quais à proximité et insertion directe dans l'itinéraire), filtrage interactif par ligne, indicateur d'arrivée imminente et affichage des retards avec tri réel.
- **Calcul d'itinéraire** : recherche de trajets entre deux arrêts avec sélection rapide de l'arrêt de départ via la géolocalisation / modale des arrêts à proximité, horaires de départ/arrivée et détail des correspondances.
- **Suivi des véhicules en direct** : timeline dynamique de la course pour les bus, trams (Citadis) et métros (via `metro_schedule`), avec position estimée, tolérance adaptée par mode et recentrage automatique.
- **Info-Trafic** : filtrage par badges de lignes (automatique selon l'arrêt sélectionné) et bandeau défilant en mode panneau.
- **Mode Panneau (`/display/<stop_id>`)** : affichage plein écran pensé pour les écrans dédiés, avec indication du quai et conservation des lignes filtrées dans l'URL.
- **Partage & Retours (Gotify)** : partage rapide d'un arrêt ou d'une vue et envoi de retours/suggestions vers un serveur **Gotify** lorsqu'il est configuré.
- **PWA** : installable sur mobile et desktop avec mise en cache des ressources statiques, gestion de version (`?v=...`) et rechargement propre lors des mises à jour du Service Worker.

## Démarrage rapide

### Via Docker Compose (image Docker Hub + PostgreSQL — recommandé)

Crée un fichier `docker-compose.yml` (et un fichier `.env` si tu souhaites externaliser tes identifiants et tokens) :

```yaml
services:
  tousteo-db:
    image: postgres:16-alpine
    container_name: tousteo-db
    restart: unless-stopped
    environment:
      - POSTGRES_DB=tousteo
      - POSTGRES_USER=tousteo
      - POSTGRES_PASSWORD=change_me_db_password
      - TZ=Europe/Paris
    volumes:
      - ./pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U $${POSTGRES_USER} -d $${POSTGRES_DB}"]
      interval: 10s
      timeout: 5s
      retries: 5

  tousteo:
    image: philgoud/tousteo:latest
    container_name: tousteo
    restart: unless-stopped
    depends_on:
      tousteo-db:
        condition: service_healthy
    ports:
      - "2016:8000"
    environment:
      - TZ=Europe/Paris
      - LOG_LEVEL=INFO
      - DATA_DIR=/app/data
      - TMP_DIR=/app/tmp
      - DATABASE_URL=postgresql://tousteo:change_me_db_password@tousteo-db:5432/tousteo
      - GTFS_RT_URL=https://api.tisseo.fr/opendata/gtfsrt/GtfsRt.json
      - CACHE_DURATION=60
      - HTTP_TIMEOUT=15
      - NEARBY_STOPS_LIMIT=5
      - SEARCH_LIMIT=20
      - SCHEDULES_LIMIT=150
      # Optionnel : retours utilisateurs via Gotify
      - GOTIFY_URL=https://gotify.exemple.fr
      - GOTIFY_TOKEN=votre_token_application_gotify
    volumes:
      - ./data:/app/data
    tmpfs:
      - /app/tmp
```

Puis démarre la stack :

```bash
docker compose up -d
```

> **Note sur la géolocalisation** : l'API de géolocalisation du navigateur requiert un contexte sécurisé (**HTTPS** ou `localhost`). En accès HTTP non sécurisé sur une IP locale, la localisation navigateur peut être bloquée par le client.

### Configuration Gotify (optionnelle)

Pour activer l'envoi de retours/suggestions depuis l'application vers un serveur **Gotify** :

1. Crée une application dédiée dans ton interface Gotify et récupère son token.
2. Renseigne les deux variables d'environnement dans `docker-compose.yml` (ou via `docker run`) :
   - `GOTIFY_URL` : l'URL de base de ton instance Gotify (ex. `https://gotify.exemple.fr`).
   - `GOTIFY_TOKEN` : le token de l'application Gotify.

Au démarrage, l'application vérifie la configuration Gotify : si les variables sont absentes ou que le serveur est inaccessible, le bouton de retour reste masqué/désactivé sans bloquer le démarrage de l'application.

### Via Docker CLI (`docker run`)

Si tu disposes déjà d'une instance PostgreSQL accessible :

```bash
docker run -d \
  --name tousteo \
  --restart unless-stopped \
  -p 2016:8000 \
  -e TZ=Europe/Paris \
  -e DATABASE_URL=postgresql://tousteo:change_me_db_password@127.0.0.1:5432/tousteo \
  -e GOTIFY_URL=https://gotify.exemple.fr \
  -e GOTIFY_TOKEN=votre_token_application_gotify \
  -v ./data:/app/data \
  philgoud/tousteo:latest
```

### Depuis les sources (build local)

```bash
git clone https://github.com/PhilGoud/tousteo.git
cd tousteo
docker compose up -d --build
```

L'application est accessible par défaut sur le port `2016` (`http://localhost:2016`).

## Synchronisation des données GTFS (`sync_gtfs.sh`)

L'application s'appuie sur les données statiques GTFS du réseau Toustéo (arrêts, lignes, horaires théoriques et tracés) stockées dans `./data`, complétées en base PostgreSQL (notamment pour les grilles horaires métro).

Le script `sync_gtfs.sh` permet de maintenir ces données à jour automatiquement :
1. **Détection des mises à jour** : interroge l'API Open Data de Toulouse Métropole et compare l'empreinte SHA-256 de la dernière archive `.zip` publiée avec celle enregistrée localement (`.gtfs_state/last_sha256`).
2. **Extraction ciblée** : si l'archive a changé, extrait uniquement les fichiers nécessaires (`trips.txt`, `stop_times.txt`, `routes.txt`, `stops.txt`) dans `./data`.
3. **Rechargement automatique** : redémarre le conteneur Docker `tousteo` uniquement lorsqu'une mise à jour a été appliquée.

### Automatisation avec `cron`

Pour planifier la synchronisation GTFS et la mise à jour de la BAN 31, la configuration est centralisée dans `/etc/cron.d/tousteo` (avec logs dédiés `sync_gtfs.log` et `sync_ban_31.log`) :

```cron
0 */3 * * * root /DATA/stacks/tousteo/sync_gtfs.sh >> /DATA/stacks/tousteo/sync_gtfs.log 2>&1
30 4 * * * root /DATA/stacks/tousteo/sync_ban_31.sh >> /DATA/stacks/tousteo/sync_ban_31.log 2>&1
```

Assure-toi que les scripts sont exécutables (`chmod +x sync_gtfs.sh sync_ban_31.sh`).

## Mentions & Confidentialité

- Réalisé par **Phil_Goud** — Contact : [goud.so](https://goud.so)
- Projet personnel et indépendant basé sur les API publiques open data.
- **Toustéo** est la marque commerciale du réseau de transports en commun de Toulouse et sa région ; ce projet n'est pas lié à cette entreprise.
- Aucune donnée personnelle n'est collectée ni conservée lors de la visite.
