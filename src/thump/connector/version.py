"""Which build of thump this is, exactly.

The package version alone cannot tell two commits apart between releases, so the
commit follows it when it is known: `0.1.0+e79731f87696`. An install from git
records its commit; the container image gets it as THUMP_COMMIT when it is built.
"""

from __future__ import annotations

import json
import os
import re
from importlib.metadata import PackageNotFoundError, distribution


def build_version() -> str:
    try:
        dist = distribution("thump")
        source = json.loads(dist.read_text("direct_url.json") or "{}")
    except PackageNotFoundError:  # pragma: no cover - only when running uninstalled
        return "unknown"
    except ValueError:
        source = {}
    commit = source.get("vcs_info", {}).get("commit_id") or os.environ.get("THUMP_COMMIT", "")
    return f"{dist.version}+{commit[:12]}" if re.fullmatch(r"[0-9a-f]{40}", commit) else dist.version
