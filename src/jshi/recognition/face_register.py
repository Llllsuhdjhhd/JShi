"""Read durable face ownership independently of names inferred in conversation."""
from contextlib import closing
from dataclasses import replace
import json
import re
import sqlite3


def profile_statuses(root, owners):
    path = root / 'subject.sqlite3'
    if not owners or not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("select 1 from sqlite_master where type='table' and name='object_profiles'").fetchone():
            return {}
        return dict(db.execute('select object_id,status from object_profiles where object_id in '
                               '(select value from json_each(?))', (json.dumps(sorted(owners)),)))


def read_faces(process, subject, *, owner='', references=()):
    faces = getattr(getattr(process, 'vision', None), 'faces', None)
    root = getattr(faces, 'root', process.repository.path.parent)
    return read_face_register(root, subject, owner=owner, references=references)


def read_face_register(root, subject, *, owner='', references=()):
    path = root / 'face_references.sqlite3'
    if not path.is_file() or not (owner or references):
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
        if owner:
            return dict(db.execute('select face,object_id from faces where subject=? and object_id=?', (subject, owner)))
        return dict(db.execute('select face,object_id from faces where subject=? '
                               'and face in (select value from json_each(?))',
                               (subject, json.dumps(list(references)))))


def ground_face_names(process, subject, request):
    from jshi.models.prompt import build_user
    refs = tuple(dict.fromkeys(re.findall(r'(?<![A-Za-z0-9_])F[1-9][0-9]{0,4}(?![A-Za-z0-9_])', build_user(request))))
    if not refs:
        return request
    try:
        records = read_faces(process, subject, references=refs[:32])
    except sqlite3.Error:
        note = '本次未能读取面孔登记。'
    else:
        if not records:
            return request
        lines = []
        for ref in refs:
            if ref not in records:
                continue
            profile = process.profiles.get(records[ref]) if records[ref] else None
            label = '姓名未关联'
            if profile and profile.status == 'confirmed':
                label = profile.label
            elif profile and profile.status == 'provisional':
                label = '待确认档案（' + profile.label + '）'
            lines.append(ref + '：' + label)
        note = '；'.join(lines) + '。'
    note = ('【面孔登记核对】\n' + note + '登记描述面孔与人物档案的对应关系，本轮是否在场另看同期采样。'
            '与登记不符的旧片场、人名自报和匠石先前的称呼只作待核线索。'
            '匹配旧照可以认出熟面孔。普通招呼直接接话，确实需要区分称呼时再问。')
    return replace(request, transport_context='\n\n'.join(filter(None, (request.transport_context, note))))
