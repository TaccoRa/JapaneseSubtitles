"""Regressions for episode-specific automation and reported selection failures."""
from types import SimpleNamespace as NS
import json
import time
import datetime
import pytest
import srt

from model.config_manager import ConfigManager
from model.word_database import WordDatabase, WordEntry
from model.annotation_provider import AnnotationProvider
from model.anki_client import AnkiClient
from model.cue_snapshot import CueSnapshotBuilder
from model.opening_times import OpeningTimes, opening_from_response, validate_opening
from model.subtitle_manager import SubtitleManager
from test_unified_controls import automation_browser, renderer_for


def test_mark_all_takes_priority_over_an_old_popup_but_respects_a_new_popup_selection():
    from controller.hotkey_controller import HotkeyController
    client = AnkiClient(ConfigManager('config.json'))
    try:
        renderer = renderer_for(client, '猫は寝る')
        popup_target = dict(ok=True,source='popup',text='old selection')
        owner = NS(renderer=renderer,config=NS(get=lambda key:False),popup=NS(current_selection_target_for_voice=lambda:dict(popup_target)),
                   _report_voice_status=lambda *args:None)
        hotkeys = HotkeyController(owner)
        object.__setattr__(hotkeys,'_modal_input_blocked',lambda:False)
        object.__setattr__(hotkeys,'_highlighted_anki_payload',renderer.highlighted_subtitle_selection_for_anki)
        hotkeys._dispatch_input_action('voice_highlight_all',source='voice')
        assert hotkeys._freeze_voice_target()['source'] == 'highlight'
        popup_target['text'] = 'new deliberate selection'
        assert hotkeys._freeze_voice_target()['text'] == 'new deliberate selection'
    finally:
        client.close()


def test_romaji_search_uses_reading_and_generates_missing_readings(tmp_path):
    db = WordDatabase(str(tmp_path/'words.json'))
    db.upsert(WordEntry(surface='猫', reading='ネコ', meaning='Katze'))
    db.upsert(WordEntry(surface='抗体', meaning='Antikörper'))
    db.upsert(WordEntry(surface='切手', reading='きって'))
    assert [entry.surface for entry in db.search('neko')] == ['猫']
    assert [entry.surface for entry in db.search('koutai')] == ['抗体']
    assert [entry.surface for entry in db.search('kitte')] == ['切手']
    assert [entry.surface for entry in db.search('Katze')] == ['猫']


def test_mark_all_replaces_a_subpart_instead_of_mistaking_it_for_a_whole_word():
    from controller.hotkey_controller import HotkeyController
    client = AnkiClient(ConfigManager('config.json'))
    try:
        renderer = renderer_for(client, '化かし合い')
        renderer.submark_for_voice([1,1])
        owner = NS(renderer=renderer,config=NS(get=lambda key:False),_report_voice_status=lambda *args:None)
        hotkeys = HotkeyController(owner)
        object.__setattr__(hotkeys,'_modal_input_blocked',lambda:False)
        hotkeys._dispatch_input_action('voice_highlight_all',source='voice')
        assert renderer.highlighted_subtitle_selection_for_anki()['text'] == '化かし合い'
    finally:
        client.close()


def test_collected_antibody_and_kana_tanuki_survive_real_snapshot_pipeline(tmp_path):
    config = ConfigManager('config.json')
    config.config.update(ANNOTATION_ENABLED=True, ANNOTATION_COLORIZE_ANKI=True,
                         ANNOTATION_RECOGNIZE_HONORIFIC_NAMES=True)
    db = WordDatabase(str(tmp_path/'words.json'))
    for word in ('抗体', '狸'):
        db.upsert(WordEntry(surface=word, source='anki', status='anki_unknown'))
    provider, client = AnnotationProvider(config, db), AnkiClient(config)
    try:
        builder = CueSnapshotBuilder(client.word_spans)
        cue = builder.build(cue_index=0, start_time=0, end_time=3, clean_text='抗体 タヌキさん',
            top_segments=[], bottom_segments=[('抗体 タヌキさん', None)], annotation_provider=provider)
        tokens = {token.surface: token for token in cue.tokens}
        assert tokens['抗体'].annotation.status == 'anki_unknown'
        assert tokens['タヌキ'].annotation.status == 'anki_unknown'
        assert tokens['タヌキ'].honorific_name
        assert tokens['さん'].annotation.status == 'name'
        assert any(segment[0] == '抗体' and segment[2]['normal_style_visible']
                   for segment in cue.renderer_segments('second', annotated=True) if len(segment)>2)
        # An external sync replaces the JSON; the next snapshot must not reuse
        # annotations from the old in-memory index/cache.
        other = WordDatabase(db.path)
        other.upsert(WordEntry(surface='抗体', source='anki', status='anki_mature'))
        provider._database_check_at = 0
        refreshed = builder.build(cue_index=0, start_time=0, end_time=3, clean_text='抗体 タヌキさん',
            top_segments=[], bottom_segments=[('抗体 タヌキさん', None)], annotation_provider=provider)
        assert next(token for token in refreshed.tokens if token.surface == '抗体').annotation.status == 'anki_mature'
    finally:
        client.close()


def test_idiom_is_one_numbered_word_and_preserves_original_components():
    client = AnkiClient(ConfigManager('config.json'))
    try:
        renderer = renderer_for(client, '命を懸けても死守するぞ')
        words = renderer.subtitle_words_for_anki()
        assert words[0] == '命を懸けても'
        assert not any(word.startswith('命') and '死守' in word for word in words)
        assert renderer.submark_for_voice([1, 3])['ok']
        assert renderer.highlighted_subtitle_selection_for_anki()['text'] == '懸け'
        separate = renderer_for(client, '命を守る')
        assert separate.subtitle_words_for_anki()[:2] == ['命', 'を']
    finally:
        client.close()


def test_multiline_and_multicue_speaker_label_only_removes_the_label():
    manager = object.__new__(SubtitleManager)
    manager.config = NS(get={'SUBTITLE_SPEAKER_MODE':'hide'}.get)
    assert manager._clean_text('（親分と弥太っぺと\n 綱ゴローと大マサ）おう') == 'おう'
    cues = [srt.Subtitle(1, datetime.timedelta(seconds=215), datetime.timedelta(seconds=217), '（親分'),
            srt.Subtitle(2, datetime.timedelta(seconds=217), datetime.timedelta(seconds=220), 'と弥太っぺと 綱ゴローと大マサ）おう'),
            srt.Subtitle(3, datetime.timedelta(seconds=222), datetime.timedelta(seconds=224), '続きを話す')]
    repaired = manager._join_split_speaker_labels(cues)
    assert repaired[0] == ''
    assert manager._clean_text(repaired[1]) == 'おう'
    assert 2 not in repaired
    # Closing punctuation alone never authorizes deleting dialogue.
    assert manager._clean_text('と弥太っぺと 綱ゴローと大マサ）おう').endswith('おう')
    cues[1].start = datetime.timedelta(seconds=240)
    assert manager._join_split_speaker_labels(cues) == {}


def data(*items):
    return {'results': [dict(skipType=kind, interval=dict(startTime=start,endTime=end),episodeLength=duration)
                        for kind,start,end,duration in items]}


def test_opening_data_excludes_recap_ending_and_wrong_editions():
    assert opening_from_response(data(('recap',0,80,1400),('ed',1300,1390,1400)),1400)[0] is None
    assert opening_from_response(data(('op',120,210,1400)),1402)[0] == (120,210)
    assert opening_from_response(data(('op',120,210,1400)),1402.01)[0] is None
    assert opening_from_response(data(('op',120,210,1400),('op',130,220,1400)),1400)[0] is None
    assert validate_opening(0,float('nan'),1400,1400) is None
    assert validate_opening(0,1401,1400,1400) is None


@pytest.mark.parametrize('found,ttl', [(True,86400),(False,3600)])
def test_opening_cache_lifetime_and_network_failures(tmp_path, monkeypatch, found, ttl):
    calls = []
    response = data(('op',120,210,1400)) if found else data()
    def get(*args, **kwargs):
        calls.append((args,kwargs))
        return NS(status_code=200,raise_for_status=lambda:None,json=lambda:response)
    monkeypatch.setattr('model.opening_times.requests.get',get)
    path = tmp_path/'opening.json'
    service = OpeningTimes(path)
    first = service.fetch(21,1014,1400)
    assert service.fetch(21,1014,1400) == first and len(calls)==1
    cache = json.loads(path.read_text())
    saved = next(iter(cache.values()))
    assert saved['ttl'] == ttl
    saved['fetched'] = time.time()-ttl-1
    path.write_text(json.dumps(cache))
    service.fetch(21,1014,1400)
    assert len(calls)==2
    import requests
    monkeypatch.setattr('model.opening_times.requests.get', lambda *a,**k: (_ for _ in ()).throw(requests.ConnectionError('offline')))
    assert 'failed' in service.fetch(21,1015,1400)[1]


def test_fixed_series_target_is_opt_in_and_cold_open_is_never_skipped():
    sync, automation, config = automation_browser({'INTRO_SKIP_TARGETS':{'one-piece':300}})
    automation.skip_intro()
    automation.ack(dict(operationId=sync.sent[-1]['operationId'],ok=False))
    assert not sync.commands
    config['INTRO_FIXED_SERIES_ENABLED'] = {'one-piece':True}
    automation.skip_intro()
    automation.ack(dict(operationId=sync.sent[-1]['operationId'],ok=False))
    assert sync.commands[-1][1]['time'] == 300
    sync.commands.clear()
    config['INTRO_FIXED_SERIES_ENABLED'] = {}
    config['INTRO_OPENING_INTERVALS'] = {automation.opening_context()['key']:dict(start=120,end=210,duration=1400)}
    automation.skip_intro()
    automation.ack(dict(operationId=sync.sent[-1]['operationId'],ok=False))
    assert not sync.commands


def test_return_to_finished_episode_pauses_and_needs_rewind_plus_real_progress():
    sync, automation, config = automation_browser({'AUTO_NEXT_EPISODE':True})
    sync.episode_automation = automation
    sync.snapshot.current_time = 1400
    sync.snapshot.received = 10
    sync.snapshot.rate = 1
    # Persist a finished position without letting the test navigate.
    sync.navigate_episode = lambda *a,**k: None
    automation.tick('ended')
    automation.begin_return('return-1')
    automation.confirm_return(sync._last_episode_context)
    assert [action for action,_ in sync.commands][-2:] == ['seek','pause']
    sync.snapshot.paused = True
    automation.tick('ended')
    assert automation.return_guard is not None
    sync.snapshot.current_time = 100
    sync.snapshot.received += .1
    automation.tick('seeking')
    sync.snapshot.seeking=False
    sync.snapshot.paused=False
    for _ in range(9):
        sync.snapshot.current_time += .25
        sync.snapshot.received += .25
        automation.tick()
    assert automation.return_guard is None
    assert sync.sent[-1]['type'] == 'NavigationGuardRelease'
    assert automation.next_requested is None


def test_empty_subtitle_hover_does_not_pause_and_visible_popup_still_counts():
    from test_hover_popup_pause import setup
    env = setup()
    env.overlay.control_show_on_subtitle_hover = False
    env.overlay.popup.ensure_on_top = lambda: None
    env.overlay.settings.control_window = env.overlay.overlay.sub_window
    env.overlay.sub_window_enter(None)
    assert env.commands == []
    env.overlay.renderer._word_regions = [{'base':'字幕'}]
    assert env.overlay._subtitle_hover_content_visible()
    env.overlay._enter_hover_domain()
    assert env.commands == ['pause']
    env.overlay.renderer._word_regions = []
    env.pointer[:] = [20,70]
    assert env.overlay._pointer_inside_hover_domain()
    env.pointer[:] = [20,10]
    env.overlay._schedule_hover_playback()
    env.root.advance(300)
    assert env.commands[-1] == 'play'


def test_opening_fetch_is_off_thread_and_cannot_seek_after_user_changes_target(monkeypatch):
    import controller.episode_automation as module
    workers, finishes = [], []
    monkeypatch.setattr(module.threading,'Thread',lambda target,**kwargs:NS(start=lambda:workers.append(target)))
    monkeypatch.setattr(module,'dispatch_to_tk',lambda root,callback:finishes.append(callback))
    monkeypatch.setattr(module.OpeningTimes,'fetch',lambda *args:((120,210),'AniSkip opening'))
    sync, automation, config = automation_browser({'INTRO_MAL_IDS':{'one-piece':21}})
    sync.snapshot.current_time = 150
    sync._control_generation = 0
    automation.skip_intro()
    automation.ack(dict(operationId=sync.sent[-1]['operationId'],ok=False))
    assert len(workers)==1 and not sync.commands
    workers[0]()
    sync._control_generation += 1  # A conscious seek while the network was pending.
    finishes[0]()
    assert not sync.commands


def test_old_navigation_generation_is_discarded_before_it_can_advance():
    sync, automation, config = automation_browser({'AUTO_NEXT_EPISODE':True})
    sync.episode_automation = automation
    automation.begin_return('new-operation')
    sync._event(dict(type='PlaybackSnapshot',navigationId='old-operation',event='ended'))
    assert not sync.commands and not sync.sent


def test_antibody_is_not_swallowed_by_contextual_suru_lemma(tmp_path):
    config = ConfigManager('config.json')
    config.config.update(ANNOTATION_ENABLED=True, ANNOTATION_COLORIZE_ANKI=True)
    db = WordDatabase(str(tmp_path/'words.json'))
    db.upsert(WordEntry(surface='抗体',source='anki',status='anki_unknown'))
    provider = AnnotationProvider(config,db)
    client = AnkiClient(config)
    try:
        text = 'この 抗体を 量産 すれば'
        tokens = client.word_spans(text)
        _, expanded, intervals = provider.analyze_segments([(text,None)],source_tokens=tokens)
        assert any(text[start:end]=='抗体' for start,end,_ in intervals)
        assert not any(token['surface']=='抗体を 量産 すれば' for token in expanded)
    finally:
        client.close()
