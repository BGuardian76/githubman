"""ghcr.io registry access: image sizes and multi-arch child manifests.

The Packages REST API reports neither sizes nor which untagged versions are
platform manifests of a tagged multi-arch image, so we ask the registry.
"""

from __future__ import annotations

import httpx

REGISTRY = "https://ghcr.io"
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
ACCEPT = ", ".join(
    INDEX_TYPES
    + (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class Registry:
    def __init__(self, login: str, token: str, image: str):
        # registry paths are lowercase: "owner/name"
        self.image = f"{login}/{image}".lower()
        r = httpx.get(
            f"{REGISTRY}/token",
            params={"scope": f"repository:{self.image}:pull", "service": "ghcr.io"},
            auth=(login, token),
            timeout=30,
        )
        r.raise_for_status()
        self.http = httpx.Client(
            base_url=f"{REGISTRY}/v2/{self.image}",
            headers={"Authorization": f"Bearer {r.json()['token']}", "Accept": ACCEPT},
            timeout=30,
        )
        self._cache: dict[str, dict] = {}

    def manifest(self, ref: str) -> dict:
        if ref not in self._cache:
            r = self.http.get(f"/manifests/{ref}")
            r.raise_for_status()
            self._cache[ref] = r.json()
        return self._cache[ref]

    def children(self, digest: str) -> list[str]:
        """Digests referenced by an index (multi-arch / attestations); [] otherwise."""
        m = self.manifest(digest)
        if m.get("mediaType") in INDEX_TYPES or "manifests" in m:
            return [c["digest"] for c in m.get("manifests", [])]
        return []

    def blobs(self, digest: str) -> dict[str, int]:
        """digest -> size of every blob (config + layers) the version pulls in."""
        out: dict[str, int] = {}
        kids = self.children(digest)
        if kids:
            for kid in kids:
                try:
                    out.update(self.blobs(kid))
                except httpx.HTTPStatusError:
                    pass  # child already deleted
            return out
        m = self.manifest(digest)
        for blob in [m.get("config", {}), *m.get("layers", [])]:
            if "digest" in blob:
                out[blob["digest"]] = blob.get("size", 0)
        return out

    def size(self, digest: str) -> int:
        return sum(self.blobs(digest).values())
