"""Versioned situation history alongside subject.sqlite3. Times are Unix seconds."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
from time import time
from typing import Mapping
from uuid import uuid4
from jshi.core.media import VISUAL_CONTACT_SECONDS

from . import budget, review, spatial as space


SPATIAL_SCOPE = '所处空间'
VISUAL_INTERACTION = '最近看见的交往'
SUMMARY_SCOPE = '现场综述'


@dataclass(frozen=True)
class SituationProposal:
    subject_id: str
    process_id: str
    base_revision: int
    session_id: str
    source: str
    source_id: str
    occurred_at: float
    changes: tuple
    live_fields: frozenset
    evidence: tuple
    person_ids: tuple
    place_id: str
    start_new: bool
    end: bool
    field_sources: str
    event_refs: tuple
    ensure_only: bool = False


def _ids(values):
    if isinstance(values, str):
        values = (values,)
    return tuple(dict.fromkeys(v.strip() for v in values or () if isinstance(v, str) and v.strip()))


def _timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("expected a positive Unix timestamp in seconds")
    return float(value)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _group(field, session_id):
    current = bool(session_id and field['session_id'] == session_id)
    if field['live']:
        return '本次现场线索' if current else '此前会话的现场线索（当前待核）'
    return '过程认识' if current else '此前留下的认识'


def _compact(fields, session_id, now, people, places, field_chars, interaction_frame=None):
    """Rank actual field assertions, then fit whole claims with their scope labels."""
    candidates = []
    summary = fields.get(SUMMARY_SCOPE)
    for name, field in fields.items():
        support = field['support']
        state = support.get('space') if name == SPATIAL_SCOPE else None
        same_session = bool(session_id and field['session_id'] == session_id)
        if name == VISUAL_INTERACTION and (not same_session or not 0 <= now-field['occurred_at'] < VISUAL_CONTACT_SECONDS
                or interaction_frame is not None and interaction_frame not in field['evidence']):
            continue  # Historical actions stay in storage, not in the current visual decision.
        if (summary and same_session and summary['session_id'] == session_id and field['live']
                and name.startswith(('现场理解-本句','现场理解-本批')) and field['revision'] <= summary['revision']
                and budget.recency(now, summary['occurred_at'], 600) >= 0.25):
            continue  # Legacy turn-attribution notes covered by this session's newer overview.
        anchored = bool(people.intersection(support.get('person_ids', ())) or
                        support.get('place_id') in places)
        durable = not field['live'] or bool(state and (state.get('label') or state.get('comparison_refs') or (same_session and state.get('place_id'))))
        # Elapsed time discounts a transient observation faster than an accumulated
        # understanding. A newly grounded durable relation can matter again on a revisit.
        relevance = budget.recency(now, field['occurred_at'], 3600 if durable else 600)
        strength = 1 + 0.5 * same_session + 0.5 * durable + min(len(field['evidence']), 3) / 6
        score = relevance * strength + anchored * (2 if durable else relevance)
        if same_session and support.get('kind') == '约定' and not field['live']:
            score += 2 * budget.recency(now, field['occurred_at'], 3600)
        if score < 0.25:
            continue
        value = space.material(state, now, compact=True) if state else review.excerpt(field['value'])
        if name == VISUAL_INTERACTION:
            value = f"约{round(now-field['occurred_at'])}秒前的采样：{value}"
        if support.get('kind'):
            moment = datetime.fromtimestamp(field['occurred_at']).strftime('%m-%d %H:%M')
            value = f"〔{support['kind']}〕{value}（依据时间 {moment}）"
        group = _group(field, session_id)
        if field['live'] and same_session and relevance < 0.5:
            group = '本次会话较早所见（当前待核）'
        if state and same_session and places and state.get('label') and state.get('place_id') not in places:
            group = '此前确认的地点（与本次取景的关系待核）'
        candidates.append((name, value, group, score, field['revision']))

    # Give orientation the first slot when it is still relevant. The other
    # candidates compete for the same remaining budget across groups.
    priority = {SPATIAL_SCOPE:2, SUMMARY_SCOPE:1}
    candidates.sort(key=lambda v: (priority.get(v[0], 0), v[3], v[4]), reverse=True)
    core_count = sum(row[0] in priority for row in candidates)
    core_chars = field_chars // max(core_count, 1) - 24
    context, selected = {}, {}
    # Once the model has formed a current overview, leave space for only a few
    # supporting claims. The full per-field baseline remains available to the UI.
    has_overview = bool(session_id and summary and summary['session_id'] == session_id and
                        any(r[0] == SUMMARY_SCOPE for r in candidates))
    detail_chars = field_chars // 3 if has_overview else field_chars
    shown = set()
    for name, value, group, _, _ in candidates:
        row = fields[name]
        duplicate = (group, value, tuple(sorted(row['evidence'])), tuple(row['support'].get('person_ids', ())),
                     row['support'].get('place_id'))
        if name not in priority and duplicate in shown:
            continue
        if core_chars >= 60 and name in priority:
            value = review.excerpt(value, core_chars)
        chars = budget.cost({name:value}) + (budget.cost(group) + 3 if group not in context else 1)
        if name not in priority and chars > detail_chars:
            continue
        if chars <= field_chars:
            if name not in priority:
                detail_chars -= chars
            context.setdefault(group, {})[name] = value
            selected[name] = group
            shown.add(duplicate)
            field_chars -= chars
    return context, selected


def _project(item, details, shared=()):
    names = [name for name in details if name in item['changes']]
    places = list(_ids(d.get('place_id','') for d in details.values()))
    people = list(_ids(p for d in details.values() for p in d.get('person_ids',())))
    item.update(field_details=details, applied_fields=names, changes={k:item['changes'][k] for k in names},
                previous={k:item['previous'][k] for k in names}, rejected_fields=[],
                evidence=list(_ids((*shared,*(ref for d in details.values() for ref in d['evidence'])))),
                person_ids=people, place_ids=places, place_id=places[0] if len(places)==1 else '',
                occurred_at=max((d['occurred_at'] for d in details.values()),default=item['occurred_at']))
    return item


def _event(row, person_id=None, place_id=None):
    changes = json.loads(row['changes'])
    item = {
        **{key: row[key] for key in ('process_id','session_id','revision','base_revision','source','source_id',
                                     'occurred_at','recorded_at','status','place_id','previous_process_id')},
        **{key: json.loads(row[key]) for key in ('previous','evidence','person_ids','rejected_fields')},
        'changes': changes, 'applied_fields': list(changes),
        'field_details': json.loads(row['field_details']), 'place_ids':[row['place_id']] if row['place_id'] else [],
    }
    if row['granular']:
        details = item['field_details']
        item['place_ids'] = list(_ids(d.get('place_id','') for d in details.values()))
        if person_id is not None or place_id is not None:
            selected = {k:d for k,d in details.items() if (person_id is None or person_id in d.get('person_ids',()))
                        and (place_id is None or d.get('place_id') == place_id)}
            return _project(item,selected)
    return item


_VISIBLE = "e.status in ('applied','partial','started','ended','reviewed')"


class SituationStore:
    def __init__(self, path):
        from .handoff import FieldWriters
        self.writers = FieldWriters()
        self.place_experiences = None
        self.bound_face_owners = None
        self.active_place_sources = None
        self.profiles = None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Add independent tables. Existing subject and memory schemas own their own migrations.
        with closing(self._connect()) as c:
            c.executescript("""
                begin immediate;
                create table if not exists situation_heads (
                    subject_id text primary key, process_id text not null, revision integer not null, last_occurred real not null
                );
                create table if not exists situation_processes (
                    subject_id text not null, process_id text not null, opened_revision integer not null,
                    started_at real not null, implicit integer not null, not_before real not null,
                    closed_revision integer, ended_at real, primary key(subject_id,process_id)
                );
                create table if not exists situation_fields (
                    subject_id text not null, process_id text not null, name text not null, value text,
                    live integer not null, revision integer not null, session_id text not null,
                    source text not null, source_id text not null, occurred_at real not null, evidence text not null,
                    primary key(subject_id,process_id,name)
                );
                create table if not exists situation_events (
                    event_id integer primary key, subject_id text not null, process_id text not null,
                    revision integer not null, base_revision integer not null, session_id text not null,
                    source text not null, source_id text not null, occurred_at real not null, recorded_at real not null,
                    status text not null, changes text not null, previous text not null, rejected_fields text not null,
                    evidence text not null, person_ids text not null, place_id text not null, previous_process_id text not null,
                    unique(subject_id,source,source_id)
                );
                create table if not exists environment_material(
                    subject text not null, process text not null, session text not null, source text not null,
                    event text not null, at real not null, section text not null, text text not null,
                    primary key(subject,source,event,section));
                create index if not exists environment_section_time on environment_material(subject,process,section,at);
                create table if not exists environment_assessments(
                    subject text primary key, process text not null, session text not null,
                    event text not null, at real not null, version integer not null, data text not null);
                create index if not exists situation_revision on situation_events(subject_id,revision);
                create index if not exists situation_process_revision on situation_events(subject_id,process_id,revision);
                create table if not exists situation_visit_names(
                    subject text not null, visit text not null, place text not null,
                    revision integer not null, evidence text not null,
                    primary key(subject,visit,revision));
                create index if not exists situation_named_visit on situation_visit_names(subject,place);
                create table if not exists witnessed_place_experiences(
                    subject text not null, place text not null, event_id integer not null,
                    primary key(subject,place));
                create table if not exists place_person_sightings(
                    subject text not null, place text not null, person text not null, face text not null,
                    stream text not null, visit integer not null, frame text not null, event_id integer not null,
                    primary key(subject,place,person,face,visit));
                create table if not exists situation_place_confirmations(
                    subject text not null, place text not null, revision integer not null,
                    retry_after real not null default 0,
                    retry_count integer not null default 0,
                    primary key(subject,place));
                create index if not exists situation_place_revision on situation_events(subject_id,place_id,revision);
                create index if not exists situation_spoken_place_revision
                    on situation_events(subject_id,place_id,revision) where source='place_statement';
                create table if not exists situation_refs (
                    subject_id text not null, kind text not null, reference text not null, event_id integer not null,
                    primary key(subject_id,kind,reference,event_id)
                );
                commit;
            """)
            cols = {row[1] for row in c.execute('pragma table_info(situation_place_confirmations)')}
            if 'retry_count' not in cols:
                c.execute('alter table situation_place_confirmations add column retry_count integer not null default 0')
            review.initialize(c)
            # Opening a previous native journal may precede camera startup.
            if c.execute("select 1 from sqlite_master where type='table' and name='field_inputs'").fetchone():
                from . import field_places
                field_places.initialize(c)
        try:
            with closing(sqlite3.connect(self.path, timeout=30)) as c:
                c.execute('pragma journal_mode=wal')
                c.execute('pragma synchronous=normal')
        except sqlite3.Error:
            pass

    def _connect(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('pragma busy_timeout=30000')
        return c

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(self._connect()) as c:
            c.execute('begin immediate' if write else 'begin')
            try:
                yield c
                c.commit()
            except BaseException:
                c.rollback()
                raise

    @staticmethod
    def _head(c, subject_id):
        row = c.execute('select * from situation_heads where subject_id=?', (subject_id,)).fetchone()
        return row or {'process_id':'', 'revision':0, 'last_occurred':0.0}

    @staticmethod
    def _fields(c, subject_id, process_id):
        rows = c.execute("""select name,value,live,revision,session_id,source,source_id,occurred_at,evidence,support
            from situation_fields where subject_id=? and process_id=? and value is not null order by name""",
            (subject_id, process_id))
        return {row['name']: {**dict(row), 'live':bool(row['live']), 'evidence':json.loads(row['evidence']),
                              'support':json.loads(row['support'])} for row in rows}

    def _shared_view(self, c, subject, fields, session, now, people, places, chars, interaction_frame=None):
        """Resolve the stored place binding only within the currently grounded session."""
        people, places = set(people), set(places)
        context, visible = _compact(fields, session, now, people, places, chars, interaction_frame)
        row = fields.get(SPATIAL_SCOPE, {})
        state = row.get('support', {}).get('space') or {}
        key = state.get('place_id')
        if (SPATIAL_SCOPE not in visible or not key or not state.get('label')
                or not session or row.get('session_id') != session or state.get('pending')
                or places and key not in places):
            return context, visible, state
        # Only place-wide knowledge is shared with the sidebar and all thinkers.
        # Personal recollections are selected separately for their actual audience.
        items = self.place_experiences.situation_experiences(subject, 'place', key, limit=3,
            people=(), places=(key,), include_current_observation=False) if self.place_experiences else ()
        # Topic-specific entries are selected at assembly, once the actual input is known.
        recall = [item['content'] for item in items if not item.get('cues') and item.get('content')
                  and item['content'] not in row['value']]
        # On a revisit the newest witnessed-place pointer soon points at this visit.
        # Bound the indexed lookup to observations made before this place was established here.
        if since := state.get('visit_revision'):
            previous = c.execute("""select json_extract(e.field_details, '$."所处空间".support.space.views')
                from situation_events e where e.subject_id=? and e.place_id=? and e.revision<?
                and e.source in (?,?) and json_array_length(e.field_details,'$."所处空间".support.space.views')>0
                and not exists(select 1 from situation_invalidations i where i.subject=e.subject_id
                               and i.revision=e.revision and i.field=?)
                order by e.revision desc limit 1""", (subject,key,since,space.VISUAL_SOURCE,space.NAMING_SOURCE,SPATIAL_SCOPE)).fetchone()
            if previous:
                recall.extend(v['text'] for v in json.loads(previous[0]) if v['text'] not in row['value'])
        if recall:
            enriched = dict(state, reflected=recall)
            view = dict(fields)
            view[SPATIAL_SCOPE] = dict(row, support={**row['support'], 'space':enriched})
            updated, chosen = _compact(view, session, now, people, places, chars, interaction_frame)
            if SPATIAL_SCOPE in chosen:
                return updated, chosen, enriched
        return context, visible, state

    def current(self, subject_id, session_id='', *, people=(), places=(), field_chars=budget.FIELD_CHARS,
                review_chars=budget.REVIEW_CHARS, interaction_frame=None, visual_initiative=False,
                evidence_refs=(), room_history=False):
        """Read the full write baseline and its budgeted model view in one transaction."""
        with self._transaction() as c:
            head = self._head(c, subject_id)
            fields = self._fields(c, subject_id, head['process_id'])
            now = time()
            view = fields
            if visual_initiative:
                # Looking at someone again can recover familiarity. It does not
                # establish that a conversation from a different visit has resumed.
                people, places = set(people), set(places)
                view = {}
                for key, field in fields.items():
                    support = field['support']
                    here = support.get('place_id') in places
                    familiar = here or bool(people.intersection(support.get('person_ids', ())))
                    same_visit = bool(session_id and field['session_id'] == session_id)
                    grounded_history = here if key == SPATIAL_SCOPE else familiar and not field['live']
                    if same_visit or grounded_history:
                        view[key] = field
            environment = self._environment(c,subject_id,head['process_id'],session_id)
            if 'field_state' in environment:
                # The native field owns the location. Neither legacy reflections
                # nor previous visits are independent observations of this frame.
                view = {k:v for k,v in view.items() if k != SPATIAL_SCOPE}
                context, visible = _compact(view, session_id, now, set(people), set(places),
                                            field_chars, interaction_frame)
            else:
                context, visible, _ = self._shared_view(c, subject_id, view, session_id, now,
                                                       people, places, field_chars, interaction_frame)
            extras = review.material(c,subject_id,head['process_id'],session_id,visible,fields,now=now,chars=review_chars,
                                     excluded=() if VISUAL_INTERACTION in visible else (VISUAL_INTERACTION,),
                                     visual_initiative=visual_initiative)
            if 'field_state' in environment:
                from .field_experience import recall
                from .field_journal import coverage
                environment['field_state']['coverage']=coverage(c,subject_id,session_id,evidence_refs)
                from . import field_live, place_segments as segments
                from .field_places import current_visit
                anchors = [('person', p) for p in people]
                visit = current_visit(c, subject_id, session_id, now) or {}
                segment = segments.active(c, subject_id, session_id, now)
                latest = segment and segments.last_view(c, subject_id, segment['id'], now)
                observed = (latest and segments.owner(c, subject_id, latest['input_id'])) or {}
                room = visit.get('room_anchor')
                live = environment['field_state'].get('live_space')
                if (room and live and live['location_status'] == '已确认' and not visit.get('conflict')
                        and live['room_id'] == visit['room'] and live['room_anchor'] == room
                        and not live['home_id'] and not visit.get('home') and segment
                        and live['segment_id'] == segment['id']):
                    # The room is confirmed. Its parent in the archive is
                    # separate evidence, never a declaration of residence.
                    parent = c.execute("""select h.name from field_profiles r join field_profiles h
                        on h.id=r.parent and h.subject=r.subject and h.active=1 and h.kind='place'
                        where r.subject=? and r.id=? and h.category='住宅' and h.name<>''
                        and not exists(select 1 from field_place_quarantine q
                            where q.subject=r.subject and q.profile=h.id)""", (subject_id, visit['room'])).fetchone()
                    if parent:
                        live['recorded_home'] = parent[0]
                recent = not visit.get('conflict') and field_live.current_room_match(latest, live, now)
                matched_frame = latest and latest['frame']
                if recent and not room and not observed.get('revision') and not observed.get('held'):
                    match = field_live.recent_room_match(c, subject_id, latest, live)
                    if match:
                        matched_frame, observed = match
                witness = None
                candidates = None
                if observed.get('tentative') and not observed.get('held'):
                    # A visual match can retrieve a place's history only while
                    # an independent reference is still eligible. Never let
                    # the matched image serve as its own historical witness.
                    from .place_view_audit import references
                    candidates = list(references(c, subject_id, profile=observed['room']))
                    witness = next((v for v in candidates
                                    if v['profile'] == observed['room'] and not v['reasons']
                                    and v['frame'] != matched_frame), None)
                    if not witness:
                        if live and live['room_id'] == observed['room']:
                            live['match_invalid'] = True
                        observed = {}
                if observed.get('held'):
                    room = None
                elif observed.get('room_anchor'):
                    if visit.get('home') and observed['home'] != visit['home']:
                        room = None
                    elif room and room != observed['room_anchor']:
                        room = None
                    else:
                        room = observed['room_anchor']
                if live and live['location_status'] == '视觉暂认' and (
                        visit.get('conflict') or observed.get('held') or latest and room != live['room_anchor']):
                    live['match_invalid'] = True
                if room:
                    anchors.append(('place', room))
                    if (room_history and latest and live and live['room_anchor'] == room
                            and live['segment_id'] == segment['id'] and not live.get('match_invalid')
                            and not visit.get('conflict') and (recent or live['location_status'] == '已确认')):
                        from .place_read import past_room_views
                        from .place_view_audit import references
                        if candidates is None:
                            candidates = references(c, subject_id, profile=live['room_id'])
                        history = past_room_views(c, subject_id, candidates, latest, live['room_id'])
                        if history:
                            environment['field_state']['past_room_views'] = history
                    if (recent and witness and witness['grounded'] and not witness['name']
                            and not live['room_name'] and witness['profile'] == live['room_id']
                            and witness['category'] == live['room_category'] and witness['parent'] == live['home_id']):
                        from .place_admission import specific_room_concept
                        if specific_room_concept(c, subject_id, witness['category']):
                            # Read-only cue. Never persist a category as a name or a confirmation.
                            live['room_category_hint'] = witness['category']
                home = visit.get('home_anchor') or observed.get('home_anchor')
                if home:
                    anchors.append(('place', home))
                if not segment and not visit:
                    # Legacy sessions have no segment or assignment ledger.
                    anchors.extend(('place', p) for p in places)
                environment['field_state']['experience'] = recall(c,subject_id,anchors)
            if visual_initiative and 'environment_material' in environment:
                environment['environment_material'] = [r for r in environment['environment_material'] if r['session']==session_id]
            return {**environment,
                    'scope_refs':{}, 'review_refs':{}, 'review_context':{}, **extras, 'process_id':head['process_id'], 'revision':head['revision'], 'session_id':session_id,
                    'fields':fields, 'context':context}

    def _environment(self, db, subject, process, session=''):
        from .field import recent_material
        rows = recent_material(db,subject,process)
        snapshot = db.execute('select version,session,data from environment_assessments where subject=? and process=?',
                              (subject,process)).fetchone()
        result = {'environment_material':rows} if rows else {}
        if snapshot:
            result['environment_assessment'] = {**json.loads(snapshot['data']),
                                                'version':snapshot['version'], 'session':snapshot['session']}
        native = getattr(self, 'environment_field', None)
        if native or db.execute("select 1 from sqlite_master where type='table' and name='field_inputs'").fetchone():
            from .field_journal import snapshot
            state = snapshot(db, subject, session)
            if native or state['version'] or state['pending']:
                result['field_state'] = state
        return result

    def refresh_field_facts(self, subject, targets, at):
        with self._transaction(write=True) as db:
            for process, source, event, section in targets:
                db.execute('update environment_material set at=max(at,?) where subject=? and process=? '
                           'and source=? and event=? and section=?', (at,subject,process,source,event,section))

    def refresh_look(self, observation):
        from .field import PEOPLE
        from .organizer import mark_unseen
        with self._transaction(write=True) as db:
            subject, session, at = observation.subject, observation.session, observation.at
            pid = self._head(db,subject)['process_id']
            snapshot = db.execute('select data from environment_assessments where subject=? and process=? and session=?',
                                  (subject,pid,session)).fetchone()
            if not snapshot:
                return False
            if observation.look['visibility']=='可见':
                return False
            if target := observation.look['target']:
                db.execute("update environment_material set at=max(at,?) where subject=? and process=? and session=? "
                           "and source='环境场' and event=? and section=?", (at,subject,pid,session,*target))
            data = json.loads(snapshot['data'])
            if (observation.look['visibility']=='未见' and
                    at >= data.get('画面人物时点',{}).get('at',0)):
                changed = mark_unseen(data['现场人物'],at,observation.capture)
                data['画面人物时点'] = {'at':at,'capture':observation.capture,'visibility':'未见'}
                if data.get('概况',{}).get(PEOPLE,{}).get('at',0)<=at:
                    changed = data.get('概况',{}).pop(PEOPLE,None) is not None or changed
                data['timestamp'] = max(at,data['timestamp'])
                db.execute('update environment_assessments set at=?,data=?,version=version+? where subject=? and process=?',
                           (data['timestamp'],_json(data),int(changed),subject,pid))
            return True

    def save_field_assessment(self, subject, base, event, assessment, updates, old, targets=()):
        from .field import add_material
        pid, at = base['process_id'], assessment['timestamp']
        with self._transaction(write=True) as db:
            if self._head(db, subject)['process_id'] != pid:
                return False
            prior = db.execute('select process,event,at,version from environment_assessments where subject=?',
                               (subject,)).fetchone()
            if prior and prior['process'] == pid and (
                prior['version'] != base.get('environment_assessment', {}).get('version') or prior['event'] == event
            ):
                return False
            version = prior['version'] + 1 if prior else 1
            db.execute('insert or replace into environment_assessments values(?,?,?,?,?,?,?)',
                       (subject,pid,base['session_id'],event,at,version,_json(assessment)))
            for i, row in enumerate(updates):
                if row['处理'] == '新增':
                    add_material(db,subject,pid,base['session_id'],'环境场',row.get('event',f'{event}:{i}'),row['at'],
                                 row['栏目'],row['内容'])
                else:
                    fact = old[row['旧事实代号']]
                    db.execute('update environment_material set at=max(at,?) where subject=? and process=? '
                               'and source=? and event=? and section=?',
                               (row['at'],subject,pid,fact['source'],fact['event'],row['栏目']))
            db.executemany("update environment_material set at=max(at,?) where subject=? and process=? and session=? "
                           "and source='环境场' and event=? and section=?",
                           ((seen,subject,pid,base['session_id'],ref,section) for seen,ref,section in targets))
            return True

    def context(self, subject_id, session_id=''):
        return self.current(subject_id, session_id)['context']

    def observe_space(self, subject_id, session_id, *, scene, frame, snapshot, at, text,
                      compared_frame='', label='', place_id='', label_refs=(), place_relation='',
                      references=(), interaction='', perspective='', brief=False, face_witnesses=None):
        """Record independently grounded parts of this view even when no turn is taken."""
        if not (session_id and frame and snapshot):
            return
        evidence = (snapshot, frame)
        changes, sources = {}, {}
        if scene and (text or label and place_id):
            known = {}
            if label and place_id:
                for ref in references:
                    feature = (ref.get('feature') or '').strip()
                    source = (ref.get('visual_source') or '').strip()
                    feature_at = ref.get('feature_captured')
                    if (ref.get('feature_source') == 'visual' and source and source != snapshot
                            and (feature_at is None or feature_at < at)
                            and 0 < len(feature) <= 160 and ref.get('place', label) == label):
                        known.setdefault(feature, source)
                        if len(known) == 3:
                            break
            changes[SPATIAL_SCOPE] = text or label
            sources[SPATIAL_SCOPE] = {
                'scene': list(scene), 'place_relation':place_relation, 'place_id':place_id,
                'compared_frame': compared_frame if compared_frame != frame else '',
                'label': label if place_id else '', 'label_refs': _ids(label_refs), 'place_only':not text,
                'known_features':[{'text':f,'source':s} for f,s in known.items()]}
            if label and place_id and face_witnesses:
                sources[SPATIAL_SCOPE].update(face_witnesses=face_witnesses, frame=frame)
        if interaction:
            changes[VISUAL_INTERACTION] = f'匠石从绑定镜头看到，{interaction}'
            sources[VISUAL_INTERACTION] = {'reason':perspective, 'brief':brief}
        if not changes:
            return
        proposal = self.propose(subject_id, session_id=session_id, source=space.VISUAL_SOURCE,
            source_id=snapshot, occurred_at=at, changes=changes, evidence=evidence,
            field_sources=sources, live_fields=changes)
        return self.apply(proposal)

    def name_observed_space(self, subject_id, frozen, *, scene, label, place_id, quote, input_id,
                            snapshot, frame, at, compared_frame=''):
        """Attach a grounded spoken name to the observed scene in the answering turn's process."""
        if not (frozen.get('process_id') and frozen.get('session_id') and scene and label and place_id
                and quote and input_id and snapshot and frame):
            return
        proposal = self.propose(subject_id, session_id=frozen['session_id'], process_id=frozen['process_id'],
            base_revision=frozen['revision'], source=space.NAMING_SOURCE, source_id=input_id, occurred_at=at,
            changes={SPATIAL_SCOPE:label}, field_sources={SPATIAL_SCOPE:{'scene':list(scene),'reason':quote}},
            evidence=_ids((input_id,snapshot,frame,compared_frame)), place_id=place_id, live_fields=(SPATIAL_SCOPE,))
        return self.apply(proposal)

    def display(self, subject_id, session_id, *, questions=None, organizer=None):
        """Expand the selected working view for display, in the same priority order."""
        with self._transaction() as c:
            head = self._head(c, subject_id)
            baseline = self._fields(c, subject_id, head['process_id'])
            fields = []
            now = time()
            compact, visible, space_state = self._shared_view(c, subject_id, baseline, session_id, now, (), (), budget.FIELD_CHARS)
            for name, group in visible.items():
                row = baseline[name]
                state = space_state if name == SPATIAL_SCOPE else None
                value = space.material(state, now, compact=False) if state else row['value']
                fields.append({'name':name, 'value': value, 'group':group})
            current_questions = questions.open_items(c, subject_id, head['process_id']) if questions else []
            if budget.cost([fields,current_questions]) > budget.VIEW_CHARS:
                for item in fields:
                    item['value'] = compact[item['group']][item['name']]
                room = budget.VIEW_CHARS - budget.cost(fields) - 3
                shown = []
                for item in current_questions:
                    size = budget.cost(item) + 1
                    if size <= room:
                        shown.append(item)
                        room -= size
                current_questions = shown
            detail_fields = [
                {'name':name, 'value':row['value'], 'group':'本次会话留存的线索（按记录先后倒序）'}
                for name, row in sorted(baseline.items(), key=lambda item:item[1]['revision'], reverse=True)
                if name not in visible and session_id and row['session_id'] == session_id]
            from .field import sections
            environment = self._environment(c,subject_id,head['process_id'],session_id)
            assessment = environment.get('environment_assessment', {})
            if organizer:
                environment['environment_live'] = organizer.live(subject_id,session=session_id,exclude=assessment.get('evidence',()))
            view = sections({**environment,'fields':baseline,'context':compact,'session_id':session_id},
                            {q['text']:q['state'] for q in current_questions}, limit=budget.VIEW_CHARS, references=False)
            if 'field_state' in environment:
                from .field_journal import uncovered
                state = environment['field_state']
                assessment = {**assessment, 'version':state['version']}
                current_questions = [{'text':r['text'],'state':r.get('question_state','待弄清')} for r in state['facts'].values() if r['kind']=='疑问']
                for item in uncovered(state):
                    detail_fields.append({'name':item['来源']+' · '+item['采集'],'value':item['线索'],'group':item['状态']})
            else:
                records = {(r['source'],r['event'],r['section']):r for r in environment.get('environment_material',())}
                for section,summary in assessment.get('概况',{}).items():
                    for r in summary.get('basis',()):
                        records.setdefault((r['source'],r['event'],section),{**r,'section':section})
                for row in sorted(records.values(),key=lambda row:row['at'],reverse=True):
                    stamp = datetime.fromtimestamp(row['at']).strftime('%m-%d %H:%M:%S')
                    scope = '本次会话' if row['session']==session_id else '此前会话'
                    detail_fields.append({'name':f"{stamp} {row['source']} · {row['section']}",'value':row['text'],
                                          'group':scope+'的采集与整理依据','evidence':row.get('evidence',[row['event']])})
            return {'revision': head['revision'],'field_version':assessment.get('version',0),
                    'sections':view,'detail_fields':detail_fields,
                    'questions': current_questions,
                    'fields':fields}

    def propose(self, subject_id, *, session_id, source, source_id, occurred_at, changes,
                process_id=None, base_revision=None, person_ids=(), place_id='', evidence=(), live_fields=(),
                start_new=False, end=False, field_sources=None, event_refs=()):
        """Freeze a patch. Inference callers pass the exact process and revision they read before inference."""
        if not all(isinstance(v,str) and v.strip() for v in (subject_id,source,source_id)):
            raise ValueError('subject_id, source and source_id are required')
        if not isinstance(session_id,str) or not isinstance(place_id,str) or not isinstance(changes,Mapping):
            raise ValueError('invalid session, place or field mapping')
        if start_new and end:
            raise ValueError('one change cannot both start and end a process')
        if (process_id is None) != (base_revision is None):
            raise ValueError('provide the process and revision from the same snapshot')
        if process_id is None:
            with self._transaction() as c:
                head = self._head(c, subject_id)
                process_id, base_revision = head['process_id'], head['revision']
        if not isinstance(process_id,str) or type(base_revision) is not int or base_revision < 0:
            raise ValueError('invalid process or revision')
        values = []
        for name, value in changes.items():
            if not isinstance(name,str) or not name.strip() or value is not None and not isinstance(value,str):
                raise ValueError('changes must map named fields to text or None')
            values.append((name.strip(), value.strip() if value and value.strip() else None))
        details = {}
        for name, inputs in (field_sources or {}).items():
            if name not in changes or not isinstance(inputs, Mapping):
                raise ValueError('field evidence must belong to a submitted change')
            detail = dict(inputs)
            if 'occurred_at' in detail:
                detail['occurred_at'] = _timestamp(detail['occurred_at'])
            if 'evidence' in detail:
                detail['evidence'] = _ids(detail['evidence'])
            if 'person_ids' in detail:
                detail['person_ids'] = _ids(detail['person_ids'])
            if 'place_id' in detail and not isinstance(detail['place_id'],str):
                raise ValueError('invalid field place')
            if detail.get('decision') and detail['decision'] not in ('accept','keep','unknown'):
                raise ValueError('invalid recheck decision')
            if detail.get('recheck') and (not isinstance(detail['recheck'],dict) or not isinstance(detail.get('reason'),str) or not detail['reason'].strip()):
                raise ValueError('recheck requires a frozen reference and an explicit reason')
            if detail.get('scope_ref') and not isinstance(detail['scope_ref'],str):
                raise ValueError('scope reference must identify a field')
            if bool(detail.get('recheck')) != bool(detail.get('decision')):
                raise ValueError('a recheck needs its reference and decision')
            details[name.strip()] = detail
        return SituationProposal(subject_id, process_id, base_revision, session_id, source, source_id,
            _timestamp(occurred_at), tuple(values), frozenset(_ids(live_fields)), _ids(evidence), _ids(person_ids),
            place_id, bool(start_new), bool(end), _json(details), _ids(event_refs))

    @staticmethod
    def _receipt(row, *, duplicate=False):
        details = json.loads(row['field_details'])
        names = [d.get('submitted', name) for name,d in details.items() if not d.get('historical_only')] if details else list(json.loads(row['changes']))
        results = {d.get('submitted', name):{'field':name,'value':d['value'],'decision':d.get('decision',''),
                                            **({'historical_only':True} if d.get('historical_only') else {})}
                   for name,d in details.items()}
        return {'process_id':row['process_id'], 'revision':row['revision'], 'status':row['status'],
                'applied_fields':names, 'rejected_fields':json.loads(row['rejected_fields']),
                'field_results':results, 'duplicate':duplicate}

    @staticmethod
    def _log(c, p, process_id, revision, status, changes, previous, rejected, previous_process='', *, details=None):
        details = details or {}
        explicit = json.loads(p.field_sources)
        whole = p.event_refs if explicit else _ids((*p.event_refs,*p.evidence))
        evidence = _ids((*whole, *(e for d in details.values() for e in d['evidence']))) if details else p.evidence
        people = _ids(person for d in details.values() for person in d['person_ids']) if details else p.person_ids
        places = _ids(d['place_id'] for d in details.values()) if details else _ids(p.place_id)
        place = places[0] if len(places)==1 else ''
        event = c.execute("""insert into situation_events
            (subject_id,process_id,revision,base_revision,session_id,source,source_id,occurred_at,recorded_at,
             status,changes,previous,rejected_fields,evidence,person_ids,place_id,previous_process_id,field_details,event_refs,granular)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) returning *""",
            (p.subject_id,process_id,revision,p.base_revision,p.session_id,p.source,p.source_id,p.occurred_at,time(),
             status,_json(changes),_json(previous),_json(rejected),_json(evidence),_json(people),place,
             previous_process,_json(details),_json(whole),int(bool(details)))).fetchone()
        refs = [('source', ref) for ref in dict.fromkeys((p.source_id, *evidence))]
        refs.extend(('person', person) for person in people)
        c.executemany('insert into situation_refs values(?,?,?,?)',
            ((p.subject_id,kind,ref,event['event_id']) for kind,ref in refs))
        for name,detail in details.items():
            members = [('person',v) for v in detail['person_ids']]
            if detail['place_id']:
                members.append(('place',detail['place_id']))
            c.executemany('insert into situation_field_members values(?,?,?,?,?)',
                ((p.subject_id,kind,member,event['event_id'],name) for kind,member in members))
        spatial = details.get(SPATIAL_SCOPE, {})
        support = spatial.get('support', {}).get('space', {})
        meta = explicit.get(SPATIAL_SCOPE, {})
        if (p.source == space.VISUAL_SOURCE and meta.get('face_witnesses') and not support.get('pending')
                and meta.get('place_id') == spatial.get('place_id') and meta.get('label') == support.get('label')):
            # Keep one source per face and visit rather than counting camera frames.
            # If that observation is corrected, a later valid frame can replace it.
            c.executemany("""insert into place_person_sightings values(?,?,?,?,?,?,?,?)
                on conflict(subject,place,person,face,visit) do update set
                frame=excluded.frame,event_id=excluded.event_id where exists(
                  select 1 from situation_invalidations i join situation_events e
                    on e.subject_id=i.subject and e.revision=i.revision
                  where e.event_id=place_person_sightings.event_id and i.field='所处空间')""",
                ((p.subject_id, spatial['place_id'], person, face, meta['scene'][0], support['visit_revision'],
                  meta['frame'], event['event_id'])
                 for face, person in meta['face_witnesses'].items()))
        if p.source in (space.VISUAL_SOURCE,space.NAMING_SOURCE) and spatial.get('place_id') and support.get('views'):
            c.execute('insert or replace into witnessed_place_experiences values(?,?,?)',
                      (p.subject_id,spatial['place_id'],event['event_id']))
        if p.source in (space.NAMING_SOURCE, 'place_statement'):
            for name, field in details.items():
                if (name in (SPATIAL_SCOPE, '地点陈述') and changes.get(name) and field['place_id']
                        and p.source_id in field['evidence'] and not field.get('historical_only')):
                    c.execute('insert or replace into situation_place_confirmations(subject,place,revision,retry_after,retry_count) values(?,?,?,0,0)',
                              (p.subject_id, field['place_id'], revision))
        return SituationStore._receipt(event)

    @staticmethod
    def _assertion(p, submitted, value, meta):
        return {'submitted':submitted, 'value':value, 'live':submitted in p.live_fields,
                'session_id':p.session_id, 'source':p.source, 'source_id':p.source_id,
                'place_id':meta.get('place_id',p.place_id),
                'person_ids':list(meta.get('person_ids',p.person_ids if len(p.person_ids)<=1 or not meta else ())),
                'occurred_at':meta.get('occurred_at',p.occurred_at),
                'evidence':list(meta.get('evidence',p.evidence)), 'reason':meta.get('reason',''),
                **({'kind':meta['kind']} if meta.get('kind') else {}),
                'scope_ref':meta.get('scope_ref',''), 'supersedes':bool(meta.get('supersedes')),
                'decision':meta.get('decision',''), 'review_id':(meta.get('recheck') or {}).get('id')}

    def _apply_fields(self, c, p, target, revision, *, blocked=False, floor=0):
        changed, previous, rejected, details = {}, {}, [], {}
        inputs = json.loads(p.field_sources)
        for submitted, value in p.changes:
            meta = inputs.get(submitted,{})
            assertion = self._assertion(p,submitted,value,meta)
            prior_alias = review.lookup(c,p.subject_id,target,submitted)
            token = meta.get('recheck') or {}
            bound = meta.get('scope_ref') or token.get('field','')
            spatial = submitted == SPATIAL_SCOPE
            if spatial:
                prior_alias = ''
                if bound != SPATIAL_SCOPE and value and not token and not assertion['supersedes']:
                    # An ordinary spatial observation may start its own field even if
                    # the model also supplied an unrelated interaction reference.
                    bound = assertion['scope_ref'] = ''
            name = bound or prior_alias or submitted
            old = c.execute('select * from situation_fields where subject_id=? and process_id=? and name=?',
                            (p.subject_id,target,name)).fetchone()
            original = review.state(old)
            observed = assertion['occurred_at']
            visual_write = spatial and p.source == space.VISUAL_SOURCE and bool(meta.get('scene'))
            interaction_view = submitted == VISUAL_INTERACTION and p.source == space.VISUAL_SOURCE
            if interaction_view and old and (observed < old['occurred_at'] or
                    observed == old['occurred_at'] and meta.get('brief')):
                # A previous interaction can differ without disputing a later observation.
                continue
            prior_space = space.prior_views(original, p.session_id) if spatial else {}
            naming = spatial and p.source == space.NAMING_SOURCE
            if naming and (not prior_space or prior_space.get('scene') != meta.get('scene')
                           or not space.nameable_refs(prior_space).intersection(assertion['evidence'])
                           or (prior_space.get('label_at', 0) > observed and prior_space.get('place_id') != p.place_id)):
                rejected.append(submitted)
                continue
            same_view = bool(prior_space and old['source'] == space.VISUAL_SOURCE and not token
                and not assertion['supersedes'] and prior_space.get('understanding_revision', 0) <= p.base_revision
                and set(assertion['evidence']).intersection(space.last_refs(prior_space)))
            independent = set(assertion['evidence'] or (p.source_id,)) - set(original.get('evidence') or (original.get('source_id'),))
            invalid_alias = ((name == SPATIAL_SCOPE) != spatial) or (bound and ((prior_alias and prior_alias != bound) or
                not c.execute('select 1 from situation_scopes where subject=? and process=? and field=? and introduced<=?',
                              (p.subject_id,target,bound,p.base_revision)).fetchone()))
            conflict = review.pending_decision(c,p,target,name,meta,old) if token and not blocked else None
            decision = meta.get('decision','')
            outdated = old and (old['revision'] > p.base_revision or old['occurred_at'] > observed)
            newer_visual_relation = interaction_view and old and old['source'] == space.VISUAL_SOURCE
            if old and (visual_write or same_view or newer_visual_relation) and old['occurred_at'] <= observed:
                outdated = False
            if naming and (old['source'] == space.VISUAL_SOURCE or p.source_id in original['evidence']):
                # A later view of the same scene or this answer's own cognitive write can arrive first.
                outdated = False
            repeated = old and old['value'] == value and (value is None or
                old['live'] == assertion['live'] and (not old['live'] or old['session_id'] == p.session_id))
            same_material = old and not independent and not repeated
            if same_view or naming and p.source_id in original['evidence']:
                same_material = False
            invalid_supersession = assertion['supersedes'] and not (bound and independent and old)
            wrong_time = not floor <= observed <= p.occurred_at
            if not (blocked or wrong_time or invalid_alias or decision):
                if not review.claim_material(c,p.subject_id,target,name,p.source,p.source_id,assertion['evidence']):
                    # Do not revive a settled assertion, or enqueue a second dispute,
                    # just because the host assigned the retry a new activity ID.
                    if old and old['value'] != value:
                        review.challenge(c,p,target,name,old,assertion,time(),reviewable=False)
                    continue
            if blocked or wrong_time or invalid_alias or name in details or (decision and not conflict) or (
                    not decision and (outdated or same_material or invalid_supersession)):
                rejected.append(submitted)
                review.challenge(c,p,target,name,old,assertion,time(),
                    reviewable=bool(not decision and not blocked and not wrong_time and old and not invalid_alias and not repeated))
                continue
            fresh_interaction = interaction_view and old and observed > old['occurred_at'] and independent
            if repeated and not fresh_interaction and not decision and (not bound or prior_alias == name):
                continue
            support = {'reason':assertion['reason'], 'observations':[{k:assertion[k] for k in ('source','source_id','occurred_at','evidence','session_id')}]}
            if conflict:
                disputed = json.loads(conflict['proposal'])
                then = json.loads(conflict['original'])
                if decision == 'accept':
                    value = disputed['value']
                    assertion.update(session_id=disputed['session_id'],live=disputed['live'],
                                     person_ids=disputed.get('person_ids',[]),place_id=disputed.get('place_id',''))
                elif decision == 'keep':
                    value = then.get('value')
                    assertion.update(session_id=then.get('session_id',p.session_id),live=then.get('live',False),
                                     person_ids=then.get('person_ids',[]),place_id=then.get('place_id',''))
                    support['upheld_revisions'] = sorted({then['revision'],*then.get('support',{}).get('upheld_revisions',())})
                else:
                    value = '尚待核实'
                    assertion['person_ids'] = sorted(set(then.get('person_ids',())) & set(disputed.get('person_ids',())))
                    assertion['place_id'] = then.get('place_id','') if then.get('place_id') == disputed.get('place_id') else ''
                if decision in ('accept','unknown') and then.get('value') != value:
                    review.invalidate(c,p.subject_id,then,name,revision)
                    if original.get('value') == then.get('value'):
                        review.invalidate(c,p.subject_id,original,name,revision)
                support['observations'] = [
                    *[{k:s.get(k) for k in ('source','source_id','occurred_at','evidence','session_id')} for s in (original,disputed) if s],
                    *support['observations']]
                assertion.update(decision=decision,conflict_id=conflict['id'],value=value,
                    evidence=list(_ids((*original.get('evidence',()),*disputed['evidence'],*assertion['evidence']))))
                assertion['support'] = support
                historical_only = (original.get('value') != then.get('value')
                                   and original.get('occurred_at',0) > max(then.get('occurred_at',0),disputed['occurred_at']))
                review.resolve(c,conflict['id'],decision,{**assertion,'revision':revision,'historical_only':historical_only})
                if historical_only:
                    # The later current observation concerns a different moment.
                    # Resolve the earlier dispute without reasserting it as present.
                    details[name] = {**assertion,'historical_only':True}
                    continue
            elif (assertion['supersedes'] or value is None) and original.get('value') != value:
                review.invalidate(c,p.subject_id,original,name,revision)
            if visual_write:
                state = space.observe(prior_space, original, meta, assertion)
            elif naming:
                state = space.named(prior_space, value, p.place_id, assertion['evidence'], observed)
                # Only the views retained by the grounded naming operation belong to
                # this binding. An earlier stop or an unplaced intervening view does not.
                visit = prior_space.get('place_id','')
                original_refs = {ref for v in prior_space.get('views',()) for ref in v['refs']}
                linked_refs = original_refs.intersection(space.citations(state))
                if (visit.startswith('未命名地点#') and linked_refs
                        and original_refs.intersection(assertion['evidence'])):
                    c.execute('insert into situation_visit_names values(?,?,?,?,?)',
                              (p.subject_id,visit,p.place_id,revision,_json(sorted(linked_refs))))

            elif (prior_space.get('pending') and value and not decision and not assertion['supersedes']
                  and set(prior_space['pending']['refs']).intersection(assertion['evidence'])):
                state = {**prior_space, 'pending':{**prior_space['pending'], 'understanding':value}}
            elif prior_space and value and not decision and not assertion['supersedes']:
                known_place = prior_space.get('place_id')
                if known_place and assertion['place_id'] and known_place != assertion['place_id']:
                    view_refs = {ref for view in prior_space['views'] for ref in view['refs']}
                    view_refs.update(prior_space.get('latest', {}).get('refs', ()))
                    if not view_refs.intersection(assertion['evidence']):
                        # A claim about an unlinked place needs review. Silently
                        # replacing this field would discard the established layout.
                        rejected.append(submitted)
                        review.challenge(c,p,target,name,old,assertion,time(),reviewable=True)
                        continue
                state = {**prior_space, 'understanding':value, 'understanding_refs':assertion['evidence'],
                         'understanding_revision':revision,
                         'place_id':known_place or assertion['place_id']}
            else:
                state = None
            if state:
                if state.get('label') and state.get('place_id') and (
                        not state.get('visit_revision') or state.get('place_id') != prior_space.get('place_id')):
                    state['visit_revision'] = revision
                value = assertion['value'] = space.compose(state)
                pending = state.get('pending')
                if pending and not naming and (visual_write or set(pending['refs']).intersection(assertion['evidence'])):
                    # Preserve the prior place in the live projection. The new
                    # observation has its own provenance and no grounded place yet.
                    assertion['evidence'] = list(_ids((*pending['refs'], *assertion['evidence'], *space.citations(state))))
                    assertion['value'] = value + '。新视角与此处的关系待核：' + (pending.get('understanding') or pending['text'])
                    assertion['place_id'] = ''
                else:
                    assertion['evidence'] = space.citations(state)
                    assertion['place_id'] = state.get('place_id', '') or assertion['place_id']
                if visual_write and state == prior_space:
                    continue
                support['space'] = state
            if assertion.get('kind'):
                support['kind'] = assertion['kind']
            support.update(person_ids=assertion['person_ids'],place_id=assertion['place_id'])
            assertion['support'] = support
            review.register(c,p.subject_id,target,name,revision)
            review.alias(c,p.subject_id,target,submitted,name,revision)
            changed[name], previous[name], details[name] = assertion['value'],original.get('value'),assertion
            c.execute("""insert into situation_fields(subject_id,process_id,name,value,live,revision,session_id,source,source_id,occurred_at,evidence,support)
                values(?,?,?,?,?,?,?,?,?,?,?,?) on conflict(subject_id,process_id,name) do update set
                value=excluded.value,live=excluded.live,revision=excluded.revision,session_id=excluded.session_id,
                source=excluded.source,source_id=excluded.source_id,occurred_at=excluded.occurred_at,evidence=excluded.evidence,support=excluded.support""",
                (p.subject_id,target,name,value,int(assertion['live']),revision,assertion['session_id'],p.source,p.source_id,
                 max(old['occurred_at'], observed) if naming else observed,_json(assertion['evidence']),_json(support)))
        return changed,previous,rejected,details

    def apply(self, proposal, *, visual_material=None):
        p = proposal
        lanes = {'quick_speech': '快思考', 'quick_visual': '视觉快思考', 'interaction_writer': '快思考写场',
                 'main_cognition': '主任知', 'visual_space': '视觉观察'}
        lane = lanes.get(p.source, '现场更新') + '正在提交环境场'
        with (self.writers.writing(p.subject_id, lane, (*p.evidence, p.source_id),
                                   '、'.join(k for k, _ in p.changes), base=p.base_revision),
              self._transaction(write=True) as c):
            seen = c.execute("""select * from situation_events where subject_id=? and source=? and source_id=?""",
                            (p.subject_id,p.source,p.source_id)).fetchone()
            if seen:
                return self._receipt(seen, duplicate=True)
            head = self._head(c, p.subject_id)
            active, version = head['process_id'], head['revision']
            process = c.execute('select * from situation_processes where subject_id=? and process_id=?',
                                (p.subject_id,active)).fetchone()
            # Two first writers may have independently read the same empty process.
            concurrent_first = (not p.process_id and process and process['implicit']
                                and p.base_revision + 1 == process['opened_revision'])
            invalid = (p.base_revision > version or (p.process_id != active and not concurrent_first)
                       or (process and p.occurred_at < process['not_before'])
                       or ((p.start_new or p.end or not active)
                           and (p.base_revision != version or p.occurred_at < head['last_occurred'])))
            if invalid:
                self._apply_fields(c,p,p.process_id,version,blocked=True)
                return self._log(c,p,p.process_id,version,'stale',{}, {},list(dict(p.changes)))
            if p.ensure_only and active:
                return self._log(c,p,active,version,'unchanged',{}, {},[])
            has_value = any(value is not None for _, value in p.changes)
            if not active and (p.end or not (p.start_new or has_value or p.ensure_only)):
                return self._log(c,p,'',version,'unchanged',{}, {},[])
            opening = p.start_new or not active
            target = uuid4().hex if opening else active
            floor = (p.occurred_at if p.start_new else process['not_before'] if process else head['last_occurred'])
            if visual_material:
                from .field import add_material
                for section, text in visual_material.items():
                    add_material(c,p.subject_id,target,p.session_id,p.source,p.source_id,p.occurred_at,section,text)
            changed,previous,rejected,details = self._apply_fields(c,p,target,version+1,floor=floor)
            if not (opening or p.end or details):
                return self._log(c,p,target,version,'stale' if rejected else 'unchanged',{}, {},rejected)
            revision = version + 1
            if active and (p.start_new or p.end):
                c.execute('update situation_processes set closed_revision=?,ended_at=? where subject_id=? and process_id=?',
                          (revision,p.occurred_at,p.subject_id,active))
            if opening:
                c.execute('insert into situation_processes values(?,?,?,?,?,?,null,null)',
                          (p.subject_id,target,revision,p.occurred_at,int(not p.start_new),floor))
            c.execute("""insert into situation_heads values(?,?,?,?) on conflict(subject_id) do update set
                process_id=excluded.process_id,revision=excluded.revision,last_occurred=excluded.last_occurred""",
                (p.subject_id,'' if p.end else target,revision,max(p.occurred_at,head['last_occurred'])))
            status = ('ended' if p.end else 'started' if p.start_new else 'partial' if rejected
                      else 'reviewed' if details and not changed else 'applied')
            return self._log(c,p,target,revision,status,changed,previous,rejected,active if p.start_new else '',
                             details=details)

    def ensure_process(self, subject_id, **kwargs):
        """Open or join precisely the implicit process observed by this input, e.g. for a first question."""
        from dataclasses import replace
        proposal = self.propose(subject_id,changes={},**kwargs)
        return self.apply(replace(proposal,ensure_only=True,source='ensure:'+proposal.source))

    def conflicts(self, subject_id, *, process_id, limit=50):
        with self._transaction() as c:
            rows = c.execute("""select * from situation_conflicts where subject=? and process=?
                order by id desc limit ?""",(subject_id,process_id,max(0,limit)))
            return [{**dict(r),'original':json.loads(r['original']),'proposal':json.loads(r['proposal']),
                     'resolution':json.loads(r['resolution']) if r['resolution'] else None} for r in rows]

    def invalidated_fields(self, subject_id, revisions):
        with self._transaction() as c:
            result = {}
            for rev, name in c.execute("""select revision,field from situation_invalidations where subject=?
                    and revision in (select value from json_each(?))""",(subject_id,_json(list(revisions)))):
                result.setdefault(rev,set()).add(name)
            return result

    def named_visits(self, subject, place=None):
        with self._transaction() as c:
            rows = c.execute("""select n.* from situation_visit_names n where subject=?1 and (?2 is null or place=?2)
                and revision=(select max(revision) from situation_visit_names later
                  where later.subject=n.subject and later.visit=n.visit)
                and not exists(select 1 from situation_invalidations i where i.subject=n.subject
                  and i.revision=n.revision and i.field=?3)""",(subject,place,SPATIAL_SCOPE))
            return [(r['visit'],set(json.loads(r['evidence'])),r['revision']) for r in rows]

    def place_person_experiences(self, subject, place, *, people, limit):
        """Historical presence only; keep the original visit and binding independently checkable."""
        if limit <= 0 or (people is not None and not people) or self.bound_face_owners is None or self.profiles is None:
            return []
        with self._transaction() as c:
            rows = c.execute("""select w.person,w.face,w.visit,w.stream,w.frame,e.revision,e.source_id,e.process_id,
                       date(e.occurred_at,'unixepoch','localtime') as day,
                       json_extract(e.field_details,'$."所处空间".support.space.label_refs') as label_refs
                from place_person_sightings w join situation_events e on w.event_id=e.event_id
                where w.subject=? and w.place=? and (? is null or w.person in (select value from json_each(?)))
                  and not exists(select 1 from situation_invalidations i where i.subject=w.subject
                    and i.revision=e.revision and i.field=?)
                order by e.revision desc""", (subject,place,
                    None if people is None else 1,_json(list(people or ())),SPATIAL_SCOPE)).fetchall()
            if len(rows) < 2:
                return []
        if self.active_place_sources:
            valid_sources = self.active_place_sources(subject, place)
            rows = [row for row in rows if valid_sources.intersection(json.loads(row['label_refs'] or '[]'))]
        owners = self.bound_face_owners(subject, sorted({row['face'] for row in rows}))
        grouped, result = {}, []
        for row in rows:
            if owners.get(row['face']) == row['person']:
                grouped.setdefault(row['person'], []).append(row)
        for person, visits in grouped.items():
            newest = visits[0]
            previous = [v for v in visits if v['visit'] != newest['visit']]
            earlier = next((v for v in previous if v['stream'] != newest['stream'] and v['day'] != newest['day']), None)
            if not earlier and previous:
                # A camera restart alone cannot turn one encounter into several.
                with self._transaction() as c:
                    stop = c.execute("""select max(e.revision) from situation_events e where e.subject_id=?
                        and e.revision between ? and ? and e.source=? and e.place_id not in ('',?) and
                        json_extract(e.field_details,'$."所处空间".support.space.label') != '' and
                        not exists(select 1 from situation_invalidations i where i.subject=e.subject_id
                            and i.revision=e.revision and i.field=?)""", (subject,previous[-1]['revision']+1,
                            newest['revision']-1,space.VISUAL_SOURCE,place,SPATIAL_SCOPE)).fetchone()[0]
                earlier = next((v for v in previous if v['revision'] < (stop or 0)), None)
            if not earlier:
                continue
            profile = self.profiles.get(person)
            if not profile or profile.status != 'confirmed':
                continue
            result.append(dict(scope='place', scope_key=place, kind='historical_presence',
                content=f'以往多次在这里见过{profile.label}。本轮在场者和说话者另依当下证据判断。',
                revision=newest['revision'],person_ids=[person],place_ids=[place],
                source_refs=[dict(revision=v['revision'],process_id=v['process_id'],source=space.VISUAL_SOURCE,
                    source_id=v['source_id'],fields=[SPATIAL_SCOPE],evidence=[v['source_id'],v['frame']])
                    for v in (earlier,newest)]))
            if len(result) == limit:
                break
        return result

    def latest_place_statement(self, subject, place):
        """A confirmed name is inspectable while its experience review is queued."""
        with self._transaction() as c:
            row = c.execute("""select e.source, f.value from situation_events e, json_each(e.field_details) f
                where e.subject_id=? and e.place_id=? and e.source in ('spoken_place','place_statement')
                and e.status in ('applied','partial','started') and f.key in (?, '地点陈述')
                and json_extract(f.value,'$.value') is not null and not coalesce(json_extract(f.value,'$.historical_only'),0)
                and e.source_id in (select value from json_each(f.value,'$.evidence'))
                and not exists(select 1 from situation_invalidations i where i.subject=e.subject_id
                    and i.revision=e.revision and i.field=f.key) order by e.revision desc limit 1""",
                (subject,place,SPATIAL_SCOPE)).fetchone()
        if row:
            detail = json.loads(row['value'])
            return detail['support'].get('reason') if row['source'] == 'spoken_place' else detail['value']

    def witnessed_place(self, subject, place):
        """Retrieve the latest directly supported observation or testimony for this place."""
        with self._transaction() as c:
            row = c.execute("""select e.* from witnessed_place_experiences w join situation_events e
                on w.event_id=e.event_id where w.subject=? and w.place=? and not exists(
                select 1 from situation_invalidations i where i.subject=e.subject_id
                and i.revision=e.revision and i.field=?)""", (subject,place,SPATIAL_SCOPE)).fetchone()
            # The original utterance can establish the name independently of a photo.
            report = c.execute("""select e.revision,e.process_id,e.source_id,f.key as field,f.value as detail
                from situation_events e, json_each(e.field_details) f
                where e.subject_id=? and e.place_id=? and e.source='place_statement'
                and f.key in (?, '地点陈述') and e.revision>? and e.status in ('applied','partial','started')
                and json_extract(f.value,'$.value') is not null and not coalesce(json_extract(f.value,'$.historical_only'),0)
                and e.source_id in (select value from json_each(f.value,'$.evidence'))
                and not exists(select 1 from situation_invalidations i where i.subject=e.subject_id
                  and i.revision=e.revision and i.field=f.key) order by e.revision desc limit 1""",
                (subject,place,SPATIAL_SCOPE,row['revision'] if row else 0)).fetchone()
            if report:
                value = json.loads(report['detail'])['value']
                return {'scope':'place','scope_key':place,'content':'当时的地点陈述：' + value,
                        'revision':report['revision'], 'kind':'observation', 'person_ids':[], 'place_ids':[place],
                        'source_refs':[{'revision':report['revision'],'process_id':report['process_id'],
                            'source':'place_statement','source_id':report['source_id'],'fields':[report['field']],
                            'evidence':[report['source_id']]}]}
        if row:
            field = json.loads(row['field_details'])[SPATIAL_SCOPE]
            # Store model interpretations separately. Only the observed layout, source and
            # explicitly grounded name belong to this immediate experience.
            witnessed = field['support']['space']
            content = '；'.join(dict.fromkeys(v['text'].rstrip('。；') for v in witnessed['views']))
            if witnessed.get('label'):
                content = witnessed['label'] + '。' + content
            return {'scope':'place','scope_key':place,'content':content,'revision':row['revision'],
                    'person_ids':[], 'place_ids':[place], 'kind':'observation',
                    'source_refs':[{'revision':row['revision'],'process_id':row['process_id'],
                                    'source_id':row['source_id'],'fields':[SPATIAL_SCOPE],
                                    'evidence':field['evidence']}]}

    MAX_PLACE_CONFIRMATION_ATTEMPTS = 3

    def pending_place_confirmation(self, subject, *, now=None):
        with self._transaction() as c:
            row = c.execute("""select place, revision from situation_place_confirmations
                where subject=? and retry_after<=? and retry_count<? order by revision limit 1""",
                (subject, time() if now is None else now, self.MAX_PLACE_CONFIRMATION_ATTEMPTS)).fetchone()
            return tuple(row) if row else None

    def defer_place_confirmation(self, subject, place, revision, until):
        with self._transaction(write=True) as c:
            c.execute("""update situation_place_confirmations set retry_after=?, retry_count=retry_count+1 where subject=? and place=? and revision=?""",
                      (until, subject, place, revision))

    def finish_place_confirmation(self, subject, place, revision):
        with self._transaction(write=True) as c:
            c.execute("""delete from situation_place_confirmations where subject=? and place=? and revision<=?""",
                      (subject, place, revision))

    def start_process(self, subject_id, **kwargs):
        return self.apply(self.propose(subject_id, start_new=True, changes=kwargs.pop('changes', {}), **kwargs))

    def end_process(self, subject_id, **kwargs):
        return self.apply(self.propose(subject_id, end=True, changes=kwargs.pop('changes', {}), **kwargs))

    @staticmethod
    def _scope(subject_id, process_id=None, person_id=None, place_id=None, *, applied_only=False):
        clauses = ['e.subject_id=?', _VISIBLE]
        args = [subject_id]
        if process_id is not None:
            clauses.append('e.process_id=?')
            args.append(process_id)
        scopes = [(k,v) for k,v in (('person',person_id),('place',place_id)) if v is not None]
        if scopes:
            legacy, old_args = [], []
            if person_id is not None:
                legacy.append("""exists(select 1 from situation_refs r where r.subject_id=e.subject_id
                    and r.kind='person' and r.reference=? and r.event_id=e.event_id)""")
                old_args.append(person_id)
            if place_id is not None:
                legacy.append('e.place_id=?')
                old_args.append(place_id)
            actual = """exists(select 1 from situation_field_members f where f.subject=e.subject_id
                and f.kind=? and f.reference=? and f.event_id=e.event_id"""
            if applied_only:
                actual += ' and f.field in (select key from json_each(e.changes))'
            new_args = list(scopes[0])
            if len(scopes)>1:
                actual += """ and exists(select 1 from situation_field_members g where g.subject=e.subject_id
                    and g.kind=? and g.reference=? and g.event_id=f.event_id and g.field=f.field)"""
                new_args.extend(scopes[1])
            clauses.append('((e.granular=0 and ' + ' and '.join(legacy) + ') or (e.granular=1 and ' + actual + ')))')
            args.extend((*old_args,*new_args))
        return clauses, args

    def history(self, subject_id, *, process_id=None, person_id=None, place_id=None, limit=50, before_revision=None):
        """Newest changes first. Pass the last revision as the exclusive cursor."""
        clauses, args = self._scope(subject_id,process_id,person_id,place_id)
        if before_revision is not None:
            clauses.append('e.revision<?')
            args.append(before_revision)
        with self._transaction() as c:
            rows = c.execute('select e.* from situation_events e where ' + ' and '.join(clauses)
                             + ' order by e.revision desc limit ?', (*args,max(0,limit)))
            return [_event(row,person_id,place_id) for row in rows]

    def sample(self, subject_id, *, process_id=None, person_id=None, place_id=None, through_revision=None, limit=12,
               include_latest_spatial=False):
        """Sample field changes across the whole history, oldest first. A limit of one returns the latest."""
        clauses, args = self._scope(subject_id,process_id,person_id,place_id,applied_only=True)
        clauses.append("e.changes!='{}'")
        if through_revision is not None:
            clauses.append('e.revision<=?')
            args.append(through_revision)
        scope = ' from situation_events e where ' + ' and '.join(clauses)
        with self._transaction() as c:
            total = c.execute('select count(*)' + scope, args).fetchone()[0]
            count = min(max(0,limit),total)
            if not count:
                return {'rows':[], 'total':total}
            positions = ([total] if count == 1 else
                         [1 + i*(total-1)//(count-1) for i in range(count)])
            rows = c.execute('with ranked as (select e.event_id,row_number() over(order by revision) as n'
                + scope + ') select e.* from ranked join situation_events e using(event_id) '
                'where n in (select value from json_each(?)) order by n', (*args,_json(positions)))
            sampled = [_event(row,person_id,place_id) for row in rows]
            if include_latest_spatial and 2 < count < total:
                # A passage through a place can have many more social updates than spatial ones.
                # Resolve the latest spatial change inside this scope, including withdrawals.
                spatial = " and exists(select 1 from json_each(e.changes) j where j.key=?)"
                spatial_args = [*args, SPATIAL_SCOPE]
                for kind, member in (('person',person_id),('place',place_id)):
                    if member is not None:
                        spatial += """ and (e.granular=0 or exists(select 1 from situation_field_members m
                            where m.event_id=e.event_id and m.kind=? and m.reference=? and m.field=?))"""
                        spatial_args.extend((kind,member,SPATIAL_SCOPE))
                row = c.execute('select e.*'+scope+spatial+' order by e.revision desc limit 1', spatial_args).fetchone()
                if row and row['revision'] not in {r['revision'] for r in sampled}:
                    target = _event(row,person_id,place_id)
                    withdrawn = c.execute('''select 1 from situation_invalidations
                        where subject=? and revision=? and field=? limit 1''',
                        (subject_id,target['revision'],SPATIAL_SCOPE)).fetchone()
                    if target['changes'].get(SPATIAL_SCOPE) and not withdrawn:
                        closest = min(range(1,count-1), key=lambda i:abs(sampled[i]['revision']-target['revision']))
                        sampled[closest] = target
                        sampled.sort(key=lambda item:item['revision'])
            return {'rows':sampled, 'total':total}

    def review_page(self, subject_id, *, after_revision, limit=12, **scope):
        """Consecutive scoped changes, including resolutions of earlier disputed evidence."""
        clauses, args = self._scope(subject_id, **scope)
        # A correction can change the owner. Wake the old archive as well as
        # the new one, but never give the old owner the new owner's material.
        owned = " and ".join(clauses)
        invalid_scope = owned.replace("e.", "prior.")
        where = owned
        query_args = list(args)
        if scope:
            query_args.extend(args)
            where = f"""(({owned}) OR EXISTS (
            SELECT 1 FROM situation_invalidations i JOIN situation_events prior
              ON prior.subject_id=i.subject AND prior.revision=i.revision
            WHERE i.subject=e.subject_id AND i.replaced_by=e.revision AND {invalid_scope}))"""
        with self._transaction() as c:
            rows = c.execute("SELECT e.* FROM situation_events e WHERE " + where
                             + " AND e.subject_id=? AND " + _VISIBLE
                             + " AND (e.changes!='{}' OR e.field_details!='{}') AND e.revision>?"
                             + " ORDER BY e.revision LIMIT ?", (*query_args,subject_id,after_revision,limit))
            result = []
            for row in rows:
                item = _event(row)
                invalid = []
                for prior in c.execute("""SELECT prior.*,i.field AS invalid_field
                        FROM situation_invalidations i JOIN situation_events prior
                        ON prior.subject_id=i.subject AND prior.revision=i.revision
                        WHERE i.subject=? AND i.replaced_by=?
                        AND (prior.field_details!='{}' OR prior.changes!='{}')""",
                        (subject_id,row['revision'])):
                    name = prior['invalid_field']
                    details = json.loads(prior['field_details'])
                    if name not in details and name not in json.loads(prior['changes']):
                        continue
                    detail = details.get(name,{})
                    invalid.append({'revision':prior['revision'],'field':name,'process_id':prior['process_id'],
                                    'person_ids':detail.get('person_ids',json.loads(prior['person_ids'])),
                                    'place_id':detail.get('place_id',prior['place_id'])})
                item['invalidations'] = invalid
                details = item['field_details']
                for name, detail in details.items():
                    if detail.get('historical_only'):
                        item['changes'][name] = detail['value']
                        item['previous'].setdefault(name, None)
                if row['granular'] and scope:
                    selected = {name: d for name, d in details.items()
                                if (not scope.get('person_id') or scope['person_id'] in d['person_ids'])
                                and (not scope.get('place_id') or scope['place_id'] == d['place_id'])}
                    item = _project(item, selected)
                if ((scope.get('process_id') and scope['process_id'] != item['process_id']) or
                    (scope.get('person_id') and scope['person_id'] not in item['person_ids']) or
                    (scope.get('place_id') and scope['place_id'] not in item['place_ids'])):
                    item['changes'] = {}
                result.append(item)
            return result

    def next_process(self, subject_id, *, after_revision):
        with self._transaction() as c:
            row = c.execute("select e.* from situation_events e where e.subject_id=? and e.revision>? and "
                            + _VISIBLE + " and e.changes!='{}' order by e.revision limit 1",
                            (subject_id,after_revision)).fetchone()
            return _event(row) if row else None

    def for_sources(self, subject_id, source_ids, *, at=None, known_by=None, limit=8, person_id=None, place_id=None):
        """Exact source/evidence links. at bounds occurrence, known_by independently bounds actual recording."""
        ids = _ids(source_ids)
        if not ids:
            return []
        at = _timestamp(at) if at is not None else None
        known_by = _timestamp(known_by) if known_by is not None else None
        with self._transaction() as c:
            # Determine the relevant occurrence time before applying LIMIT. One
            # late field in a large batch must not reorder an earlier unrelated field.
            rows = c.execute("""with linked as (
                select e.*,exists(select 1 from json_each(e.field_details) d, json_each(d.value,'$.evidence') t
                    where t.value in (select value from json_each(:ids))) as specific
                from situation_events e where subject_id=:subject and changes!='{}' and """ + _VISIBLE + """
                and (:known is null or recorded_at<=:known) and event_id in (
                    select event_id from situation_refs where subject_id=:subject and kind='source'
                    and reference in (select value from json_each(:ids)))),
                matched as (select *,case when field_details='{}' then occurred_at else
                    (select max(json_extract(d.value,'$.occurred_at')) from json_each(field_details) d
                    where coalesce(json_extract(d.value,'$.historical_only'),0)=0 and
                    (:at is null or json_extract(d.value,'$.occurred_at')<=:at)
                    and (granular=0 or :person is null or :person in (select value from json_each(d.value,'$.person_ids')))
                    and (granular=0 or :place is null or json_extract(d.value,'$.place_id')=:place)
                    and ((not specific and (source_id in (select value from json_each(:ids)) or
                        exists(select 1 from json_each(event_refs) a where a.value in (select value from json_each(:ids)))))
                        or exists(select 1 from json_each(d.value,'$.evidence') a where a.value in (select value from json_each(:ids)))))
                    end as relevant_at from linked
                    where granular=1 or ((:person is null or :person in (select value from json_each(person_ids)))
                                          and (:place is null or place_id=:place)))
                select * from matched where relevant_at is not null and (:at is null or relevant_at<=:at)
                order by relevant_at desc,revision desc limit :limit""",
                dict(subject=subject_id,ids=_json(ids),at=at,known=known_by,limit=max(0,limit),person=person_id,place=place_id))
            result = []
            for row in rows:
                item = _event(row)
                if item['field_details']:
                    shared = set(json.loads(row['event_refs']))
                    whole_event = not row['specific'] and (item['source_id'] in ids or bool(shared.intersection(ids)))
                    details = {k:d for k,d in item['field_details'].items()
                               if not d.get('historical_only') and (whole_event or set(d['evidence']).intersection(ids))
                               and (at is None or d['occurred_at'] <= at)
                               and (not row['granular'] or person_id is None or person_id in d.get('person_ids',()))
                               and (not row['granular'] or place_id is None or place_id == d.get('place_id'))}
                    if row['granular']:
                        _project(item,details,sorted(shared))
                    else:  # Historical rows knew only the participants of the whole event.
                        people,places,place = item['person_ids'],item['place_ids'],item['place_id']
                        _project(item,details,sorted(shared))
                        item.update(person_ids=people,place_ids=places,place_id=place)
                item['matched_sources'] = [ref for ref in ids if ref == item['source_id'] or ref in item['evidence']]
                item['known_at_cutoff'] = None if at is None else item['recorded_at'] <= at
                result.append(item)
            return result
