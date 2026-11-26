"""Nonblocking dictionary lookup shared by subtitle and popup result windows."""
import threading
import time
from utils import dispatch_to_tk


def active_marker(value):
    if isinstance(value, dict):
        return tuple(value.get(key) for key in ('base', 'lookup', 'line_index', 'char_start', 'char_end', 'sentence_lookup'))
    return value


def _dictionary_entries(region, together=False):
    query = str(region.get('lookup') or region.get('base') or '').strip()
    entries = None if together else region.get('dictionary_entries')
    return tuple(entries or ((region.get('base') or query, query),))


def _dictionary_result(owner, query, refresh=None):
    """On the UI thread, read a result or attach the current view to one lookup."""
    cache = vars(owner).setdefault('_dictionary_result_cache', {})
    expiry = vars(owner).setdefault('_dictionary_error_expiry', {})
    pending = vars(owner).setdefault('_dictionary_pending', {})
    if query in expiry and expiry[query] <= time.monotonic():
        expiry.pop(query)
        cache.pop(query, None)
    if query in cache:
        return cache[query]
    if query in pending:
        if refresh is not None:
            pending[query] = refresh
        return None
    if refresh is None and len(pending) >= 2:
        return None

    widget = getattr(owner, 'canvas', None) or getattr(owner, 'root', None)
    lookup = getattr(owner, '_dictionary_lookup', None)
    pending[query] = refresh

    def worker():
        try:
            if not callable(lookup):
                raise RuntimeError('Dictionary service unavailable')
            value = str(lookup(query) or '').strip()
            text = value or f'No dictionary entry found for {query}'
            failed = False
        except Exception as exc:
            text = f'Dictionary lookup failed for {query}: {exc}'
            failed = True

        def finish():
            notify = pending.pop(query, None)
            cache[query] = text
            if failed:
                expiry[query] = time.monotonic() + 3
            if len(cache) > 256:
                oldest = next(iter(cache))
                cache.pop(oldest)
                expiry.pop(oldest, None)
            if notify is not None:
                notify()

        dispatch_to_tk(widget, finish)

    threading.Thread(target=worker, daemon=True, name='dictionary-lookup').start()
    return None


def warm_dictionary_lookup(owner, region):
    """Start the lookup during the hover delay without opening a result window."""
    for _, query in _dictionary_entries(region):
        if query:
            _dictionary_result(owner, query)


def dictionary_layer_text(owner, region, layers):
    entries = _dictionary_entries(region, together='dictionary_together' in layers)
    active = active_marker(getattr(owner, '_hover_active_region', None))
    target = (id(getattr(owner, '_cue_snapshot', None)), active, entries, tuple(layers))
    owner._dictionary_result_target = target

    def refresh():
        if (getattr(owner, '_dictionary_result_target', None) == target
                and active_marker(getattr(owner, '_hover_active_region', None)) == active
                and id(getattr(owner, '_cue_snapshot', None)) == target[0]):
            owner._show_hover_layers(region, layers)

    output = []
    for label, query in entries:
        if query:
            value = _dictionary_result(owner, query, refresh)
            if value is None:
                output.append(f"{label}: Looking up…")
            else:
                head, separator, gloss = value.partition(" — ")
                output.append(f"{head}: {gloss}" if separator else value)
    return '\n'.join(output) or 'No dictionary query available'


def copy_dictionary_text(owner, region):
    query = str(region.get('lookup') or region.get('base') or '').strip()
    cache = getattr(owner, '_dictionary_result_cache', {})
    if query not in cache:
        owner._show_hover_layers(region, ('dictionary',))
        return ''
    value = cache[query]
    return '' if value.startswith(('No dictionary entry found', 'Dictionary lookup failed')) else value
