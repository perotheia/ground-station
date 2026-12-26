"""mender-artifact for the tests, vault's and API's: the pinned one (vault/Dockerfile), found once."""
from __future__ import annotations

from pathlib import Path

UPDATE_TOOL_IMAGE = ("mendersoftware/create-artifact-worker:v4.1.5"
                     "@sha256:2eeecfd17b36872105d43cd929c9c156e275a03590f80dce12da33a45b6f3af6")   # as vault/Dockerfile


def _update_tool() -> str:
    """mender-artifact for the signer under test: GS_MENDER_ARTIFACT, else one on PATH, else the vault image's own,
    copied once from the pinned image by docker. Without any, the signing tests FAIL (the signer says the update
    tool is not here): they are not passed over."""
    import os
    import shutil
    import subprocess
    if os.environ.get("GS_MENDER_ARTIFACT"):
        return os.environ["GS_MENDER_ARTIFACT"]
    if shutil.which("mender-artifact"):
        return shutil.which("mender-artifact")
    cache = Path.home() / ".cache" / "gs-vault-tests" / UPDATE_TOOL_IMAGE.rsplit(":", 1)[-1] / "mender-artifact"
    if not cache.is_file() and shutil.which("docker"):
        cache.parent.mkdir(parents=True, exist_ok=True)
        c = subprocess.run(["docker", "create", UPDATE_TOOL_IMAGE], capture_output=True, text=True)
        if c.returncode == 0:
            cid = c.stdout.strip()
            subprocess.run(["docker", "cp", f"{cid}:/usr/bin/mender-artifact", str(cache)], capture_output=True)
            subprocess.run(["docker", "rm", cid], capture_output=True)
    return str(cache) if cache.is_file() else "mender-artifact"
