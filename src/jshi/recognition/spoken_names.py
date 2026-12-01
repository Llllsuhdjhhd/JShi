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
