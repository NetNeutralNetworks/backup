"""Exit 1 when the API has active jobs, which a restart would kill (`make update`).

Runs in the API container, where nbctl loads the admin bundle. Fails closed: an
unreachable API raises, which also exits non-zero.
"""

import json
import subprocess
import sys

ACTIVE = ("queued", "running", "cancelling", "mapping", "ready")

busy = []
for status in ACTIVE:
    out = subprocess.run(
        ["nbctl", "--raw", "jobs", "list", "--status", status, "--limit", "1"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if json.loads(out)["jobs"]:
        busy.append(status)
if busy:
    print(f"Active jobs ({', '.join(busy)}).", file=sys.stderr)
    sys.exit(1)
