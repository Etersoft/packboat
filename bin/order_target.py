"""The version a build order targets, decided by script, not by the worker.

An order taken from the update queue (source "queue") asks for the newest upstream version the
queue knows (inventory.json: target_version, candidate_versions, verified_upstream_version). The
current Sisyphus version comes from RDB. target() returns
  {'current': '3.10.1', 'target': '3.11.0', 'source': URL}  - a newer version to build;
  {'current': '3.10.1', 'target': None}                      - nothing newer known: the order is stale;
  None                                                       - not decidable (new package, RDB or
                                                               inventory unavailable): the worker decides.
A worker once closed the order for python3-module-paste as stale although PyPI had 3.11.0 (2026-10-31).
"""
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _rpmvercmp():
    spec = importlib.util.spec_from_file_location('package_update_queue', HERE / 'package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.rpmvercmp


def sisyphus_version(name):
    import altrepo_sync
    answer = altrepo_sync.versions([name]).get(name)
    rows = (answer or {}).get('versions') or [] if isinstance(answer, dict) else []
    return next((row['version'] for row in rows if row.get('branch') == 'sisyphus'), None)


def target(queue, name):
    try:
        rows = json.loads((Path(queue) / 'inventory.json').read_text())['packages']
    except (OSError, ValueError, KeyError):
        return None
    row = next((r for r in rows if r.get('name') == name), None)
    if not row:
        return None
    try:
        current = sisyphus_version(name)
    except Exception:  # RDB unavailable: not decidable here
        return None
    if not current:
        return None
    vercmp = _rpmvercmp()
    candidates = [v for v in [row.get('verified_upstream_version'), row.get('target_version'),
                              *(row.get('candidate_versions') or [])] if v]
    newer = [v for v in candidates if vercmp(v, current) > 0]
    if not newer:
        return {'current': current, 'target': None}
    best = newer[0]
    for version in newer[1:]:
        if vercmp(version, best) > 0:
            best = version
    urls = row.get('target_urls') or []
    return {'current': current, 'target': best, 'source': urls[0] if urls and best == row.get('target_version') else ''}
