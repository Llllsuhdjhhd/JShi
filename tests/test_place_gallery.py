"""Coverage, repetition and ownership in isolated camera journals."""
from io import BytesIO

from PIL import Image, ImageDraw

from jshi.situation import field_journal as journal, place_admission, place_gallery, place_recall
from jshi.situation import place_view_audit as audit
from tests.test_place_reference_growth import active, confirm, observe, room, store, SUBJECT


def camera(exposure=0, *, opened=False, foreground=0, x=25, flipped=False):
    picture = Image.new('L', (320, 240), 70 + exposure)
    draw = ImageDraw.Draw(picture)
    draw.rectangle((x, 15, x + 75, 222), fill=170+exposure, outline=220+exposure, width=5)
    draw.rectangle((242, 103, 252, 122), fill=205+exposure)
    if opened:
        draw.rectangle((x+6, 22, x+28, 211), fill=25+exposure)
    if foreground:
        draw.rectangle((115, 52, 203, 217), fill=foreground)
    if flipped:
        picture = picture.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    out = BytesIO()
    picture.save(out, 'PNG')
    return out.getvalue()


def add(db, ident, profile, pixels, box=None):
    frame = f'private-frame-{ident}'
    observe(db, ident, color=None, extra={'tracks':[{'box':box}]} if box else {})
    journal.save_pixels(db, SUBJECT, {frame:pixels})
    confirm(db, ident, profile, statement=ident+1)
    return frame


def test_camera_burst_keeps_raw_frames_but_not_duplicate_references_or_signature_changes(store):
    with store._transaction(write=True) as db:
        profile = room(db)
        first = add(db, 1, profile, camera())
        before = place_recall._references(db, SUBJECT, 's', 3, False)[-1]
        for i in range(1, 21):
            last = add(db, 1+2*i, profile, camera(i))
        assert active(db) == {(profile, first)}
        assert db.execute("select count(*) from field_place_views").fetchone()[0] == 1
        assert db.execute("select count(*) from field_frames").fetchone()[0] == 21
        # A new angle belongs even when its global appearance barely changes.
        assert before == place_recall._references(db, SUBJECT, 's', 3, False)[-1]
        opened = add(db, 45, profile, camera(opened=True))
        assert active(db) == {(profile, first), (profile, opened)}
        db.execute('delete from field_frames where frame=?', (first,))
        place_admission.supplement(db, SUBJECT, profile, [41])
        assert active(db) == {(profile, last), (profile, opened)}


def test_person_movement_is_not_a_new_view_but_revealed_background_can_be(store):
    with store._transaction(write=True) as db:
        profile = room(db)
        box = (.30, .12, .70, 1)
        covered = add(db, 1, profile, camera(foreground=13), box)
        add(db, 3, profile, camera(foreground=234), box)
        add(db, 5, profile, camera(opened=True), (0, 0, 1, 1))
        assert active(db) == {(profile, covered)}
        clear = add(db, 7, profile, camera())
        assert active(db) == {(profile, covered), (profile, clear)}


def test_skipped_duplicate_remains_attributed_and_cannot_be_reimported_as_another_room(store):
    with store._transaction(write=True) as db:
        a, b = room(db), room(db, 'living')
        first = add(db, 1, a, camera())
        duplicate = add(db, 3, a, camera(2))
        assert active(db) == {(a, first)}
        add(db, 5, b, camera(2))
        assert active(db) == {(a, first)}
        assert place_recall.image(db, SUBJECT, duplicate)


def test_new_distinct_angle_displaces_a_crowded_one_without_losing_the_old_picture(store):
    with store._transaction(write=True) as db:
        profile, peer = room(db), room(db, 'living')
        peer_ref = add(db, 1, peer, camera(opened=True, flipped=True))
        for n in range(place_gallery.VIEW_LIMIT):
            add(db, 3+2*n, profile, camera(x=4+6*n))
        before = active(db)
        assert len(before) == 1 + place_gallery.VIEW_LIMIT
        blank = BytesIO()
        Image.new('L', (320, 240), 0).save(blank, 'PNG')
        add(db, 99, profile, blank.getvalue())
        assert active(db) == before
        new = add(db, 101, profile, camera(flipped=True))
        chosen = active(db)
        assert (profile, new) in chosen and (peer, peer_ref) in chosen
        assert len(chosen) == len(before)
        (_, old), = before - chosen
        assert place_recall.image(db, SUBJECT, old)
        assert audit.audit(db, SUBJECT)['excluded'] == 1
        assert set(place_admission._frame_owners(db, SUBJECT, old)) == {(profile, old)}


def test_legacy_snapshot_preserves_distinct_angles_and_compacts_only_at_initialization(store, monkeypatch):
    with store._transaction(write=True) as db:
        profile = room(db)
        for n in range(60):
            frame = f'old-{n:03}'
            journal.save_pixels(db, SUBJECT, {frame:camera(n%12, flipped=n==59)})
            place_recall.remember(db, profile, SUBJECT, [
                dict(source='慢看', text='', meta=journal.pack(dict(sample_frame=frame)))])
        db.execute("drop table field_place_spare_views")
        before = db.total_changes
        selected = active(db)
        assert db.total_changes == before and len(selected) == place_gallery.VIEW_LIMIT
        assert (profile, 'old-059') in selected
        audit.initialize(db)
        monkeypatch.setattr(place_gallery, 'overflow', lambda *a: (_ for _ in ()).throw(AssertionError()))
        assert active(db) == selected
        assert len(list(audit.references(db, SUBJECT))) == place_gallery.VIEW_LIMIT
        stats = audit.audit(db, SUBJECT)
        assert stats['references'] == 60 and stats['excluded'] == 60 - place_gallery.VIEW_LIMIT
        assert db.execute("select count(*) from field_frames").fetchone()[0] == 60
        frame = db.execute("select frame from field_place_spare_views limit 1").fetchone()[0]
        peer = room(db, 'living')
        place_recall.remember(db, peer, SUBJECT, [
            dict(source='慢看', text='', meta=journal.pack(dict(sample_frame=frame)))])
        assert active(db) == selected
        conflict = [v for v in audit.references(db, SUBJECT) if v['frame'] == frame]
        assert len(conflict) == 2 and all('conflicting_owners' in v['reasons'] for v in conflict)
