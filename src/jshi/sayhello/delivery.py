"""Per-item delivery binding, segment-level confirmation, and interruption recovery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


ITEM_CONFIRMED = "confirmed"
ITEM_PROMPTED = "prompted"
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
    status: str  # confirmed | prompted | partial_unknown | unplayed | version_mismatch | duplicate_ignored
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
    """Check the played segments for each item, including on a completed reply."""
    delivery_id = str(delivery_snapshot.get("reply_id") or "")
    state = str(delivery_snapshot.get("state") or "")
    completed = set(delivery_snapshot.get("completed") or ())
    played = str(delivery_snapshot.get("played_text") or "")
    partial = str(delivery_snapshot.get("partial_text") or "")
    texts = delivery_snapshot.get("segment_texts") or ()
    matters = delivery_snapshot.get("segment_matters") or ()
    targets = delivery_snapshot.get("targets") or ()
    default_target = delivery_snapshot.get("object_id")
    current = delivery_snapshot.get("current", len(completed) if partial else None)
    versions = current_versions or {}

    def addressed_to(target, indices):
        if not target:
            return True
        if delivery_snapshot.get("recipient_pending"):
            return False
        if actual_target_ids is not None and target not in actual_target_ids:
            return False
        if not targets:
            return target in (actual_target_ids if actual_target_ids is not None else (default_target,))
        return all(i < len(targets) and target in (targets[i] or (default_target,)) for i in indices)

    def settle(b):
        def result(status, reason, text="", fragment=""):
            return ItemSettlement(
                b.opportunity_id, b.source_kind, b.source_ref, b.source_version,
                status, played_text=text, partial_text=fragment, reason=reason,
            )
        if b.opportunity_id in (already_settled or ()):
            return result(ITEM_DUPLICATE_IGNORED, "already_settled")
        if versions.get(b.opportunity_id, b.source_version) != b.source_version:
            return result(ITEM_VERSION_MISMATCH, "source_changed")
        if delivery_id != b.delivery_id:
            return result(ITEM_UNPLAYED, "wrong_receipt")
        indices = b.segment_indices or tuple(
            i for i, ids in enumerate(matters) if b.opportunity_id in ids or b.source_ref in ids
        )
        if any(i < 0 or (texts and i >= len(texts)) for i in indices):
            return result(ITEM_UNPLAYED, "invalid_segment")
        if not addressed_to(b.target_object_id, indices or completed):
            return result(ITEM_UNPLAYED, "target_mismatch")
        if indices:
            done = [i for i in indices if i in completed]
            text = "".join(texts[i] for i in done) if texts else played
            if len(done) < len(indices):
                if done or (partial and current in indices):
                    return result(ITEM_PARTIAL_UNKNOWN, "interrupted_mid_item", text,
                                  partial if current in indices else "")
                return result(ITEM_UNPLAYED, "item_segments_not_started")
            if not played.strip() or not text.strip():
                return result(ITEM_UNPLAYED, "no_played_text")
            if texts and "".join(t for i, t in enumerate(texts) if i in completed) != played:
                return result(ITEM_UNPLAYED, "played_text_mismatch")
            if b.source_kind == "watch" and b.opportunity_id in delivery_snapshot.get("prompted_opportunities", ()):
                return result(ITEM_PROMPTED, "return_greeting_in_reply", text)
            return result(ITEM_CONFIRMED, "all_item_segments_completed", text)
        # An unmarked reply cannot stand in for every pending commitment.
        if state != "completed":
            if played or partial:
                return result(ITEM_PARTIAL_UNKNOWN, "interrupted_partial_playback", played, partial)
            return result(ITEM_UNPLAYED, "aborted_before_playback")
        if b.requires_confirmation and (not played.strip() or played.strip() != b.required_semantic.strip()):
            return result(ITEM_UNPLAYED, "missing_delivery_evidence")
        return result(ITEM_CONFIRMED, "delivery_completed", played)

    return DeliverySettlement(delivery_id, state, tuple(settle(b) for b in bindings))
