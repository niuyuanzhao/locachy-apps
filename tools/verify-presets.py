#!/usr/bin/env python3
"""Verify LOCachy app presets against live Arch Linux repositories and the AUR.

Modes:
  --discover [--only NAME,NAME] [--providers PATH] [--matrix-out PATH]
      Validate every apps/*.conf via locachy_apps, resolve its package, extras,
      and full transitive AUR dependency graph (including virtual provides and
      recorded provider choices via locachy_aur), and emit {"repo": [...], "aur": [...]}.
  --verify-repo PRESET [PRESET ...]
      Install repo presets and their extras with pacman, then verify command,
      declared .desktop files, and ELF shared-library resolution (ldd).
  --verify-aur PRESET
      Build an AUR preset and its transitive AUR dependencies in topological
      order with makepkg as an unprivileged builder user, install the built
      packages and extras, then verify command, .desktop files, and ELF ldd.
"""

import argparse
from collections import defaultdict, deque
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True

VKS_URL = "https://keys.openpgp.org/vks/v1/by-fingerprint/{fpr}"
AUR_GIT_BASE = "https://aur.archlinux.org"
USER_AGENT = "locachy-preset-verify/1"
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
MISSING_LDD_RE = re.compile(r"^\s*(\S+)\s+=>\s+not found")
SRCINFO_DEP_KEYS = (
    "depends",
    "makedepends",
    "checkdepends",
    "depends_x86_64",
    "makedepends_x86_64",
    "checkdepends_x86_64",
)
RPC_DEP_FIELDS = ("Depends", "MakeDepends", "CheckDepends")


def load_locachy_modules(locachy_src):
    """Import locachy_apps and locachy_aur directly from a LOCachy checkout."""
    link_dir = Path(locachy_src).resolve() / "link"
    if not link_dir.is_dir():
        raise RuntimeError(f"LOCachy link helper directory not found: {link_dir}")
    link_str = str(link_dir)
    if link_str not in sys.path:
        sys.path.insert(0, link_str)

    loaded = {}
    for mod_name in ("locachy_apps", "locachy_aur"):
        path = link_dir / f"{mod_name}.py"
        if not path.is_file():
            raise RuntimeError(f"missing LOCachy helper module: {path}")
        spec = importlib.util.spec_from_file_location(mod_name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        loaded[mod_name] = mod
    return loaded["locachy_apps"], loaded["locachy_aur"]


def run_cmd(cmd, cwd=None, env=None, input_bytes=None, timeout=600):
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=env,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )


def fetch_bytes(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def tail_lines(text, limit=60):
    lines = text.strip().splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join(lines[-limit:])


def dep_name(spec):
    return re.split(r"[<>=]", spec, maxsplit=1)[0]


def pacman_in_repo(spec):
    return subprocess.run(
        ["pacman", "-Sp", "--", spec],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    ).returncode == 0


def pacman_installed(spec):
    return subprocess.run(
        ["pacman", "-T", "--", spec],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    ).returncode == 0


def pacman_local_version(pkg):
    proc = run_cmd(["pacman", "-Q", "--", pkg], timeout=30)
    if proc.returncode != 0:
        return ""
    parts = proc.stdout.decode("utf-8", errors="replace").strip().split()
    return parts[1] if len(parts) >= 2 else ""


def pacman_sync_version(pkg):
    proc = run_cmd(["pacman", "-Si", "--", pkg], env=dict(os.environ, LC_ALL="C"), timeout=30)
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("Version"):
            return line.split(":", 1)[1].strip()
    return ""


def parse_srcinfo_fields(text):
    fields = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or " = " not in line:
            continue
        k, v = line.split(" = ", 1)
        fields.setdefault(k, []).append(v)
    return fields


def parse_presets(apps_mod, apps_dir, only=None):
    """Validate the whole catalog via locachy_apps and return parsed preset dicts."""
    fmt, raw_presets = apps_mod.validate_tree(str(apps_dir))
    parsed = {
        name: apps_mod.preset_values(name, data, fmt)
        for name, data in sorted(raw_presets.items())
    }
    if only:
        requested = [item.strip() for item in only if item.strip()]
        unknown = [name for name in requested if name not in parsed]
        if unknown:
            raise RuntimeError(f"unknown preset(s): {', '.join(unknown)}")
        parsed = {name: parsed[name] for name in requested}
    return fmt, parsed


def resolve_providers_path(args):
    """Return the provider-choices path from --providers or default tools/ci-providers.conf."""
    if args.providers:
        return Path(args.providers)
    default_path = Path(args.apps_dir) / "tools" / "ci-providers.conf"
    return default_path if default_path.is_file() else None


def load_providers(args, aur_mod):
    """Load recorded AUR provider choices from --providers (or default ci-providers.conf)."""
    path = resolve_providers_path(args)
    if path is None:
        return {}, None
    if args.providers and not path.is_file():
        raise RuntimeError(f"AUR provider file not found: {path}")
    if not path.is_file():
        return {}, None
    return aur_mod.read_providers(str(path)), path


def format_ambiguous_provider_error(aur_mod, exc, providers_path=None):
    """Format an AmbiguousProviderError with every capability, stale record, and candidate."""
    target = str(providers_path) if providers_path else "tools/ci-providers.conf"
    lines = [
        "ambiguous AUR provider(s) require an explicit choice (zero-guess policy):",
    ]
    ambiguous = getattr(exc, "ambiguous", None) or ()
    for entry in ambiguous:
        cap, spec, candidates, *rest = entry
        previous = rest[0] if rest else ""
        header = f"  capability '{cap}' (required by '{spec}')"
        if previous:
            header += (
                f" — recorded provider '{previous}' in {target} is stale "
                f"and no longer satisfies '{spec}'"
            )
        lines.append(header + ":")
        for cand in candidates or ():
            if isinstance(cand, dict):
                name = cand.get("Name", "?")
                ver = cand.get("Version", "-")
                votes = cand.get("NumVotes", 0)
                ood = " [out-of-date]" if cand.get("OutOfDate") else ""
                desc = (cand.get("Description") or "").strip()
                desc_part = f" — {desc}" if desc else ""
                lines.append(f"    - {name} {ver} (votes: {votes}){ood}{desc_part}")
            else:
                lines.append(f"    - {cand}")
    if not ambiguous:
        formatted = (
            aur_mod.format_provider_choices(ambiguous)
            if hasattr(aur_mod, "format_provider_choices")
            else str(exc)
        )
        if formatted:
            lines.append(formatted)
    lines.append(
        f"Record the chosen package(s) as '<capability>=<package>' in {target} "
        "(or update any stale entry shown above)."
    )
    return "\n".join(lines)


def resolve_aur_closure(aur_mod, root_specs, *, exact_roots=None, providers=None, providers_path=None):
    """Resolve root AUR package specs and their transitive AUR dependencies.

    Uses locachy_aur's canonical provides-aware resolver with explicit recorded
    provider choices (never silently guessing when multiple AUR providers match).
    Returns (packages_by_name, resolved_root_map, edges_by_name).
    """
    if not hasattr(aur_mod, "resolve_aur_packages"):
        raise RuntimeError(
            "locachy_aur.resolve_aur_packages is required; update the LOCachy checkout (--locachy-src)"
        )

    ambiguous_exc = getattr(aur_mod, "AmbiguousProviderError", ())
    exact = set(exact_roots or ())
    prov = dict(providers or {})
    try:
        root_res = aur_mod.resolve_aur_packages(
            list(root_specs), exact_roots=exact, strict=True, providers=prov
        )
        resolved_roots = {}
        root_pkgs = {}
        for spec in root_specs:
            bare = dep_name(spec)
            if spec in root_res:
                pkg = root_res[spec]
            elif bare in root_res:
                pkg = root_res[bare]
            else:
                raise RuntimeError(f"AUR package could not be resolved: {spec}")
            pkg_name = pkg["Name"] if isinstance(pkg, dict) else str(pkg)
            resolved_roots[spec] = pkg_name
            if isinstance(pkg, dict):
                root_pkgs[pkg_name] = pkg

        roots_map = {name: {name} for name in resolved_roots.values()}

        def policy(dep):
            if pacman_installed(dep) or pacman_in_repo(dep):
                return None
            return dep, True

        packages, _provenance = aur_mod.dependency_closure(
            roots_map, policy, strict=True, providers=prov
        )

        # Map every AUR dependency spec of every discovered package to its resolved
        # AUR package name so we can build an exact topological build order.
        unresolved_dep_specs = set()
        for pkg in packages.values():
            for field in RPC_DEP_FIELDS:
                for dep in pkg.get(field, []) or []:
                    if pacman_installed(dep) or pacman_in_repo(dep):
                        continue
                    bare = dep_name(dep)
                    if bare not in packages:
                        unresolved_dep_specs.add(dep)

        spec_to_pkg = {}
        if unresolved_dep_specs:
            known_roots = list(root_pkgs.values())
            res_map = aur_mod.resolve_aur_packages(
                sorted(unresolved_dep_specs),
                strict=True,
                providers=prov,
                known_roots=known_roots,
            )
            for spec, entry in res_map.items():
                name = entry["Name"] if isinstance(entry, dict) else str(entry)
                spec_to_pkg[spec] = name
                spec_to_pkg[dep_name(spec)] = name
    except ambiguous_exc as exc:
        raise RuntimeError(format_ambiguous_provider_error(aur_mod, exc, providers_path)) from exc

    edges = {}
    for pkg_name, pkg in packages.items():
        deps = set()
        for field in RPC_DEP_FIELDS:
            for dep in pkg.get(field, []) or []:
                if pacman_installed(dep) or pacman_in_repo(dep):
                    continue
                bare = dep_name(dep)
                target = bare if bare in packages else spec_to_pkg.get(dep) or spec_to_pkg.get(bare)
                if target and target in packages and target != pkg_name:
                    deps.add(target)
        edges[pkg_name] = deps

    return packages, resolved_roots, edges


def topological_pkgbases(packages, edges):
    """Order AUR PackageBases dependency-first (Kahn's algorithm).

    Split packages sharing a PackageBase are built once together.
    """
    base_to_pkgs = defaultdict(list)
    for name, pkg in sorted(packages.items()):
        base_to_pkgs[pkg["PackageBase"]].append(name)

    base_deps = {base: set() for base in base_to_pkgs}
    dependents = {base: set() for base in base_to_pkgs}
    for name, deps in edges.items():
        src_base = packages[name]["PackageBase"]
        for dep in deps:
            dep_base = packages[dep]["PackageBase"]
            if dep_base != src_base:
                base_deps[src_base].add(dep_base)
                dependents[dep_base].add(src_base)

    indeg = {base: len(deps) for base, deps in base_deps.items()}
    ready = deque(sorted(base for base, deg in indeg.items() if deg == 0))
    order = []
    while ready:
        base = ready.popleft()
        order.append((base, base_to_pkgs[base]))
        for nxt in sorted(dependents[base]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)

    if len(order) != len(base_to_pkgs):
        remaining = sorted(set(base_to_pkgs) - {b for b, _ in order})
        raise RuntimeError(f"dependency cycle in AUR graph: {', '.join(remaining)}")
    return order


def resolve_command_target(preset):
    """Return the executable path to check for a preset's command + arguments."""
    cmd = preset["command"]
    if cmd == "/usr/bin/env":
        args = shlex.split(preset.get("arguments", ""))
        for tok in args:
            if tok == "--" or tok.startswith("-") or ENV_ASSIGN_RE.match(tok):
                continue
            if tok.startswith("/"):
                return tok
            return cmd
    return cmd


def check_command_and_desktops(preset):
    """Verify the preset command is executable and declared .desktop files exist."""
    target = resolve_command_target(preset)
    if not os.path.isfile(target) or not os.access(target, os.X_OK):
        raise RuntimeError(f"command target is missing or not executable: {target}")

    desktops = preset.get("desktop", "").split()
    missing_desktops = []
    for entry in desktops:
        path = Path("/usr/share/applications") / entry
        if not path.is_file():
            missing_desktops.append(str(path))
    if missing_desktops:
        raise RuntimeError(f"missing .desktop file(s): {', '.join(missing_desktops)}")
    return target


_FILES_DB_SYNCED = False
_SONAME_PROVIDERS_CACHE = {}


def package_optdepends(pkg):
    """Return bare package names declared in Optional Deps of an installed package."""
    proc = run_cmd(["pacman", "-Qi", "--", pkg], env=dict(os.environ, LC_ALL="C"), timeout=30)
    if proc.returncode != 0:
        return set()
    opts = set()
    in_opt = False
    for raw in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if raw.startswith("Optional Deps"):
            in_opt = True
            val = raw.split(":", 1)[1].strip()
        elif in_opt and raw.startswith(" "):
            val = raw.strip()
        else:
            in_opt = False
            continue
        if not val or val == "None":
            continue
        # Format: "pkg: description [installed]" or "pkg>=1.0: description"
        name = val.split(":", 1)[0].split()[0]
        name = re.split(r"[<>=]", name, maxsplit=1)[0].strip()
        if name:
            opts.add(name)
    return opts


def soname_providers(soname):
    """Return repo package names providing a library filename via pacman -F."""
    global _FILES_DB_SYNCED
    if soname in _SONAME_PROVIDERS_CACHE:
        return _SONAME_PROVIDERS_CACHE[soname]
    if not _FILES_DB_SYNCED:
        sync = run_cmd(["pacman", "-Fy", "--noconfirm"], env=dict(os.environ, LC_ALL="C"), timeout=180)
        _FILES_DB_SYNCED = sync.returncode == 0
    providers = set()
    if _FILES_DB_SYNCED:
        proc = run_cmd(["pacman", "-F", "--machinereadable", "--", soname],
                       env=dict(os.environ, LC_ALL="C"), timeout=60)
        if proc.returncode == 0:
            for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split("\x00")
                if len(parts) >= 4 and parts[3].rsplit("/", 1)[-1] == soname:
                    providers.add(parts[1])
    _SONAME_PROVIDERS_CACHE[soname] = providers
    return providers


def check_elf_ldd(pkg_names, *, cmd_target=None, allow_optdepends=False):
    """Mirror locachy-app's ELF ldd check on regular ELF executables with PT_INTERP.

    When allow_optdepends is True (used for official Arch repo packages), a
    missing shared library on a non-command auxiliary ELF (such as an optional
    plug-in) is exempted only when Arch's pacman files database proves it is
    provided by a package listed in the package's own Optional Deps.
    """
    missing = set()
    checked_bins = 0
    seen_pkgs = []
    resolved_cmd = os.path.realpath(cmd_target) if cmd_target else None
    for pkg in pkg_names:
        if pkg in seen_pkgs:
            continue
        seen_pkgs.append(pkg)
        optdeps = None
        proc = run_cmd(["pacman", "-Qlq", "--", pkg], timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"pacman -Qlq {pkg} failed:\n{tail_lines(proc.stdout.decode('utf-8', 'replace'))}")
        for raw_path in proc.stdout.decode("utf-8", errors="replace").splitlines():
            p = raw_path.strip()
            if not p or p.endswith("/"):
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                with open(p, "rb") as fh:
                    magic = fh.read(4)
            except OSError:
                continue
            if magic != b"\x7fELF":
                continue
            re_proc = run_cmd(["readelf", "-lW", p], env=dict(os.environ, LC_ALL="C"), timeout=30)
            if re_proc.returncode != 0:
                continue
            if b"program interpreter" not in re_proc.stdout:
                continue
            checked_bins += 1
            is_cmd = resolved_cmd is not None and os.path.realpath(p) == resolved_cmd
            ldd_proc = run_cmd(["ldd", p], env=dict(os.environ, LC_ALL="C"), timeout=60)
            out = ldd_proc.stdout.decode("utf-8", errors="replace")
            for line in out.splitlines():
                m = MISSING_LDD_RE.match(line)
                if not m:
                    continue
                soname = m.group(1)
                if allow_optdepends and not is_cmd:
                    if optdeps is None:
                        optdeps = package_optdepends(pkg)
                    if optdeps:
                        matched = sorted(soname_providers(soname) & optdeps)
                        if matched:
                            sys.stdout.write(
                                f"note: {pkg}: {p} -> {soname} provided by optdepends ({', '.join(matched)})\n"
                            )
                            continue
                missing.add(f"{pkg}: {p} -> {soname} => not found")
    if missing:
        raise RuntimeError("missing shared libraries:\n" + "\n".join(sorted(missing)))
    return checked_bins


def ensure_builder_user(name="builder"):
    proc = run_cmd(["id", "-u", name], timeout=15)
    if proc.returncode != 0:
        res = run_cmd(["useradd", "-m", "-s", "/bin/bash", name], timeout=30)
        if res.returncode != 0:
            raise RuntimeError(f"useradd {name} failed:\n{res.stdout.decode('utf-8', 'replace')}")


def import_pgp_keys(builder_user, keys):
    if not keys:
        return
    for fpr in sorted(set(keys)):
        imported = False
        try:
            key_bytes = fetch_bytes(VKS_URL.format(fpr=urllib.parse.quote(fpr)), timeout=30)
            proc = run_cmd(
                ["runuser", "-u", builder_user, "--", "gpg", "--batch", "--import"],
                input_bytes=key_bytes,
                timeout=60,
            )
            if proc.returncode == 0:
                imported = True
        except Exception:
            pass
        if not imported:
            for server in ("hkps://keyserver.ubuntu.com", "hkps://keys.openpgp.org", "hkps://pgp.surf.nl"):
                proc = run_cmd(
                    ["runuser", "-u", builder_user, "--", "gpg", "--batch", "--keyserver", server, "--recv-keys", fpr],
                    timeout=90,
                )
                if proc.returncode == 0:
                    imported = True
                    break
        if not imported:
            raise RuntimeError(f"failed to import upstream PGP key {fpr} into {builder_user} keyring")


def git_clone_aur(pkgbase, dest):
    url = f"{AUR_GIT_BASE}/{urllib.parse.quote(pkgbase)}.git"
    last_err = ""
    for attempt in range(1, 4):
        shutil.rmtree(dest, ignore_errors=True)
        proc = run_cmd(["git", "clone", "--depth", "1", "--quiet", url, str(dest)], timeout=180)
        if proc.returncode == 0:
            return
        last_err = proc.stdout.decode("utf-8", errors="replace")
        if attempt < 3:
            time.sleep(attempt * 3)
    raise RuntimeError(f"git clone {url} failed after 3 attempts:\n{tail_lines(last_err)}")


def pacman_install(pkgs, *, asdeps=False, timeout=900):
    if not pkgs:
        return
    cmd = ["pacman", "-S", "--needed", "--noconfirm"]
    if asdeps:
        cmd.append("--asdeps")
    cmd.append("--")
    cmd.extend(pkgs)
    proc = run_cmd(cmd, env=dict(os.environ, LC_ALL="C"), timeout=timeout)
    if proc.returncode != 0:
        out = proc.stdout.decode("utf-8", errors="replace")
        raise RuntimeError(f"pacman -S {' '.join(pkgs)} failed:\n{tail_lines(out)}")


def write_ci_makepkg_conf(path=Path("/tmp/ci-makepkg.conf")):
    nproc = os.cpu_count() or 2
    path.write_text(
        "source_makepkg_config /etc/makepkg.conf\n"
        f'MAKEFLAGS="-j{nproc}"\n'
        "OPTIONS+=(!debug !lto)\n"
        "PKGEXT='.pkg.tar'\n",
        encoding="utf-8",
    )
    return path


def build_and_install_aur_base(pkgbase, pkgnames, target_pkgs, mkconf):
    """Clone, resolve repo deps, import PGP keys, build with makepkg, and install."""
    build_dir = Path("/build") / pkgbase
    pkgdest = Path("/build/pkgs") / pkgbase
    shutil.rmtree(build_dir, ignore_errors=True)
    shutil.rmtree(pkgdest, ignore_errors=True)
    pkgdest.mkdir(parents=True, exist_ok=True)

    git_clone_aur(pkgbase, build_dir)
    chown = run_cmd(["chown", "-R", "builder:builder", str(build_dir), str(pkgdest)], timeout=60)
    if chown.returncode != 0:
        raise RuntimeError(f"chown failed for {pkgbase}:\n{chown.stdout.decode('utf-8', 'replace')}")

    srcinfo_proc = run_cmd(
        ["runuser", "-u", "builder", "--", "makepkg", "--printsrcinfo"],
        cwd=build_dir,
        timeout=60,
    )
    srcinfo_text = srcinfo_proc.stdout.decode("utf-8", errors="replace")
    if srcinfo_proc.returncode != 0:
        raise RuntimeError(f"makepkg --printsrcinfo failed for {pkgbase}:\n{tail_lines(srcinfo_text)}")
    fields = parse_srcinfo_fields(srcinfo_text)

    self_names = set(fields.get("pkgname", [])) | {
        p.split("=", 1)[0] for p in fields.get("provides", [])
    }
    raw_deps = []
    for key in SRCINFO_DEP_KEYS:
        raw_deps.extend(fields.get(key, []))

    missing_repo_deps = []
    for dep in sorted(set(raw_deps)):
        bare = dep_name(dep)
        if bare in self_names:
            continue
        if pacman_installed(dep):
            continue
        if pacman_in_repo(dep):
            missing_repo_deps.append(dep)

    if missing_repo_deps:
        # Pre-seed a software Vulkan driver if a virtual vulkan-driver dep is requested
        # so pacman --noconfirm resolves deterministically without interactive ambiguity.
        if any(dep_name(d) == "vulkan-driver" for d in missing_repo_deps) and not pacman_installed("vulkan-driver"):
            pacman_install(["vulkan-swrast"], asdeps=True)
            missing_repo_deps = [d for d in missing_repo_deps if not pacman_installed(d)]
        if missing_repo_deps:
            pacman_install(missing_repo_deps, asdeps=True)

    import_pgp_keys("builder", fields.get("validpgpkeys", []))

    print(f"=== building AUR {pkgbase} ({', '.join(pkgnames)}) ===", flush=True)
    build_proc = run_cmd(
        [
            "runuser", "-u", "builder", "--",
            "env", "LANG=C.UTF-8", f"PKGDEST={pkgdest}",
            "makepkg", "--config", str(mkconf), "--force", "--noconfirm",
        ],
        cwd=build_dir,
        timeout=2400,
    )
    build_out = build_proc.stdout.decode("utf-8", errors="replace")
    sys.stdout.write(build_out)
    sys.stdout.flush()
    if build_proc.returncode != 0:
        raise RuntimeError(f"makepkg failed for {pkgbase} (exit {build_proc.returncode}):\n{tail_lines(build_out)}")

    archives = [
        p for p in sorted(pkgdest.glob("*.pkg.tar*"))
        if "-debug-" not in p.name and not p.name.endswith(".sig")
    ]
    if not archives:
        raise RuntimeError(f"makepkg produced no package archive in {pkgdest}")

    # Install archives whose pkgname is needed (or all non-debug split packages when
    # multiple outputs exist so inter-split dependencies stay satisfied).
    want_set = set(pkgnames)
    selected = []
    for arc in archives:
        info = run_cmd(["bsdtar", "-xOf", str(arc), ".PKGINFO"], timeout=30)
        arc_name = ""
        if info.returncode == 0:
            for line in info.stdout.decode("utf-8", errors="replace").splitlines():
                if line.startswith("pkgname = "):
                    arc_name = line.split(" = ", 1)[1].strip()
                    break
        if not want_set or not arc_name or arc_name in want_set:
            selected.append((arc_name, arc))
    if not selected:
        selected = [("", arc) for arc in archives]

    # Install all selected archives from this pkgbase in one transaction so split
    # packages that depend on each other resolve cleanly, then mark explicit targets.
    all_arcs = [str(arc) for _, arc in selected]
    explicit_names = sorted({name for name, _ in selected if name in target_pkgs})
    up = run_cmd(["pacman", "-U", "--noconfirm", "--asdeps", *all_arcs], timeout=600)
    if up.returncode != 0:
        raise RuntimeError(f"pacman -U failed for {pkgbase}:\n{tail_lines(up.stdout.decode('utf-8', 'replace'))}")
    if explicit_names:
        mark = run_cmd(["pacman", "-D", "--asexplicit", "--", *explicit_names], timeout=60)
        if mark.returncode != 0:
            raise RuntimeError(f"pacman -D --asexplicit failed for {pkgbase}:\n{tail_lines(mark.stdout.decode('utf-8', 'replace'))}")

    return [name for name, _ in selected if name]


def render_markdown(title, rows, errors):
    lines = [
        f"## {title}",
        "",
        "| Preset | Package | Source | Version | Status | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        status = row["status"] if row["status"] in ("PASS", "SKIP") else "**FAIL**"
        detail = row["detail"].replace("\n", " ").replace("|", "\\|")
        lines.append(
            f"| `{row['preset']}` | `{row['package']}` | {row['source']} | "
            f"`{row['version'] or '-'}` | {status} | {detail} |"
        )
    if errors:
        lines.append("")
        lines.append("### Failure details")
        for preset, err in errors:
            lines.append("")
            lines.append(f"#### `{preset}`")
            lines.append("```text")
            lines.append(tail_lines(err, limit=60))
            lines.append("```")
    lines.append("")
    return "\n".join(lines)


def write_outputs(md, paths):
    sys.stdout.write(md)
    sys.stdout.flush()
    for p in paths:
        if not p:
            continue
        path = Path(p)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(md)


def cmd_discover(args, apps_mod, aur_mod):
    only = [x for x in (args.only or "").split(",") if x.strip()]
    fmt, presets = parse_presets(apps_mod, args.apps_dir, only=only or None)
    providers, providers_path = load_providers(args, aur_mod)

    repo_presets = []
    aur_presets = []
    rows = []
    errors = []

    for name, preset in presets.items():
        pkg = preset["package"]
        extras = preset.get("extras", "").split()
        try:
            if pacman_in_repo(pkg):
                ver = pacman_sync_version(pkg) or "-"
                aur_extras = [e for e in extras if not pacman_in_repo(e)]
                if aur_extras:
                    aur_pkgs, _, edges = resolve_aur_closure(
                        aur_mod,
                        aur_extras,
                        exact_roots=set(aur_extras),
                        providers=providers,
                        providers_path=providers_path,
                    )
                    order = topological_pkgbases(aur_pkgs, edges)
                    chain = [base for base, _ in order]
                    aur_presets.append(name)
                    rows.append({
                        "preset": name,
                        "package": pkg,
                        "source": "repo+AUR",
                        "version": ver,
                        "status": "PASS",
                        "detail": f"repo package + {len(chain)} AUR extra pkgbase(s): {', '.join(chain)}",
                    })
                else:
                    repo_presets.append(name)
                    rows.append({
                        "preset": name,
                        "package": pkg,
                        "source": "repo",
                        "version": ver,
                        "status": "PASS",
                        "detail": f"repo package OK ({len(extras)} extra(s))",
                    })
            else:
                source = "AUR"
                roots = [pkg] + [e for e in extras if not pacman_in_repo(e)]
                aur_pkgs, resolved_roots, edges = resolve_aur_closure(
                    aur_mod,
                    roots,
                    exact_roots=set(roots),
                    providers=providers,
                    providers_path=providers_path,
                )
                order = topological_pkgbases(aur_pkgs, edges)
                resolved_main = resolved_roots[pkg]
                ver = aur_pkgs[resolved_main].get("Version", "-")
                chain = [base for base, _ in order]
                aur_presets.append(name)
                rows.append({
                    "preset": name,
                    "package": pkg,
                    "source": source,
                    "version": ver,
                    "status": "PASS",
                    "detail": f"AUR closure OK ({len(chain)} pkgbase(s): {', '.join(chain)})",
                })
        except Exception as exc:
            msg = str(exc)
            rows.append({
                "preset": name,
                "package": pkg,
                "source": "repo" if pacman_in_repo(pkg) else "AUR",
                "version": "-",
                "status": "FAIL",
                "detail": msg.splitlines()[0][:140],
            })
            errors.append((name, msg))

    matrix = {"repo": repo_presets, "aur": aur_presets}
    if args.matrix_out:
        out_path = Path(args.matrix_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")

    title = f"Preset Discovery & Dependency Audit (format {fmt}, {datetime.now(timezone.utc).strftime('%Y-%m-%d')})"
    md = render_markdown(title, rows, errors)
    write_outputs(md, [args.summary, args.report])
    return 1 if errors else 0


def cmd_verify_repo(args, apps_mod, _aur_mod):
    _, presets = parse_presets(apps_mod, args.apps_dir, only=args.verify_repo)
    rows = []
    errors = []

    for name, preset in presets.items():
        pkg = preset["package"]
        extras = preset.get("extras", "").split()
        try:
            to_install = [pkg] + extras
            if not pacman_installed("vulkan-driver"):
                # Pre-install vulkan-swrast if any target pulls virtual vulkan-driver
                probe = run_cmd(["pacman", "-Sp", "--print-format", "%n", "--", *to_install], timeout=60)
                if probe.returncode != 0 and b"vulkan-driver" in probe.stdout:
                    pacman_install(["vulkan-swrast"], asdeps=True)
            pacman_install(to_install)
            ver = pacman_local_version(pkg) or pacman_sync_version(pkg) or "-"
            cmd_target = check_command_and_desktops(preset)
            checked_bins = check_elf_ldd([pkg], cmd_target=cmd_target, allow_optdepends=True)
            rows.append({
                "preset": name,
                "package": pkg,
                "source": "repo",
                "version": ver,
                "status": "PASS",
                "detail": f"cmd `{cmd_target}` OK; {checked_bins} ELF bin(s) ldd OK",
            })
        except Exception as exc:
            msg = str(exc)
            rows.append({
                "preset": name,
                "package": pkg,
                "source": "repo",
                "version": pacman_local_version(pkg) or "-",
                "status": "FAIL",
                "detail": msg.splitlines()[0][:140],
            })
            errors.append((name, msg))

    md = render_markdown("Repo Preset Verification", rows, errors)
    write_outputs(md, [args.summary, args.report])
    return 1 if errors else 0


def cmd_verify_aur(args, apps_mod, aur_mod):
    name = args.verify_aur
    _, presets = parse_presets(apps_mod, args.apps_dir, only=[name])
    preset = presets[name]
    pkg = preset["package"]
    extras = preset.get("extras", "").split()

    rows = []
    errors = []
    ver = "-"
    try:
        providers, providers_path = load_providers(args, aur_mod)
        ensure_builder_user("builder")
        mkconf = write_ci_makepkg_conf()

        pkg_in_repo = pacman_in_repo(pkg)
        repo_pkgs = ([pkg] if pkg_in_repo else []) + [e for e in extras if pacman_in_repo(e)]
        aur_roots = ([] if pkg_in_repo else [pkg]) + [e for e in extras if not pacman_in_repo(e)]

        aur_pkgs, resolved_roots, edges = resolve_aur_closure(
            aur_mod,
            aur_roots,
            exact_roots=set(aur_roots),
            providers=providers,
            providers_path=providers_path,
        )
        order = topological_pkgbases(aur_pkgs, edges)
        target_pkgs = {resolved_roots[r] for r in aur_roots}

        built_pkg_names = []
        for pkgbase, pkgnames in order:
            installed_names = build_and_install_aur_base(pkgbase, pkgnames, target_pkgs, mkconf)
            built_pkg_names.extend(installed_names or pkgnames)

        if repo_pkgs:
            pacman_install(repo_pkgs)

        resolved_main = pkg if pkg_in_repo else resolved_roots[pkg]
        ver = pacman_local_version(resolved_main) or (
            pacman_sync_version(pkg) if pkg_in_repo else aur_pkgs[resolved_main].get("Version", "-")
        )
        cmd_target = check_command_and_desktops(preset)

        # Check ELF shared library resolution: strict on AUR-built packages
        # (matching locachy-app), optdepends-aware on a repo main package.
        if pkg_in_repo:
            checked_bins = check_elf_ldd([resolved_main], cmd_target=cmd_target, allow_optdepends=True)
            checked_bins += check_elf_ldd(built_pkg_names, cmd_target=cmd_target, allow_optdepends=False)
        else:
            ldd_targets = [resolved_main] + [p for p in built_pkg_names if p != resolved_main]
            checked_bins = check_elf_ldd(ldd_targets, cmd_target=cmd_target, allow_optdepends=False)
        rows.append({
            "preset": name,
            "package": pkg,
            "source": "repo+AUR" if pkg_in_repo else "AUR",
            "version": ver,
            "status": "PASS",
            "detail": f"built {len(order)} pkgbase(s); cmd `{cmd_target}` OK; {checked_bins} ELF bin(s) ldd OK",
        })
    except Exception as exc:
        msg = str(exc)
        rows.append({
            "preset": name,
            "package": pkg,
            "source": "AUR",
            "version": pacman_local_version(pkg) or ver,
            "status": "FAIL",
            "detail": msg.splitlines()[0][:140],
        })
        errors.append((name, msg))

    md = render_markdown(f"AUR Preset Verification: {name}", rows, errors)
    write_outputs(md, [args.summary, args.report])
    return 1 if errors else 0


def main():
    repo_root = Path(__file__).resolve().parents[1]
    default_locachy_src = repo_root.parent / "locachy" / "src"

    parser = argparse.ArgumentParser(
        description="Discover, build, and verify LOCachy app presets against Arch/AUR."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--discover", action="store_true", help="Validate presets and resolve repo/AUR dependency graphs.")
    mode.add_argument("--verify-repo", nargs="+", metavar="PRESET", help="Install and verify one or more repo presets.")
    mode.add_argument("--verify-aur", metavar="PRESET", help="Build, install, and verify one AUR preset and its AUR deps.")

    parser.add_argument("--locachy-src", default=str(default_locachy_src), help="Path to LOCachy src/ directory.")
    parser.add_argument("--apps-dir", default=str(repo_root), help="Path to locachy-apps repository root.")
    parser.add_argument(
        "--providers",
        metavar="PATH",
        help="Path to recorded AUR provider choices (default: <apps-dir>/tools/ci-providers.conf if present).",
    )
    parser.add_argument("--only", help="Comma-separated preset names to filter in --discover mode.")
    parser.add_argument("--matrix-out", help="Write discovered {\"repo\": [...], \"aur\": [...]} JSON here.")
    parser.add_argument("--report", help="Append Markdown report to this file.")
    parser.add_argument("--summary", help="Append Markdown summary to this file (e.g. $GITHUB_STEP_SUMMARY).")

    args = parser.parse_args()
    apps_mod, aur_mod = load_locachy_modules(args.locachy_src)

    if args.discover:
        return cmd_discover(args, apps_mod, aur_mod)
    if args.verify_repo:
        return cmd_verify_repo(args, apps_mod, aur_mod)
    return cmd_verify_aur(args, apps_mod, aur_mod)


if __name__ == "__main__":
    raise SystemExit(main())
