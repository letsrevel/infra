"""Anonymous ghcr.io client for revelctl: tag digests and image labels. Stdlib only."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Optional

from revelctl_lib import CtlError

BE_REPO, FE_REPO = "revel", "revel-frontend"


class Registry:
    """Anonymous GHCR manifest lookup. Returns the digest or None when the tag is missing."""

    ACCEPT = ", ".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ])

    def _token(self, repo: str) -> str:
        with urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:letsrevel/{repo}:pull",
                                    timeout=15) as resp:
            return json.load(resp)["token"]

    def _open(self, repo: str, path: str, token: str, method: str = "GET", accept: Optional[str] = None):
        req = urllib.request.Request(
            f"https://ghcr.io/v2/letsrevel/{repo}/{path}", method=method,
            headers={"Authorization": f"Bearer {token}", "Accept": accept or self.ACCEPT})
        return urllib.request.urlopen(req, timeout=15)  # follows the blob redirect

    def _json(self, repo: str, path: str, token: str, accept: Optional[str] = None) -> dict:
        with self._open(repo, path, token, accept=accept) as resp:
            return json.load(resp)

    def digest(self, repo: str, tag: str) -> Optional[str]:
        token = self._token(repo)  # outside the try: a token error is not a missing tag
        try:
            with self._open(repo, f"manifests/{tag}", token, "HEAD") as resp:
                return resp.headers.get("Docker-Content-Digest")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def labels(self, repo: str, tag: str) -> dict[str, str]:
        """The image config labels (linux/amd64 for an index). Raises on any registry error."""
        token = self._token(repo)
        manifest = self._json(repo, f"manifests/{tag}", token)
        if "manifests" in manifest:  # an index: skip the attestation entries (platform unknown/unknown)
            pick = next((m for m in manifest["manifests"]
                         if (m.get("platform") or {}).get("os") == "linux"
                         and (m.get("platform") or {}).get("architecture") == "amd64"), None)
            if pick is None:
                raise ValueError("no linux/amd64 image in the index")
            manifest = self._json(repo, f"manifests/{pick['digest']}", token)
        config = self._json(repo, f"blobs/{manifest['config']['digest']}", token, accept="*/*")
        return (config.get("config") or {}).get("Labels") or {}


def check_registry(registry: Registry, be: str, fe: Optional[str]) -> dict[str, Optional[str]]:
    digests: dict[str, Optional[str]] = {}
    for key, repo, tag in (("be", BE_REPO, be), ("fe", FE_REPO, fe)):
        if tag is None:
            digests[key] = None
            continue
        try:
            digest = registry.digest(repo, tag)
        except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
            raise CtlError(f"Cannot check ghcr.io/letsrevel/{repo}:{tag}: {exc}", 2)
        if digest is None:
            raise CtlError(f"Tag not found: ghcr.io/letsrevel/{repo}:{tag}", 2)
        digests[key] = digest
    return digests
