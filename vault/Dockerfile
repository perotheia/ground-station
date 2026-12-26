# The update tool the boards trust (mender-artifact 4.4.2, a static binary), from the image tools/swp-publish.sh pins,
# by digest: it signs every release (gs_vault/mender.py); openssl, in the base image, checks the signature.
FROM mendersoftware/create-artifact-worker:v4.1.5@sha256:2eeecfd17b36872105d43cd929c9c156e275a03590f80dce12da33a45b6f3af6 AS update-tool

# gs-vault: the security vault's signer. The ONLY container of the ground station that mounts /security-vault,
# and it runs as a user of its own (security model, section 3; docs/INSTALL-FLEET-HOST.md).
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# a fixed number, so that the host folder can be given to it before the first start (GS_VAULT_UID to change it)
# ssh-keygen checks a person's signed request (ssh-keygen -Y verify) and reads a public key that is listed
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*

ARG VAULT_UID=10501
RUN groupadd --gid "$VAULT_UID" vault && useradd --uid "$VAULT_UID" --gid "$VAULT_UID" --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin vault

WORKDIR /vault
COPY pyproject.toml ./
COPY gs_vault ./gs_vault
COPY --from=update-tool /usr/bin/mender-artifact /usr/local/bin/mender-artifact
RUN pip install --no-cache-dir .

USER vault
ENV GS_VAULT_DIR=/security-vault GS_WEB_TLS_DIR=/run/gs-web-tls
EXPOSE 8080
CMD ["uvicorn", "gs_vault.app:app", "--host", "0.0.0.0", "--port", "8080"]
