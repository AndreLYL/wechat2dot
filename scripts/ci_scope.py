"""Select lightweight checks only for a known, nonempty documentation diff."""

import json
import os
from pathlib import Path
import re
import subprocess


def comparison_base(event, payload):
    if event == "pull_request":
        # Actions checks out the test merge. Compare it to the PR's base commit.
        return payload["pull_request"]["base"]["sha"]
    if event == "push" and payload["ref"] == "refs/heads/main":
        message = (payload.get("head_commit") or {}).get("message", "")
        if "[publish-alpha2]" not in message.lower():
            return payload["before"]
    return None


def docs_only(base, repo="."):
    if not base or not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        return False
    # Count both sides of renames. A force push can make the old SHA unavailable.
    diff = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--"],
        cwd=repo, stdout=subprocess.PIPE,
    )
    if diff.returncode or not diff.stdout:
        return False
    return all(
        (path.endswith(b".md") and (b"/" not in path or path.startswith(b"docs/")))
        or path == b"docs/assets/wechat-group.png"
        for path in diff.stdout.rstrip(b"\0").split(b"\0")
    )


if __name__ == "__main__":
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    base = comparison_base(os.environ["GITHUB_EVENT_NAME"], payload)
    print(f"docs_only={str(docs_only(base)).lower()}")
