# Controls and subtitle follow-up — 2026-11-10

## Repository state

The starting work, including `annotation_words.json` and `settings_profiles/Tobi.json`, was committed as `8e912977` and pushed to `RemoteSRTSelection/feature/browser-sync-native-capture`. Generated test directories were removed from the index and ignored; their local files were retained. Subsequent implementation remains uncommitted. Later external changes to `annotation_words.json` were preserved.

## Implemented behavior

- Only General, Anki, Annotation and Controls remain visible. Controls has one settings model and one lazily constructed view. Modes and lower keyboard options use the existing compact two-column layout and the same scroll canvas.
- Only the two automatic play/skip switches moved to General's **left column**. The new opening editor retains its full-width position below the columns.
- Advanced Settings clears its search on reopening. Opening maps participate in Apply, Reload, profiles and General Reset; edits are validated against the connected episode.
- Manual previous-episode requests carry an operation ID and a pause guard. The guard starts before navigation, survives page replacement, restores a saved finished position and pauses. Native player countdown cancellation uses local player controls only. Auto-next requires a backward seek followed by two seconds of observed playback to re-arm. Stale operation IDs and ended events away from the actual end cannot advance.
- Website Skip Intro remains supported. Fallback uses opening-only AniSkip data or an explicit episode/edition interval. Edition keys include series, season, episode, website/page and duration. A reference duration mismatch over two seconds prevents use. Cold opens are retained. Legacy fixed series targets remain stored and require explicit activation.
- AniSkip requests run on a worker; results are cached locally for 24 hours, missing results for one hour. AniList metadata includes `idMal`; only an existing confirmed series binding supplies that mapping. A per-series MAL override is available in General. No recap recognition or story-start estimation was added.
- Mark all toggles complete word selections, while a selected subpart is expanded to the whole word. It now honors the automatic dictionary/translation/status switches. A stale popup cannot override a fresh mark-all selection, and a subsequent deliberate popup selection still works.
- Explicit translation and dictionary commands can reveal their result window after recording hid mouse tooltips until fresh motion. Manual and automatic mark-all translation were verified with an actual Tk window and asynchronous callback.
- `命を懸けても` is matched conservatively through the explicit lexical entry `命を懸ける`, with its original morphological components retained. The following independent predicate is not concatenated into it.
- Speaker labels wrapping within a cue or across up to three nearby cues are handled only when an explicit opening bracket is present. Unmatched closing text alone does not authorize deleting dialogue.
- Empty subtitle areas do not acquire a pause lease. Visible result windows remain part of the hover domain. Clearing an empty episode display also clears stale word hit regions.
- Romaji word-database queries use stored readings or a lazily generated tokenizer reading; for example `neko` finds `猫` even if its imported reading is empty.
- Katakana nicknames with honorifics are recognized. For collected `タヌキさん`, the known base retains its status and `さん` receives name styling. Changed database files are reloaded before building a later cue, and changing the configured database path recreates the annotation index.

## `抗体` and launch method

The actual desktop shortcut already points to the project root and `.venv\Scripts\python.exe`, using `cmd /k` for console output. It does not point to a second installation. `main.py` additionally fixes its working directory to the repository root before startup.

Read-only checks of the user's current database found `抗体` as an enabled `anki_unknown` entry and `タヌキ` through the canonical spelling `狸`. Full snapshot/render-segment checks for `抗体を渡せ!` and `抗体は 俺が全員分 作る!` produced visible red annotation. The originally reported invisible occurrence was **not reproduced**; the new path diagnostics and external-file refresh address possible stale runtime state without claiming that as the proven cause.

## Validation

- **294 Python tests passed**, covering settings, actual startup order, word analysis, annotations, hover leases, cue cleaning, capture ranges/overlap, opening validation/cache and episode guards. The corpus run required launching the existing Kakasi helper outside the sandbox. Two existing `utcnow()` deprecation warnings remain.
- **76 browser tests passed**, including page-replacement return guards, stale release requests, embedded-player guard ordering, actual-link navigation adapters, recording conflicts and the existing capture regressions.
- `dev/verify_controls_runtime.py` and its `--automatic` variant both passed: an actual Tk result window was viewable and displayed the asynchronously returned translation after mark all, starting with the post-recording fresh-motion suppression flag set. No Tk callback errors occurred. Network translation was stubbed; no external card writes were performed.
- General and Controls were visually inspected at normal window size. Command rows were legible, scrolling worked, the lower mode controls occupied two compact columns, and the two automatic switches were confirmed on the left while the opening editor stayed in place.
- `compileall` and `git diff --check` passed.

### Broader test limitations

The old native-capture fixture now initializes its missing manual-offset state. This exposes further older tests that still use invalid placeholder media and assume synchronous completion despite the checkpoint's worker-based recording save. The broader capture/browser run stopped after eight failures. Both capture completion-order failures were also reproduced with the **checkpoint controller**, independently of these changes. Three older local episode-follow tests also assume the former synchronous selection path. These broader suites are not reported as passing.

## Settings timings

Historical checked-in first-open timing: **284.7 ms**, reopen **6.0 ms**. A new same-session comparison using the checkpoint UI measured **377.8 ms** first-open, **8.9 ms** reopen and **1159.5 ms** for first Controls selection. The corresponding unprofiled new UI measured **404.6 ms**, **11.2 ms** and **896.9 ms** respectively. Earlier unprofiled new-UI measurements ranged from 344 to 577 ms for first-open.

The final run with debug stage logging measured **641.0 ms** first-open, **8.7 ms** reopen and **1121.1 ms** for Controls. Recorded stages: shell 41.2 ms, General builder including its initial Tk layout 395.4 ms, value loading 30.2 ms, final initial layout 86.6 ms. Controls widget construction took 157.8 ms, followed by a 914.1 ms layout pass. These measurements overlap where Tk flushes queued work and should not be summed as independent stages. The **300 ms target remains unmet**; remaining time is predominantly Tk widget/layout work. Speech recognition is not initialized to open settings; microphone discovery remains asynchronous.

## Live data and website limitations

The public AniSkip endpoint returned HTTP 200 for MAL 21 episodes 1011–1013 on 2026-11-10, using `types[]=op` and discovery duration `0.000`:

| Episode | Opening interval (s) | Reference duration (s) |
| --- | --- | --- |
| 1011 | 0–130.065 | 1430.679 |
| 1012 | 1–129.939 | 1430.7916 |
| 1013 | 0–131 | 1430.679 |

These are opening intervals, not confirmed ends of recaps or starts of the main story. Production requests use the actual video duration, and edition matching still must succeed. The request shape follows the [official AniSkip client](https://github.com/aniskip/aniskip-extension/blob/main/src/api/aniskip-http-client/aniskip-http-client.ts).

**Live episode navigation with the updated extension has not been verified on Miruro or an authenticated Netflix player.** Current adapter and guard results are fixture-tested, not a claim of live website compatibility. No live Anki test was performed. The deleted local cache file for One Piece 1014 was unavailable; the supplied speaker example is covered by regression fixtures, but that exact episode/time was not replayed.

Restart the app and reload the existing browser extension (**0.3.13**) before checking the navigation changes in a viewing session.
