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

    def digest(self, repo: str, tag: str) -> Optional[str]:
        token_url = f"https://ghcr.io/token?scope=repository:letsrevel/{repo}:pull"
        with urllib.request.urlopen(token_url, timeout=15) as resp:
            token = json.load(resp)["token"]
        req = urllib.request.Request(
            f"https://ghcr.io/v2/letsrevel/{repo}/manifests/{tag}", method="HEAD",
            headers={"Authorization": f"Bearer {token}", "Accept": self.ACCEPT})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.headers.get("Docker-Content-Digest")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise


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
