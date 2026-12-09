"""In-flight writers are operational state. Only a frozen store view proves field coverage."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock


class FieldWriters:
    def __init__(self):
        self._lock = Lock()
        self._running = {}
        self._matter = ContextVar('field_writer_matter', default=None)

    @contextmanager
    def for_matter(self, session, ref, version):
        token = self._matter.set((session, ref, version))
        try:
            yield
        finally:
            self._matter.reset(token)

    @contextmanager
    def writing(self, subject, lane, ids, summary='', *, base=None):
        token = object()
        with self._lock:
            self._running[token] = (subject, lane, frozenset(ids), summary[:80], base, self._matter.get())
        try:
            yield
        finally:
            with self._lock:
                del self._running[token]

    def material(self, subject, session, reading=None, inputs=()):
        refs = {name: {ref.material_id, *ref.related} for name, ref in getattr(reading, 'refs', {}).items()}
        for i, item in enumerate(inputs, 1):
            if getattr(item, 'input_id', None):
                refs.setdefault(f'I{i}', {item.input_id})
        with self._lock:
            active = list(self._running.values())
        writers = []
        for owner, lane, ids, summary, base, matter in active:
            if owner != subject:
                continue
            writers.append({'任务': lane, '状态': '处理中', '材料摘要': summary,
                            **({'事项': matter[1], '事项版本': matter[2]} if matter and matter[0] == session else {}),
                            '本轮重合材料': [ref for ref, sources in refs.items() if sources.intersection(ids)],
                            **({'所读环境场版': base} if base is not None else {})})
        material = {'writers': writers} if writers else {}
        if reading is None:
            return material
        snap = reading.snap
        if state:=snap.get('field_state'):
            material['current_version']=state['version']
            material['本轮材料在当前栏目中的写入依据']={ref:list(dict.fromkeys(
                status for origin in origins for status in state.get('coverage',{}).get(origin,()))) or '未见对应依据'
                for ref,origins in refs.items()}
            return material
        material['current_version'] = snap['revision']
        covered = {}
        recent = []
        for name, row in sorted(snap['fields'].items(), key=lambda p: -p[1]['revision']):
            sources = set(row.get('evidence', ())) | {row.get('source_id')}
            for ref, origins in refs.items():
                if origins.intersection(sources):
                    covered.setdefault(ref, []).append(name)
            if row.get('session_id') == session and len(recent) < 3:
                recent.append({'已在环境场': name, '写入版': row['revision']})
        if recent:
            material['recent'] = recent
        if refs:
            material['本轮材料在当前栏目中的写入依据'] = {
                ref: covered.get(ref) or '未见对应依据' for ref in refs}
        return material
