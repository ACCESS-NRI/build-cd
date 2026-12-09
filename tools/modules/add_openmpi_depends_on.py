#!/usr/bin/env python3
"""
Make the root modulefile of every spack environment in one spack instance load openmpi
(`module load openmpi/VERSION` for Environment Modules, `depends-on openmpi/VERSION` for
Lmod), using the openmpi external module recorded in that environment's spack.lock.

For each `<environments-dir>/*/spack.lock`:
  1. ROOT is the package name of `spack.specs[0]` in the sibling spack.yaml
     (variants, `@` versions, compilers etc. stripped).
  2. The root modulefile is `<modules-dir>/*/<projection>`, where <projection> is
     `spack.modules.default.tcl.projections[ROOT]` rendered against the root spec in
     spack.lock (`{name}` and `{hash}`/`{hash:N}` are substituted, any other `{token}`
     is matched as a glob `*`).
     Environments in a scope listed in DEFAULT_SCOPE_MODULES_DIRS or given with
     --scope-modules-dir are looked for in that scope's modules directory first, then in
     <modules-dir> (where some of them were deployed), eg. `ukmo-restricted-scope` ->
     `<deployment-root>/restricted/ukmo/release/modules`. A match in both is a conflict.
     An environment is in a scope if its spack.yaml `_custom-scopes` definition lists it,
     or its spack.lock contains one of that scope's SCOPE_PACKAGES (for
     ukmo-restricted-scope: um, um7, gcom, gcom4).
  3. The openmpi version is the `external.module` of the `openmpi`/`nci-openmpi` spec
     found in the root spec's dependency closure in spack.lock.
  4. The modulefile's Environment Modules/Lmod autoload block gets openmpi as the first
     entry of each branch:
         if {![info exists ::env(LMOD_VERSION_MAJOR)]} {
             # Added by tools/modules/add_openmpi_depends_on.py from <spack.lock>
             module load openmpi/VERSION
             module load ...
         } else {
             # Added by tools/modules/add_openmpi_depends_on.py from <spack.lock>
             depends-on openmpi/VERSION
             depends-on ...
         }
     Modulefiles without exactly one such if/else block are skipped and reported.

It is a dry run unless --apply is given: it only prints the diff of what would change.
With --apply, originals are copied to --backup-dir first (which must be outside the
module tree, or the backups would show up in `module avail`), then the modulefiles
are rewritten in place so owner, group, mode and ACLs are preserved.

Modulefiles that already load a different openmpi are reported as conflicts and left
alone; --replace only rewrites lines previously added by this script.

Run once per spack instance, dry run first, e.g.:

    python3 add_openmpi_depends_on.py /g/data/vk83/apps/spack/0.20 \\
        --environments-dir /g/data/vk83/apps/spack/0.20/spack/var/spack/environments
    python3 add_openmpi_depends_on.py /g/data/vk83/apps/spack/0.22
    python3 add_openmpi_depends_on.py /g/data/vk83/apps/spack/1.1

then the same commands with `--apply`.

NOTE: a later `spack module tcl refresh` for an environment regenerates its modulefile
and drops the added lines.

Requires Python 3.9+ and PyYAML, eg. in a virtual environment:

    python3 -m venv ~/venvs/openmpi-depends-on
    source ~/venvs/openmpi-depends-on/bin/activate
    pip install -r tools/modules/requirements.txt
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import glob
import json
import os
import re
import shutil
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

SCRIPT_ID = "tools/modules/add_openmpi_depends_on.py"
MARKER_PREFIX = f"# Added by {SCRIPT_ID}"
LOAD_TEMPLATE = "module load {module}"  # Environment Modules (`if`) branch
DEPENDS_ON_TEMPLATE = "depends-on {module}"  # Lmod (`else`) branch
OPENMPI_PACKAGE_NAMES = {"openmpi", "nci-openmpi"}
# Environments with one of these in their `_custom-scopes` definition keep their modulefiles
# in this directory (relative to DEPLOYMENT_ROOT) instead of --modules-dir
DEFAULT_SCOPE_MODULES_DIRS = {"ukmo-restricted-scope": "restricted/ukmo/release/modules"}
# ...as are environments with any of these packages anywhere in their spack.lock, which covers
# environments deployed before `_custom-scopes` existed in the manifest
SCOPE_PACKAGES = {"ukmo-restricted-scope": {"um", "um7", "gcom", "gcom4"}}

# Package name at the start of a spec string, eg. `access-om2` in `access-om2@git.2024.03.0 +foo`
ROOT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+")
# Projection tokens, eg. `{name}`, `{hash:7}`, `{variants.ad}`
PROJECTION_TOKEN_RE = re.compile(r"\{[^{}]*\}")
HASH_TOKEN_RE = re.compile(r"^\{hash(?::(\d+))?\}$")
# Any (possibly indented, eg. inside an old-style autoload `if` block) line that loads openmpi
EXISTING_OPENMPI_RE = re.compile(
    r"^\s*(depends-on|prereq|prereq-all|always-load|module\s+load)\s+.*\b(nci-)?openmpi/"
)
# The autoload block: `if {![info exists ::env(LMOD_VERSION_MAJOR)]} {` ... `} else {` ... `}`
LMOD_IF_RE = re.compile(
    r"^\s*if\s*\{\s*!\s*\[\s*info\s+exists\s+(::)?env\(LMOD_VERSION_MAJOR\)\s*\]\s*\}\s*\{\s*$"
)
ELSE_RE = re.compile(r"^\s*\}\s*else\s*\{\s*$")
CLOSE_RE = re.compile(r"^\s*\}\s*$")

STATUSES = ["updated", "would-update", "already-present", "conflict", "skipped", "error"]


class Skip(Exception):
    """This environment/modulefile is deliberately not changed."""


class Conflict(Exception):
    """This modulefile needs a human to look at it."""


@dataclass
class Result:
    status: str
    lockfile: Path
    detail: str
    modulefile: Optional[Path] = None
    diff: str = ""


################
# spack.yaml   #
################


def _get(mapping: Any, key: str) -> Any:
    """dict.get that also accepts spack's `key::` override syntax (loaded by YAML as `key:`)."""
    if not isinstance(mapping, dict):
        return None
    return mapping.get(key, mapping.get(f"{key}:"))


def get_root_name(manifest: dict[str, Any]) -> str:
    specs = _get(_get(manifest, "spack"), "specs")
    if not specs:
        raise Skip("spack.yaml has no spack.specs")
    first = specs[0]
    if not isinstance(first, str):
        raise Skip(f"spack.specs[0] is not a spec string: {first!r}")
    match = ROOT_NAME_RE.match(first.strip())
    if not match:
        raise Skip(f"spack.specs[0] does not start with a package name: {first!r}")
    return match.group(0)


def get_env_scopes(manifest: dict[str, Any], lock: dict[str, Any], known_scopes: set[str]) -> dict[str, str]:
    """Which of known_scopes this environment is in, each mapped to the reason:
    - its `_custom-scopes` reserved definition lists it, eg. `- _custom-scopes: [ukmo-restricted-scope]`, or
    - spack.lock contains one of its SCOPE_PACKAGES (for environments from before `_custom-scopes`)."""
    found: dict[str, str] = {}
    for definition in _get(_get(manifest, "spack"), "definitions") or []:
        if isinstance(definition, dict) and "_custom-scopes" in definition:
            value = definition["_custom-scopes"] or []
            for scope in value if isinstance(value, list) else [value]:
                found.setdefault(str(scope), "_custom-scopes")

    lock_package_names = {
        spec.get("name") for spec in lock.get("concrete_specs", {}).values() if isinstance(spec, dict)
    }
    for scope, packages in SCOPE_PACKAGES.items():
        hits = sorted(lock_package_names & packages)
        if hits:
            found.setdefault(scope, f"spack.lock has {'/'.join(hits)}")

    return {scope: why for scope, why in found.items() if scope in known_scopes}


DEFAULT_TREE = "default"


def get_env_search_dirs(
    manifest: dict[str, Any], lock: dict[str, Any], default_dir: Path, scope_dirs: dict[str, Path]
) -> tuple[list[tuple[str, Path]], Optional[str]]:
    """The (tree name, modules directory) pairs to look for this environment's root modulefile in,
    and which scope the environment is in and why (if any).

    A scoped environment is looked for in its scope's directory and in the default one, since
    some environments that should be in a scope were deployed to the default directory."""
    default = (DEFAULT_TREE, default_dir)
    scopes = get_env_scopes(manifest, lock, set(scope_dirs))
    if not scopes:
        return [default], None
    if len(scopes) > 1:
        raise Conflict(f"in several scopes with their own modules directory: {scopes}")
    scope, why = next(iter(scopes.items()))
    scope_dir = scope_dirs[scope]
    label = f"{scope} via {why}"
    if not scope_dir.exists():
        # eg. older spack instances that have no restricted tree at all
        return [default], f"{label}; {scope_dir} doesn't exist"
    if not (scope_dir.is_dir() and os.access(scope_dir, os.R_OK | os.X_OK)):
        # Don't fall back silently: the modulefile could be in the tree we can't read
        raise PermissionError(f"modules directory for {scope} is not readable: {scope_dir}")
    return [(scope, scope_dir), default], label


def get_root_projection(manifest: dict[str, Any], root_name: str) -> str:
    projections = _get(_get(_get(_get(_get(manifest, "spack"), "modules"), "default"), "tcl"), "projections")
    projection = _get(projections, root_name)
    if not projection:
        raise Skip(f"no spack.modules.default.tcl.projections.{root_name} in spack.yaml")
    return str(projection)


################
# spack.lock   #
################


def get_root_hashes(lock: dict[str, Any], root_name: str) -> list[str]:
    concrete_specs: dict[str, Any] = lock.get("concrete_specs", {})
    hashes = [
        root["hash"]
        for root in lock.get("roots", [])
        if concrete_specs.get(root.get("hash"), {}).get("name") == root_name
    ]
    if not hashes:
        raise Skip(f"no root spec named {root_name} in spack.lock roots")
    return hashes


def get_openmpi_module(lock: dict[str, Any], root_hash: str) -> str:
    """Return the single openmpi external module in the dependency closure of root_hash."""
    concrete_specs: dict[str, Any] = lock.get("concrete_specs", {})

    seen: set[str] = set()
    queue: deque[str] = deque([root_hash])
    openmpi_specs: list[dict[str, Any]] = []
    while queue:
        spec_hash = queue.popleft()
        if spec_hash in seen:
            continue
        seen.add(spec_hash)
        spec = concrete_specs.get(spec_hash)
        if spec is None:
            continue
        if spec.get("name") in OPENMPI_PACKAGE_NAMES:
            openmpi_specs.append(spec)
        for dep in spec.get("dependencies", []) or []:
            if isinstance(dep, dict) and dep.get("hash"):
                queue.append(dep["hash"])

    if not openmpi_specs:
        raise Skip("no openmpi/nci-openmpi in the root spec's dependency closure")

    modules: set[str] = set()
    for spec in openmpi_specs:
        external_modules = (spec.get("external") or {}).get("module") or []
        if isinstance(external_modules, str):
            external_modules = [external_modules]
        modules.update(external_modules)

    if not modules:
        names = ", ".join(sorted({f"{s.get('name')}@{s.get('version')}" for s in openmpi_specs}))
        raise Skip(f"openmpi is spack-built, no external module ({names})")
    if len(modules) > 1:
        raise Conflict(f"multiple openmpi external modules in dependency closure: {sorted(modules)}")
    return modules.pop()


################
# modulefiles  #
################


def projection_to_glob(projection: str, root_name: str, root_hash: str) -> str:
    parts: list[str] = []
    last = 0
    for token in PROJECTION_TOKEN_RE.finditer(projection):
        parts.append(glob.escape(projection[last:token.start()]))
        text = token.group(0)
        hash_match = HASH_TOKEN_RE.match(text)
        if text == "{name}":
            parts.append(glob.escape(root_name))
        elif hash_match:
            length = int(hash_match.group(1)) if hash_match.group(1) else None
            parts.append(glob.escape(root_hash[:length] if length else root_hash))
        else:
            parts.append("*")
        last = token.end()
    parts.append(glob.escape(projection[last:]))
    return "".join(parts)


def _find_in_tree(modules_dir: Path, pattern: str) -> list[Path]:
    found: list[Path] = []
    for arch_dir in sorted(p for p in modules_dir.glob("*") if p.is_dir()):
        matches = sorted(Path(m) for m in glob.glob(str(arch_dir / pattern)) if Path(m).is_file())
        if len(matches) > 1:
            raise Conflict(f"projection matches several modulefiles in {arch_dir}: {[str(m) for m in matches]}")
        found.extend(matches)
    return found


def find_modulefiles(trees: list[tuple[str, Path]], pattern: str) -> tuple[str, list[Path]]:
    """The name of the one tree with modulefiles matching pattern, and those modulefiles."""
    hits = {name: files for name, directory in trees if (files := _find_in_tree(directory, pattern))}
    if not hits:
        raise Skip("no modulefile matching " + " or ".join(f"{d}/*/{pattern}" for _, d in trees))
    if len(hits) > 1:
        found = [str(f) for files in hits.values() for f in files]
        raise Conflict(f"modulefiles in more than one tree, pick one by hand: {found}")
    return next(iter(hits.items()))


def find_lmod_block(lines: list[str]) -> tuple[int, int, int]:
    """Return the line indexes of the `if {![info exists ::env(LMOD_VERSION_MAJOR)]} {`,
    `} else {` and closing `}` lines of the modulefile's single autoload block."""
    starts = [i for i, line in enumerate(lines) if LMOD_IF_RE.match(line)]
    if not starts:
        raise Skip("no `if {![info exists ::env(LMOD_VERSION_MAJOR)]} { ... } else { ... }` block")
    if len(starts) > 1:
        raise Conflict(f"{len(starts)} LMOD_VERSION_MAJOR blocks, expected one")

    start = starts[0]
    else_idx: Optional[int] = None
    depth = 0
    for i in range(start, len(lines)):
        if i > start and depth == 1 and ELSE_RE.match(lines[i]):
            if else_idx is not None:
                raise Skip("LMOD_VERSION_MAJOR block has more than one else")
            else_idx = i  # `} else {` closes and reopens: depth stays 1
            continue
        depth += lines[i].count("{") - lines[i].count("}")
        if depth <= 0:
            if else_idx is None or depth < 0 or not CLOSE_RE.match(lines[i]):
                raise Skip(f"LMOD_VERSION_MAJOR block at line {start + 1} is not a plain if/else block")
            return start, else_idx, i
    raise Skip(f"LMOD_VERSION_MAJOR block at line {start + 1} is never closed")


def _branch_indent(lines: list[str], open_idx: int, close_idx: int) -> str:
    """Indentation of the first non-blank line in a branch, or the opening line's indent + 4 spaces."""
    for line in lines[open_idx + 1:close_idx]:
        if line.strip():
            return line[: len(line) - len(line.lstrip())]
    opening = lines[open_idx]
    return opening[: len(opening) - len(opening.lstrip())] + "    "


def compute_new_text(text: str, module: str, lockfile: Path, replace: bool) -> Optional[str]:
    """Return the modulefile text with openmpi added to both branches of the autoload block,
    or None if it is already there."""
    lines = text.splitlines(keepends=True)
    if not lines or not lines[0].startswith("#%Module"):
        raise Skip("not a Tcl modulefile (no #%Module header)")

    desired_load = LOAD_TEMPLATE.format(module=module)
    desired_dep = DEPENDS_ON_TEMPLATE.format(module=module)
    marker = f"{MARKER_PREFIX} from {lockfile}"
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"

    if_idx, else_idx, end_idx = find_lmod_block(lines)

    existing = [i for i, line in enumerate(lines) if EXISTING_OPENMPI_RE.match(line)]
    if existing:
        in_if = [lines[i].strip() for i in existing if if_idx < i < else_idx]
        in_else = [lines[i].strip() for i in existing if else_idx < i < end_idx]
        if len(existing) == 2 and in_if == [desired_load] and in_else == [desired_dep]:
            return None

        managed = [i for i in existing if i > 0 and lines[i - 1].lstrip().startswith(MARKER_PREFIX)]
        unmanaged = [i for i in existing if i not in managed]
        if unmanaged or not replace:
            found = "; ".join(f"line {i + 1}: {lines[i].strip()}" for i in existing)
            hint = "" if unmanaged else " (added by this script; rerun with --replace to update)"
            raise Conflict(f"already loads a different/partial openmpi: {found}{hint}")
        # --replace: drop our old lines (and their markers), then insert afresh below
        for i in sorted(managed, reverse=True):
            del lines[i - 1:i + 1]
        if_idx, else_idx, end_idx = find_lmod_block(lines)

    # Insert into the else branch first, so if_idx/else_idx stay valid for the if branch
    for open_idx, close_idx, desired in ((else_idx, end_idx, desired_dep), (if_idx, else_idx, desired_load)):
        indent = _branch_indent(lines, open_idx, close_idx)
        lines[open_idx + 1:open_idx + 1] = [indent + marker + newline, indent + desired + newline]

    find_lmod_block(lines)  # sanity check: the block still parses
    return "".join(lines)


def write_in_place(path: Path, new_text: str, backup_dir: Path) -> Path:
    backup = backup_dir / str(path).lstrip("/")
    if backup.exists():
        raise FileExistsError(f"backup {backup} already exists, refusing to overwrite it")
    # Private top-level backup dir: copies of restricted modulefiles must not become readable to others
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)
    # Rewrite the existing inode rather than replacing the file, to keep owner/group/mode/ACLs
    with open(path, "r+", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.seek(0)
        f.write(new_text)
        f.truncate()
    return backup


################
# main         #
################


def process_lockfile(
    lockfile: Path,
    default_modules_dir: Path,
    args: argparse.Namespace,
    claimed: dict[Path, Path],
) -> list[Result]:
    try:
        manifest_path = lockfile.parent / "spack.yaml"
        if not manifest_path.is_file():
            raise Skip(f"no sibling {manifest_path.name}")
        with open(manifest_path) as f:
            manifest = yaml.safe_load(f) or {}
        with open(lockfile) as f:
            lock = json.load(f)

        trees, scope = get_env_search_dirs(manifest, lock, default_modules_dir, args.scope_modules_dirs)
        root_name = get_root_name(manifest)
        projection = get_root_projection(manifest, root_name)
        root_hashes = get_root_hashes(lock, root_name)
    except Skip as e:
        return [Result("skipped", lockfile, str(e))]
    except Conflict as e:
        return [Result("conflict", lockfile, str(e))]
    except Exception as e:  # noqa: BLE001 - report and carry on with the next environment
        return [Result("error", lockfile, f"{type(e).__name__}: {e}")]

    results: list[Result] = []
    for root_hash in root_hashes:
        label = f"{root_name}/{root_hash[:7]}" + (f" [{scope}]" if scope else "")
        try:
            module = get_openmpi_module(lock, root_hash)
            pattern = projection_to_glob(projection, root_name, root_hash)
            try:
                tree, modulefiles = find_modulefiles(trees, pattern)
                if scope and tree == DEFAULT_TREE:
                    label += f" (found in default {default_modules_dir}, not the scope's)"
            except Skip as e:
                if scope is None:
                    # Diagnose: is it in a scope's tree that this environment wasn't detected as being in?
                    elsewhere = [
                        f"{s}: {m}"
                        for s, d in args.scope_modules_dirs.items() if d.is_dir()
                        for m in glob.glob(str(d / "*" / pattern))
                    ]
                    if elsewhere:
                        raise Skip(
                            f"{e}; but found {elsewhere} - this environment has neither that scope in "
                            "_custom-scopes nor any of its SCOPE_PACKAGES in spack.lock"
                        ) from e
                raise
        except Skip as e:
            results.append(Result("skipped", lockfile, f"{label}: {e}"))
            continue
        except Conflict as e:
            results.append(Result("conflict", lockfile, f"{label}: {e}"))
            continue

        for modulefile in modulefiles:
            real = modulefile.resolve()
            shown = modulefile if real == modulefile else Path(f"{modulefile} -> {real}")
            detail = f"{label} -> {module}"
            if real in claimed:
                results.append(Result("conflict", lockfile, f"{detail}: modulefile also targeted by {claimed[real]}", shown))
                continue
            claimed[real] = lockfile
            try:
                with open(real, encoding="utf-8", errors="surrogateescape", newline="") as f:
                    text = f.read()
                new_text = compute_new_text(text, module, lockfile, args.replace)
                if new_text is None:
                    results.append(Result("already-present", lockfile, detail, shown))
                    continue
                diff = "".join(
                    difflib.unified_diff(
                        text.splitlines(keepends=True),
                        new_text.splitlines(keepends=True),
                        fromfile=str(real),
                        tofile=str(real),
                    )
                )
                if args.apply:
                    backup = write_in_place(real, new_text, args.backup_dir)
                    results.append(Result("updated", lockfile, f"{detail} (backup: {backup})", shown, diff))
                else:
                    results.append(Result("would-update", lockfile, detail, shown, diff))
            except Skip as e:
                results.append(Result("skipped", lockfile, f"{detail}: {e}", shown))
            except Conflict as e:
                results.append(Result("conflict", lockfile, f"{detail}: {e}", shown))
            except Exception as e:  # noqa: BLE001 - eg. PermissionError; report and carry on
                results.append(Result("error", lockfile, f"{detail}: {type(e).__name__}: {e}", shown))
    return results


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0].strip(),
        epilog="See the module docstring for details. Dry run unless --apply is given.",
    )
    parser.add_argument(
        "deployment_root",
        type=Path,
        help="Root of one spack instance, eg. /g/data/vk83/apps/spack/0.22",
    )
    parser.add_argument(
        "--environments-dir",
        type=Path,
        help="Directory of spack environments (default: DEPLOYMENT_ROOT/environments; "
        "for spack 0.20 use DEPLOYMENT_ROOT/spack/var/spack/environments)",
    )
    parser.add_argument(
        "--modules-dir",
        type=Path,
        help="Directory containing per-arch modulefile directories (default: DEPLOYMENT_ROOT/release/modules)",
    )
    parser.add_argument(
        "--scope-modules-dir",
        action="append",
        default=[],
        metavar="SCOPE=DIR",
        help="Modules directory for environments whose spack.yaml `_custom-scopes` includes SCOPE; "
        "a relative DIR is under DEPLOYMENT_ROOT. Repeatable; adds to/overrides "
        + ", ".join(f"{s}={d}" for s, d in DEFAULT_SCOPE_MODULES_DIRS.items()),
    )
    parser.add_argument("--apply", action="store_true", help="Actually modify modulefiles (default: dry run)")
    parser.add_argument(
        "--backup-dir",
        type=Path,
        help="Where originals are copied with --apply (default: ./modulefile-backups-<timestamp>)",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Update openmpi lines previously added by this script if the version differs",
    )
    parser.add_argument("--no-diff", action="store_true", help="Don't print diffs")
    args = parser.parse_args(argv)

    args.environments_dir = args.environments_dir or args.deployment_root / "environments"
    args.modules_dir = args.modules_dir or args.deployment_root / "release" / "modules"

    scope_dirs: dict[str, str] = dict(DEFAULT_SCOPE_MODULES_DIRS)
    for item in args.scope_modules_dir:
        scope, sep, directory = item.partition("=")
        if not (sep and scope and directory):
            parser.error(f"--scope-modules-dir expects SCOPE=DIR, got {item!r}")
        scope_dirs[scope] = directory
    # An absolute DIR replaces DEPLOYMENT_ROOT in the join
    args.scope_modules_dirs = {s: args.deployment_root / d for s, d in scope_dirs.items()}

    if args.backup_dir is None:
        args.backup_dir = Path.cwd() / f"modulefile-backups-{datetime.datetime.now():%Y%m%dT%H%M%S}"
    args.backup_dir = args.backup_dir.absolute()
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    for name in ("environments_dir", "modules_dir"):
        if not getattr(args, name).is_dir():
            print(f"error: --{name.replace('_', '-')} {getattr(args, name)} is not a directory", file=sys.stderr)
            return 2
    modules_dir = args.modules_dir.resolve()
    args.scope_modules_dirs = {s: d.resolve() for s, d in args.scope_modules_dirs.items()}
    for tree in [modules_dir, *args.scope_modules_dirs.values()]:
        if args.apply and args.backup_dir.resolve().is_relative_to(tree):
            print(f"error: --backup-dir {args.backup_dir} is inside {tree}; it would show up in `module avail`", file=sys.stderr)
            return 2

    lockfiles = sorted(args.environments_dir.glob("*/spack.lock"))
    if not lockfiles:
        print(f"error: no {args.environments_dir}/*/spack.lock found", file=sys.stderr)
        return 2

    print(f"{'APPLYING' if args.apply else 'DRY RUN'}: {len(lockfiles)} environments in {args.environments_dir}, modules in {modules_dir}")
    for scope, directory in args.scope_modules_dirs.items():
        packages = "/".join(sorted(SCOPE_PACKAGES.get(scope, ())))
        print(f"  environments in {scope} (_custom-scopes{f' or {packages} in spack.lock' if packages else ''}): "
              f"modules in {directory}, else the default above")
    if args.apply:
        print(f"Backups: {args.backup_dir}")
    print()

    claimed: dict[Path, Path] = {}
    results: list[Result] = []
    for lockfile in lockfiles:
        for result in process_lockfile(lockfile, modules_dir, args, claimed):
            results.append(result)
            print(f"[{result.status}] {result.lockfile.parent.name}: {result.detail}")
            if result.modulefile:
                print(f"    {result.modulefile}")
            if result.diff and not args.no_diff:
                print("    " + result.diff.rstrip("\n").replace("\n", "\n    "))

    print("\nSummary:")
    for status in STATUSES:
        count = sum(r.status == status for r in results)
        if count:
            print(f"  {status:16} {count}")

    return 1 if any(r.status in ("error", "conflict") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
