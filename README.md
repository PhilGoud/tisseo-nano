# <img src="https://i.imgur.com/QHYgEPL.png" alt="Icône Tisséo Nano" width="32" align="absmiddle" /> Tisséo Nano

Application web et PWA légère permettant de consulter en temps réel les prochains passages, le suivi des véhicules en direct et l'info-trafic du réseau **Tisséo** (Toulouse et sa région).

## Aperçu

| Accueil (Favoris & Récents) | Vue arrêt (Jean Jaurès) |
| :---: | :---: |
| ![Home avec favoris et récents](https://i.imgur.com/prsAhcW.png) | ![Vue arrêt Jean Jaurès](https://i.imgur.com/j0pBsy6.png) |

| Suivi de bus en direct | Mode panneau (`/display`) |
| :---: | :---: |
| ![Vue tracking de bus](https://i.imgur.com/IyCMfcO.png) | ![Vue panneau](https://i.imgur.com/juhb5hD.png) |

## Fonctionnalités

- **Prochains passages en temps réel** : recherche d'arrêt par nom ou géolocalisation, filtrage interactif par ligne, indicateur d'arrivée imminente (`< 1 min` / `< 2 min`) et affichage des retards avec tri réel.
- **Suivi de bus en direct** : timeline dynamique de la course avec position estimée du véhicule et recentrage automatique.
- **Info-Trafic** : filtrage par badges de lignes (automatique selon l'arrêt sélectionné) et bandeau défilant en mode panneau.
- **Mode Panneau (`/display/<stop_id>`)** : affichage plein écran pensé pour les écrans dédiés, avec indication du quai et conservation des lignes filtrées dans l'URL.
- **Partage & Retours (Gotify)** : partage rapide d'un arrêt ou d'une vue et envoi de retours/suggestions vers un serveur **Gotify** lorsqu'il est configuré.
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
      # Optionnel : retours utilisateurs via Gotify
      - GOTIFY_URL=https://gotify.exemple.fr
      - GOTIFY_TOKEN=votre_token_application_gotify
    volumes:
      - ./data:/app/data
    tmpfs:
      - /app/tmp
```

Puis démarre le conteneur :

```bash
docker compose up -d
```

### Configuration Gotify (optionnelle)

Pour activer l'envoi de retours/suggestions depuis l'application vers un serveur **Gotify** :

1. Crée une application dédiée dans ton interface Gotify et récupère son token.
2. Renseigne les deux variables d'environnement dans `docker-compose.yml` (ou via `docker run`) :
   - `GOTIFY_URL` : l'URL de base de ton instance Gotify (ex. `https://gotify.exemple.fr`).
   - `GOTIFY_TOKEN` : le token de l'application Gotify.

Au démarrage, l'application vérifie la configuration Gotify : si les variables sont absentes ou que le serveur est inaccessible, le bouton de retour reste masqué/désactivé sans bloquer le démarrage de l'application.

### Via Docker CLI (`docker run`)

```bash
docker run -d \
  --name tisseo \
  --restart unless-stopped \
  -p 2015:8000 \
  -e TZ=Europe/Paris \
  -e GOTIFY_URL=https://gotify.exemple.fr \
  -e GOTIFY_TOKEN=votre_token_application_gotify \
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

## Synchronisation des données GTFS (`sync_gtfs.sh`)

L'application s'appuie sur les données statiques GTFS du réseau Tisséo (arrêts, lignes, horaires théoriques et tracés) stockées dans `./data`.

Le script `sync_gtfs.sh` permet de maintenir ces données à jour automatiquement :
1. **Détection des mises à jour** : interroge l'API Open Data de Toulouse Métropole et compare l'empreinte SHA-256 de la dernière archive `.zip` publiée avec celle enregistrée localement (`.gtfs_state/last_sha256`).
2. **Extraction ciblée** : si l'archive a changé, extrait uniquement les fichiers nécessaires (`trips.txt`, `stop_times.txt`, `routes.txt`, `stops.txt`) dans `./data`.
3. **Rechargement automatique** : redémarre le conteneur Docker `tisseo` uniquement lorsqu'une mise à jour a été appliquée.

### Automatisation avec `cron`

Pour vérifier quotidiennement les mises à jour (par exemple chaque nuit à 4h30) :

```bash
chmod +x sync_gtfs.sh
```

Puis ajoute la ligne suivante dans la crontab (`sudo crontab -e` si Docker nécessite les droits root) :

```cron
30 4 * * * /chemin/vers/tisseo-nano/sync_gtfs.sh >/dev/null 2>> /chemin/vers/tisseo-nano/sync_gtfs.log
```

## Mentions & Confidentialité

- Réalisé par **Phil_Goud** — Contact : [goud.so](https://goud.so)
- Projet personnel et indépendant basé sur les API publiques open data.
- **Tisséo** est la marque commerciale du réseau de transports en commun de Toulouse et sa région ; ce projet n'est pas lié à cette entreprise.
- Aucune donnée personnelle n'est collectée ni conservée lors de la visite.