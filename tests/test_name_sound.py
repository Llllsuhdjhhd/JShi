import pytest

from jshi.recognition.name_sound import similar_spoken_name
from jshi.recognition.profile import ObjectProfile, ObjectProfileRepository


@pytest.mark.parametrize(("existing", "incoming"), [
    ("陆信", "陆兴"), ("陆信", "路欣"), ("章丽", "张利"), ("安子", "安智"),
    ("陆信", "陸信"), ("lux", "ＬＵＸ"), ("陆Alex", "陆alex"),
])
def test_possible_spoken_variants(existing, incoming):
    assert similar_spoken_name(existing, incoming)
    assert similar_spoken_name(incoming, existing)


@pytest.mark.parametrize(("existing", "incoming"), [
    ("陆信", "李明"), ("林安", "李安"), ("陆信", "小陆"), ("陆信", "小陆信"),
    ("林信", "凌兴"), ("信", "兴"), ("吕宁", "鲁宁"),
    ("陆Xin", "陆兴"), ("lux", "Luke"), ("", ""), ("  ", " "), ("?", "?"),
])
def test_names_without_a_supported_sound_match(existing, incoming):
    assert not similar_spoken_name(existing, incoming)
    assert not similar_spoken_name(incoming, existing)


def test_similar_names_can_belong_to_two_distinct_people(tmp_path):
    profiles = ObjectProfileRepository(tmp_path / "profiles.sqlite")
    first = profiles.create(ObjectProfile("a", "陆信"))
    second = profiles.create(ObjectProfile("b", "陆兴"))

    assert similar_spoken_name(first.label, second.label)
    assert [p.object_id for p in profiles.find_by_names("陆信")] == ["a"]
    assert [p.object_id for p in profiles.find_by_names("陆兴")] == ["b"]
