import json
from pathlib import Path

import pytest

from scripts.jinja_template.render import render_using_context
from scripts.model_config_manifest.get_prerelease import (
    BOT_LOGIN,
    PrereleaseError,
    get_latest_prerelease,
    get_manifest_key,
    resolve_prerelease,
)

#### Helpers ####

def marker_comment(
    path: str,
    version: str,
    created_at: str,
    deployments: list[dict] | None = None,
    login: str = BOT_LOGIN,
) -> dict:
    """A deployment comment, as returned by the GitHub REST API, with a Prerelease marker."""
    if deployments is None:
        deployments = [{"name": "Gadi", "result": "success", "module_name": f"access-issm/{version}"}]

    marker = {"spack_manifest_path": path, "prerelease_version": version, "deployments": deployments}

    return {
        "user": {"login": login},
        "created_at": created_at,
        "body": f":rocket: Deployed\n\n<!-- build-cd-prerelease {json.dumps(marker)} -->",
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """An MDR with a root manifest, an `ad` manifest and a Setonix-only manifest."""
    manifests = {
        "spack.yaml": ["Gadi"],
        "ad/spack.yaml": ["Gadi"],
        "setonix/spack.yaml": ["Setonix"],
    }

    for path, hpcs in manifests.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(
            "spack:\n"
            "  definitions:\n"
            "  - _name: [access-issm]\n"
            f"  - _hpcs: [{', '.join(hpcs)}]\n"
        )

    return tmp_path

#### get_manifest_key ####

@pytest.mark.parametrize(
    "path, expected",
    [
        ("spack.yaml", "access-issm"),
        ("./spack.yaml", "access-issm"),
        ("ad/spack.yaml", "access-issm.ad"),
        ("a/b/spack.yaml", "access-issm.a.b"),
    ],
)
def test_get_manifest_key(path, expected):
    assert get_manifest_key("access-issm", path) == expected

#### get_latest_prerelease ####

def test_get_latest_prerelease__latest_for_manifest():
    comments = [
        marker_comment("ad/spack.yaml", "pr53-8", "2026-12-14T09:36:34Z"),
        marker_comment("./spack.yaml", "pr53-9", "2026-12-14T09:37:26Z"),
        marker_comment("ad/spack.yaml", "pr53-11", "2026-12-14T22:53:11Z"),
        # Out of order, older than the above
        marker_comment("ad/spack.yaml", "pr53-1", "2026-12-01T00:00:00Z"),
    ]

    assert get_latest_prerelease(comments, "ad/spack.yaml")["prerelease_version"] == "pr53-11"
    # Paths are normalised on both sides
    assert get_latest_prerelease(comments, "spack.yaml")["prerelease_version"] == "pr53-9"
    assert get_latest_prerelease(comments, "other/spack.yaml") is None


def test_get_latest_prerelease__ignores_untrusted_and_malformed():
    comments = [
        marker_comment("spack.yaml", "pr53-1", "2026-12-14T00:00:00Z"),
        # A user's comment can't be used to point configs at another module
        marker_comment("spack.yaml", "pr53-99", "2026-12-15T00:00:00Z", login="someone"),
        {"user": {"login": BOT_LOGIN}, "created_at": "2026-12-16T00:00:00Z", "body": "<!-- build-cd-prerelease {not json} -->"},
        {"user": {"login": BOT_LOGIN}, "created_at": "2026-12-16T00:00:00Z", "body": "No marker here"},
        {"user": None, "created_at": None, "body": None},
    ]

    assert get_latest_prerelease(comments, "spack.yaml")["prerelease_version"] == "pr53-1"

#### resolve_prerelease ####

@pytest.mark.parametrize(
    "spack_manifest, module, expected",
    [
        (
            "spack.yaml",
            "access-issm/pr53-9",
            {
                "spack-manifest": "spack.yaml",
                "manifest-key": "access-issm",
                "module": "access-issm/pr53-9",
                "root-sbd": "access-issm",
                "prerelease-version": "pr53-9",
            },
        ),
        (
            "ad/spack.yaml",
            "access-issm-ad/pr53-9",
            {
                "spack-manifest": "ad/spack.yaml",
                "manifest-key": "access-issm.ad",
                "module": "access-issm-ad/pr53-9",
                # Taken from the module, as the projection differs from _name
                "root-sbd": "access-issm-ad",
                "prerelease-version": "pr53-9",
            },
        ),
    ],
)
def test_resolve_prerelease__valid(repo, spack_manifest, module, expected):
    comments = [
        marker_comment(
            spack_manifest, "pr53-9", "2026-12-14T00:00:00Z",
            deployments=[{"name": "Gadi", "result": "success", "module_name": module}],
        ),
    ]

    # Targets are compared case-insensitively with _hpcs
    assert resolve_prerelease(spack_manifest, comments, "gadi", repo) == expected


@pytest.mark.parametrize("spack_manifest", ["../spack.yaml", "/abs/spack.yaml", "ad/other.yaml", "a b/spack.yaml", ".hidden/spack.yaml"])
def test_resolve_prerelease__invalid_path(repo, spack_manifest):
    with pytest.raises(PrereleaseError, match="spack_manifest"):
        resolve_prerelease(spack_manifest, [], "gadi", repo)


def test_resolve_prerelease__missing_manifest(repo):
    with pytest.raises(PrereleaseError, match="doesn't exist"):
        resolve_prerelease("missing/spack.yaml", [], "gadi", repo)


def test_resolve_prerelease__target_not_in_hpcs(repo):
    comments = [marker_comment("setonix/spack.yaml", "pr53-1", "2026-12-14T00:00:00Z")]

    with pytest.raises(PrereleaseError, match="_hpcs"):
        resolve_prerelease("setonix/spack.yaml", comments, "gadi", repo)


def test_resolve_prerelease__no_prerelease(repo):
    comments = [marker_comment("spack.yaml", "pr53-1", "2026-12-14T00:00:00Z")]

    with pytest.raises(PrereleaseError, match="No Prerelease of `ad/spack.yaml`"):
        resolve_prerelease("ad/spack.yaml", comments, "gadi", repo)


def test_resolve_prerelease__failed_latest_prerelease(repo):
    comments = [
        marker_comment("spack.yaml", "pr53-1", "2026-12-14T00:00:00Z"),
        marker_comment(
            "spack.yaml", "pr53-2", "2026-12-15T00:00:00Z",
            deployments=[{"name": "Gadi", "result": "failure", "module_name": ""}],
        ),
    ]

    # The older successful Prerelease isn't used, as it may not reflect the PR
    with pytest.raises(PrereleaseError, match="pr53-2"):
        resolve_prerelease("spack.yaml", comments, "gadi", repo)


def test_resolve_prerelease__no_deployment_to_target(repo):
    comments = [
        marker_comment(
            "spack.yaml", "pr53-1", "2026-12-14T00:00:00Z",
            deployments=[{"name": "Setonix", "result": "success", "module_name": "access-issm/pr53-1"}],
        ),
    ]

    with pytest.raises(PrereleaseError, match="wasn't deployed successfully"):
        resolve_prerelease("spack.yaml", comments, "gadi", repo)


@pytest.mark.parametrize("module", ["access-issm/pr53-1; rm -rf /", "access-issm/pr53-1\nevil=1", "no-version", "", None])
def test_resolve_prerelease__invalid_module(repo, module):
    comments = [
        marker_comment(
            "spack.yaml", "pr53-1", "2026-12-14T00:00:00Z",
            deployments=[{"name": "Gadi", "result": "success", "module_name": module}],
        ),
    ]

    with pytest.raises(PrereleaseError, match="module name"):
        resolve_prerelease("spack.yaml", comments, "gadi", repo)


def test_resolve_prerelease__invalid_target(repo):
    with pytest.raises(PrereleaseError, match="target"):
        resolve_prerelease("spack.yaml", [], "gadi; rm -rf /", repo)

#### Round trip with the deployment comment template ####

def test_deployment_comment_marker_round_trip(repo):
    deployments = [
        {"name": "Gadi", "result": "success", "module_name": "access-issm-ad/pr53-8", "modules_location": "/g/data/vk83/prerelease/modules"},
        {"name": "Setonix", "result": "failure", "module_name": "", "modules_location": ""},
    ]

    body = render_using_context(
        "scripts/jinja_template/templates/deployment-comment-body.md.j2",
        {
            "deployment_errors": "true",
            "run_url": "https://example.com",
            "root_sbd": "access-issm",
            "model": "ACCESS-ISSM",
            "prerelease_version": "pr53-8",
            "spack_manifest_path": "ad/spack.yaml",
            "head_sha": "b5812286f048e65ae8ff785372bfefcef1e1f3ef",
            # A '-->' in a value must not end the marker early
            "deployments": [{**d, "release_version": "<!-- --> 2026.07.0"} for d in deployments],
        },
    )

    comments = [{"user": {"login": BOT_LOGIN}, "created_at": "2026-12-14T00:00:00Z", "body": body}]

    assert resolve_prerelease("ad/spack.yaml", comments, "gadi", repo)["module"] == "access-issm-ad/pr53-8"
