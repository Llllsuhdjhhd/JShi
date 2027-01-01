from jshi.voice.transcripts import TranscriptAssembler
from jshi.voice.cloud_alignment import align_words
from jshi.voice.contracts import SpeechSegment


def test_provider_words_allow_two_speakers_in_one_utterance():
    assembler=TranscriptAssembler()
    rows=assembler.accept({'result':{'utterances':[{
        'text':'还想说两句？别说了，睡了。','start_time':0,'end_time':3000,'definite':True,
        'words':[{'text':'还想说两句？','start_time':0,'end_time':1500},
                 {'text':'别说了，睡了。','start_time':1500,'end_time':3000}],
        'additions':{'speaker_id':'one-provider-track'}}]}})
    assert len(rows)==1 and len(rows[0].words)==2
    parts=align_words(rows[0],(SpeechSegment([], 'a',0,1500),SpeechSegment([], 'b',1500,3000)))
    assert [p.track_id for p in parts]==['a','b']
    assert ''.join(p.text for p in parts)==rows[0].text


def test_invalid_word_times_are_not_invented():
    rows=TranscriptAssembler().accept({'result':{'utterances':[{
        'text':'你好','start_time':0,'end_time':1000,'definite':True,
        'words':[{'text':'你好','start_time':-1,'end_time':1000}]}]}})
    assert rows[0].words==()


def test_punctuation_omitted_from_tokens_preserves_exact_text():
    from jshi.voice.contracts import Transcript, TimedWord
    row=Transcript('你好，睡了。','a',0,2000,True,words=(
        TimedWord('你好',0,900),TimedWord('睡了',1000,2000)))
    parts=align_words(row,(SpeechSegment([], 'a',0,950),SpeechSegment([], 'b',1000,2000)))
    assert len(parts)==2
    assert ''.join(p.text for p in parts)==row.text
    assert [p.track_id for p in parts]==['a','b']


def test_untimed_spaces_do_not_discard_timed_words_or_hide_speaker_switch():
    text = '接下来介绍 Open Air 计划。先走了。'
    words = [
        {'text': '接下来介绍', 'start_time': 0, 'end_time': 800},
        {'text': ' ', 'start_time': -1, 'end_time': -1},
        {'text': 'Open', 'start_time': 900, 'end_time': 1300},
        {'text': ' ', 'start_time': -1, 'end_time': -1},
        {'text': 'Air', 'start_time': 1400, 'end_time': 1800},
        {'text': ' ', 'start_time': -1, 'end_time': -1},
        {'text': '计划', 'start_time': 1900, 'end_time': 2100},
        {'text': '先走了', 'start_time': 2400, 'end_time': 2950},
    ]
    utterance = dict(start_time=0, end_time=3000, definite=True, speaker_id='0',
                     text=text, words=words)
    row, = TranscriptAssembler().accept({'result': {'utterances': [utterance]}})
    assert row.text == text
    assert [(w.text, w.start_ms, w.end_ms) for w in row.words] == [
        ('接下来介绍', 0, 800), ('Open', 900, 1300), ('Air', 1400, 1800),
        ('计划', 1900, 2100), ('先走了', 2400, 2950)]
    parts = align_words(row, (SpeechSegment([], 'a', 0, 2100), SpeechSegment([], 'b', 2300, 3000)))
    assert [p.track_id for p in parts] == ['a', 'b']
    assert ''.join(p.text for p in parts) == text
    assert words[1] == {'text': ' ', 'start_time': -1, 'end_time': -1}


def test_spaces_in_word_only_final_preserve_text_without_becoming_audio():
    gap = {'text': ' ', 'start_time': -1, 'end_time': -1}
    words = [gap, {'text': '播放', 'start_time': 0, 'end_time': 300}, gap,
             {'text': 'Jazz', 'start_time': 450, 'end_time': 700}, gap]
    final = dict(start_time=0, end_time=1000, definite=True, words=words)
    def parse(**changes):
        return TranscriptAssembler().accept({'result': {'utterances': [{**final, **changes}]}})

    row, = parse()
    assert row.text == '播放 Jazz'
    assert [w.text for w in row.words] == ['播放', 'Jazz']
    assert not parse(words=[gap])
    assert not parse(definite=False)
    for invalid in [dict(gap, text='歌'), dict(gap, text=None),
                    {'text': '歌', 'start_time': 200, 'end_time': 250}]:
        malformed = words[:3] + [invalid] + words[3:]
        assert not parse(words=malformed)
        original, = parse(text='播放歌曲。', words=malformed)
        assert original.text == '播放歌曲。' and not original.words
