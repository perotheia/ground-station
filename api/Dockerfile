# gs-api — the ground-station operator backend (FastAPI + uvicorn).
# Reuses ../fleet/fleet.py (the Mender client) mounted at /gs/fleet; the package
# itself ships here. Runs on the Mender network so it reaches the GW + gs-minio.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# A user of its own, not root, and not the security vault's user: gs-api holds the update server's token and
# the object store's key, and it is what the network talks to.
ARG GS_API_UID=10502
RUN groupadd --gid "$GS_API_UID" gsapi \
 && useradd --uid "$GS_API_UID" --gid "$GS_API_UID" --create-home --home-dir /home/gsapi --shell /usr/sbin/nologin gsapi

WORKDIR /gs/api
COPY pyproject.toml ./
COPY gs_api ./gs_api
RUN pip install --no-cache-dir .

# fleet.py is mounted at /gs/fleet by compose (clients.py loads it from there);
# the package resolves it relative to this dir's parent (parents[2] == /gs).
USER gsapi
ENV HOME=/home/gsapi
EXPOSE 8080
CMD ["uvicorn", "gs_api.app:app", "--host", "0.0.0.0", "--port", "8080"]
