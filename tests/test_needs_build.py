"""When the scheduled run rebuilds the image (.github/scripts/needs_build.py)."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "needs_build.py"
spec = importlib.util.spec_from_file_location("needs_build", SCRIPT)
needs_build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(needs_build)

NOW = datetime(2026, 12, 24, 6, tzinfo=timezone.utc)
UPSTREAM = "teslamate/teslamate:latest@sha256:aaa postgres:19-trixie@sha256:bbb"


def config(upstream=UPSTREAM, packages_age_days=3):
    installed = NOW - timedelta(days=packages_age_days)
    return {
        "config": {"Labels": {needs_build.LABEL: upstream} if upstream else None},
        "history": [
            {"created": "2026-01-01T00:00:00Z", "created_by": "base layer"},
            # Nanoseconds, the way BuildKit writes them.
            {
                "created": installed.strftime("%Y-%m-%dT%H:%M:%S.063155612Z"),
                "created_by": "RUN /bin/sh -c apt-get update && apt-get upgrade -y",
            },
        ],
    }


def reason(cfg, upstream=UPSTREAM, source_changed=False):
    return needs_build.reason_to_build(cfg, upstream, source_changed, NOW)


def test_nothing_new_means_no_build():
    assert reason(config()) is None


def test_a_new_upstream_image_is_built_and_named():
    newer = UPSTREAM.replace("sha256:aaa", "sha256:ccc")
    assert "teslamate/teslamate:latest" in reason(config(), newer)
    assert "postgres" not in reason(config(), newer)


def test_a_new_upstream_version_is_built():
    assert "postgres:20-trixie" in reason(config(), UPSTREAM.replace("19-trixie", "20-trixie"))


def test_an_image_without_the_label_is_rebuilt():
    assert reason(config(upstream=None))


def test_packages_are_refreshed_after_30_days():
    assert reason(config(packages_age_days=29)) is None
    assert "30 days" in reason(config(packages_age_days=30))


def test_unknown_package_age_is_rebuilt():
    cfg = config()
    cfg["history"] = []
    assert reason(cfg)


def test_merged_changes_that_were_never_published_are_built():
    assert "main" in reason(config(), source_changed=True)


def test_the_amd64_image_is_the_one_compared():
    index = {
        "manifests": [
            {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
        ]
    }
    assert needs_build.amd64_digest(index, "sha256:whole") == "sha256:amd"
    assert needs_build.amd64_digest({"layers": []}, "sha256:whole") == "sha256:whole"


def test_other_runs_build_without_reading_the_published_image(monkeypatch, tmp_path):
    def registry(*args):
        assert "--config" not in args, "read the published image"
        return b'{"manifests": []}'

    monkeypatch.setattr(needs_build, "skopeo", registry)
    monkeypatch.setenv("UPSTREAM_IMAGES", "postgres:19-trixie")
    monkeypatch.setenv("IMAGE", "ghcr.io/example/image")
    monkeypatch.setenv("ONLY_IF_UPDATED", "false")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))

    needs_build.main()

    out = (tmp_path / "out").read_text()
    assert "build=true" in out
    assert "upstream=postgres:19-trixie@sha256:" in out
