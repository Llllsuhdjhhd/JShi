"""从每个范围连续消费环境场修订，保留可复核的处置结果。"""
from datetime import datetime, timezone
import re

from jshi.core.params import reflection_param
from jshi.skill.base import SkillError
from .memory_store import dump
from . import experience_updates as updates

FILTER = {"journey": "process_id", "place": "place_id", "person": "person_id"}
LABEL = {"journey": "行程或连续过程", "place": "地点", "person": "人物", "self": "匠石自身"}
TASK = {"journey": "按经历的先后提炼下次仍有用的认识。有空间依据时，回顾我怎样弄清所处位置、周围布局或移动中的变化。地点尚未命名，也可以记下这段过程中已熟悉的空间特征。有独立依据的空间收获单独成条。人物称呼按当时已知的程度讲述。若经验正文写入具体人名，所引每一条 sources 的「本段已确认的人物」都须包含该人，否则不要写实名或拆成两条。",
        "place": "提炼再次置身此处值得知道的事：空间怎样使用，有谁在这里活动，人们怎样合作，哪些安排、路线或重要变化影响下次行动。人物和地点都须有同段归属，区分某次遇见与经常如此。判断 impact 时用所引材料说清发生了什么后果，例如通道受阻后改了路线。一次入镜的衣着、姿态、身边物品或门的开合，若只说明当时看到了什么，就合并为 skip。多帧看到同一件事仍是一次经历。若经验正文写入具体人名，所引每一条 sources 的「本段已确认的人物」都须包含该人；引用「未提供实名归属」的 E 时，即使其原文提到人名，该条正文也不得写实名，请把纯空间特征与含实名的人物在场经验拆成两条。",
        "self": "只回顾我自己的判断和行动。写清我在什么条件下容易怎样判断，发生了什么后果，下次可怎样处理，什么例外会改变做法。区分偶发失误与稳定习惯。提炼可跨交谈对象使用的认识，去掉具体人物、私密事项、时间和地点细节；离开这些细节就不成立的，选 skip。",
        "person": "提炼我逐渐怎样认识这个人：共同经历、关系、在意的事、表达方式、默契、边界、怎样合作、何时需要重新确认。保留本人介绍和例外的适用条件。用新依据补充、质疑、修正或撤回旧经验。"}


def _membership(row):
    yield "journey", row["process_id"]
    for old in row.get("invalidations", ()):
        yield from _membership(old)
    for place in row.get("place_ids", (row["place_id"],)):
        if place:
            yield "place", place
    for person in row["person_ids"]:
        yield "person", person


def _person_attribution_supported(scope, key, content, cited, profiles, people):
    """A scoped synthesis may not retrospectively name someone in an anonymous source."""
    if profiles is None or scope == "person":
        return True
    from jshi.vision.scene import place_name
    if scope == "place":
        content = content.replace(place_name(key), '')
    for person in people:
        profile = profiles.get(person)
        if not profile:
            continue
        names = {profile.label, *getattr(profile, 'aliases', ())}
        for name in filter(None, names):
            pattern = re.escape(name)
            if name.isascii():
                pattern = r'(?<![a-z0-9_])' + pattern + r'(?![a-z0-9_])'
            if re.search(pattern, content, re.IGNORECASE) and (
                    any(person not in row["person_ids"] or scope == "place" and row["place_id"] != key for row in cited)):
                return False
    return True


def _observations(rows):
    observations = []
    for row in rows:
        for field, value in row['changes'].items():
            detail = row['field_details'].get(field, {})
            spatial = detail.get('support',{}).get('space',{})
            evidence = detail.get('evidence',row['evidence']) or [row['source_id']]
            # A frame can be described more than once. Keep all raw references
            # for audit, but count the underlying frames as independent material.
            roots = evidence
            if row['source'] == 'visual_space' and spatial:
                views = list(spatial.get('views',()))
                views += [spatial.get('latest',{}),spatial.get('pending',{})]
                frames = [v['refs'][-1] for v in views if v.get('refs')]
                if frames:
                    roots = list(dict.fromkeys(frames))
            observations.append(dict(row, changes={field:value},support_roots=roots,
                kind=detail.get('kind'), basis=detail.get('reason'),
                person_ids=detail.get('person_ids',row['person_ids']),
                place_id=detail.get('place_id',row['place_id']),
                evidence=evidence,
                witnessed=bool((detail.get('support',{}).get('space') or {}).get('comparison_refs')),
                named_here=(bool(value) and row['source'] in ('place_statement','spoken_place') and
                            field in ('地点陈述','所处空间') and row['source_id'] in detail.get('evidence',row['evidence']) and
                            bool(detail.get('place_id',row['place_id']))),
                live=detail.get('live', False), historical=detail.get('historical_only',False),
                occurred_at=detail.get('occurred_at',row['occurred_at'])))
    return observations


def _reference(row):
    return {k:row[k] for k in ('revision','process_id','source','source_id','evidence','occurred_at','person_ids','place_id')} | {
        'fields':list(row['changes']), 'support_roots':row.get('support_roots',row['evidence']),
        **({'dependencies':row['dependencies']} if row.get('dependencies') else {})}


def _materials(rows, scope, key, profiles, archive, *, portrait=None):
    from jshi.vision.scene import place_name
    def person_name(pid):
        profile = profiles.get(pid) if profiles is not None else None
        return profile.label if profile else ''
    label = place_name(key) if scope == 'place' else person_name(key) if scope == 'person' else ''
    payload = {'回顾范围':' · '.join(filter(None,(LABEL[scope],label))),
               '本轮任务':TASK[scope], '过程材料':[], '旧经验':{}}
    if portrait:
        payload['本版人物经验（供对照）'] = portrait
    batch_people = {p for r in rows for p in r['person_ids']}
    place_label = place_name(key) if scope == 'place' else ''
    def mentions_batch_person(changes):
        if profiles is None or not batch_people:
            return False
        text = dump(changes)
        if place_label:
            text = text.replace(place_label, '')
        for person in batch_people:
            profile = profiles.get(person)
            if not profile:
                continue
            for name in filter(None, (profile.label, *getattr(profile, 'aliases', ()))):
                pattern = re.escape(name)
                if name.isascii():
                    pattern = r'(?<![a-z0-9_])' + pattern + r'(?![a-z0-9_])'
                if re.search(pattern, text, re.IGNORECASE):
                    return True
        return False
    references = {}
    for row in rows:
        code = f'E{len(references)+1}'
        references[code] = row
        entry = {'材料':code,'发生':datetime.fromtimestamp(row['occurred_at'],timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
                 '更新':row['changes'], '性质':'历史复核' if row['historical'] else '现场' if row['live'] else '过程认识'}
        if row.get('kind'):
            entry['认识类别'] = row['kind']
            if row['kind']=='判断' and row.get('basis'):
                entry['判断依据'] = row['basis']
        if row['source'] in ('portrait', 'reflection'):
            entry['整理于'] = entry.pop('发生')
            entry['性质'] = '据过往事件形成的可修订经验'
        if row['witnessed']:
            entry['地点依据'] = '本次停留有连续观察'
        if row['named_here']:
            entry['地点命名依据'] = '当事人在现场说明了此处的名称或归属'
        if scope in ('journey', 'place'):
            confirmed = list(filter(None,map(person_name,row['person_ids'])))
            if confirmed:
                entry['本段已确认的人物'] = confirmed
            elif mentions_batch_person(row['changes']):
                entry['本段已确认的人物'] = '未提供实名归属（引用本条时正文不得写实名，即使原文出现人名）'
            else:
                entry['本段已确认的人物'] = '未提供实名归属'
        if scope == 'journey':
            entry['本段已确认的地点'] = place_name(row['place_id']) or '未提供地点归属'
        payload['过程材料'].append(entry)
    # Prefer entries derived from this same field. The host keeps IDs and full provenance.
    fields = {field for row in rows for field in row['changes']}
    roots = {code:updates.sources([_reference(row)]) for code,row in references.items()}
    def related(old):
        prior = updates.sources(old['source_refs'])
        return (any(prior.intersection(group) for group in roots.values()),
                any(fields.intersection(r.get('fields',())) for r in old['source_refs'] if isinstance(r,dict)))
    targets = {}
    for old in sorted(archive.values(),key=related,reverse=True):
        code = f'A{len(targets)+1}'
        payload['旧经验'][code] = (old['content'] if not old.get('invalid') else {'已失效待纠正':old['content']})
        prior = updates.sources(old['source_refs'])
        linked = [entry for entry in payload['过程材料'] if roots[entry['材料']].intersection(prior)]
        for entry in linked:
            entry.setdefault('与旧经验有同源依据', []).append(code)
        if len(dump(payload)) > int(reflection_param('REFLECTION_CONTEXT_CHARS')):
            del payload['旧经验'][code]
            for entry in linked:
                entry['与旧经验有同源依据'].pop()
                if not entry['与旧经验有同源依据']:
                    del entry['与旧经验有同源依据']
            continue
        targets[code] = old
    return payload, references, targets


def _decisions(answer, refs, targets, scope, key, profiles):
    result, covered, touched = [], set(), set()
    people = {p for row in refs.values() for p in row['person_ids']}
    from jshi.vision.scene import place_name
    places = {place_name(r['place_id']) for r in refs.values() if r['place_id']}
    for item in answer['operations']:
        if not isinstance(item, dict):
            raise SkillError('经验处置应为一条操作')
        op, target, effect = (item.get(k) for k in ('op','target','effect'))
        codes, content = item.get('sources'), item.get('content')
        value, reason = item.get('value'), item.get('reason')
        if (op in ('add', 'skip') and effect == 'none' and isinstance(target, str)
                and target in refs and isinstance(codes, list) and target in codes):
            target = ''
        if (value == 'temporary' and effect in (None, 'none') and
                (op == 'add' and target == '' or op in ('merge','revise') and isinstance(target, str)
                 and target in targets and not targets[target].get('invalid'))):
            # An explicitly temporary finding cannot add to or revise the archive.
            # Treat it only as a disposition of the cited evidence.
            op, target, effect = 'skip', '', 'none'
        if op == 'skip' and effect == 'none' and isinstance(target, str) and (not target or target in targets):
            # A citation of a visible old entry on an explicit skip is explanatory.
            # An empty skip covers no evidence. The page-wide coverage check below
            # still requires a real decision for every supplied observation.
            target = ''
            if codes == []:
                continue
        if (value not in ('temporary','impact','reusable') or not isinstance(reason,str) or not reason.strip()
                or op not in ('add','merge','revise','withdraw','skip') or not isinstance(content,str) or not content.strip()
                or not isinstance(codes,list) or not codes or any(not isinstance(c, str) or c not in refs for c in codes)
                or not isinstance(target, str) or (target not in targets if op in ('merge','revise','withdraw') else target != '')
                or (effect not in ('changed','mistaken') if op in ('revise','withdraw') else effect != 'none')
                or (target and target in touched)):
            raise SkillError('经验操作、旧条目或依据无效')
        if target and targets[target].get('invalid') and (
                op not in ('revise','withdraw') or effect != 'mistaken'):
            raise SkillError('旧经验已失效，只能据新修订纠正或撤回')
        cited = [refs[c] for c in dict.fromkeys(codes)]
        covered.update(codes)
        if target:
            touched.add(target)
        if op not in ('withdraw','skip'):
            if (not _person_attribution_supported(scope,key,content,cited,profiles,people)
                    or any(name in content and any(place_name(r['place_id']) != name for r in cited) for name in places)):
                raise SkillError('经验归属缺少同段证据')
            if any(None in r['changes'].values() for r in cited):
                raise SkillError('撤回的字段不能建立新事实')
            if all(r['historical'] for r in cited) or value == 'temporary' or (scope != 'journey' and all(r['live'] for r in cited)
                    and not (scope == 'place' and any(r['witnessed'] or r['named_here'] for r in cited))):
                # A live field alone has not been established as lasting.
                op, target, effect, content = 'skip', '', 'none', '仅有当前现场的观察'
        cues = item.get('cues', [])
        if (not isinstance(cues, list) or len(cues) > 6
                or any(not isinstance(cue, str) or not cue.strip() or len(cue) > 24 for cue in cues)):
            raise SkillError('经验适用情境应为至多六个简短说法')
        distinct = []
        if op == 'add':
            roots = updates.sources([_reference(row) for row in cited])
            same = {code for code,old in targets.items() if roots and roots <= updates.sources(old['source_refs'])}
            distinct = item.get('distinct_from', [])
            if not isinstance(distinct,list) or any(not isinstance(code,str) or code not in same for code in distinct):
                raise SkillError('新经验与同源旧项的对照无效')
            if same.difference(distinct) and all(targets[c]['content'] != content.strip() for c in same):
                op = 'skip'
                reason = '同源事件已经整理，本轮没有明确指出另一项新认识'
        old = targets.get(target) or {}
        if op == 'add':
            inherited = next((v for v in targets.values() if v.get('visit_id') and v['content']==content.strip()), None)
            if inherited:
                op, old = 'merge', inherited
        result.append(dict(op=op,value=value,reason=reason,content=content.strip(),effect=effect,target=old.get('content',''),
            expected_version=old.get('version'),expected_revision=old.get('revision'),
            **({'inherited':old} if old.get('visit_id') else {}),
            **({'distinct_from':[targets[c]['content'] for c in distinct]} if distinct else {}),
            **{k:item[k].strip() for k,n in [('brief',90),('essence',40)] if isinstance(item.get(k),str) and 0<len(item[k].strip())<=n},
            **({'cues':list(dict.fromkeys(cue.strip() for cue in cues))} if cues else {}),
            at=max(r['occurred_at'] for r in cited),source_refs=[_reference(r) for r in cited],
            person_ids=sorted({p for r in cited for p in r['person_ids']}),
            place_ids=sorted({r['place_id'] for r in cited if r['place_id']})))
    if covered != set(refs):
        raise SkillError('有修订尚未处置，保留作业')
    return result


def _withdrawals(archive, rows):
    invalid = {(x['revision'],x['field']): row for row in rows for x in row['invalidations']}
    retired, withdrawals = set(), []
    if not invalid:
        return retired, withdrawals
    for old in archive.values():
        correction = next((invalid[dep] for dep in updates.dependencies(old) if dep in invalid),None)
        if correction:
            retired.add(old['content'])
            withdrawals.append(dict(op='withdraw',invalidation=True,effect='mistaken',target=old['content'],
                expected_version=old['version'],expected_revision=old['revision'],
                at=correction['occurred_at'],content=old['content'],
                source_refs=[_reference(correction)],person_ids=[],place_ids=[]))
    return retired, withdrawals


def review(executor, subject, task):
    if 'external' in task:
        from . import person_review
        return person_review.review(executor, subject, task['external'])
    scope, key = task['scope'], task['key']
    if scope not in FILTER or not isinstance(key,str) or not key.strip():
        raise ValueError('回顾范围无效')
    owner = (subject,scope,key)
    store = executor.store
    situation = executor.process.situation
    with store.connect() as db:
        base = updates.checkpoint(db,owner)
        archive = updates.load_archive(db,owner)
        generation = updates.person_generation(db,owner)
    rows = situation.review_page(subject,after_revision=base,**{FILTER[scope]:key})
    profiles = getattr(executor.process,'profiles',None)
    while rows:
        withdrawn = situation.invalidated_fields(subject,[row['revision'] for row in rows])
        usable, skipped = [], []
        for row in _observations(rows):
            if set(row['changes']).intersection(withdrawn.get(row['revision'],())):
                skipped.append(dict(op='skip',content='原字段已失效',source_refs=[_reference(row)]))
            else:
                usable.append(row)
        retired, withdrawals = _withdrawals(archive, rows)
        visible = {k:dict(v,invalid=k in retired) for k,v in archive.items()
                   if v['revision'] <= rows[-1]['revision'] and
                   (k in retired or not store.invalid_experience(subject,v,situation=situation))}
        if scope == 'place':
            for old in store.inherited_place_experiences(subject,key,situation=situation):
                if old['name_revision'] <= rows[-1]['revision']:
                    visible.setdefault(old['content'],old)
        skipped.extend(withdrawals)
        payload, refs, targets = _materials(usable,scope,key,profiles,visible)
        if len(dump(payload)) <= int(reflection_param('REFLECTION_CONTEXT_CHARS')):
            break
        if len(rows) == 1:
            raise SkillError('单次修订超过回顾预算，保留作业')
        rows = rows[:max(1,len(rows)//2)]
    if not rows:
        return base
    revision = rows[-1]['revision']
    operations = skipped
    if refs:
        previous = getattr(executor,'_record_activity_id','')
        executor._record_activity_id = f'situation-review-{scope}-{key}-{revision}'
        try:
            answer = executor.ask('situation',subject,payload)
        finally:
            executor._record_activity_id = previous
        proposed = _decisions(answer,refs,targets,scope,key,profiles)
        handled = {item['target'] for item in proposed if item['op'] in ('revise','withdraw')}
        operations = [item for item in operations if not item.get('invalidation') or item['target'] not in handled]
        operations.extend(proposed)
    executor.checkpoint()
    return updates.commit(store,owner,base,revision,operations,generation=generation)


def pending_process(executor, subject, *, failures=None, now=None):
    from . import person_review
    if getattr(getattr(executor.process, 'vision', None), 'field_organizer', None):
        # P80-70 owns the live field. This lane only consumes accepted reflection.
        return person_review.pending(executor, subject, reflection_only=True, failures=failures, now=now)
    with executor.store.connect() as db:
        last = db.execute('select lane from experience_review_turn where subject=?', (subject,)).fetchone()
    if last and last[0] == 'scene':
        return (person_review.pending(executor, subject, failures=failures, now=now)
                or _pending_scene(executor, subject, failures=failures, now=now))
    return (_pending_scene(executor, subject, failures=failures, now=now)
            or person_review.pending(executor, subject, failures=failures, now=now))


def _pending_scene(executor, subject, *, failures=None, now=None):
    import time as _time
    stamp = _time.time() if now is None else now
    store = getattr(executor.process, "situation", None)
    if store is None:
        return None
    start = cursor = executor.store.situation_cursor(subject)
    advance_to = start
    blocked = False
    # Only advance past a row when ALL its overlapping scopes have been covered.
    # Review one scope per idle slot. A single rare stop in a long journey remains discoverable.
    for _ in range(24):
        page = store.review_page(subject, after_revision=cursor, limit=1)
        row = page[0] if page else None
        if not row:
            break
        all_covered = True
        with executor.store.connect() as db:
            for kind, key in dict.fromkeys(_membership(row)):
                covered = updates.checkpoint(db,(subject,kind,key))
                if covered < row["revision"]:
                    all_covered = False
                    if failures:
                        count, until = failures.get((subject, kind, key), (0, 0.0))
                        if count >= 3 or stamp < until:
                            continue
                    if advance_to > start:
                        executor.store.situation_cursor(subject, advance=advance_to)
                    return {"scope": kind, "key": key}
        cursor = row["revision"]
        if not all_covered:
            blocked = True
        elif not blocked:
            advance_to = cursor
    if advance_to > start:
        executor.store.situation_cursor(subject, advance=advance_to)
    return None
