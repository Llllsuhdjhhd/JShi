"""Entry judgment for the voice session and its typed input."""
from __future__ import annotations


class VoiceJudgmentMixin:
    async def _settle_judgment(self, current, decision, record, items, *, origin, explicit_stop=False):
        """Apply semantic control before the caller handles playback and queue ownership."""
        control = record.get('control')
        if origin == 'typed' and not control and decision.action == 'stop':
            control = 'stop'
        stopped = control in {'stop', 'redirect'} and not record.get('control_applied')
        if stopped:
            await self.stop('semantic_' + control)
        if origin == 'speech':
            self._capture_jev_inputs(current, items, entry_status='rule' if explicit_stop else None,
                                     interaction=record.get('interaction'))
        else:
            self._capture_jev_inputs(current, items)
        if origin == 'typed':
            await self._publish_attribution(current, items, record)
        if record:
            self._update_jev_continuation(current, record)
        if control == 'redirect' and record.get('route') == 'wait':
            return False, stopped
        if control == 'stop' and not record.get('silent_operation'):
            if origin == 'speech':
                self.jev_pending_inputs.clear()
            return False, stopped
        if control == 'keep' and record.get('route') not in {'main', 'self_reply'}:
            if origin != 'typed':
                self._preserve_background(current)
            return False, stopped
        if origin == 'typed' and not record.get('judged') and not record.get('fallback_to_main'):
            self._preserve_background(current)
            return False, stopped
        return True, stopped
