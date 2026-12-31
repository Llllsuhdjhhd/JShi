"""SQLite-backed cross-session opportunity registry, reflection interest store, and audit log."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import threading
from time import time
from typing import Any, Sequence

from .delivery import (
    DeliveryBinding,
    DeliverySettlement,
    ITEM_CONFIRMED,
    ITEM_PROMPTED,
    ITEM_PARTIAL_UNKNOWN,
    ITEM_UNPLAYED,
    settle_delivery_bindings,
)
from .models import (
    DecisionTrace,
    MatterForm,
    ObservationRequest,
    Opportunity,
    OpportunityState,
    PrivacyLevel,
    ScopeKind,
    SourceKind,
)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class SayHelloRegistry:
    """Durable store for SayHello opportunities, delivery bindings, and explainability traces."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(
                """
                create table if not exists sayhello_opportunities (
                    opportunity_id text primary key,
                    subject_id text not null,
                    source_kind text not null,
                    source_ref text not null,
                    source_version integer not null default 1,
                    form text not null,
                    scope text not null,
                    target_object_id text not null default '',
                    proposer_object_id text not null default '',
                    privacy text not null default 'public',
                    goal text not null default '',
                    summary text not null default '',
                    context_text text not null default '',
                    priority integer not null default 50,
                    urgency integer not null default 0,
                    allow_interrupt integer not null default 0,
                    needs_main_cognition integer not null default 0,
                    requires_confirmation integer not null default 0,
                    prunable_by_reflection integer not null default 0,
                    created_at real not null,
                    captured_at real not null,
                    expires_at real,
                    session_id text not null default '',
                    scene_scope text not null default '[]',
                    state text not null default 'eligible',
                    activity_score real not null default 1.0,
                    do_not_mention integer not null default 0,
                    defer_reason text not null default '',
                    resume_condition text not null default '',
                    delivery_id text not null default '',
                    claimed_by text not null default '',
                    claimed_at real not null default 0.0,
                    attempt_count integer not null default 0,
                    resolution_reason text not null default '',
                    meta text not null default '{}',
                    updated_at real not null
                );
                create index if not exists idx_sayhello_opp_subject_state
                    on sayhello_opportunities(subject_id, state, updated_at);
                create unique index if not exists idx_sayhello_opp_source
                    on sayhello_opportunities(subject_id, source_kind, source_ref);

                create table if not exists sayhello_deliveries (
                    delivery_id text not null,
                    opportunity_id text not null,
                    source_kind text not null,
                    source_ref text not null,
                    source_version integer not null,
                    target_object_id text not null default '',
                    segment_indices text not null default '[]',
                    required_semantic text not null default '',
                    requires_confirmation integer not null default 1,
                    settlement_status text not null default 'pending',
                    played_text text not null default '',
                    partial_text text not null default '',
                    reason text not null default '',
                    updated_at real not null,
                    primary key (delivery_id, opportunity_id)
                );
                create index if not exists idx_sayhello_deliv_opp
                    on sayhello_deliveries(opportunity_id, updated_at);

                create table if not exists sayhello_traces (
                    trace_id text primary key,
                    subject_id text not null,
                    session_id text not null default '',
                    occurred_at real not null,
                    channel text not null default 'voice',
                    shadow_mode integer not null default 0,
                    route text not null,
                    selected_ids text not null default '[]',
                    merged_ids text not null default '[]',
                    deferred_reasons text not null default '{}',
                    dropped_reasons text not null default '{}',
                    audience_summary text not null default '{}',
                    delivery_id text not null default '',
                    outcome text not null default '',
                    reason text not null default ''
                );
                create index if not exists idx_sayhello_traces_subject
                    on sayhello_traces(subject_id, occurred_at desc);
                """
            )
            conn.commit()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma busy_timeout=15000")
        return closing(conn)

    @staticmethod
    def _row_to_opp(row: sqlite3.Row) -> Opportunity:
        return Opportunity(
            opportunity_id=row["opportunity_id"],
            subject_id=row["subject_id"],
            source_kind=SourceKind(row["source_kind"]),
            source_ref=row["source_ref"],
            source_version=int(row["source_version"]),
            form=MatterForm(row["form"]),
            scope=ScopeKind(row["scope"]),
            target_object_id=row["target_object_id"],
            proposer_object_id=row["proposer_object_id"],
            privacy=PrivacyLevel(row["privacy"]),
            goal=row["goal"],
            summary=row["summary"],
            context_text=row["context_text"],
            priority=int(row["priority"]),
            urgency=int(row["urgency"]),
            allow_interrupt=bool(row["allow_interrupt"]),
            needs_main_cognition=bool(row["needs_main_cognition"]),
            requires_confirmation=bool(row["requires_confirmation"]),
            prunable_by_reflection=bool(row["prunable_by_reflection"]),
            created_at=float(row["created_at"]),
            captured_at=float(row["captured_at"]),
            expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
            session_id=row["session_id"],
            scene_scope=tuple(_loads(row["scene_scope"], [])),
            state=OpportunityState(row["state"]),
            activity_score=float(row["activity_score"]),
            do_not_mention=bool(row["do_not_mention"]),
            defer_reason=row["defer_reason"],
            resume_condition=row["resume_condition"],
            delivery_id=row["delivery_id"],
            claimed_by=row["claimed_by"],
            claimed_at=float(row["claimed_at"]),
            attempt_count=int(row["attempt_count"]),
            resolution_reason=row["resolution_reason"],
            meta=_loads(row["meta"], {}),
        )

    def register(self, opp: Opportunity, *, now: float | None = None) -> Opportunity:
        """Register or update an opportunity keyed by (subject_id, source_kind, source_ref).

        If `source_version` advances, any prior in-flight claim or delivery binding is cleared
        so stale receipts cannot confirm the updated matter.
        """
        ts = float(time() if now is None else now)
        # Hard safety rule: explicit commitments are never prunable by reflection.
        prunable = bool(opp.prunable_by_reflection and opp.form == MatterForm.OPEN_INTEREST)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            existing = conn.execute(
                """
                select * from sayhello_opportunities
                where subject_id = ? and source_kind = ? and source_ref = ?
                """,
                (opp.subject_id, opp.source_kind.value, opp.source_ref),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    insert into sayhello_opportunities (
                        opportunity_id, subject_id, source_kind, source_ref, source_version,
                        form, scope, target_object_id, proposer_object_id, privacy,
                        goal, summary, context_text, priority, urgency,
                        allow_interrupt, needs_main_cognition, requires_confirmation, prunable_by_reflection,
                        created_at, captured_at, expires_at, session_id, scene_scope,
                        state, activity_score, do_not_mention, defer_reason, resume_condition,
                        delivery_id, claimed_by, claimed_at, attempt_count, resolution_reason,
                        meta, updated_at
                    ) values (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        opp.opportunity_id,
                        opp.subject_id,
                        opp.source_kind.value,
                        opp.source_ref,
                        int(opp.source_version),
                        opp.form.value,
                        opp.scope.value,
                        opp.target_object_id,
                        opp.proposer_object_id,
                        opp.privacy.value,
                        opp.goal,
                        opp.summary,
                        opp.context_text,
                        int(opp.priority),
                        int(opp.urgency),
                        int(opp.allow_interrupt),
                        int(opp.needs_main_cognition),
                        int(opp.requires_confirmation),
                        int(prunable),
                        float(opp.created_at),
                        float(opp.captured_at),
                        opp.expires_at,
                        opp.session_id,
                        _dumps(list(opp.scene_scope)),
                        opp.state.value,
                        float(opp.activity_score),
                        int(opp.do_not_mention),
                        opp.defer_reason,
                        opp.resume_condition,
                        opp.delivery_id,
                        opp.claimed_by,
                        float(opp.claimed_at),
                        int(opp.attempt_count),
                        opp.resolution_reason,
                        _dumps(opp.meta),
                        ts,
                    ),
                )
                row = conn.execute(
                    "select * from sayhello_opportunities where opportunity_id = ?",
                    (opp.opportunity_id,),
                ).fetchone()
            else:
                incoming_ver = int(opp.source_version)
                existing_ver = int(existing["source_version"])
                # Strictly monotonic version guard: stale updates never overwrite newer versions,
                # and resolved/withdrawn items cannot be resurrected without a strictly newer version.
                if incoming_ver < existing_ver:
                    return self._row_to_opp(existing)
                if existing["state"] == OpportunityState.RESOLVED.value and incoming_ver <= existing_ver:
                    return self._row_to_opp(existing)
                if (opp.opportunity_id.startswith("field_q:") and incoming_ver == existing_ver
                        and opp.state != OpportunityState.RESOLVED):
                    # Unrelated field commits resubmit every open question. Never wipe
                    # a playback receipt or re-target an existing revision on replay.
                    return self._row_to_opp(existing)
                version_changed = incoming_ver > existing_ver
                if opp.source_kind == SourceKind.WATCH and not version_changed:
                    # Reprojecting a field row at playback must not turn a
                    # private reminder into an open invitation for the scene.
                    if existing["privacy"] == PrivacyLevel.SENSITIVE.value:
                        opp = replace(opp, privacy=PrivacyLevel.SENSITIVE)
                    if existing["target_object_id"] and existing["target_object_id"] != opp.target_object_id:
                        opp = replace(opp, target_object_id=existing["target_object_id"])
                reset = version_changed or opp.state == OpportunityState.RESOLVED
                next_state = opp.state.value
                if not reset:
                    # At a fixed watch revision the source can only advance from
                    # OPEN to READY. A delayed OPEN cannot undo a promotion.
                    if (opp.source_kind == SourceKind.WATCH
                            and opp.state == OpportunityState.WAITING_EVIDENCE
                            and existing["state"] != OpportunityState.WAITING_EVIDENCE.value):
                        return self._row_to_opp(existing)
                    if existing["state"] in (OpportunityState.CLAIMED.value, OpportunityState.AWAITING_FEEDBACK.value,
                                             OpportunityState.DEFERRED.value):
                        next_state = existing["state"]
                next_delivery = "" if reset else existing["delivery_id"]
                next_claimed_by = "" if reset else existing["claimed_by"]
                next_claimed_at = 0.0 if reset else float(existing["claimed_at"])
                keep_dnm = int(bool(existing["do_not_mention"]) or bool(opp.do_not_mention))
                conn.execute(
                    """
                    update sayhello_opportunities
                    set source_version = ?, form = ?, scope = ?, target_object_id = ?,
                        proposer_object_id = ?, privacy = ?, goal = ?, summary = ?,
                        context_text = ?, priority = ?, urgency = ?, allow_interrupt = ?,
                        needs_main_cognition = ?, requires_confirmation = ?,
                        prunable_by_reflection = ?, captured_at = ?, expires_at = ?,
                        session_id = ?, scene_scope = ?, state = ?, activity_score = ?,
                        do_not_mention = ?, delivery_id = ?, claimed_by = ?, claimed_at = ?,
                        resolution_reason = ?, defer_reason = ?, resume_condition = ?,
                        meta = ?, updated_at = ?
                    where opportunity_id = ?
                    """,
                    (
                        int(opp.source_version),
                        opp.form.value,
                        opp.scope.value,
                        opp.target_object_id,
                        opp.proposer_object_id,
                        opp.privacy.value,
                        opp.goal,
                        opp.summary,
                        opp.context_text,
                        int(opp.priority),
                        int(opp.urgency),
                        int(opp.allow_interrupt),
                        int(opp.needs_main_cognition),
                        int(opp.requires_confirmation),
                        int(prunable),
                        float(opp.captured_at),
                        opp.expires_at,
                        opp.session_id,
                        _dumps(list(opp.scene_scope)),
                        next_state,
                        float(opp.activity_score),
                        keep_dnm,
                        next_delivery,
                        next_claimed_by,
                        next_claimed_at,
                        opp.resolution_reason if reset else existing["resolution_reason"],
                        existing["defer_reason"] if next_state == OpportunityState.DEFERRED.value else opp.defer_reason,
                        existing["resume_condition"] if next_state == OpportunityState.DEFERRED.value else opp.resume_condition,
                        _dumps(opp.meta),
                        ts,
                        existing["opportunity_id"],
                    ),
                )
                row = conn.execute(
                    "select * from sayhello_opportunities where opportunity_id = ?",
                    (existing["opportunity_id"],),
                ).fetchone()
            conn.commit()
            return self._row_to_opp(row)

    def promote_observation(
        self, request: ObservationRequest, captured_at: float, *, now: float
    ) -> Opportunity | None:
        """Accept a condition once, only while its exact source revision is waiting."""
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """update sayhello_opportunities set state=?, captured_at=?, updated_at=?
                   where opportunity_id=? and subject_id=? and source_ref=? and source_version=?
                   and state=? and (expires_at is null or expires_at>?)
                   and (target_object_id='' or target_object_id=?)""",
                (OpportunityState.ELIGIBLE.value, captured_at, now,
                 request.opportunity_id, request.subject_id, request.source_ref, request.source_version,
                 OpportunityState.WAITING_EVIDENCE.value, max(captured_at, now), request.required_target),
            ).rowcount
            if not changed:
                return None
            row = conn.execute(
                "select * from sayhello_opportunities where opportunity_id=?", (request.opportunity_id,)
            ).fetchone()
            conn.commit()
            return self._row_to_opp(row)

    def get(self, opportunity_id: str) -> Opportunity | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "select * from sayhello_opportunities where opportunity_id = ?",
                (opportunity_id,),
            ).fetchone()
            return self._row_to_opp(row) if row is not None else None

    def get_by_source(
        self,
        subject_id: str,
        source_kind: SourceKind | str,
        source_ref: str,
    ) -> Opportunity | None:
        kind_val = source_kind.value if isinstance(source_kind, SourceKind) else str(source_kind)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                select * from sayhello_opportunities
                where subject_id = ? and source_kind = ? and source_ref = ?
                """,
                (subject_id, kind_val, str(source_ref)),
            ).fetchone()
            return self._row_to_opp(row) if row is not None else None

    def list_opportunities(
        self,
        subject_id: str,
        *,
        state: str | None = None,
        limit: int = 50,
    ) -> list[Opportunity]:
        with self._lock, self._connect() as conn:
            if state:
                rows = conn.execute(
                    """
                    select * from sayhello_opportunities
                    where subject_id = ? and state = ?
                    order by updated_at desc
                    limit ?
                    """,
                    (subject_id, state, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    select * from sayhello_opportunities
                    where subject_id = ?
                    order by updated_at desc
                    limit ?
                    """,
                    (subject_id, max(1, int(limit))),
                ).fetchall()
            return [self._row_to_opp(r) for r in rows]

    def list_active(self, subject_id: str) -> list[Opportunity]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                select * from sayhello_opportunities
                where subject_id = ? and state != ? and do_not_mention = 0
                order by urgency desc, priority desc, created_at asc
                """,
                (subject_id, OpportunityState.RESOLVED.value),
            ).fetchall()
            return [self._row_to_opp(r) for r in rows]

    def open_field_questions(self, subject, session):
        with self._connect() as conn:
            return [self._row_to_opp(r) for r in conn.execute(
                """select * from sayhello_opportunities where subject_id=? and session_id=? and
                    source_kind='field' and state!='resolved' and opportunity_id like 'field_q:%'""",
                (subject, session))]

    def record_field_receipt(self, subject, link, delivery_id, *, now, reply_ref="", speaker=""):
        """Advance one question attempt only. Its business outcome belongs to the field."""
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            oid = f"field_q:{subject}:{link['ref']}"
            row = conn.execute("""select * from sayhello_opportunities where opportunity_id=?
                and subject_id=? and source_kind='field' and session_id=? and source_version=?
                and state!='resolved' and do_not_mention=0""",
                (oid, subject, link["session"], link["version"])).fetchone()
            if not row or (row["target_object_id"] and row["target_object_id"] != link["target"]):
                return False
            meta = _loads(row["meta"], {})
            played = meta.get("field_played_at")
            if reply_ref:
                if (not speaker or row["delivery_id"] != delivery_id or played is None
                        or not 0 <= now-played <= 30 or meta.get("field_reply_ref")
                        or meta.get("field_recipient") and meta["field_recipient"] != speaker):
                    return False
                meta.update(field_reply_at=now, field_reply_ref=reply_ref)
            else:
                if not delivery_id or row["delivery_id"] == delivery_id or (played is not None and now <= played):
                    return False
                meta.pop("field_reply_at", None)
                meta.pop("field_reply_ref", None)
                meta.update(field_played_at=now, field_recipient=link["target"])
            conn.execute("""update sayhello_opportunities set delivery_id=?,meta=?,updated_at=?
                            where opportunity_id=?""", (delivery_id, _dumps(meta), now, oid))
            conn.commit()
            return True

    def withdraw(
        self,
        subject_id: str,
        source_kind: SourceKind,
        source_ref: str,
        *,
        reason: str = "withdrawn",
        version: int | None = None,
        now: float | None = None,
    ) -> bool:
        ts = float(time() if now is None else now)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                update sayhello_opportunities
                set state = ?, resolution_reason = ?, claimed_by = '', delivery_id = '', updated_at = ?
                where subject_id = ? and source_kind = ? and source_ref = ? and state != ?
                  and (? is null or source_version=?)
                """,
                (
                    OpportunityState.RESOLVED.value,
                    reason,
                    ts,
                    subject_id,
                    source_kind.value,
                    source_ref,
                    OpportunityState.RESOLVED.value,
                    version, version,
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def suppress_interest(
        self,
        subject_id: str,
        source_ref: str,
        *,
        reason: str = "user_declined_topic",
        now: float | None = None,
    ) -> bool:
        """Permanently respect a user's unwillingness to discuss an open interest."""
        ts = float(time() if now is None else now)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                update sayhello_opportunities
                set do_not_mention = 1, state = ?, resolution_reason = ?, updated_at = ?
                where subject_id = ? and source_ref = ? and form = ?
                """,
                (
                    OpportunityState.RESOLVED.value,
                    reason,
                    ts,
                    subject_id,
                    source_ref,
                    MatterForm.OPEN_INTEREST.value,
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def apply_reflection_review(
        self,
        subject_id: str,
        *,
        source_ref: str,
        action: str,  # 'decay' | 'resolve' | 'suppress'
        new_activity_score: float | None = None,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        """Let reflection update/prune open interests while hard-protecting commitments and in-flight items."""
        ts = float(time() if now is None else now)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute(
                """
                select opportunity_id, form, prunable_by_reflection, state
                from sayhello_opportunities
                where subject_id = ? and source_ref = ?
                """,
                (subject_id, source_ref),
            ).fetchone()
            if row is None:
                conn.commit()
                return False
            # Hard invariant: never touch explicit commitments or in-flight claimed/awaiting items.
            if (
                row["form"] != MatterForm.OPEN_INTEREST.value
                or not row["prunable_by_reflection"]
                or row["state"] in (OpportunityState.CLAIMED.value, OpportunityState.AWAITING_FEEDBACK.value)
            ):
                conn.commit()
                return False
            if action == "decay":
                score = max(0.0, min(1.0, float(0.5 if new_activity_score is None else new_activity_score)))
                conn.execute(
                    "update sayhello_opportunities set activity_score = ?, updated_at = ? where opportunity_id = ?",
                    (score, ts, row["opportunity_id"]),
                )
            elif action == "resolve":
                conn.execute(
                    "update sayhello_opportunities set state = ?, resolution_reason = ?, updated_at = ? where opportunity_id = ?",
                    (OpportunityState.RESOLVED.value, reason or "reflection_resolved", ts, row["opportunity_id"]),
                )
            elif action == "suppress":
                conn.execute(
                    "update sayhello_opportunities set do_not_mention = 1, state = ?, resolution_reason = ?, updated_at = ? where opportunity_id = ?",
                    (OpportunityState.RESOLVED.value, reason or "reflection_suppressed", ts, row["opportunity_id"]),
                )
            else:
                conn.commit()
                return False
            conn.commit()
            return True

    def reconcile_on_restart(
        self,
        subject_id: str,
        *,
        active_session_id: str = "",
        active_scene_scope: tuple[Any, ...] = (),
        now: float | None = None,
    ) -> dict[str, int]:
        """Reconcile persisted opportunities after process restart (Section 8).

        - MOMENT and SCENE items expire cleanly (never revive old waves or stale greetings).
        - Old SESSION items expire if session_id changed.
        - Overdue CROSS_SESSION items expire with reason 'expired_while_offline'.
        - Valid CROSS_SESSION commitments and LONG_TERM interests stay intact;
          any stale in-flight claims from the previous process are safely released.
        """
        ts = float(time() if now is None else now)
        expired_count = 0
        released_count = 0
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            rows = conn.execute(
                "select * from sayhello_opportunities where subject_id = ? and state != ?",
                (subject_id, OpportunityState.RESOLVED.value),
            ).fetchall()
            for row in rows:
                scope = ScopeKind(row["scope"])
                oid = row["opportunity_id"]
                expires_at = row["expires_at"]
                should_expire = False
                reason = ""
                if scope == ScopeKind.MOMENT:
                    should_expire, reason = True, "restart_moment_expired"
                elif scope == ScopeKind.SCENE:
                    saved_scene = tuple(_loads(row["scene_scope"], []))
                    if not active_scene_scope or saved_scene != tuple(active_scene_scope):
                        should_expire, reason = True, "restart_scene_changed"
                elif scope == ScopeKind.SESSION:
                    if not active_session_id or row["session_id"] != active_session_id:
                        should_expire, reason = True, "restart_session_ended"
                if not should_expire and expires_at is not None and float(expires_at) <= ts:
                    should_expire, reason = True, "expired_while_offline"

                if should_expire:
                    conn.execute(
                        """
                        update sayhello_opportunities
                        set state = ?, resolution_reason = ?, claimed_by = '', delivery_id = '', updated_at = ?
                        where opportunity_id = ?
                        """,
                        (OpportunityState.RESOLVED.value, reason, ts, oid),
                    )
                    expired_count += 1
                elif row["state"] in (OpportunityState.CLAIMED.value, OpportunityState.AWAITING_FEEDBACK.value):
                    # Release orphaned in-flight claim from crashed/restarted process.
                    resume = (OpportunityState.WAITING_EVIDENCE if row["resume_condition"] == "new_evidence"
                              else OpportunityState.ELIGIBLE)
                    conn.execute(
                        """
                        update sayhello_opportunities
                        set state = ?, claimed_by = '', claimed_at = 0.0, delivery_id = '', updated_at = ?
                        where opportunity_id = ?
                        """,
                        (resume.value, ts, oid),
                    )
                    released_count += 1
            conn.commit()
        return {"expired": expired_count, "released": released_count}

    def claim_opportunities(
        self,
        subject_id: str,
        opportunity_ids: Sequence[str],
        *,
        claim_token: str,
        expected_versions: dict[str, int] | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Claim the entire selected bundle or leave every member untouched."""
        ids = [oid for oid in dict.fromkeys(opportunity_ids) if oid]
        if not ids or not claim_token:
            return []
        ts = float(time() if now is None else now)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            for oid in ids:
                cur = conn.execute(
                    """
                    update sayhello_opportunities
                    set state = ?, claimed_by = ?, claimed_at = ?, attempt_count = attempt_count + 1, updated_at = ?
                    where opportunity_id = ? and subject_id = ?
                      and state in (?, ?) and do_not_mention = 0
                      and (expires_at is null or expires_at > ?)
                      and source_version = coalesce(?, source_version)
                    """,
                    (
                        OpportunityState.CLAIMED.value,
                        claim_token,
                        ts,
                        ts,
                        oid,
                        subject_id,
                        OpportunityState.ELIGIBLE.value,
                        OpportunityState.DEFERRED.value,
                        ts,
                        expected_versions[oid] if expected_versions is not None else None,
                    ),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return []
            conn.commit()
        return ids

    def release_claim(
        self,
        opportunity_ids: Sequence[str],
        *,
        claim_token: str = "",
        defer_reason: str = "",
        resume_condition: str = "",
        resolve_instant: bool = False,
        now: float | None = None,
    ) -> int:
        ts = float(time() if now is None else now)
        released = 0
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            for oid in opportunity_ids:
                row = conn.execute(
                    "select form, claimed_by, state from sayhello_opportunities where opportunity_id = ?",
                    (oid,),
                ).fetchone()
                if row is None or row["state"] != OpportunityState.CLAIMED.value:
                    continue
                if row["claimed_by"] != claim_token:
                    continue
                if resolve_instant and row["form"] == MatterForm.INSTANT.value:
                    next_state = OpportunityState.RESOLVED.value
                    res_reason = defer_reason or "quiet_instant_closed"
                elif defer_reason:
                    next_state = OpportunityState.DEFERRED.value
                    res_reason = ""
                else:
                    next_state = OpportunityState.ELIGIBLE.value
                    res_reason = ""
                conn.execute(
                    """
                    update sayhello_opportunities
                    set state = ?, claimed_by = '', claimed_at = 0.0,
                        defer_reason = ?, resume_condition = ?, resolution_reason = ?, updated_at = ?
                    where opportunity_id = ?
                    """,
                    (next_state, defer_reason, resume_condition, res_reason, ts, oid),
                )
                released += 1
            conn.commit()
        return released

    def bind_delivery(
        self,
        bindings: Sequence[DeliveryBinding],
        *,
        claim_token: str = "",
        now: float | None = None,
    ) -> int:
        if not bindings:
            return 0
        ts = float(time() if now is None else now)
        count = 0
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            for b in bindings:
                if not b.delivery_id:
                    continue
                # Insert once: a late or repeated bind must never reset a receipt
                # to pending, revive a closed item or steal a newer delivery.
                bound = conn.execute(
                    """
                    insert into sayhello_deliveries (
                        delivery_id, opportunity_id, source_kind, source_ref, source_version,
                        target_object_id, segment_indices, required_semantic, requires_confirmation,
                        settlement_status, played_text, partial_text, reason, updated_at
                    )
                    select ?, opportunity_id, source_kind, source_ref, source_version,
                           target_object_id, ?, ?, requires_confirmation, 'pending', '', '', '', ?
                    from sayhello_opportunities
                    where opportunity_id=? and source_kind=? and source_ref=? and source_version=?
                      and target_object_id=? and claimed_by=? and state not in (?, ?) and do_not_mention=0
                      and (expires_at is null or expires_at>?)
                    on conflict(delivery_id, opportunity_id) do nothing
                    """,
                    (
                        b.delivery_id,
                        _dumps(list(b.segment_indices)),
                        b.required_semantic,
                        ts,
                        b.opportunity_id,
                        b.source_kind,
                        b.source_ref,
                        int(b.source_version),
                        b.target_object_id,
                        claim_token,
                        OpportunityState.RESOLVED.value,
                        OpportunityState.AWAITING_FEEDBACK.value,
                        ts,
                    ),
                )
                if not bound.rowcount:
                    continue
                # A direct exchange can fulfill a watch early. An aborted attempt
                # must not turn it into permission to proactively remind someone.
                conn.execute(
                    """
                    update sayhello_opportunities
                    set state = ?, delivery_id = ?, updated_at = ?,
                        resume_condition = case when state='waiting_evidence' then 'new_evidence' else '' end
                    where opportunity_id = ? and source_version = ?
                    """,
                    (
                        OpportunityState.AWAITING_FEEDBACK.value,
                        b.delivery_id,
                        ts,
                        b.opportunity_id,
                        int(b.source_version),
                    ),
                )
                count += 1
            conn.commit()
        return count

    def settle_delivery(
        self,
        delivery_id: str,
        delivery_snapshot: dict[str, Any],
        *,
        actual_target_ids: Sequence[str] | None = None,
        now: float | None = None,
    ) -> DeliverySettlement:
        """Settle all opportunities bound to `delivery_id` atomically and idempotently."""
        ts = float(time() if now is None else now)
        state = str(delivery_snapshot.get("state") or "")
        if (not delivery_id or delivery_snapshot.get("reply_id") != delivery_id
                or state not in ("completed", "stopped", "failed")):
            return DeliverySettlement(delivery_id, state, ())
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            rows = conn.execute(
                "select * from sayhello_deliveries where delivery_id = ?",
                (delivery_id,),
            ).fetchall()
            if not rows:
                conn.commit()
                return DeliverySettlement(
                    delivery_id=delivery_id,
                    delivery_state=str(delivery_snapshot.get("state") or ""),
                    items=(),
                )
            bindings: list[DeliveryBinding] = []
            already_settled: set[str] = set()
            current_versions: dict[str, int] = {}
            for r in rows:
                oid = r["opportunity_id"]
                if r["settlement_status"] != "pending":
                    already_settled.add(oid)
                bindings.append(
                    DeliveryBinding(
                        delivery_id=r["delivery_id"],
                        opportunity_id=oid,
                        source_kind=r["source_kind"],
                        source_ref=r["source_ref"],
                        source_version=int(r["source_version"]),
                        target_object_id=r["target_object_id"],
                        segment_indices=tuple(_loads(r["segment_indices"], [])),
                        required_semantic=r["required_semantic"],
                        requires_confirmation=bool(r["requires_confirmation"]),
                    )
                )
                opp_row = conn.execute(
                    "select source_version, state, delivery_id from sayhello_opportunities where opportunity_id = ?",
                    (oid,),
                ).fetchone()
                if opp_row is None:
                    already_settled.add(oid)
                else:
                    current_versions[oid] = int(opp_row["source_version"])
                    # Restart can release an orphan and rebind the *same* source
                    # version. Only its current pending delivery may settle it.
                    if (current_versions[oid] == r["source_version"]
                            and (opp_row["state"] != OpportunityState.AWAITING_FEEDBACK.value
                                 or opp_row["delivery_id"] != delivery_id)):
                        already_settled.add(oid)

            settlement = settle_delivery_bindings(
                bindings,
                delivery_snapshot,
                current_versions=current_versions,
                already_settled=already_settled,
                actual_target_ids=actual_target_ids,
            )

            for item in settlement.items:
                if item.status == "duplicate_ignored":
                    continue
                conn.execute(
                    """
                    update sayhello_deliveries
                    set settlement_status = ?, played_text = ?, partial_text = ?, reason = ?, updated_at = ?
                    where delivery_id = ? and opportunity_id = ?
                    """,
                    (
                        item.status,
                        item.played_text,
                        item.partial_text,
                        item.reason,
                        ts,
                        delivery_id,
                        item.opportunity_id,
                    ),
                )
                if item.status in (ITEM_CONFIRMED, ITEM_PROMPTED):
                    conn.execute(
                        """
                        update sayhello_opportunities
                        set state = ?, resolution_reason = ?, claimed_by = '', claimed_at = 0,
                            defer_reason = '', resume_condition = '', updated_at = ?
                        where opportunity_id = ? and source_version = ? and state = ? and delivery_id = ?
                        """,
                        (
                            OpportunityState.RESOLVED.value,
                            f"{item.status}:{delivery_id}",
                            ts,
                            item.opportunity_id,
                            int(item.source_version),
                            OpportunityState.AWAITING_FEEDBACK.value, delivery_id,
                        ),
                    )
                elif item.status in (ITEM_UNPLAYED, ITEM_PARTIAL_UNKNOWN):
                    partial = item.status == ITEM_PARTIAL_UNKNOWN
                    conn.execute(
                        """
                        update sayhello_opportunities
                        set state = case
                                when form = 'instant' then 'resolved'
                                when resume_condition = 'new_evidence' then 'waiting_evidence'
                                else ?
                            end,
                            resolution_reason = case
                                when form = 'instant' then 'instant_unplayed_aborted'
                                else resolution_reason
                            end,
                            defer_reason = ?,
                            resume_condition = case when resume_condition = 'new_evidence' then 'new_evidence' else ? end,
                            claimed_by = '', claimed_at = 0, delivery_id = '', updated_at = ?
                        where opportunity_id = ? and source_version = ? and state = ? and delivery_id = ?
                        """,
                        (
                            OpportunityState.DEFERRED.value if partial else OpportunityState.ELIGIBLE.value,
                            "partial_playback_interrupted" if partial else "",
                            "conversation_idle" if partial else "",
                            ts, item.opportunity_id, int(item.source_version),
                            OpportunityState.AWAITING_FEEDBACK.value, delivery_id,
                        ),
                    )
            conn.commit()
            return settlement

    def record_trace(self, trace: DecisionTrace) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                insert or replace into sayhello_traces (
                    trace_id, subject_id, session_id, occurred_at, channel, shadow_mode,
                    route, selected_ids, merged_ids, deferred_reasons, dropped_reasons,
                    audience_summary, delivery_id, outcome, reason
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace.trace_id,
                    trace.subject_id,
                    trace.session_id,
                    float(trace.occurred_at),
                    trace.channel,
                    int(trace.shadow_mode),
                    trace.route,
                    _dumps(list(trace.selected_ids)),
                    _dumps(list(trace.merged_ids)),
                    _dumps(trace.deferred_reasons),
                    _dumps(trace.dropped_reasons),
                    _dumps(trace.audience_summary),
                    trace.delivery_id,
                    trace.outcome,
                    trace.reason,
                ),
            )
            conn.commit()

    def recent_traces(self, subject_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                select * from sayhello_traces
                where subject_id = ?
                order by occurred_at desc
                limit ?
                """,
                (subject_id, max(1, int(limit))),
            ).fetchall()
            return [
                {
                    "trace_id": r["trace_id"],
                    "subject_id": r["subject_id"],
                    "session_id": r["session_id"],
                    "occurred_at": float(r["occurred_at"]),
                    "channel": r["channel"],
                    "shadow_mode": bool(r["shadow_mode"]),
                    "route": r["route"],
                    "selected_ids": _loads(r["selected_ids"], []),
                    "merged_ids": _loads(r["merged_ids"], []),
                    "deferred_reasons": _loads(r["deferred_reasons"], {}),
                    "dropped_reasons": _loads(r["dropped_reasons"], {}),
                    "audience_summary": _loads(r["audience_summary"], {}),
                    "delivery_id": r["delivery_id"],
                    "outcome": r["outcome"],
                    "reason": r["reason"],
                }
                for r in rows
            ]

    def explain_opportunity(self, subject_id: str, opportunity_id: str) -> dict[str, Any]:
        """Explain an opportunity's full lifecycle: current state, deliveries, and decision traces."""
        with self._lock, self._connect() as conn:
            opp_row = conn.execute(
                "select * from sayhello_opportunities where subject_id = ? and opportunity_id = ?",
                (subject_id, opportunity_id),
            ).fetchone()
            deliveries = conn.execute(
                "select * from sayhello_deliveries where opportunity_id = ? order by updated_at asc",
                (opportunity_id,),
            ).fetchall() if opp_row is not None else []
            traces = conn.execute(
                """
                select * from sayhello_traces
                where subject_id = ?
                  and (selected_ids like ? or merged_ids like ? or deferred_reasons like ? or dropped_reasons like ?)
                order by occurred_at desc
                limit 20
                """,
                (subject_id, f'%"{opportunity_id}"%', f'%"{opportunity_id}"%', f'%"{opportunity_id}"%', f'%"{opportunity_id}"%'),
            ).fetchall()
        from dataclasses import asdict
        return {
            "opportunity": asdict(self._row_to_opp(opp_row)) if opp_row is not None else None,
            "deliveries": [
                {
                    "delivery_id": d["delivery_id"],
                    "source_version": int(d["source_version"]),
                    "status": d["settlement_status"],
                    "played_text": d["played_text"],
                    "partial_text": d["partial_text"],
                    "reason": d["reason"],
                    "updated_at": float(d["updated_at"]),
                }
                for d in deliveries
            ],
            "traces": [
                {
                    "trace_id": t["trace_id"],
                    "occurred_at": float(t["occurred_at"]),
                    "route": t["route"],
                    "shadow_mode": bool(t["shadow_mode"]),
                    "selected_ids": _loads(t["selected_ids"], []),
                    "deferred_reasons": _loads(t["deferred_reasons"], {}),
                    "dropped_reasons": _loads(t["dropped_reasons"], {}),
                    "outcome": t["outcome"],
                }
                for t in traces
            ],
        }
