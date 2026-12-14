# Tisséo Nano

Application web et PWA légère permettant de consulter en temps réel les prochains passages, le suivi des véhicules en direct et l'info-trafic du réseau **Tisséo** (Toulouse et sa région).

## Fonctionnalités

- **Prochains passages en temps réel** : recherche d'arrêt par nom ou géolocalisation, filtrage interactif par ligne, indicateur d'arrivée imminente (`< 2 min`) et affichage des retards.
- **Suivi de bus en direct** : timeline dynamique de la course avec position estimée du véhicule et recentrage automatique.
- **Info-Trafic** : filtrage par badges de lignes (automatique selon l'arrêt sélectionné) et bandeau défilant en mode panneau.
- **Mode Panneau (`/display/<stop_id>`)** : affichage plein écran pensé pour les écrans dédiés, avec conservation des lignes filtrées dans l'URL.
- **PWA** : installable sur mobile et desktop avec mise en cache des ressources statiques.

## Démarrage rapide

### Via Docker Compose (image Docker Hub — recommandé)

Crée un fichier `docker-compose.yml` :

```yaml
services:
  tisseo:
    image: philgoud/tisseo-nano:latest
    container_name: tisseo
    restart: unless-stopped
    ports:
      - "2015:8000"
    environment:
      - TZ=Europe/Paris
      - LOG_LEVEL=INFO
      - DATA_DIR=/app/data
      - TMP_DIR=/app/tmp
      - GTFS_RT_URL=https://api.tisseo.fr/opendata/gtfsrt/GtfsRt.json
      - CACHE_DURATION=60
      - HTTP_TIMEOUT=15
      - NEARBY_STOPS_LIMIT=5
      - SEARCH_LIMIT=20
      - SCHEDULES_LIMIT=150
    volumes:
      - ./data:/app/data
    tmpfs:
      - /app/tmp
```

Puis démarre le conteneur :

```bash
docker compose up -d
```

### Via Docker CLI (`docker run`)

```bash
docker run -d \
  --name tisseo \
  --restart unless-stopped \
  -p 2015:8000 \
  -e TZ=Europe/Paris \
  -v ./data:/app/data \
  philgoud/tisseo-nano:latest
```

### Depuis les sources (build local)

```bash
git clone https://github.com/PhilGoud/tisseo-nano.git
cd tisseo-nano
docker compose up -d --build
```

L'application est accessible par défaut sur le port `2015` (`http://localhost:2015`).

## Mentions & Confidentialité

- Réalisé par **Phil_Goud** — Contact : [goud.so](https://goud.so)
- Projet personnel et indépendant basé sur les API publiques open data.
- **Tisséo** est la marque commerciale du réseau de transports en commun de Toulouse et sa région ; ce projet n'est pas lié à cette entreprise.
- Aucune donnée personnelle n'est collectée ni conservée lors de la visite.