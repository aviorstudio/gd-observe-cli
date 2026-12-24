"""Source binding and finding comparison from the Akros PR image gate prototype."""

from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess

REPOSITORY = "aviorstudio/gd-observe-cli"
REPOSITORY_ID = 1446024215
BASE_REF = "main"
SHA = re.compile(r"[0-9a-f]{40}")
SEVERITIES = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def git(checkout, *args):
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", checkout, *args],
        capture_output=True,
        check=False,
    )
    require(result.returncode == 0, f"cannot read the fixture Git objects ({args[0]})")
    return result.stdout


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate field in evidence JSON")
        result[key] = value
    return result


def read_object(data):
    try:
        value = json.loads(data, object_pairs_hook=unique_keys)
    except RecursionError as error:
        raise ValueError("evidence JSON is nested too deeply") from error
    require(isinstance(value, dict), "evidence JSON must be an object")
    return value


def object_file(path):
    return read_object(path.read_bytes())


def source_binding(checkout):
    require(os.environ.get("GITHUB_ACTIONS") == "true", "run is outside GitHub Actions")
    require(os.environ.get("GITHUB_EVENT_NAME") == "pull_request", "event is outside PR CI")
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "repository is outside the fixture")
    require(os.environ.get("GITHUB_JOB") == "advisory", "job is outside PR CI")
    event = object_file(Path(os.environ.get("GITHUB_EVENT_PATH", "")))
    require(event.get("action") == "opened", "PR action is outside PR CI")
    number = event.get("number")
    require(type(number) is int and number > 0, "PR number is missing or invalid")
    merge_ref = f"refs/pull/{number}/merge"
    require(
        os.environ.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/.github/workflows/image-gate-advisory.yml@{merge_ref}",
        "workflow is outside PR CI",
    )
    require(os.environ.get("GITHUB_REF") == merge_ref, "event ref is outside the PR merge ref")

    try:
        pr = event["pull_request"]
        base = pr["base"]["sha"]
        head = pr["head"]["sha"]
        repository_ids = (event["repository"]["id"], pr["base"]["repo"]["id"])
        base_ref = pr["base"]["ref"]
    except (KeyError, TypeError) as error:
        raise ValueError("PR event is missing source context") from error
    require(repository_ids == (REPOSITORY_ID, REPOSITORY_ID), "PR target repository differs")
    require(
        base_ref == BASE_REF and os.environ.get("GITHUB_BASE_REF") == BASE_REF,
        "PR target ref differs",
    )
    require(
        all(isinstance(sha, str) and SHA.fullmatch(sha) for sha in (base, head)),
        "PR event has an invalid source SHA",
    )
    require(pr.get("draft") is True and pr["head"]["repo"]["id"] == REPOSITORY_ID, "run is outside the draft fixture")
    require(pr["head"]["ref"] == "pilot/pr-image-advisory", "run is outside the fixture branch")
    candidate = git(checkout, "rev-parse", "HEAD").decode().strip()
    require(SHA.fullmatch(candidate) and candidate == os.environ.get("GITHUB_SHA"), "checkout differs from workflow SHA")
    # Read the actual parent headers, including when the checkout is shallow.
    headers = git(checkout, "cat-file", "commit", candidate).split(b"\n\n", 1)[0]
    parents = [line[7:].decode() for line in headers.splitlines() if line.startswith(b"parent ")]
    require(parents == [base, head], "candidate parents differ from the PR base and head")

    return base, head, candidate


def protected_base(protection, base):
    branch = object_file(protection)
    require(branch.get("name") == BASE_REF and branch.get("protected") is True,
            "base is not protected")
    require(branch.get("commit", {}).get("sha") == base, "protected base SHA differs")
    return base


def compare(candidate, secrets, baseline):
    available = Counter(baseline)
    blockers = sum(secrets.values())
    warnings = 0
    for name, count in secrets.items():
        print(f"BLOCK {name} has {count} secret finding(s).")
    # Allocate critical occurrences before high occurrences. A higher baseline
    # severity can cover a lower severity when it has an occurrence left.
    ordered = sorted(candidate, key=lambda item: SEVERITIES.index(item[2]), reverse=True)
    for name, identity, severity in ordered:
        status = "BLOCK"
        if name == "api-amd64":
            for previous in SEVERITIES[SEVERITIES.index(severity):]:
                key = (name, identity, previous)
                if available[key]:
                    available[key] -= 1
                    status = "WARN existing"
                    warnings += 1
                    break
        blockers += status == "BLOCK"
    return {"exit": int(blockers != 0), "warn": warnings, "block": blockers}
