"""Validate the complete published catalog; AD checks are explicitly unsupported."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "runtime"))
from library_manager.domain.graph import decode_record, verify_graph, verify_asset
from library_manager.domain.sync import RepositoryManifest

root = Path(__file__).resolve().parents[1]
def read(path):
    target=root/path
    if target.is_symlink() or not target.is_file() or target.stat().st_size>16777216:
        raise ValueError("Missing or unsafe published file")
    return target.read_bytes()
def object_record(key):
    if key.startswith("snp_"):path="snapshots/"+key+".json"
    elif key.startswith("rev_"):path="history/revisions/"+key+".json"
    else:raise ValueError("Invalid object ID")
    return decode_record(read(path))
def summary(key,sha):return decode_record(read("history/changesets/"+key+"_"+sha+".json"))
try:
    manifest=RepositoryManifest.model_validate(decode_record(read("library-manager.json")))
    if manifest.snapshot_id:
        snapshots,revisions,assets=verify_graph(manifest.snapshot_id,object_record,summary)
        for key,value in assets.items():
            verify_asset(key,value,decode_record(read("assets/manifests/"+key+".json")),read("assets/blobs/"+value.sha256+"."+value.extension))
        if any(revisions[r]["content"].get("content_schema")!="inventory.v1" for r in snapshots[manifest.snapshot_id]["entities"].values() if not revisions[r]["tombstone"]):
            raise ValueError("Legacy live content is unsupported")
    print(json.dumps({"status":"passed","snapshot_id":manifest.snapshot_id,"catalog_schema":"passed","asset_bytes":"passed","ad_smoke":"unsupported","datasheet_review":"unsupported"}))
except Exception as error:
    print(json.dumps({"status":"failed","error_type":type(error).__name__,"ad_smoke":"unsupported"}))
    raise SystemExit(1)
