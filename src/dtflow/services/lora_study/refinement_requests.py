"""Exact recorded-refinement requests shared by the standalone and desktop pilots."""

from contextlib import closing
from dataclasses import fields, replace
import json
import re
import sqlite3

from .refinement import MAX_STACK_WEIGHT, QUEUE_SOURCE

ENGINES = {"drawthings-cloud": ("DT+ Cloud", "cloud"), "drawthings-grpc": ("Draw Things Local", "local")}
STACK_WEIGHT_NOTICE = "The pilot requires every LoRA weight to be 1.0 or below."


def check_cloud_bindings(state, bindings, *, exact_queue=False):
    path = state / "assets.sqlite3"
    if path.resolve() != path or not path.is_file():
        raise ValueError("The original state's LoRA receipt database is unavailable.")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            for item in bindings:
                if exact_queue:
                    # The verified original attempt pins the bytes. A refreshed or
                    # missing receipt is resolved by the active account at dispatch.
                    matched = db.execute(
                        """SELECT 1 FROM assets a WHERE a.asset_id=? AND a.kind='lora'
                        AND a.backend_id=? AND a.origin=? AND a.sha256=? AND a.size=? AND (
                            a.identifier=? OR EXISTS (SELECT 1 FROM asset_key_receipts k
                            WHERE k.asset_id=a.asset_id AND k.identifier=?)
                        )""",
                        (
                            item.receipt_id,
                            item.backend_id,
                            item.origin,
                            item.sha256,
                            item.size,
                            item.identifier,
                            item.identifier,
                        ),
                    ).fetchone()
                    if matched is None:
                        raise ValueError(f"No matching local receipt record for LoRA {item.identifier}.")
                    continue
                matched = db.execute(
                    """SELECT 1 FROM assets AS a WHERE a.asset_id=? AND a.kind='lora'
                    AND a.backend_id=? AND a.origin=? AND a.sha256=? AND a.size=? AND (
                        (a.identifier=? AND a.state='confirmed' AND a.remote_id=?) OR EXISTS (
                            SELECT 1 FROM asset_key_receipts AS k WHERE k.asset_id=a.asset_id
                            AND k.state='confirmed' AND k.identifier=? AND k.remote_id=?
                        )
                    )""",
                    (
                        item.receipt_id,
                        item.backend_id,
                        item.origin,
                        item.sha256,
                        item.size,
                        item.identifier,
                        item.remote_id,
                        item.identifier,
                        item.remote_id,
                    ),
                ).fetchone()
                if matched is None:
                    raise ValueError(
                        "A LoRA used by the original image has no matching confirmed receipt in this state."
                    )
    except sqlite3.Error:
        raise ValueError("The original state's LoRA receipts could not be verified read-only.") from None


def validated_config(raw, target, weight, backend, state, name, *, exact_queue=False):
    """Fail closed if the ordinary CLI config cannot round-trip the saved controls."""
    try:
        from dtflow.core.request_records import request_from_record
        from dtflow.services.config import export_config, parse_document, resolve_request
    except ImportError:
        raise ValueError("Launch the pilot with uv run to enable canonical DTFlow configs.") from None
    original = request_from_record(raw)
    selector = ENGINES.get(backend, (None, None))[1]
    if selector == "local" and original.prepared_assets:
        raise ValueError(
            "The Local CLI cannot pin the exact LoRA files recorded by this case; --asset is DT+ Cloud only."
        )
    if selector != "cloud":
        raise ValueError("The pilot has no verified CLI handoff for this recorded engine.")
    if not 0 <= weight <= MAX_STACK_WEIGHT or any(item.weight > MAX_STACK_WEIGHT for item in original.loras):
        raise ValueError(STACK_WEIGHT_NOTICE)
    assets = {item.identifier: item.receipt_id for item in original.prepared_assets}
    if set(assets) != {item.identifier for item in original.loras} or not all(
        re.fullmatch(r"[a-zA-Z0-9_-]+", receipt) for receipt in assets.values()
    ):
        raise ValueError("The saved request does not identify a usable receipt for every LoRA.")
    if any(item.backend_id != backend or not item.family for item in original.prepared_assets):
        raise ValueError(
            "A saved LoRA receipt belongs to a different engine or is missing its Draw Things architecture."
        )
    proposed = replace(
        original,
        loras=tuple(replace(item, weight=weight) if item.identifier == target else item for item in original.loras),
    )
    document = export_config(proposed)
    replay = resolve_request(parse_document(document), {}, config_name=name)
    restored = replace(
        replay,
        request_id=proposed.request_id,
        prepared_assets=proposed.prepared_assets,
        resolution_evidence=proposed.resolution_evidence,
    )
    if restored != proposed:
        changed = [
            field.name for field in fields(proposed) if getattr(restored, field.name) != getattr(proposed, field.name)
        ]
        raise ValueError("The CLI configuration cannot preserve: " + ", ".join(changed) + ".")
    check_cloud_bindings(state, original.prepared_assets, exact_queue=exact_queue)
    request = replace(
        replay,
        prepared_assets=proposed.prepared_assets,
        resolution_evidence=(*replay.resolution_evidence, ("source", QUEUE_SOURCE)),
    )
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8"), request, assets
