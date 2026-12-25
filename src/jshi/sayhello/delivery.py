"""Per-item delivery binding, segment-level confirmation, and interruption recovery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


ITEM_CONFIRMED = "confirmed"
ITEM_PARTIAL_UNKNOWN = "partial_unknown"
ITEM_UNPLAYED = "unplayed"
ITEM_VERSION_MISMATCH = "version_mismatch"
ITEM_DUPLICATE_IGNORED = "duplicate_ignored"


@dataclass(frozen=True)
class DeliveryBinding:
    """Associates one proactive opportunity with its expected delivery segments."""

    delivery_id: str
    opportunity_id: str
    source_kind: str
    source_ref: str
    source_version: int
    target_object_id: str = ""
    # Concrete segment indices on Delivery.texts that carry this item.
    # Empty tuple means "covers the full reply" (legacy single-item fallback).
    segment_indices: tuple[int, ...] = ()
    required_semantic: str = ""
    requires_confirmation: bool = True


@dataclass(frozen=True)
class ItemSettlement:
    """Per-item settlement outcome derived from actual player receipts."""

    opportunity_id: str
    source_kind: str
    source_ref: str
    source_version: int
    status: str  # confirmed | partial_unknown | unplayed | version_mismatch | duplicate_ignored
    played_text: str = ""
    partial_text: str = ""
    reason: str = ""


@dataclass(frozen=True)
class DeliverySettlement:
    """Aggregate settlement result for one playback reply_id."""

    delivery_id: str
    delivery_state: str
    items: tuple[ItemSettlement, ...]


def settle_delivery_bindings(
    bindings: Sequence[DeliveryBinding],
    delivery_snapshot: dict[str, Any],
    *,
    current_versions: dict[str, int] | None = None,
    already_settled: set[str] | None = None,
    actual_target_ids: Sequence[str] | None = None,
) -> DeliverySettlement:
    """Settle each bound opportunity independently using real player segment receipts.

    Zero-overhead fast path:
    - When `state == 'completed'`, all version-matching bindings confirm directly.
    - When `state in ('stopped', 'failed')`, each binding is settled against
      `completed` segment indices so confirmed earlier items are never repeated
      and unplayed later items cleanly return for recovery.
    """
    delivery_id = str(delivery_snapshot.get("reply_id") or "")
    state = str(delivery_snapshot.get("state") or "")
    completed_indices = set(int(i) for i in (delivery_snapshot.get("completed") or ()))
    played_text = str(delivery_snapshot.get("played_text") or "").strip()
    partial_text = str(delivery_snapshot.get("partial_text") or "").strip()
    segment_matters = delivery_snapshot.get("segment_matters") or ()
    settled_set = already_settled or set()
    versions = current_versions or {}

    results: list[ItemSettlement] = []
    for binding in bindings:
        if binding.opportunity_id in settled_set:
            results.append(
                ItemSettlement(
                    opportunity_id=binding.opportunity_id,
                    source_kind=binding.source_kind,
                    source_ref=binding.source_ref,
                    source_version=binding.source_version,
                    status=ITEM_DUPLICATE_IGNORED,
                    reason="already_settled",
                )
            )
            continue

        # Stale version guard: edited/revoked matters must NEVER be confirmed by old receipts.
        live_version = versions.get(binding.opportunity_id)
        if live_version is not None and int(live_version) != int(binding.source_version):
            results.append(
                ItemSettlement(
                    opportunity_id=binding.opportunity_id,
                    source_kind=binding.source_kind,
                    source_ref=binding.source_ref,
                    source_version=binding.source_version,
                    status=ITEM_VERSION_MISMATCH,
                    reason=f"expected_v{live_version}_got_v{binding.source_version}",
                )
            )
            continue

        # Target mismatch guard when explicit audience is known.
        if binding.target_object_id and actual_target_ids is not None:
            if binding.target_object_id not in actual_target_ids:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_UNPLAYED,
                        reason="target_mismatch",
                    )
                )
                continue

        # Determine which segments belong to this binding.
        seg_ids = tuple(binding.segment_indices)
        if not seg_ids and segment_matters:
            matched = [
                idx for idx, matters in enumerate(segment_matters)
                if binding.opportunity_id in matters or binding.source_ref in matters
            ]
            seg_ids = tuple(matched)

        if state == "completed":
            if played_text or not binding.requires_confirmation:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_CONFIRMED,
                        played_text=played_text,
                        reason="delivery_completed",
                    )
                )
            else:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_UNPLAYED,
                        reason="completed_without_played_text",
                    )
                )
            continue

        # Interrupted / failed / stopped path: evaluate segment-by-segment.
        if seg_ids:
            done_segs = [idx for idx in seg_ids if idx in completed_indices]
            if len(done_segs) == len(seg_ids):
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_CONFIRMED,
                        played_text=played_text,
                        reason="all_item_segments_completed",
                    )
                )
            elif done_segs or (partial_text and min(seg_ids) <= len(completed_indices)):
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_PARTIAL_UNKNOWN,
                        played_text=played_text,
                        partial_text=partial_text,
                        reason="interrupted_mid_item",
                    )
                )
            else:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_UNPLAYED,
                        reason="item_segments_not_started",
                    )
                )
        else:
            # No segment mapping available (whole-reply fallback).
            if not played_text and not partial_text:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_UNPLAYED,
                        reason="aborted_before_playback",
                    )
                )
            else:
                results.append(
                    ItemSettlement(
                        opportunity_id=binding.opportunity_id,
                        source_kind=binding.source_kind,
                        source_ref=binding.source_ref,
                        source_version=binding.source_version,
                        status=ITEM_PARTIAL_UNKNOWN,
                        played_text=played_text,
                        partial_text=partial_text,
                        reason="interrupted_partial_playback",
                    )
                )

    return DeliverySettlement(
        delivery_id=delivery_id,
        delivery_state=state,
        items=tuple(results),
    )
