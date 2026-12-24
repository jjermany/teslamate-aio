"""Decide whether a scheduled run has anything new to build.

Compares the upstream images with the ones the published image was made from
(recorded in its LABEL). Every other kind of run always builds.
"""
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

LABEL = "teslamate-aio.upstream"
# Debian packages such as Mosquitto are installed on top of the upstream
# images, so their security updates need a rebuild of their own.
MAX_PACKAGE_AGE = timedelta(days=30)


def amd64_digest(manifest, whole):
    """The digest of the amd64 image, so rebuilds for other CPUs don't count."""
    for entry in manifest.get("manifests", []):
        platform = entry.get("platform", {})
        if (platform.get("os"), platform.get("architecture")) == ("linux", "amd64"):
            return entry["digest"]
    return whole


def packages_installed(config):
    """When the image's Debian packages were installed; the build cache can
    make that much earlier than the image itself."""
    for step in config.get("history", []):
        if "apt-get upgrade" in step.get("created_by", ""):
            seconds = re.match(r"[\d-]+T[\d:]+", step["created"]).group()
            return datetime.fromisoformat(seconds).replace(tzinfo=timezone.utc)
    return None


def reason_to_build(config, upstream, source_changed, now):
    """Why the image needs a rebuild, or None. `config` is the published one."""
    if source_changed:
        return "main has changes that are not published yet"
    published = ((config.get("config") or {}).get("Labels") or {}).get(LABEL)
    if not published:
        return "the published image does not say what it was built from"
    new = sorted(set(upstream.split()) - set(published.split()))
    if new:
        return "new upstream image: " + ", ".join(ref.split("@")[0] for ref in new)
    installed = packages_installed(config)
    if installed is None or now - installed >= MAX_PACKAGE_AGE:
        return f"Debian packages were last updated {MAX_PACKAGE_AGE.days} days ago or more"
    return None


def skopeo(*args):
    return subprocess.run(
        ["skopeo", "inspect", "--retry-times", "3", *args], check=True, stdout=subprocess.PIPE
    ).stdout


def upstream_digest(ref):
    raw = skopeo("--raw", f"docker://docker.io/{ref}")
    return amd64_digest(json.loads(raw), "sha256:" + hashlib.sha256(raw).hexdigest())


def source_changed_since(revision):
    # The same files the workflow's paths-ignore leaves out.
    return subprocess.run(
        ["git", "diff", "--quiet", revision, "HEAD", "--", ".", ":!README.md", ":!unraid"]
    ).returncode != 0


def published_reason(upstream):
    config = json.loads(skopeo("--config", f"docker://{os.environ['IMAGE']}:latest"))
    labels = (config.get("config") or {}).get("Labels") or {}
    revision = labels.get("org.opencontainers.image.revision", "unknown")
    return reason_to_build(
        config, upstream, source_changed_since(revision), datetime.now(timezone.utc)
    )


def main():
    upstream = " ".join(f"{ref}@{upstream_digest(ref)}" for ref in os.environ["UPSTREAM_IMAGES"].split())
    build = True
    if os.environ.get("ONLY_IF_UPDATED") == "true":
        reason = published_reason(upstream)
        build = reason is not None
        print(f"::notice::Update check: {reason or 'nothing new, not building'}")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"upstream={upstream}\nbuild={str(build).lower()}\n")


if __name__ == "__main__":
    main()
