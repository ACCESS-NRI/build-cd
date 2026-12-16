"""
Finds the latest Prerelease of a spack manifest in a PR, for the `!update-configs` Comment Command.

Each manifest in a multi-manifest MDR is deployed separately, with its own Prerelease version and module name,
so neither can be inferred from the PR alone. Instead, they are read from the hidden marker in build-cd's
deployment comments on the PR (see scripts/jinja_template/templates/deployment-comment-body.md.j2), of the form:

    <!-- build-cd-prerelease {"spack_manifest_path": "ad/spack.yaml", "prerelease_version": "pr12-3", "deployments": [...]} -->
"""

import argparse
import json
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Any

from scripts.spack_manifest.getter import ReservedDefinitions

# Only comments made by build-cd (via github.token) are trusted to contain a Prerelease marker
BOT_LOGIN = "github-actions[bot]"
# Values in the marker are JSON-encoded with Jinja's `tojson`, which escapes '<' and '>', so '-->' can't appear in them
MARKER_REGEX = re.compile(r"<!-- build-cd-prerelease (.*?) -->")

# Must be kept in step with `spack_manifest` in the auto-configs-pr schema, whose directory part is the same as
# the manifest directory check in deploy.yml's check-spack-yaml job
SPACK_MANIFEST_REGEX = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_/-]*/)?spack\.yaml$")
# Values used in git branch names and shell arguments
NAME_REGEX = re.compile(r"^[A-Za-z0-9._-]+$")
# Module names are of the form NAME/VERSION, possibly with more '/'-separated components
MODULE_REGEX = re.compile(r"^[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)+$")
PRERELEASE_VERSION_REGEX = re.compile(r"^pr[0-9]+-[0-9]+$")


class PrereleaseError(Exception):
    """Raised when a usable Prerelease can't be found. The message is Markdown, and only contains validated values."""

    pass


def normalise_manifest_path(path: str) -> str:
    """Normalises a manifest path relative to the repository root, eg. './spack.yaml' -> 'spack.yaml'."""
    return posixpath.normpath(path)


def get_manifest_key(name: str, path: str) -> str:
    """
    Returns an identifier unique to each manifest in a repository.

    Must be kept in step with the manifest-key in deploy.yml's check-spack-yaml job:
    '<_name>' for the root manifest, or '<_name>.<'.'-separated manifest dir>' for manifests in a subdirectory.
    """
    manifest_dir = posixpath.dirname(normalise_manifest_path(path))

    if manifest_dir in ("", "."):
        return name

    return f"{name}.{manifest_dir.replace('/', '.')}"


def get_latest_prerelease(comments: list[dict[str, Any]], path: str) -> dict[str, Any] | None:
    """
    Returns the marker of the latest build-cd deployment comment for the given manifest, or None if there isn't one.

    Args:
        comments: PR comments, as returned by the GitHub REST API.
        path: Path to the manifest, relative to the repository root.
    """
    path = normalise_manifest_path(path)
    latest: dict[str, Any] | None = None

    for comment in sorted(comments, key=lambda c: c.get("created_at") or ""):
        if (comment.get("user") or {}).get("login") != BOT_LOGIN:
            continue

        for match in MARKER_REGEX.finditer(comment.get("body") or ""):
            try:
                marker = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue

            if (
                isinstance(marker, dict)
                and isinstance(marker.get("spack_manifest_path"), str)
                and normalise_manifest_path(marker["spack_manifest_path"]) == path
            ):
                latest = marker

    return latest


def resolve_prerelease(
    spack_manifest: str,
    comments: list[dict[str, Any]],
    target: str,
    repo_root: Path,
) -> dict[str, str]:
    """
    Resolves the latest Prerelease of a manifest in a PR, which must have been deployed successfully to the target.

    Args:
        spack_manifest: Path to the manifest, relative to repo_root, from the auto-configs-pr profile.
        comments: PR comments, as returned by the GitHub REST API.
        target: Deployment target of the auto-configs-pr profile, eg. 'gadi'. Compared case-insensitively with `_hpcs`.
        repo_root: Path to a checkout of the PR HEAD.

    Returns:
        A dict with the 'spack-manifest', 'manifest-key', 'module', 'root-sbd' and 'prerelease-version'.

    Raises:
        PrereleaseError: If there isn't a usable Prerelease. An older successful Prerelease is never used instead
            of a failed latest one, as it may not reflect the PR.
    """
    if not NAME_REGEX.fullmatch(target):
        raise PrereleaseError(f"The profile's target must match `{NAME_REGEX.pattern}`")

    path = normalise_manifest_path(spack_manifest)
    if not SPACK_MANIFEST_REGEX.fullmatch(path):
        raise PrereleaseError(f"The profile's `spack_manifest` must match `{SPACK_MANIFEST_REGEX.pattern}`")

    try:
        defs = ReservedDefinitions.from_file(str(repo_root / path))
        name = str(defs.get("name"))
        hpcs = [str(hpc) for hpc in defs.get_list("hpcs")]
    except Exception:
        raise PrereleaseError(f"`{path}` doesn't exist in this PR, or its `_name` or `_hpcs` couldn't be read")

    if not NAME_REGEX.fullmatch(name):
        raise PrereleaseError(f"The `_name` of `{path}` must match `{NAME_REGEX.pattern}`")

    if target.lower() not in {hpc.lower() for hpc in hpcs}:
        raise PrereleaseError(f"`{path}` isn't deployed to `{target}`, as it isn't in its `_hpcs`")

    prerelease = get_latest_prerelease(comments, path)
    if prerelease is None:
        raise PrereleaseError(f"No Prerelease of `{path}` was found in this PR. Push a change to it, or `!redeploy`")

    version = str(prerelease.get("prerelease_version", ""))
    if not PRERELEASE_VERSION_REGEX.fullmatch(version):
        version = "unknown"

    deployment = next(
        (
            d for d in prerelease.get("deployments", [])
            if isinstance(d, dict) and str(d.get("name", "")).lower() == target.lower()
        ),
        None,
    )
    if deployment is None or deployment.get("result") != "success":
        raise PrereleaseError(f"The latest Prerelease of `{path}` (`{version}`) wasn't deployed successfully to `{target}`")

    module = deployment.get("module_name")
    if not isinstance(module, str) or not MODULE_REGEX.fullmatch(module):
        raise PrereleaseError(f"The module name of the latest Prerelease of `{path}` (`{version}`) is missing or invalid")

    return {
        "spack-manifest": path,
        "manifest-key": get_manifest_key(name, path),
        "module": module,
        # Release modules in configs that start with '<root-sbd>/' are replaced by the Prerelease module.
        # This is taken from the module rather than `_name`, as projections can differ (eg. 'access-issm-ad/...')
        "root-sbd": module.split("/", 1)[0],
        "prerelease-version": version,
    }


def parse_args(args: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Finds the latest Prerelease of a spack manifest in a PR, from build-cd's deployment comments."
    )
    parser.add_argument(
        "--spack-manifest",
        type=str,
        required=True,
        help="Path to the spack manifest, relative to --repo-root, from the auto-configs-pr profile",
    )
    parser.add_argument(
        "--comments",
        type=Path,
        required=True,
        help="Path to a JSON file containing a list of the PR comments, as returned by the GitHub REST API",
    )
    parser.add_argument(
        "--target",
        type=str,
        required=True,
        help="Deployment target of the auto-configs-pr profile, eg. 'gadi'",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        required=True,
        help="Path to a checkout of the PR HEAD",
    )

    return parser.parse_args(args)


def write_outputs(outputs: dict[str, str]) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        for key, value in outputs.items():
            f.write(f"{key}={value}\n")


def main() -> int:
    args = parse_args(sys.argv[1:])

    with open(args.comments, "r") as f:
        comments = json.load(f)

    try:
        prerelease = resolve_prerelease(
            spack_manifest=args.spack_manifest,
            comments=comments,
            target=args.target,
            repo_root=args.repo_root,
        )
    except PrereleaseError as e:
        print(f"::error::{e}")
        write_outputs({"error-reason": str(e)})
        return 1

    print(f"Using {prerelease['module']}, the latest Prerelease of {prerelease['spack-manifest']}")
    write_outputs(prerelease)

    return 0


if __name__ == "__main__":
    sys.exit(main())
