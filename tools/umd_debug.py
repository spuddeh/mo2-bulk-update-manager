"""Standalone harness for the Nexus-facing half of the plugin.

Runs outside MO2 with plain stdlib, so you can confirm credentials and API
behaviour without restarting MO2 every time.

    python tools/umd_debug.py creds
    python tools/umd_debug.py validate
    python tools/umd_debug.py updated <domain> [1d|1w|1m]
    python tools/umd_debug.py mod <domain> <mod_id>
    python tools/umd_debug.py files <domain> <mod_id>
    python tools/umd_debug.py changelog <domain> <mod_id>
    python tools/umd_debug.py requirements <domain> <mod_id> [<mod_id> ...]
    python tools/umd_debug.py requirements <domain> --mods <MO2 mods folder>
    python tools/umd_debug.py dependents <domain> <mod_id|name> --mods <folder>

Credentials are never printed, only their source and length.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

import importlib.util
import types

# Load credentials.py under a stand-in package rather than importing the real
# one: the real __init__ pulls in plugin.py, which needs mobase and PyQt from
# MO2's embedded interpreter. The stand-in still has to be a package, because
# the module uses relative imports.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PKG_DIR = os.path.join(_ROOT, "mo2_bulk_update_manager")

_pkg = types.ModuleType("_umd")
_pkg.__path__ = [_PKG_DIR]
sys.modules["_umd"] = _pkg


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"_umd.{name}", os.path.join(_PKG_DIR, f"{name}.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"_umd.{name}"] = module
    spec.loader.exec_module(module)
    return module


_load("log")
resolve_auth = _load("credentials").resolve_auth

API_BASE = "https://api.nexusmods.com/v1"
API_GRAPHQL = "https://api.nexusmods.com/v2/graphql"

# legacyModsByDomain is capped by query complexity, not by row count. Sixty mods
# with the selection below sits under the 10000 limit; sixty-eight does not.
REQUIREMENTS_BATCH = 60

_NEXUS_URL = re.compile(r"nexusmods\.com/([A-Za-z0-9]+)/mods/(\d+)")

REQUIREMENTS_QUERY = """
query($ids: [CompositeDomainWithIdInput!]!, $count: Int!) {
  legacyModsByDomain(ids: $ids, count: $count) {
    nodes {
      modId
      gameId
      name
      modRequirements {
        nexusRequirements {
          nodes { modId gameId modName externalRequirement url notes }
        }
        dlcRequirements { notes gameExpansion { name } }
      }
    }
  }
}
"""


def _auth():
    auth, note = resolve_auth(os.environ.get("NEXUS_API_KEY", ""))
    if note:
        print(f"note: {note}")
    if auth is None:
        sys.exit(1)
    return auth


def _get(path: str, absolute: str = ""):
    auth = _auth()
    request = urllib.request.Request(absolute or f"{API_BASE}/{path}")
    request.add_header("Accept", "application/json")
    request.add_header("Application-Name", "MO2")
    request.add_header("Application-Version", "2.5.3")
    request.add_header("Protocol-Version", "1.0.0")
    request.add_header("User-Agent", "MO2-BulkUpdateManager-debug")
    auth.apply_to(lambda name, value: request.add_header(
        name.decode("ascii"), value.decode("utf-8")
    ))

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            for header in ("x-rl-hourly-remaining", "x-rl-daily-remaining"):
                value = response.headers.get(header)
                if value:
                    print(f"{header}: {value}")
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.reason}")
        body = exc.read().decode("utf-8", "replace")
        print(body[:500])
        sys.exit(2)


def _graphql(ids: list) -> list:
    """Fetch declared requirements for one batch of mods.

    The v2 endpoint answers without credentials, so no auth header is sent and
    nothing is charged to the account's v1 budget.
    """
    body = json.dumps(
        {"query": REQUIREMENTS_QUERY, "variables": {"ids": ids, "count": len(ids)}}
    )
    request = urllib.request.Request(
        API_GRAPHQL, data=body.encode("utf-8"), method="POST"
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", "MO2-BulkUpdateManager-debug")

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.reason}")
        print(exc.read().decode("utf-8", "replace")[:500])
        sys.exit(2)

    if "errors" in data:
        for error in data["errors"]:
            print(f"graphql error: {error.get('message')}")
        sys.exit(2)
    return data["data"]["legacyModsByDomain"]["nodes"]


def _hourly_remaining(domain: str, mod_id: int):
    """Read the v1 hourly counter, or None when the credentials are unusable.

    The v2 endpoint carries no rate-limit headers, so reading v1 on either side
    of a requirements pass is the only way to show what that pass costs. The
    probe itself spends one request.
    """
    auth, _ = resolve_auth(os.environ.get("NEXUS_API_KEY", ""))
    if auth is None:
        print("budget probe unavailable: no credentials")
        return None

    request = urllib.request.Request(f"{API_BASE}/games/{domain}/mods/{mod_id}.json")
    request.add_header("Accept", "application/json")
    request.add_header("Application-Name", "MO2")
    request.add_header("Application-Version", "2.5.3")
    request.add_header("Protocol-Version", "1.0.0")
    request.add_header("User-Agent", "MO2-BulkUpdateManager-debug")
    auth.apply_to(lambda name, value: request.add_header(
        name.decode("ascii"), value.decode("utf-8")
    ))

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
            value = response.headers.get("x-rl-hourly-remaining")
    except urllib.error.HTTPError as exc:
        print(f"budget probe unavailable: HTTP {exc.code} {exc.reason}")
        return None
    return int(value) if value else None


def _installed_ids(mods_path: str) -> dict:
    """Map Nexus mod id to installed mod name, read from each mod's meta.ini.

    MO2 owns meta.ini and answers from memory, so run this with MO2 closed.
    """
    found = {}
    for name in sorted(os.listdir(mods_path)):
        meta = os.path.join(mods_path, name, "meta.ini")
        if not os.path.isfile(meta):
            continue
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            parser.read(meta, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError, OSError):
            continue
        try:
            mod_id = int(parser.get("General", "modid", fallback="0").strip())
        except ValueError:
            continue
        if mod_id > 0:
            found.setdefault(mod_id, name)
    return found


def _edges_cache(domain: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"umd_requirements_{domain}.json")


def _load_edges(domain: str):
    try:
        with open(_edges_cache(domain), encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None
    return {
        int(mod_id): {
            "name": edge["name"],
            "requires": {int(k): v for k, v in edge["requires"].items()},
        }
        for mod_id, edge in raw.items()
    }


def _save_edges(domain: str, edges: dict) -> None:
    with open(_edges_cache(domain), "w", encoding="utf-8") as handle:
        json.dump(edges, handle)


def _fetch_edges(domain: str, installed: dict) -> dict:
    """Requirements declared by every installed mod, keyed by installed mod id.

    Only the forward direction is fetched. ``modsRequiringThisMod`` answers the
    reverse question directly, but it answers it for the whole of Nexus: Cyber
    Engine Tweaks has 5576 dependents, and paging those to intersect them with
    one profile costs far more than reading the profile's own edges once.
    """
    edges = {}
    wanted = sorted(installed)
    for start in range(0, len(wanted), REQUIREMENTS_BATCH):
        chunk = wanted[start:start + REQUIREMENTS_BATCH]
        for node in _graphql([{"modId": m, "gameDomain": domain} for m in chunk]):
            declared = {}
            for dep in node["modRequirements"]["nexusRequirements"]["nodes"]:
                link = _nexus_link(dep.get("url")) if dep.get("externalRequirement") else None
                if link is not None and link[0] == domain.lower():
                    declared[link[1]] = dep["modName"]
                elif not dep.get("externalRequirement"):
                    declared[int(dep["modId"])] = dep["modName"]
            edges[int(node["modId"])] = {"name": node["name"], "requires": declared}
    return edges


def _dependents(edges: dict, installed: dict, target: int) -> list:
    """Installed mods that name ``target`` as a requirement."""
    rows = []
    for mod_id, edge in edges.items():
        if target in edge["requires"]:
            rows.append((installed.get(mod_id, edge["name"]), mod_id))
    return sorted(rows, key=lambda row: row[0].lower())


def _resolve_target(edges: dict, installed: dict, term: str):
    """Turn a mod id or a name fragment into one mod id, or None.

    Names come from the requirement rows themselves, so a mod can be named even
    when it is not installed.
    """
    if term.isdigit():
        return int(term)

    needle = term.lower()
    matches = {}
    for mod_id, edge in edges.items():
        if needle in (edge["name"] or "").lower():
            matches[mod_id] = edge["name"]
        for dep_id, dep_name in edge["requires"].items():
            if needle in (dep_name or "").lower():
                matches[dep_id] = dep_name
    if not matches:
        print(f"Nothing matches {term!r}.")
        return None
    if len(matches) > 1:
        print(f"{len(matches)} mods match {term!r}:")
        for mod_id, name in sorted(matches.items(), key=lambda row: row[1].lower()):
            print(f"  {mod_id}  {name}")
        return None
    return next(iter(matches))


def _nexus_link(url: str):
    """Split a Nexus mod page URL into its domain and mod id, or None.

    An off-site requirement can still point at Nexus: authors pick the external
    field and paste a link rather than choosing the mod from the list. Four of
    the fifteen external requirements in a Starfield profile are Nexus mods.
    """
    match = _NEXUS_URL.search(url or "")
    if match is None:
        return None
    return match.group(1).lower(), int(match.group(2))


def _report(nodes: list, installed, domain: str) -> None:
    """Print each mod's declared requirements, flagging the ones not installed.

    ``installed`` is None when explicit mod ids were given, because nothing is
    then known about what the profile holds.
    """
    missing = {}
    named_by = {}
    for node in sorted(nodes, key=lambda row: (row["name"] or "").lower()):
        requirements = node["modRequirements"]["nexusRequirements"]["nodes"]
        expansions = node["modRequirements"]["dlcRequirements"]
        if not requirements and not expansions:
            continue

        print(f"\n{node['name']} ({node['modId']})")
        for expansion in expansions:
            label = (expansion.get("gameExpansion") or {}).get("name") or "?"
            print(f"  [dlc]        {label}")

        for dep in requirements:
            dep_id = int(dep["modId"])
            name = dep["modName"] or f"mod {dep_id}"
            if dep.get("externalRequirement"):
                link = _nexus_link(dep.get("url"))
                if link is None:
                    print(f"  [external]   {name}  {dep.get('url') or 'no link'}")
                elif link[0] != domain.lower():
                    print(f"  [other game] {name} (linked to {link[0]})")
                elif installed is None:
                    print(f"  [required]   {name} ({link[1]}), linked")
                elif link[1] in installed:
                    print(f"  [installed]  {name}, linked")
                else:
                    print(f"  [MISSING]    {name} ({link[1]}), linked")
                    missing[link[1]] = name
                    named_by.setdefault(link[1], []).append(node["name"])
            elif str(dep["gameId"]) != str(node["gameId"]):
                print(f"  [other game] {name} (game {dep['gameId']})")
            elif installed is None:
                print(f"  [required]   {name} ({dep_id})")
            elif dep_id in installed:
                print(f"  [installed]  {name}")
            else:
                print(f"  [MISSING]    {name} ({dep_id})")
                missing[dep_id] = name
                named_by.setdefault(dep_id, []).append(node["name"])

    if installed is None:
        return

    # A requirement named by many installed mods is a framework the profile is
    # short of. One named by a single mod is as likely to be a suggestion, since
    # authors use the requirements table for "goes with" as well as "needs".
    print(f"\n{len(missing)} requirement(s) not installed, most-named first")
    ranked = sorted(
        missing.items(), key=lambda row: (-len(named_by[row[0]]), row[1].lower())
    )
    for dep_id, name in ranked:
        callers = named_by[dep_id]
        print(f"  {len(callers):3}x  {name} ({dep_id})")
        if len(callers) == 1:
            print(f"         named by {callers[0]}")


def main(argv: list[str]) -> None:
    if not argv:
        print(__doc__)
        return

    command, rest = argv[0], argv[1:]

    if command == "creds":
        auth, note = resolve_auth(os.environ.get("NEXUS_API_KEY", ""))
        if note:
            print(f"note: {note}")
        if auth is None:
            print("No credentials found.")
            return
        print(f"scheme: {auth.scheme}")
        print(f"source: {auth.source}")
        print(f"token length: {len(auth.token)}")
        return

    if command == "validate":
        auth, _ = resolve_auth(os.environ.get("NEXUS_API_KEY", ""))
        if auth is not None and auth.scheme == "oauth":
            # v1/users/validate is API-key only; OAuth identifies via the
            # accounts service instead.
            data = _get("", absolute="https://users.nexusmods.com/oauth/userinfo")
        else:
            data = _get("users/validate.json")
        keys = (
            "user_id",
            "sub",
            "name",
            "is_premium",
            "membership_roles",
            "group_id",
        )
        print(json.dumps({k: v for k, v in data.items() if k in keys}, indent=2))
        return

    if command == "updated":
        domain = rest[0]
        period = rest[1] if len(rest) > 1 else "1w"
        data = _get(f"games/{domain}/mods/updated.json?period={period}")
        print(f"{len(data)} mod(s) updated in the last {period}")
        for row in data[:10]:
            print(f"  {row['mod_id']}  {row.get('latest_file_update')}")
        return

    if command == "mod":
        data = _get(f"games/{rest[0]}/mods/{rest[1]}.json")
        print(
            json.dumps(
                {
                    k: data.get(k)
                    for k in ("name", "version", "status", "available", "updated_timestamp")
                },
                indent=2,
            )
        )
        return

    if command == "files":
        data = _get(f"games/{rest[0]}/mods/{rest[1]}/files.json")
        for info in data.get("files", []):
            print(
                f"  [{info.get('category_name')}] {info.get('name')} "
                f"v{info.get('version')} file_id={info.get('file_id')} "
                f"primary={info.get('is_primary')}"
            )
        return

    if command == "changelog":
        data = _get(f"games/{rest[0]}/mods/{rest[1]}/changelogs.json")
        for version, lines in data.items():
            print(f"  {version}")
            for line in lines:
                print(f"      {line}")
        return

    if command == "dependents":
        domain, term = rest[0], rest[1]
        mods_path = rest[rest.index("--mods") + 1] if "--mods" in rest else ""
        if not mods_path:
            print("dependents needs --mods <MO2 mods folder>")
            return

        installed = _installed_ids(mods_path)
        edges = None if "--refresh" in rest else _load_edges(domain)
        if edges is None or set(edges) != set(installed):
            started = time.time()
            edges = _fetch_edges(domain, installed)
            _save_edges(domain, edges)
            print(
                f"read {len(edges)} mod(s) in {time.time() - started:.1f}s, "
                f"cached in {_edges_cache(domain)}"
            )

        target = _resolve_target(edges, installed, term)
        if target is None:
            return

        label = edges.get(target, {}).get("name") or installed.get(target) or str(target)
        rows = _dependents(edges, installed, target)
        here = "installed" if target in installed else "NOT installed"
        print(f"\n{label} ({target}) is {here}")
        print(f"{len(rows)} installed mod(s) name it as a requirement")
        for name, mod_id in rows:
            print(f"  {name} ({mod_id})")
        return

    if command == "requirements":
        domain = rest[0]
        if len(rest) > 2 and rest[1] == "--mods":
            installed = _installed_ids(rest[2])
            print(f"{len(installed)} mod(s) with a Nexus id under {rest[2]}")
            wanted = sorted(installed)
        else:
            installed = None
            wanted = sorted(int(value) for value in rest[1:])
        if not wanted:
            print("No mod ids to look up.")
            return

        before = _hourly_remaining(domain, wanted[0])
        nodes = []
        batches = 0
        started = time.time()
        for start in range(0, len(wanted), REQUIREMENTS_BATCH):
            chunk = wanted[start:start + REQUIREMENTS_BATCH]
            nodes.extend(_graphql([{"modId": m, "gameDomain": domain} for m in chunk]))
            batches += 1
        elapsed = time.time() - started
        after = _hourly_remaining(domain, wanted[0])

        _report(nodes, installed, domain)
        print(
            f"\n{batches} graphql request(s) for {len(wanted)} mod(s), "
            f"{len(nodes)} resolved, in {elapsed:.1f}s"
        )
        if before is not None and after is not None:
            print(
                f"v1 hourly remaining {before} -> {after}. "
                f"{before - after} spent, of which 1 is the second probe."
            )
        return

    print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
