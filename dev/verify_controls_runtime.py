"""Real Tk translation/annotation verification with disposable user state."""
import json
from pathlib import Path
import sys
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'SubtitlePlayer'))
from model.config_manager import ConfigManager
from model.anki_client import AnkiClient
from model.cue_snapshot import CueSnapshotBuilder
from model.renderer import SubtitleRenderer
from model.word_database import WordDatabase, WordEntry
from model.annotation_provider import AnnotationProvider
from view.subtitle_overlay import SubtitleOverlayUI
from controller.hotkey_controller import HotkeyController
from utils import TkMainThreadDispatcher


def main():
    folder = Path(tempfile.mkdtemp(prefix='.tmp_runtime_', dir=ROOT/'dev'))
    (folder/'config.json').write_text((ROOT/'config.json').read_text('utf-8-sig'), 'utf-8')
    config = ConfigManager(str(folder/'config.json'))
    config.config.update(ANNOTATION_ENABLED=True, ANNOTATION_COLORIZE_ANKI=True,
                         ANNOTATION_ONLY_ON_HOVER=False, OVERLAY_SHOW_BACKGROUND=True)
    automatic = '--automatic' in sys.argv
    config.config['VOICE_HIGHLIGHT_AUTO_TRANSLATION'] = automatic
    root = tk.Tk()
    root.title('Selection QA — disposable config')
    root.geometry('500x70+80+80')
    dispatcher = TkMainThreadDispatcher(root)
    errors = []
    root.report_callback_exception = lambda *args: errors.append(str(args[1]))
    overlay = SubtitleOverlayUI(root, config, [], (1000,200))
    renderer = SubtitleRenderer(overlay.subtitle_canvas, config)
    client = AnkiClient(config)
    db = WordDatabase(str(folder/'words.json'))
    for word in ('抗体','狸'):
        db.upsert(WordEntry(surface=word,source='anki',status='anki_unknown'))
    provider = AnnotationProvider(config,db)
    renderer.bind_annotation_provider(provider)
    text = '抗体を渡せ！ タヌキさん'
    cue = CueSnapshotBuilder(client.word_spans).build(cue_index=0,start_time=0,end_time=4,
        clean_text=text, top_segments=[],bottom_segments=[(text,None)],annotation_provider=provider)
    renderer.render_subtitle([],[(text,None)],overlay,cue_snapshot=cue)
    root.update()
    requests = []
    def lookup(query, **kwargs):
        requests.append(query)
        return 'Antikörper übergeben! Herr Tanuki.'
    renderer.bind_translation_lookup(lookup)
    controller = NS(renderer=renderer,config=config,popup=NS(current_selection_target_for_voice=lambda:{}),
        _report_voice_status=lambda *args:None)
    hotkeys = HotkeyController(controller)
    object.__setattr__(hotkeys,'_modal_input_blocked',lambda:False)
    object.__setattr__(hotkeys,'_highlighted_anki_payload',renderer.highlighted_subtitle_selection_for_anki)
    hotkeys._active_voice_target = None
    renderer._hover_requires_fresh_motion = True  # Actual post-recording state.
    hotkeys._dispatch_input_action('voice_highlight_all',source='voice')
    if not automatic:
        hotkeys._show_voice_lookup_layers(('translation',),report=True)
    deadline = time.monotonic()+3
    while time.monotonic()<deadline and ('Antikörper' not in renderer._hover_text_current or
                                        not renderer._hover_text_window.winfo_viewable()):
        root.update()
        time.sleep(.01)
    assert requests and requests[0] == text, requests
    assert 'Antikörper' in renderer._hover_text_current
    assert renderer._hover_text_window.winfo_viewable(), 'Translation exists but window is hidden'
    assert any(item.annotation and item.surface=='抗体' for item in cue.tokens)
    assert not errors, errors
    report = dict(translation_visible=True, automatic=automatic, query=requests[0], annotation_visible=True, tk_errors=errors)
    name = 'runtime-automatic-verification.json' if automatic else 'runtime-verification.json'
    (ROOT/'dev/reviews/unified-controls'/name).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
    print(json.dumps(report,ensure_ascii=True),flush=True)
    if '--keep' in sys.argv:
        root.after(180000,root.destroy)
        root.mainloop()
    else:
        root.destroy()
    client.close()
    dispatcher.close()


if __name__ == '__main__':
    main()
