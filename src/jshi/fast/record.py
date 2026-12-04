"""Project a gate decision into the common part of its host record."""
from dataclasses import asdict


def judgment_record(result, *, input_ids, mode, ms, input_prepare_ms, prompt_activity_id, timed_out=False):
    failed = next((stage for stage in reversed(result.stage_records) if stage.get('status') == 'failed'), {})
    return {
        'items': [asdict(item) for item in result.items], 'input_ids': list(input_ids),
        'judged': result.judged, 'model_error': result.model_error,
        'main_prompt_hint': result.main_prompt_hint, 'entry_support': list(result.entry_support),
        'decision_reason': result.decision_reason, 'decision_refs': list(result.decision_refs),
        'control': result.control, 'utterance_complete': result.utterance_complete,
        'work_updates': dict(result.work_updates), 'work_target': result.work_target,
        'work_playback': result.work_playback,
        'entry_route': result.entry_route, 'process_refs': list(result.process_refs),
        'pending_refs': list(result.pending_refs), 'interaction': result.interaction,
        'stages': list(result.stage_records), 'silent_operation': result.silent_operation,
        'mode': mode, 'ms': ms, 'input_prepare_ms': input_prepare_ms, 'prompt_activity_id': prompt_activity_id,
        'failure_kind': 'timeout' if timed_out else failed.get('error_kind', 'unclassified' if result.model_error else ''),
        'failure_stage': failed.get('stage', ''),
    }
