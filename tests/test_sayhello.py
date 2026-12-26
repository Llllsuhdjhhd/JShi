"""Comprehensive regression & acceptance tests for the SayHello coordinator."""
from __future__ import annotations

import py_compile
import tempfile
import threading
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from jshi.models.base import ResponseItem
from jshi.sayhello import (
    AudienceContext,
    ConditionVerdict,
    DurationRule,
    MatterForm,
    ObservationRequest,
    ObservationSample,
    ObservationTier,
    Opportunity,
    OpportunityState,
    PrivacyLevel,
    RouteKind,
    SayHelloCoordinator,
    ScopeKind,
    SourceKind,
)
from jshi.sayhello.delivery import (
    ITEM_CONFIRMED,
    ITEM_DUPLICATE_IGNORED,
    ITEM_PARTIAL_UNKNOWN,
    ITEM_UNPLAYED,
    ITEM_VERSION_MISMATCH,
)
from jshi.voice.delivery import DeliveryTracker


class SayHelloAcceptanceTest(unittest.TestCase):
    def test_homecoming_multi_matter_arbitration_and_no_waiting_ack(self):
        """Section 1 & 6: wave + keys reminder merge on FAST; complex hotel & interview defer."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3")
            now = 1000.0

            wave = Opportunity(
                opportunity_id="perc:s1:wave-1",
                subject_id="s1",
                source_kind=SourceKind.PERCEPTION,
                source_ref="wave-1",
                form=MatterForm.INSTANT,
                scope=ScopeKind.MOMENT,
                target_object_id="wang",
                privacy=PrivacyLevel.PUBLIC,
                goal="回应小王挥手",
                summary="小王进门挥手",
                priority=90,
                urgency=2,
                needs_main_cognition=False,
                requires_confirmation=False,
                created_at=now,
                captured_at=now,
                expires_at=now + 12.0,
            )
            keys = coord.register_watch_opportunity(
                "s1",
                watch_id=1,
                goal="提醒小王带钥匙",
                target_object_id="wang",
                privacy=PrivacyLevel.NORMAL,
                scope=ScopeKind.CROSS_SESSION,
                expires_at=now + 3600.0,
                needs_main_cognition=False,
                urgency=1,
                priority=80,
                now=now,
            )
            hotel = coord.register_tool_opportunity(
                "s1",
                task_id="hotel-1",
                goal="告知酒店查询结果",
                target_object_id="wang",
                privacy=PrivacyLevel.NORMAL,
                expires_at=now + 3600.0,
                needs_main_cognition=True,
                priority=75,
                now=now,
            )
            interview = coord.register_reflection_interest(
                "s1",
                interest_id="interview-1",
                goal="关心小王面试近况",
                target_object_id="wang",
                privacy=PrivacyLevel.NORMAL,
                needs_main_cognition=True,
                priority=40,
                now=now,
            )

            scene = AudienceContext(
                channel="voice",
                visible_person_count=1,
                identified_object_ids=("wang",),
                identity_confirmed=True,
                session_id="sess-1",
            )
            res = coord.arbitrate(
                "s1", scene, extra_opportunities=(wave,), claim_token="turn-1", now=now + 1.0
            )

            self.assertEqual(res.route, RouteKind.FAST)
            self.assertFalse(res.allow_waiting_ack)
            self.assertEqual(res.primary.opportunity_id, wave.opportunity_id)
            self.assertEqual([m.opportunity_id for m in res.merged], [keys.opportunity_id])
            deferred_map = {oid: reason for oid, reason, _ in res.deferred}
            self.assertIn(hotel.opportunity_id, deferred_map)
            self.assertIn(interview.opportunity_id, deferred_map)

            # Audit trail recorded.
            audit = coord.explain("s1")
            self.assertEqual(len(audit["recent_traces"]), 1)
            self.assertEqual(audit["recent_traces"][0]["route"], "fast")

    def test_conservative_privacy_gate_and_audience_isolation(self):
        """Section 6 & 7: single camera != alone; bystanders never receive targeted matters."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3")
            now = 2000.0
            sensitive = coord.register_reflection_interest(
                "s1",
                interest_id="hospital-1",
                goal="关心医院检查结果",
                target_object_id="wang",
                privacy=PrivacyLevel.SENSITIVE,
                now=now,
            )
            hotel = coord.register_tool_opportunity(
                "s1",
                task_id="hotel-2",
                goal="告知酒店结果",
                target_object_id="wang",
                privacy=PrivacyLevel.NORMAL,
                now=now,
            )

            # 1. Bystander 'li' present, not 'wang': neither can fire.
            bystander_scene = AudienceContext(
                visible_person_count=1,
                identified_object_ids=("li",),
                identity_confirmed=True,
            )
            r1 = coord.arbitrate("s1", bystander_scene, now=now + 1.0)
            self.assertIsNone(r1.primary)
            self.assertEqual(r1.route, RouteKind.DEFER)

            # 2. 'wang' visible on single camera without confirmed privacy: sensitive blocked, normal hotel allowed.
            single_cam_scene = AudienceContext(
                visible_person_count=1,
                identified_object_ids=("wang",),
                identity_confirmed=True,
                single_camera_only=True,
                private_channel_confirmed=False,
            )
            r2 = coord.arbitrate("s1", single_cam_scene, now=now + 2.0)
            self.assertEqual(r2.primary.opportunity_id, hotel.opportunity_id)
            deferred_map = {oid: reason for oid, reason, _ in r2.deferred}
            self.assertIn("single_camera_cannot_prove_alone", deferred_map[sensitive.opportunity_id])

            # 3. Recent other voice within 60s still blocks sensitive even if private_channel_confirmed.
            other_voice_scene = AudienceContext(
                visible_person_count=1,
                identified_object_ids=("wang",),
                identity_confirmed=True,
                single_camera_only=False,
                recent_other_voice_seconds=20.0,
            )
            r3 = coord.arbitrate("s1", other_voice_scene, now=now + 3.0)
            deferred_map3 = {oid: reason for oid, reason, _ in r3.deferred}
            self.assertIn("recent_other_voice", deferred_map3[sensitive.opportunity_id])

            # 4. Confirmed private environment allows sensitive item (after hotel is withdrawn).
            coord.registry.withdraw("s1", SourceKind.TOOL, "hotel-2")
            private_scene = AudienceContext(
                visible_person_count=1,
                identified_object_ids=("wang",),
                identity_confirmed=True,
                single_camera_only=True,
                private_channel_confirmed=True,
            )
            r4 = coord.arbitrate("s1", private_scene, now=now + 4.0)
            self.assertEqual(r4.primary.opportunity_id, sensitive.opportunity_id)

    def test_interruption_yields_and_drops_missed_instant(self):
        """Section 6: user speaking/in-call drops instant cues and defers commitments."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3")
            now = 3000.0
            wave = Opportunity(
                opportunity_id="perc:s1:wave-busy",
                subject_id="s1",
                source_kind=SourceKind.PERCEPTION,
                source_ref="wave-busy",
                form=MatterForm.INSTANT,
                scope=ScopeKind.MOMENT,
                priority=90,
                created_at=now,
                captured_at=now,
                expires_at=now + 12.0,
            )
            keys = coord.register_watch_opportunity(
                "s1", watch_id=2, goal="提醒带钥匙", target_object_id="wang", now=now
            )
            busy_scene = AudienceContext(
                visible_person_count=1,
                identified_object_ids=("wang",),
                identity_confirmed=True,
                in_call_or_side_talk=True,
            )
            res = coord.arbitrate("s1", busy_scene, extra_opportunities=(wave,), now=now + 1.0)
            self.assertIsNone(res.primary)
            self.assertEqual(dict(res.dropped)[wave.opportunity_id], "missed_window:in_call_or_side_talk")
            self.assertEqual(res.deferred[0][0], keys.opportunity_id)
            self.assertEqual(res.deferred[0][2], "conversation_idle")

    def test_per_item_segment_delivery_interruption_idempotency_and_version_guard(self):
        """Section 7: segment-level confirmation, partial recovery, duplicate & stale-version guards."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3", allow_multi_confirmable=True)
            now = 4000.0
            keys = coord.register_watch_opportunity(
                "s1", watch_id=10, revision=1, goal="提醒带钥匙", target_object_id="wang", now=now
            )
            hotel = coord.register_tool_opportunity(
                "s1", task_id="hotel-10", version=1, goal="告知酒店房态", target_object_id="wang", now=now
            )
            extra = coord.register_watch_opportunity(
                "s1", watch_id=11, revision=1, goal="顺带提醒关窗", target_object_id="wang", now=now
            )

            tracker = DeliveryTracker()
            items = (
                ResponseItem("verbal", "回来啦，别忘了带钥匙。", ("wang",), (keys.opportunity_id,)),
                ResponseItem("verbal", "你让我查的酒店有结果了。周五还有房。", ("wang",), (hotel.opportunity_id,)),
                ResponseItem("verbal", "出门记得关窗。", ("wang",), (extra.opportunity_id,)),
            )
            d = tracker.begin("".join(i.text for i in items), "wang", items=items)
            coord.bind_delivery(d.reply_id, (keys, hotel, extra), now=now)

            # Segment 0 (keys) completes; Segment 1 (hotel part 1) starts then phone call interrupts!
            tracker.acknowledge(d.reply_id, 0, "started")
            tracker.acknowledge(d.reply_id, 0, "completed")
            tracker.acknowledge(d.reply_id, 1, "started")
            tracker.stop("user_call")

            settlement = coord.settle_delivery(d.reply_id, d.snapshot(), now=now + 3.0)
            by_id = {item.opportunity_id: item for item in settlement.items}
            self.assertEqual(by_id[keys.opportunity_id].status, ITEM_CONFIRMED)
            self.assertEqual(by_id[hotel.opportunity_id].status, ITEM_PARTIAL_UNKNOWN)
            self.assertEqual(by_id[extra.opportunity_id].status, ITEM_UNPLAYED)

            # Verify persisted states: keys RESOLVED, hotel DEFERRED (not lost, not marked done), extra ELIGIBLE.
            self.assertEqual(coord.registry.get(keys.opportunity_id).state, OpportunityState.RESOLVED)
            self.assertEqual(coord.registry.get(hotel.opportunity_id).state, OpportunityState.DEFERRED)
            self.assertEqual(coord.registry.get(extra.opportunity_id).state, OpportunityState.ELIGIBLE)

            # Duplicate receipt must be ignored idempotently.
            dup = coord.settle_delivery(d.reply_id, d.snapshot(), now=now + 4.0)
            self.assertTrue(all(item.status == ITEM_DUPLICATE_IGNORED for item in dup.items))

            # Stale version guard: user edits 'extra' to revision=2 while an old reply receipt arrives.
            d2 = tracker.begin("出门记得关窗。", "wang", items=(items[2],))
            coord.bind_delivery(d2.reply_id, (extra,), now=now + 5.0)
            coord.register_watch_opportunity(
                "s1", watch_id=11, revision=2, goal="明早再提醒关窗", target_object_id="wang", now=now + 6.0
            )
            tracker.acknowledge(d2.reply_id, 0, "completed")
            tracker.generated(d2.reply_id)
            stale = coord.settle_delivery(d2.reply_id, d2.snapshot(), now=now + 7.0)
            self.assertEqual(stale.items[0].status, ITEM_VERSION_MISMATCH)
            self.assertEqual(coord.registry.get(extra.opportunity_id).state, OpportunityState.ELIGIBLE)

    def test_continuous_vs_cumulative_observation_and_vision_throttle_hook(self):
        """Section 5: capture-time duration rules, occlusion, reset, and VisionService hook."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3")
            opp = coord.register_watch_opportunity(
                "s1", watch_id=20, goal="连续玩手机10分钟提醒", target_object_id="kid", ready=False, now=100.0
            )
            req = ObservationRequest(
                request_id="obs:phone:W20",
                subject_id="s1",
                opportunity_id=opp.opportunity_id,
                source_ref="W20",
                source_version=1,
                tier=ObservationTier.LOCAL,
                target_object_id="kid",
                focus_description="是否持续使用手机",
                interval_seconds=10.0,
                expires_at=2000.0,
                duration_rule=DurationRule(
                    mode="continuous",
                    target_seconds=60.0,
                    max_gap_seconds=25.0,
                    require_target_object_id="kid",
                ),
            )
            coord.register_observation(req)
            self.assertTrue(coord.has_due_observation("s1", now=105.0))

            # Sample 1 at t=110 (start)
            v, st = coord.record_observation_sample(
                req.request_id, ObservationSample(110.0, "f1", "kid", True, True)
            )
            self.assertEqual(v, ConditionVerdict.UNSATISFIED)
            # Duplicate frame ignored
            v_dup, _ = coord.record_observation_sample(
                req.request_id, ObservationSample(120.0, "f1", "kid", True, True)
            )
            self.assertEqual(st.accumulated_seconds, 0.0)
            # Sample 2 at t=130 (+20s)
            coord.record_observation_sample(
                req.request_id, ObservationSample(130.0, "f2", "kid", True, True)
            )
            self.assertAlmostEqual(st.accumulated_seconds, 20.0)
            # Occlusion at t=140 -> INSUFFICIENT_EVIDENCE (gap not counted, within 25s max_gap)
            v_occ, _ = coord.record_observation_sample(
                req.request_id, ObservationSample(140.0, "f3", "kid", True, None, "hand_occluded")
            )
            self.assertEqual(v_occ, ConditionVerdict.INSUFFICIENT_EVIDENCE)
            # Explicit stop at t=145 -> resets continuous interval to 0
            coord.record_observation_sample(
                req.request_id, ObservationSample(145.0, "f4", "kid", True, False)
            )
            self.assertAlmostEqual(st.accumulated_seconds, 0.0)

            # Fresh continuous 60s run: 200 -> 220 -> 240 -> 260
            for idx, ts in enumerate((200.0, 220.0, 240.0, 260.0), start=10):
                v, st = coord.record_observation_sample(
                    req.request_id, ObservationSample(ts, f"f{idx}", "kid", True, True)
                )
            self.assertEqual(v, ConditionVerdict.SATISFIED)
            self.assertEqual(coord.registry.get(opp.opportunity_id).state, OpportunityState.ELIGIBLE)

            # Verify VisionService._local_reason respects due SayHello observation demands.
            from jshi.vision.config import VisionConfig
            from jshi.vision.service import VisionService

            svc = VisionService.__new__(VisionService)
            svc.lock = threading.Lock()
            svc.config = VisionConfig(local_refresh_seconds=2.0, static_person_refresh_seconds=15.0)
            svc.local_timing = {("s1", "visual"): (monotonic() - 5.0, 1.0)}
            svc.online_pending = {}
            svc.online_active = None
            svc.online_future = None
            svc._yolo_state = {}
            svc.sayhello = coord
            # Register a fresh due request for VisionService check.
            coord.register_observation(
                ObservationRequest(
                    request_id="obs:live",
                    subject_id="s1",
                    opportunity_id=opp.opportunity_id,
                    source_ref="W20",
                    source_version=1,
                    tier=ObservationTier.LOCAL,
                    interval_seconds=2.0,
                )
            )
            self.assertEqual(svc._local_reason(("s1", "visual"), False, "cap1", has_person=True), "observation_demand")
            coord.observations.remove("obs:live")
            coord.observations.remove(req.request_id)
            self.assertIsNone(svc._local_reason(("s1", "visual"), False, "cap1", has_person=True))

    def test_reflection_pruning_and_hard_commitment_protection(self):
        """Section 3 & 4: reflection prunes open interests & respects do_not_mention, never deletes commitments."""
        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "sayhello.sqlite3")
            now = 5000.0
            commit = coord.register_watch_opportunity(
                "s1", watch_id=30, goal="明天提醒开会", target_object_id="wang", now=now
            )
            interest = coord.register_reflection_interest(
                "s1", interest_id="hobby-1", goal="聊聊最近的旅行", target_object_id="wang", now=now
            )

            # Reflection MUST NOT resolve or suppress an explicit commitment.
            self.assertFalse(
                coord.apply_reflection_review("s1", interest_id="W30", action="resolve", now=now + 10.0)
            )
            self.assertEqual(coord.registry.get(commit.opportunity_id).state, OpportunityState.ELIGIBLE)

            # Reflection CAN decay and suppress an open interest.
            self.assertTrue(
                coord.apply_reflection_review(
                    "s1", interest_id="hobby-1", action="decay", new_activity_score=0.3, now=now + 10.0
                )
            )
            self.assertAlmostEqual(coord.registry.get(interest.opportunity_id).activity_score, 0.3)

            self.assertTrue(
                coord.apply_reflection_review(
                    "s1", interest_id="hobby-1", action="suppress", reason="user_declined", now=now + 20.0
                )
            )
            suppressed = coord.registry.get(interest.opportunity_id)
            self.assertTrue(suppressed.do_not_mention)
            self.assertEqual(suppressed.state, OpportunityState.RESOLVED)

    def test_restart_reconciliation_and_cross_channel_single_owner_claim(self):
        """Section 8: restart expires transient scopes, keeps valid cross-session, enforces single claim."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sayhello.sqlite3"
            coord = SayHelloCoordinator(db)
            now = 6000.0
            moment = coord.register_opportunity(
                Opportunity(
                    opportunity_id="perc:s1:m1",
                    subject_id="s1",
                    source_kind=SourceKind.PERCEPTION,
                    source_ref="m1",
                    form=MatterForm.INSTANT,
                    scope=ScopeKind.MOMENT,
                    created_at=now,
                    captured_at=now,
                ),
                now=now,
            )
            cross = coord.register_watch_opportunity(
                "s1",
                watch_id=40,
                goal="明天开会提醒",
                scope=ScopeKind.CROSS_SESSION,
                expires_at=now + 86400.0,
                now=now,
            )
            # Simulate crash while cross-session commitment was claimed.
            claimed = coord.registry.claim_opportunities("s1", [cross.opportunity_id], claim_token="old-proc", now=now)
            self.assertEqual(claimed, [cross.opportunity_id])

            # Restart with a new session: moment expires, orphaned cross-session claim releases cleanly.
            coord2 = SayHelloCoordinator(db)
            summary = coord2.reconcile_on_restart("s1", active_session_id="sess-new", now=now + 100.0)
            self.assertEqual(summary["expired"], 1)
            self.assertEqual(summary["released"], 1)
            self.assertEqual(coord2.registry.get(moment.opportunity_id).state, OpportunityState.RESOLVED)
            self.assertEqual(coord2.registry.get(cross.opportunity_id).state, OpportunityState.ELIGIBLE)

            # Single-owner claim across voice and web channels.
            voice_claim = coord2.registry.claim_opportunities("s1", [cross.opportunity_id], claim_token="voice-1", now=now + 101)
            web_claim = coord2.registry.claim_opportunities("s1", [cross.opportunity_id], claim_token="web-1", now=now + 101)
            self.assertEqual(voice_claim, [cross.opportunity_id])
            self.assertEqual(web_claim, [])

    def test_shadow_mode_visual_bridge_and_proactive_waiting_ack_guard(self):
        """Section 10: shadow mode logs without claiming, VisualArrival bridge works, initiative disables waiting_ack."""
        with tempfile.TemporaryDirectory() as tmp:
            shadow = SayHelloCoordinator(Path(tmp) / "shadow.sqlite3", shadow_mode=True)
            now = 7000.0
            opp = shadow.register_watch_opportunity("s1", watch_id=50, goal="提醒喝水", now=now)
            scene = AudienceContext(visible_person_count=1, identity_confirmed=True)
            res = shadow.arbitrate("s1", scene, claim_token="shadow-run", now=now + 1.0)
            self.assertEqual(res.primary.opportunity_id, opp.opportunity_id)
            # In shadow mode, opportunity must NOT be claimed/mutated.
            self.assertEqual(shadow.registry.get(opp.opportunity_id).state, OpportunityState.ELIGIBLE)
            self.assertTrue(shadow.explain("s1")["recent_traces"][0]["shadow_mode"])

            # VisualArrival FocusItem bridge.
            from jshi.app.visual_arrival import FocusItem

            f1 = FocusItem(kind="instant", priority=100, text="有人回来啦", fingerprint="ret-1")
            f2 = FocusItem(kind="watch", priority=80, text="带钥匙", fingerprint="w-1", summary="提醒带钥匙")
            primary, context, merged = shadow.arbitrate_visual_focus("s1", [f1, f2], allow_merge=True)
            self.assertEqual(primary, f1)
            self.assertEqual(merged, (f2,))
            self.assertIn("提醒带钥匙", context)

            # VoiceTurnMixin._schedule_waiting_ack must no-op on initiative turns.
            from jshi.app.voice_turn import VoiceTurnMixin

            dummy = object.__new__(VoiceTurnMixin)
            turn = SimpleNamespace(envelope=SimpleNamespace(source="initiative", jev_calls=()))
            self.assertIsNone(dummy._schedule_waiting_ack(turn, "normal"))

    def test_live_runtime_bridges_watch_tool_vision_delivery_and_web_display(self):
        import json
        from dataclasses import asdict
        from weakref import WeakMethod
        from jshi.app.visual_arrival import FocusItem
        from jshi.models.base import ResponseItem
        from jshi.sayhello import AudienceContext, DurationRule, ObservationRequest, OpportunityState, SayHelloCoordinator
        from jshi.voice.delivery import DeliveryTracker

        with tempfile.TemporaryDirectory() as tmp:
            coord = SayHelloCoordinator(Path(tmp) / "subject.sqlite3")

            # P0-1: Tool listener must be a bound method accepted by WeakMethod (hang_store.add_result_listener).
            wm = WeakMethod(coord.note_tool_result)
            self.assertIsNotNone(wm())

            # Issue 1: Real field_watches statuses ('待兑现' -> ELIGIBLE, '已取消' -> RESOLVED without error).
            w_open = coord.sync_watch_row(
                "s1",
                "sess-1",
                {"id": 42, "status": "留心中", "owner": "xiaoming", "goal": "提醒带伞", "revision": 1},
                now=1000.0,
            )
            self.assertIsNotNone(w_open)
            self.assertEqual(w_open.state, OpportunityState.WAITING_EVIDENCE)
            w_ready = coord.sync_watch_row(
                "s1",
                "sess-1",
                {"id": 42, "status": "待兑现", "owner": "xiaoming", "goal": "提醒带伞", "revision": 2},
                now=1010.0,
            )
            self.assertEqual(w_ready.state, OpportunityState.ELIGIBLE)

            # Issue 4a: Stale version (v1) arriving after v2 must NOT overwrite v2.
            stale_w = coord.sync_watch_row(
                "s1",
                "sess-1",
                {"id": 42, "status": "留心中", "owner": "xiaoming", "goal": "旧版本", "revision": 1},
                now=1011.0,
            )
            self.assertEqual(stale_w.source_version, 2)
            self.assertEqual(stale_w.goal, "提醒带伞")

            # Issue 1b + 4b: '已取消' withdraws cleanly and late unplayed receipt CANNOT resurrect it.
            w_cancel_target = coord.sync_watch_row(
                "s1",
                "sess-1",
                {"id": 43, "status": "待兑现", "owner": "xiaoming", "goal": "买牛奶", "revision": 1},
                now=1012.0,
            )
            coord.bind_delivery("reply-cancel-1", [w_cancel_target], now=1013.0)
            cancelled = coord.sync_watch_row(
                "s1",
                "sess-1",
                {"id": 43, "status": "已取消", "owner": "xiaoming", "goal": "买牛奶", "revision": 1},
                now=1014.0,
            )
            self.assertEqual(cancelled.state, OpportunityState.RESOLVED)
            coord.settle_delivery(
                "reply-cancel-1",
                {"reply_id": "reply-cancel-1", "state": "stopped", "completed": [], "played_text": ""},
                now=1015.0,
            )
            self.assertEqual(coord.registry.get(w_cancel_target.opportunity_id).state, OpportunityState.RESOLVED)

            # Tool listener hook
            tool_rec = SimpleNamespace(
                subject_id="s1",
                hang_id="hang-99",
                object_id="xiaoming",
                summary="周五酒店还有房且可免费取消",
                revision=1,
            )
            t_opp = coord.note_tool_result(tool_rec, ())
            self.assertIsNotNone(t_opp)
            self.assertEqual(t_opp.state, OpportunityState.ELIGIBLE)

            # Issue 3: TTS splits item 0 ("回来啦。别忘了带钥匙。") into 2 segments (0, 1)
            # and item 1 ("酒店有房。") into segment 2. Stopping after segments 0 & 1 must NOT
            # confirm item 1 (unplayed!).
            tracker = DeliveryTracker()
            items = [
                ResponseItem(channel="speech", text="回来啦。别忘了带钥匙。", matter_ids=(w_ready.opportunity_id,)),
                ResponseItem(channel="speech", text="酒店有房。", matter_ids=(t_opp.opportunity_id,)),
            ]
            d = tracker.begin("回来啦。别忘了带钥匙。\n酒店有房。", "xiaoming", items=items)
            self.assertEqual(len(d.texts), 3)
            bound = coord.bind_turn_delivery(
                "s1", d.reply_id, items, segment_matters=d.segment_matters, now=1020.0
            )
            self.assertEqual(bound, 2)
            tracker.acknowledge(d.reply_id, 0, "completed")
            tracker.acknowledge(d.reply_id, 1, "completed")
            tracker.stop("interrupted")
            settlement = coord.settle_delivery(d.reply_id, d.snapshot(), now=1025.0)
            by_id = {it.opportunity_id: it.status for it in settlement.items}
            self.assertEqual(by_id[w_ready.opportunity_id], "confirmed")
            self.assertEqual(by_id[t_opp.opportunity_id], "unplayed")

            # Web display receipt settles remaining tool opportunity using unified delivery table
            coord.bind_delivery("web-act-1", [t_opp], expected_text="酒店有房。", now=1030.0)
            web_settlement = coord.settle_web_display("web-act-1", "酒店有房。", target_object_id="xiaoming", now=1031.0)
            self.assertEqual(web_settlement.items[0].status, "confirmed")
            self.assertEqual(coord.registry.get(t_opp.opportunity_id).state, OpportunityState.RESOLVED)

            # Issue 2: Raw negative description ("屋里没有人，桌上没有手机") must NEVER satisfy phone watch;
            # only explicit structured verdict + confirmed identity satisfies it.
            phone_watch = coord.register_watch_opportunity(
                subject_id="s1",
                watch_id="W77",
                goal="连续看手机满10秒提醒休息",
                target_object_id="xiaoming",
                ready=False,
                now=2000.0,
            )
            coord.register_observation(
                ObservationRequest(
                    request_id="obs-phone-1",
                    subject_id="s1",
                    opportunity_id=phone_watch.opportunity_id,
                    source_ref="W77",
                    source_version=1,
                    tier=ObservationTier.LOCAL,
                    target_object_id="xiaoming",
                    focus_description="手机",
                    interval_seconds=10.0,
                    expires_at=2600.0,
                    duration_rule=DurationRule(
                        mode="continuous",
                        target_seconds=10.0,
                        max_gap_seconds=15.0,
                        require_target_object_id="xiaoming",
                    ),
                )
            )
            self.assertEqual(
                coord.record_vision_observation(
                    "s1", frame_id="f0a", captured_at=2000.0, description="屋里没有人，桌上没有手机。", now=2000.0
                ),
                [],
            )
            self.assertEqual(
                coord.record_vision_observation(
                    "s1", frame_id="f0b", captured_at=2012.0, description="屋里没有人，桌上没有手机。", now=2012.0
                ),
                [],
            )
            # Now supply explicit structured verdicts + confirmed identity -> satisfies after 12s.
            self.assertEqual(
                coord.record_vision_observation(
                    "s1",
                    frame_id="f1",
                    captured_at=2020.0,
                    description="小明在沙发上低头看手机",
                    confirmed_object_ids=("xiaoming",),
                    structured_verdicts={"obs-phone-1": (True, "vlm_confirmed_phone")},
                    now=2020.0,
                ),
                [],
            )
            promoted = coord.record_vision_observation(
                "s1",
                frame_id="f2",
                captured_at=2032.0,
                description="小明还在低头看手机",
                confirmed_object_ids=("xiaoming",),
                structured_verdicts={"obs-phone-1": (True, "vlm_confirmed_phone")},
                now=2032.0,
            )
            self.assertEqual(len(promoted), 1)
            self.assertEqual(promoted[0].opportunity_id, phone_watch.opportunity_id)
            self.assertEqual(promoted[0].state, OpportunityState.ELIGIBLE)

            # P0-2: arbitrate_visual_focus routes through unified arbitrate() (yields when user is speaking).
            f_wave = FocusItem(kind="instant", priority=100, text="有人挥手", fingerprint="wave-1")
            p_silent, ctx_silent, merged_silent = coord.arbitrate_visual_focus(
                "s1",
                [f_wave],
                audience=AudienceContext(channel="voice", user_speaking=True),
                now=2100.0,
            )
            self.assertIsNone(p_silent)
            self.assertEqual(ctx_silent, "")
            self.assertEqual(merged_silent, ())

            # Debug API serialization check (list_opportunities + explain)
            listed = coord.registry.list_opportunities("s1", limit=10)
            encoded = json.dumps([asdict(o) for o in listed], ensure_ascii=False)
            self.assertIn("提醒带伞", encoded)
            explained = coord.explain("s1", t_opp.opportunity_id)
            self.assertTrue(json.dumps(explained, ensure_ascii=False))

    def test_all_sayhello_and_integrated_files_compile_cleanly(self):
        root = Path(__file__).resolve().parents[1]
        for rel in (
            "src/jshi/sayhello/__init__.py",
            "src/jshi/sayhello/models.py",
            "src/jshi/sayhello/policy.py",
            "src/jshi/sayhello/observation.py",
            "src/jshi/sayhello/delivery.py",
            "src/jshi/sayhello/registry.py",
            "src/jshi/sayhello/coordinator.py",
            "src/jshi/models/base.py",
            "src/jshi/voice/delivery.py",
            "src/jshi/app/visual_arrival.py",
            "src/jshi/app/voice_turn.py",
            "src/jshi/app/voice.py",
            "src/jshi/app/cli.py",
            "src/jshi/subject/process.py",
            "src/jshi/situation/environment.py",
            "src/jshi/vision/service.py",
        ):
            py_compile.compile(str(root / rel), doraise=True)


if __name__ == "__main__":
    unittest.main()
