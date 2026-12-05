"""Portable canonical graph verification shared by local storage, sync and CI."""

import json

from library_manager.core.ids import digest
from library_manager.domain.catalog import Revision, Snapshot, catalog_bytes, object_id
from library_manager.domain.inventory import AssetContent, validate_inventory


def decode_record(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("Duplicate JSON key")
            value[key] = item
        return value

    value = json.loads(raw, object_pairs_hook=pairs)
    if not isinstance(value, dict) or catalog_bytes(value) != raw:
        raise ValueError("Non-canonical JSON object")
    return value


def ancestors(key, records):
    seen = set()
    pending = [key]
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(records[current]["parents"])
    return seen


def verify_graph(head, read_object, read_summary, *, catalog_id=None, validate_content=True):
    snapshots, revisions = {}, {}
    pending = [head]
    while pending:
        key = pending.pop()
        if key in snapshots:
            continue
        record = read_object(key)
        Snapshot.model_validate(record)
        if object_id("snp", record) != key:
            raise ValueError("Snapshot hash mismatch")
        if catalog_id is None:
            catalog_id = record["workspace_id"]
        if record["workspace_id"] != catalog_id:
            raise ValueError("Catalog identity mismatch")
        snapshots[key] = record
        pending.extend(record["parents"])
        if len(snapshots) > 100000:
            raise ValueError("Snapshot graph exceeds limit")
    pending = [value for snapshot in snapshots.values() for value in snapshot["entities"].values()]
    while pending:
        key = pending.pop()
        if key in revisions:
            continue
        record = read_object(key)
        Revision.model_validate(record)
        if object_id("rev", record) != key or record["workspace_id"] != catalog_id:
            raise ValueError("Revision identity mismatch")
        revisions[key] = record
        pending.extend(record["parents"])
        if len(revisions) > 100000:
            raise ValueError("Revision graph exceeds limit")
    for rev in revisions.values():
        for parent in rev["parents"]:
            old = revisions[parent]
            if (old["entity_id"], old["kind"]) != (rev["entity_id"], rev["kind"]):
                raise ValueError("Wrong revision parent")
            if old["tombstone"] and not rev["tombstone"] and not rev["restored"]:
                raise ValueError("Implicit resurrection")
        if rev["restored"] and (
            rev["tombstone"] or not any(revisions[p]["tombstone"] for p in rev["parents"])
        ):
            raise ValueError("Invalid restoration")
    for snapshot in snapshots.values():
        for entity, key in snapshot["entities"].items():
            if revisions[key]["entity_id"] != entity:
                raise ValueError("Wrong entity revision")
        for parent in snapshot["parents"]:
            for entity, old in snapshots[parent]["entities"].items():
                if entity not in snapshot["entities"] or old not in ancestors(
                    snapshot["entities"][entity], revisions
                ):
                    raise ValueError("History was discarded")
        if snapshot.get("policy_version") == "2":
            summary = read_summary(snapshot["changeset_id"], snapshot["changeset_hash"])
            if (
                digest(catalog_bytes(summary)) != snapshot["changeset_hash"]
                or summary["workspace_id"] != catalog_id
                or summary["changeset_id"] != snapshot["changeset_id"]
                or summary["base_snapshot_id"] not in snapshot["parents"]
                or summary["author"] != snapshot["author"]
                or summary["created_at"] != snapshot["created_at"]
                or summary["policy_version"] != "2"
            ):
                raise ValueError("Invalid shared ChangeSet")
            base = snapshots[summary["base_snapshot_id"]]["entities"]
            expected = {
                key: rev for key, rev in snapshot["entities"].items() if base.get(key) != rev
            }
            if {
                item["entity_id"]: item["after_revision"] for item in summary["changes"]
            } != expected:
                raise ValueError("Shared ChangeSet differs from snapshot")
            if any(
                item["before_revision"] != base.get(item["entity_id"])
                for item in summary["changes"]
            ):
                raise ValueError("Shared ChangeSet baseline differs")
            if "revert_context" in summary:
                context = summary["revert_context"]
                source = snapshots[context["source_snapshot_id"]]
                if (
                    context["source_snapshot_id"]
                    not in ancestors(summary["base_snapshot_id"], snapshots)
                    or source["changeset_id"] != context["source_changeset_id"]
                    or source.get("changeset_hash") != context["source_summary_hash"]
                    or context["expected_snapshot_id"] != summary["base_snapshot_id"]
                ):
                    raise ValueError("Compensation provenance differs from reachable history")
    assets: dict[str, AssetContent] = {}
    if validate_content:
        for snapshot in snapshots.values():
            live = {
                key: revisions[rev]
                for key, rev in snapshot["entities"].items()
                if not revisions[rev]["tombstone"]
            }
            for key, manifest in validate_inventory(live).items():
                if key in assets and assets[key].model_dump(
                    exclude={"source_ids"}
                ) != manifest.model_dump(exclude={"source_ids"}):
                    raise ValueError("Asset identity changed bytes")
                assets[key] = manifest
    return snapshots, revisions, assets


def verify_asset(asset_id, manifest, descriptor, raw):
    original = AssetContent.model_validate(descriptor["manifest"])
    if (
        descriptor.get("schema_version") != 1
        or descriptor.get("asset_id") != asset_id
        or (original.sha256, original.extension, original.size)
        != (manifest.sha256, manifest.extension, manifest.size)
        or len(raw) != manifest.size
        or digest(raw) != manifest.sha256
    ):
        raise ValueError("Asset descriptor or bytes mismatch")
