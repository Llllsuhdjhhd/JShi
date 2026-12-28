"""A self-introduction belongs to one utterance even before its speaker is known."""
import json


WRITTEN_OR_SPELLED = frozenset({
    'text_self_report', 'typed_correction', 'operator_written_confirmation',
    'spelling_confirmation', 'manual_annotation', 'manual_selection', 'manual_rename',
})

SCHEMA = """
    CREATE TABLE IF NOT EXISTS spoken_name_claims (
        subject TEXT NOT NULL, session TEXT NOT NULL, input_id TEXT NOT NULL,
        name TEXT NOT NULL, original_text TEXT NOT NULL, basis TEXT NOT NULL,
        person TEXT NOT NULL DEFAULT '', certainty TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL, PRIMARY KEY(subject, session, input_id)
    );
    CREATE INDEX IF NOT EXISTS spoken_names_by_person ON spoken_name_claims(person, certainty);
    CREATE TABLE IF NOT EXISTS spoken_spelling_holds (
        subject TEXT NOT NULL, session TEXT NOT NULL, input_id TEXT NOT NULL,
        established TEXT NOT NULL, needs_check INTEGER NOT NULL,
        PRIMARY KEY(subject,session,input_id)
    );
    CREATE VIEW IF NOT EXISTS usable_spoken_names AS
        SELECT c.* FROM spoken_name_claims c WHERE NOT EXISTS (
            SELECT 1 FROM spoken_spelling_holds h WHERE
            (h.subject,h.session,h.input_id)=(c.subject,c.session,c.input_id)
        );
"""


def disputed_operator_spelling(db, subject, person):
    """Recover a clarification missed when a self-report only amended a past observation.

    A written operator note can disagree with the person's later introduction.
    Require attribution, an independently recorded field interpretation and the
    original words. This can only open a question, never rename or link anyone.
    """
    latest = db.execute("""select name,at,basis from usable_spoken_names
        where subject=? and person=? and certainty='confirmed'
        and basis in ({}) order by at desc limit 1""".format(','.join('?' for _ in WRITTEN_OR_SPELLED)),
        (subject, person, *WRITTEN_OR_SPELLED)).fetchone()
    if not latest or latest[2] != 'operator_written_confirmation':
        return ()
    established, since, _ = latest
    if db.execute("""select count(*) from sqlite_master where type='table'
            and name in ('field_inputs','field_changes')""").fetchone()[0] != 2:
        return ()
    from .name_sound import similar_spoken_name
    from jshi.voice.jev import explicit_name
    rows = db.execute("""select session,captured,meta from field_inputs
        where subject=? and json_extract(meta,'$.speaker_object')=? and captured>?
          and source='交谈陈述' and done=1 and json_valid(meta)
          and json_extract(meta,'$.speaker_status')='confirmed'
        order by captured desc limit 32""", (subject, person, since))
    for session, at, raw in rows:
        meta = json.loads(raw)
        label = (meta.get('owners') or {}).get(person)
        words = meta.get('speaker_words') or ''
        if not label or not words:
            continue
        heard = explicit_name(words)
        if not heard or not similar_spoken_name(established, heard):
            continue
        if not db.execute("""select 1 from field_changes where subject=? and session=? and at=?
                and owner=? and kind='人物现况' and op in ('补记当时','新增','补充','修正')
                and instr(content,?)>0 limit 1""", (subject, session, at, label, heard)).fetchone():
            continue
        if heard == established:
            return ()
        if words.count(heard) >= 2:
            return established, heard
    return ()


def refresh_spellings(db, subject, person):
    """Project this person's claims; changing one attribution can change which spelling leads."""
    from .name_sound import similar_spoken_name

    claims = db.execute("""
        SELECT session,input_id,name,basis,certainty FROM spoken_name_claims
        WHERE subject=? AND person=? AND certainty IN ('confirmed','possible') ORDER BY at,rowid
        """, (subject,person)).fetchall()
    if not claims:
        return
    db.execute("""DELETE FROM spoken_spelling_holds WHERE subject=? AND (session,input_id) IN
               (SELECT session,input_id FROM spoken_name_claims WHERE subject=? AND person=?)""",
               (subject,subject,person))
    settled = {}
    def accept(name, *, verified):
        settled.setdefault(name.casefold(), (name, verified))

    # A spelled or typed answer can resolve an already-known voice's earlier transcriptions.
    written = [r for r in reversed(claims) if r[3] in WRITTEN_OR_SPELLED and r[4]=='confirmed']
    profile = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='object_profiles'").fetchone():
        profile = db.execute('SELECT label,aliases,source FROM object_profiles WHERE object_id=?', (person,)).fetchone()
    # First reconcile the most recent explicit spelling, then older speech, then possible speakers.
    stored = []
    if profile:
        label, aliases, source = profile
        basis = '' if source in ('voice_anonymous','voice_self_introduction') else 'manual_selection'
        stored = [(None,None,n,basis,'confirmed') for n in (label, *json.loads(aliases))
                  if not n.startswith('未命名访客')]
    ordered = [*written, *stored, *(r for r in claims if r[4]=='confirmed' and r[3] not in WRITTEN_OR_SPELLED),
               *(r for r in claims if r[4]=='possible')]
    holds = []
    for session, iid, name, basis, certainty in ordered:
        key = name.casefold()
        if key in settled:
            continue
        near = next(((candidate, verified) for candidate, verified in settled.values()
                     if similar_spoken_name(candidate, name)), None)
        if near:
            if session is not None:
                holds.append((subject,session,iid,near[0],int(not near[1])))
        else:
            accept(name, verified=basis in WRITTEN_OR_SPELLED and certainty=='confirmed')
    db.executemany('INSERT INTO spoken_spelling_holds VALUES(?,?,?,?,?)', holds)


def refresh_person_spellings(db, person):
    for subject, in db.execute('SELECT DISTINCT subject FROM spoken_name_claims WHERE person=?', (person,)).fetchall():
        refresh_spellings(db, subject, person)
