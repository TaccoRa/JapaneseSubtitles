from types import SimpleNamespace

import pytest

from model import dictionary_feedback as feedback


@pytest.fixture
def lookup_view(monkeypatch):
    workers = []
    monkeypatch.setattr(feedback.threading, 'Thread',
                        lambda target, **kwargs: SimpleNamespace(start=lambda: workers.append(target)))
    monkeypatch.setattr(feedback, 'dispatch_to_tk', lambda widget, callback: callback())
    view = SimpleNamespace(root=object(), _dictionary_lookup=lambda query: 'cat', shown=[])
    view._show_hover_layers = lambda region, layers: view.shown.append(region)
    return view, workers


@pytest.mark.parametrize('finish_before_display', [True, False])
def test_hover_uses_one_lookup_across_dwell_and_repeated_word(lookup_view, finish_before_display):
    view, workers = lookup_view
    first = dict(base='猫', char_start=0)
    second = dict(base='猫', char_start=3)
    layers = ('dictionary',)
    view._hover_active_region = first
    feedback.warm_dictionary_lookup(view, first)
    if finish_before_display:
        workers.pop()()
    assert view.shown == []
    first_text = feedback.dictionary_layer_text(view, first, layers)
    view._dictionary_result_target = None
    view._hover_active_region = second
    feedback.warm_dictionary_lookup(view, second)
    second_text = feedback.dictionary_layer_text(view, second, layers)
    if finish_before_display:
        assert first_text == second_text == '猫 — cat'
        assert not workers and not view.shown
    else:
        assert 'Looking up' in first_text and first_text == second_text
        assert len(workers) == 1
        workers.pop()()
        assert view.shown == [second]
        assert feedback.dictionary_layer_text(view, second, layers) == '猫 — cat'


def test_late_lookup_cannot_open_during_new_dwell_for_same_word(lookup_view):
    view, workers = lookup_view
    region = view._hover_active_region = dict(base='猫')
    feedback.dictionary_layer_text(view, region, ('dictionary',))
    view._dictionary_result_target = None
    feedback.warm_dictionary_lookup(view, region)
    assert len(workers) == 1
    workers.pop()()
    assert not view.shown
    assert feedback.dictionary_layer_text(view, region, ('dictionary',)) == '猫 — cat'


def test_requested_lookup_can_start_when_warmup_limit_is_reached(lookup_view):
    view, workers = lookup_view
    for word in ('猫', '犬', '鳥'):
        feedback.warm_dictionary_lookup(view, dict(base=word))
    assert len(workers) == 2
    region = view._hover_active_region = dict(base='鳥')
    feedback.dictionary_layer_text(view, region, ('dictionary',))
    assert len(workers) == 3


def test_warmed_error_can_retry_after_its_expiry(lookup_view, monkeypatch):
    view, workers = lookup_view
    now = [1.0]
    monkeypatch.setattr(feedback.time, 'monotonic', lambda: now[0])

    def offline(query):
        raise RuntimeError('offline')

    view._dictionary_lookup = offline
    region = view._hover_active_region = dict(base='猫')
    feedback.warm_dictionary_lookup(view, region)
    workers.pop()()
    assert 'offline' in feedback.dictionary_layer_text(view, region, ('dictionary',))
    assert not workers
    now[0] += 4
    view._dictionary_lookup = lambda query: 'cat'
    feedback.warm_dictionary_lookup(view, region)
    workers.pop()()
    assert feedback.dictionary_layer_text(view, region, ('dictionary',)) == '猫 — cat'
