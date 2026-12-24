"""Run the advisory gate against a real scanner and synthetic OCI images."""

import gzip
import hashlib
import io
import json
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path

# Python isolated mode omits this directory from the import path.
fixture = Path(__file__).parent
image = runpy.run_path(str(fixture / "image.py"))["image"]
policy = runpy.run_path(str(fixture / "policy.py"))
checkout, work, protection = map(Path, sys.argv[1:])
root = work / "results"
root.mkdir()
cache = work / "cache"
asset = work / "trivy"
results = {}

FIXTURE_FILES = {key: value.encode() for key, value in {
    "etc/os-release": 'ID=debian\nNAME="Debian GNU/Linux"\nVERSION_ID="12"\nVERSION_CODENAME=bookworm\n',
    "etc/debian_version": "12.12\n",
    "var/lib/dpkg/status": """Package: openssl
Status: install ok installed
Priority: optional
Section: utils
Installed-Size: 1
Maintainer: Fixture <fixture@example.invalid>
Architecture: amd64
Source: openssl
Version: 3.0.11-1~deb12u1
Description: Synthetic package inventory for an advisory test.
""",
}.items()}

def require(condition, reason):
    if not condition:
        raise ValueError(reason)

def git(*args):
    return policy["git"](checkout, *args)

def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()

def object_at(path):
    return policy["object_file"](path)

def verify_layout(layout, revision, inputs):
    require(object_at(layout / "oci-layout") == {"imageLayoutVersion": "1.0.0"}, "bad OCI layout")
    index = object_at(layout / "index.json")
    manifest_item, = index["manifests"]
    require(manifest_item["platform"] == {"os": "linux", "architecture": "amd64"}, "bad platform")

    def blob(descriptor):
        identity = descriptor["digest"]
        require(identity.startswith("sha256:") and len(identity) == 71, "bad descriptor")
        data = (layout / "blobs" / "sha256" / identity.removeprefix("sha256:")).read_bytes()
        require(sha(data) == identity and len(data) == descriptor["size"], "bad OCI blob identity")
        return data

    manifest = policy["read_object"](blob(manifest_item))
    config_descriptor = manifest["config"]
    cfg = policy["read_object"](blob(config_descriptor))
    require(cfg["config"]["Labels"]["org.opencontainers.image.revision"] == revision, "wrong OCI source")
    require(cfg["os"] == "linux" and cfg["architecture"] == "amd64", "wrong OCI config platform")
    layer, = manifest["layers"]
    contents = gzip.decompress(blob(layer))
    diff_id = sha(contents)
    require(cfg["rootfs"]["diff_ids"] == [diff_id], "wrong OCI diff ID")
    with tarfile.open(fileobj=io.BytesIO(contents)) as files:
        require(set(files.getnames()) == set(inputs), "unexpected files in the synthetic layer")
        for name, expected in inputs.items():
            require(files.extractfile(name).read() == expected, "layer does not match source")
    return manifest_item["digest"], config_descriptor["digest"], diff_id

def reports(bundle, source):
    layout = bundle / "oci"
    layout.mkdir(parents=True)
    # The pilot represents a pinned package inventory. It puts only Git IDs
    # and inert metadata into the layer and does not build application code.
    tree = git("rev-parse", f"{source}^{{tree}}").decode().strip()
    inputs = {**FIXTURE_FILES, "source.json": json.dumps({"commit": source, "tree": tree}).encode()}
    archive = bundle / "image.tar"
    repeat = bundle / "image-repeat.tar"
    image(archive, source, inputs)
    image(repeat, source, inputs)
    require(archive.read_bytes() == repeat.read_bytes(), "exact source rebuild is not reproducible")
    with tarfile.open(archive) as files:
        files.extractall(layout, filter="data")
    manifest, image_id, diff = verify_layout(layout, source, inputs)
    cli = [str(asset), "--cache-dir", str(cache), "--timeout", "2m", "image", "--offline-scan",
           "--skip-db-update", "--skip-java-db-update", "--skip-check-update",
           "--parallel", "2", "--platform", "linux/amd64", "--input", str(layout)]
    report = bundle / "report.json"
    sbom = bundle / "sbom.json"
    for filename, options in [
        (report, ["--format", "json", "--scanners", "vuln,secret"]),
        (sbom, ["--format", "cyclonedx"]),
    ]:
        subprocess.run([*cli, *options, "--output", str(filename)], check=True)
    receipt = {
        "source": source, "tree": tree, "archive": sha(archive.read_bytes()), "manifest": manifest,
        "image_id": image_id, "diff_id": diff, "report": sha(report.read_bytes()),
        "sbom": sha(sbom.read_bytes()),
    }
    (bundle / "receipt.json").write_text(json.dumps(receipt))
    results[bundle.name] = receipt

def read_findings(bundle, source):
    receipt = object_at(bundle / "receipt.json")
    require(receipt["source"] == source, "report source SHA differs")
    expected_tree = git("rev-parse", f"{source}^{{tree}}").decode().strip()
    require(receipt["tree"] == expected_tree, "report source tree differs")
    archive = bundle / "image.tar"
    for name, file in (("archive", archive), ("report", bundle / "report.json"), ("sbom", bundle / "sbom.json")):
        require(receipt[name] == sha(file.read_bytes()), f"{name} differs from the receipt")
    report = object_at(bundle / "report.json")
    sbom = object_at(bundle / "sbom.json")
    metadata = report["Metadata"]
    require(report["SchemaVersion"] == 2 and report["ArtifactType"] == "container_image", "invalid Trivy report")
    require(report["Trivy"]["Version"] == "0.70.0", "scanner version differs")
    require(metadata["ImageID"] == receipt["image_id"] and metadata["DiffIDs"] == [receipt["diff_id"]], "Trivy image identity differs")
    require(metadata["ImageConfig"]["config"]["Labels"]["org.opencontainers.image.revision"] == source, "Trivy source label differs")
    require(sbom["bomFormat"] == "CycloneDX", "invalid SBOM")
    component = sbom["metadata"]["component"]
    properties = {p["name"]: p["value"] for p in component["properties"]}
    require(component["type"] == "container" and properties["aquasecurity:trivy:ImageID"] == receipt["image_id"], "SBOM image identity differs")
    components = {c["purl"] for c in sbom["components"] if "purl" in c}
    findings = []
    secrets = {}
    for result in report["Results"]:
        for finding in result.get("Vulnerabilities", []):
            severity = finding["Severity"]
            if severity not in ("HIGH", "CRITICAL"):
                continue
            purl = finding["PkgIdentifier"]["PURL"]
            require(purl in components, "finding package has no SBOM entry")
            require(finding["Layer"]["DiffID"] == receipt["diff_id"], "finding layer identity differs")
            identity = (result["Type"], finding["PkgName"], purl, finding.get("PkgPath") or "",
                        finding["InstalledVersion"], finding["VulnerabilityID"])
            findings.append(("api-amd64", identity, severity))
        if result.get("Secrets"):
            secrets["api-amd64"] = secrets.get("api-amd64", 0) + len(result["Secrets"])
    require(findings, "fixture expects at least one blocking real finding")
    return findings, secrets



def gate(candidate_bundle, candidate_source, baseline_bundle, baseline_source, branch_proof):
    try:
        candidate, secrets = read_findings(candidate_bundle, candidate_source)
    except (OSError, KeyError, TypeError, ValueError) as error:
        return {"exit": 2, "reason": f"Invalid candidate evidence. {error}"}
    try:
        policy["protected_base"](branch_proof, baseline_source)
        baseline, _ = read_findings(baseline_bundle, baseline_source)
    except (OSError, KeyError, TypeError, ValueError) as error:
        return {**policy["compare"](candidate, secrets, []), "reason": f"Strict scan. {error}"}
    return {**policy["compare"](candidate, secrets, baseline), "reason": "Protected base comparison."}


base, head, merge = policy["source_binding"](checkout)
results["source"] = {"base": base, "head": head, "merge": merge}
print(json.dumps(results["source"]))
candidate = root / "candidate"
baseline = root / "baseline"
reports(candidate, merge)
try:
    reports(baseline, base)
except (OSError, ValueError, subprocess.CalledProcessError) as error:
    fallback = gate(candidate, merge, root / "missing", base, protection)
    results["unavailable_baseline"] = fallback
    (root / "evidence.json").write_text(json.dumps(results, indent=2) + "\n")
    raise SystemExit(f"Baseline collection failed. Strict outcome {fallback}. {error}")
original = object_at(baseline / "receipt.json")
results["protected_base"] = gate(candidate, merge, baseline, base, protection)
results["missing_baseline"] = gate(candidate, merge, root / "missing", base, protection)
results["wrong_baseline"] = gate(candidate, merge, candidate, base, protection)

receipt_path = baseline / "receipt.json"
try:
    receipt_path.write_text(json.dumps({**original, "report": "invalid"}))
    results["invalid_baseline"] = gate(candidate, merge, baseline, base, protection)
finally:
    receipt_path.write_text(json.dumps(original))

results["invalid_candidate"] = gate(root / "missing", merge, baseline, base, protection)
(root / "evidence.json").write_text(json.dumps(results, indent=2) + "\n")
for name in ("protected_base", "missing_baseline", "wrong_baseline", "invalid_baseline", "invalid_candidate"):
    print(name, results[name])
positive = results["protected_base"]
require(positive["exit"] == 0 and positive["warn"] > 0, "protected comparison did not warn on existing findings")
for name in ("missing_baseline", "wrong_baseline", "invalid_baseline"):
    case = results[name]
    require(case["exit"] == 1 and case["block"] == positive["warn"], f"{name} did not apply strict policy")
require(results["invalid_candidate"]["exit"] == 2, "invalid candidate evidence did not fail")
