import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

def sha(data):
    return hashlib.sha256(data).hexdigest()

def archive(contents):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path, content in sorted(contents.items()):
            item = tarfile.TarInfo(path)
            item.size = len(content)
            item.mode = 0o644
            tar.addfile(item, io.BytesIO(content))
    return out.getvalue()

def image(path, revision, inputs):
    layer = archive(inputs)
    entries = {"oci-layout": encoded({"imageLayoutVersion": "1.0.0"})}

    def blob(value, media_type):
        digest = sha(value)
        entries[f"blobs/sha256/{digest}"] = value
        return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(value)}

    layer_item = blob(gzip.compress(layer, mtime=0), "application/vnd.oci.image.layer.v1.tar+gzip")
    config = encoded({
        "os": "linux",
        "architecture": "amd64",
        "config": {"Labels": {"org.opencontainers.image.revision": revision}},
        "rootfs": {"type": "layers", "diff_ids": [f"sha256:{sha(layer)}"]},
        "history": [{"created_by": "synthetic fixture"}],
    })
    config_item = blob(config, "application/vnd.oci.image.config.v1+json")
    manifest_item = blob(encoded({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": config_item,
        "layers": [layer_item],
    }), "application/vnd.oci.image.manifest.v1+json")
    entries["index.json"] = encoded({
        "schemaVersion": 2,
        "manifests": [{
            **manifest_item,
            "platform": {"os": "linux", "architecture": "amd64"},
            "annotations": {"org.opencontainers.image.ref.name": "pilot"},
        }],
    })
    path.write_bytes(archive(entries))
    print(revision, sha(path.read_bytes()), manifest_item["digest"], config_item["digest"])
