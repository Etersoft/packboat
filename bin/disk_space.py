"""Local free-space evidence shared by the board and queue admission checks."""
import math
from pathlib import Path
import shutil

import settings


def minimum_free_gib():
    minimum = float(settings.get('TMP_MIN_FREE_GB') or 20)
    if not math.isfinite(minimum) or minimum <= 0:
        raise ValueError('TMP_MIN_FREE_GB must be positive and finite')
    return minimum


def space_status(target, minimum):
    target = Path(target)
    path = target
    while not path.exists() and path != path.parent:
        path = path.parent
    usage = shutil.disk_usage(path)
    free = usage.free / 2**30
    return {'path': str(target), 'filesystem_path': str(path),
            'free_gib': free, 'total_gib': usage.total / 2**30,
            'minimum_gib': minimum, 'level': 'low' if free < minimum else 'ok'}


def tmp_status():
    target = settings.SETTINGS.tmp_base()
    try:
        return space_status(target, minimum_free_gib())
    except (OSError, ValueError) as error:
        return {'path': str(target), 'level': 'unknown', 'error': str(error)}
