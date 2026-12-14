# Tisséo Nano

Application web et PWA légère permettant de consulter en temps réel les prochains passages, le suivi des véhicules en direct et l'info-trafic du réseau **Tisséo** (Toulouse et sa région).

## Fonctionnalités

- **Prochains passages en temps réel** : recherche d'arrêt par nom ou géolocalisation, filtrage interactif par ligne, indicateur d'arrivée imminente (`< 2 min`) et affichage des retards.
- **Suivi de bus en direct** : timeline dynamique de la course avec position estimée du véhicule et recentrage automatique.
- **Info-Trafic** : filtrage par badges de lignes (automatique selon l'arrêt sélectionné) et bandeau défilant en mode panneau.
- **Mode Panneau (`/display/<stop_id>`)** : affichage plein écran pensé pour les écrans dédiés, avec conservation des lignes filtrées dans l'URL.
- **PWA** : installable sur mobile et desktop avec mise en cache des ressources statiques.

## Démarrage rapide (Docker)

    git clone https://github.com/PhilGoud/tisseo-nano.git
    cd tisseo-nano
    docker compose up -d --build

L'application est accessible par défaut sur le port `2015` (`http://localhost:2015`).

## Mentions & Confidentialité

- Réalisé par **Phil_Goud** — Contact : [goud.so](https://goud.so)
- Projet personnel et indépendant basé sur les API publiques open data.
- **Tisséo** est la marque commerciale du réseau de transports en commun de Toulouse et sa région ; ce projet n'est pas lié à cette entreprise.
- Aucune donnée personnelle n'est collectée ni conservée lors de la visite.
