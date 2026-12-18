FROM python:3.11-slim

WORKDIR /app

# Définition du fuseau horaire
ENV TZ="Europe/Paris"
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN python3 -c "import urllib.request; urllib.request.urlretrieve('https://geo.api.gouv.fr/departements/31/communes?format=geojson&geometry=contour', '/app/communes_31.geojson')" || \
    python3 -c "import urllib.request; urllib.request.urlretrieve('https://raw.githubusercontent.com/gregoiredavid/france-geojson/master/departements/31-haute-garonne/communes-31-haute-garonne.geojson', '/app/communes_31.geojson')" || true

COPY . .

RUN chmod +x /app/sync_gtfs.sh /app/sync_ban_31.sh 2>/dev/null || true

ENV GUNICORN_PRELOAD="1"
CMD ["gunicorn", "--preload", "--worker-class", "gthread", "--bind", "0.0.0.0:8000", "--workers", "4", "--threads", "6", "--timeout", "60", "--keep-alive", "5", "--access-logfile", "/dev/null", "--log-level", "error", "app:app"]
