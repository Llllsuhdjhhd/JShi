"""A place question is covered by completed playback, not by its review signal."""
from unittest.mock import Mock

import pytest

from tests.test_visual_arrival import space_arrival


@pytest.mark.parametrize('late', [False, True])
def test_unplayed_space_review_retries_after_cooldown_including_fresh_sample_fallback(space_arrival, late):
    deliver, wakes, conversation, arrival = space_arrival
    assert deliver(0) is None
    arrival._new_review_sample = Mock(return_value={'frame': 'fresh', 'captured': 1057.})
    review = deliver(40, lag=18 if late else 2)
    assert review and bool(review.review_anchor) == late
    assert wakes.claim(allow_timer=False) == (review,)
    assert not arrival.space_review.covered
    # A spoken question on a different topic cannot cover this place.
    conversation.interaction_feedback.played('other', 0, '今天过得怎么样？', ())
    assert deliver(70) is None and deliver(100) is None
    assert not arrival.space_review.covered
    assert deliver(146 if late else 129) is None
    retry = deliver(147 if late else 130)
    assert retry and '地点称呼' in retry.description
    assert not arrival.space_review.covered


def test_played_place_question_during_cooldown_covers_only_this_space(space_arrival):
    deliver, wakes, conversation, arrival = space_arrival
    assert deliver(0) is None
    signal = deliver(33)
    assert wakes.claim(allow_timer=False) == (signal,)
    assert not arrival.space_review.covered
    conversation.interaction_feedback.played('asked', 0, '你能告诉我这里是哪儿吗？', ())
    assert deliver(40) is None
    assert arrival.space_review.covered
    # Playback itself expires from the feedback window after two minutes.
    assert deliver(110) is None and deliver(165) is None
    assert not conversation.interaction_feedback.snapshot()['questions']
    assert arrival.space_review.covered
    assert deliver(170, scene='next', relation='new') is None
    assert not arrival.space_review.covered
    assert deliver(201, scene='next')


@pytest.mark.parametrize('late', [False, True])
def test_rejected_offer_does_not_delay_next_opportunity(space_arrival, monkeypatch, late):
    deliver, wakes, _, arrival = space_arrival
    assert deliver(0) is None
    arrival._new_review_sample = Mock(return_value={'frame': 'fresh', 'captured': 1057.})
    with monkeypatch.context() as patch:
        offer = Mock()
        patch.setattr(wakes, 'offer', offer)
        assert deliver(40, lag=18 if late else 2) is None
        offer.assert_called_once()
    assert not arrival.space_review.covered and not arrival.space_review.retry_at
    assert deliver(60)
