"""Reading-based romaji search, initialized only when a Latin query needs it."""
from functools import lru_cache
import unicodedata

_KANA = {}
for chars, syllables in (
    ('あいうえお', 'a i u e o'), ('かきくけこ', 'ka ki ku ke ko'),
    ('がぎぐげご', 'ga gi gu ge go'), ('さしすせそ', 'sa shi su se so'),
    ('ざじずぜぞ', 'za ji zu ze zo'), ('たちつてと', 'ta chi tsu te to'),
    ('だぢづでど', 'da ji zu de do'), ('なにぬねの', 'na ni nu ne no'),
    ('はひふへほ', 'ha hi fu he ho'), ('ばびぶべぼ', 'ba bi bu be bo'),
    ('ぱぴぷぺぽ', 'pa pi pu pe po'), ('まみむめも', 'ma mi mu me mo'),
    ('やゆよ', 'ya yu yo'), ('らりるれろ', 'ra ri ru re ro'),
    ('わをん', 'wa wo n'), ('ぁぃぅぇぉゔ', 'a i u e o vu'),
):
    _KANA.update(zip(chars, syllables.split()))
for char, prefix in zip('きぎしじちにひびぴみり', ('ky', 'gy', 'sh', 'j', 'ch', 'ny', 'hy', 'by', 'py', 'my', 'ry')):
    for small, vowel in zip('ゃゅょ', 'auo'):
        _KANA[char + small] = prefix + vowel
_tagger = None
_KANA.update(dict(zip(('ふぁ','ふぃ','ふぇ','ふぉ','てぃ','でぃ','とぅ','どぅ','しぇ','じぇ','ちぇ',
                      'つぁ','つぃ','つぇ','つぉ','ゔぁ','ゔぃ','ゔぇ','ゔぉ','うぃ','うぇ','うぉ'),
                     ('fa','fi','fe','fo','ti','di','tu','du','she','je','che',
                      'tsa','tsi','tse','tso','va','vi','ve','vo','wi','we','wo'))))


@lru_cache(maxsize=16000)
def romaji_reading(text):
    global _tagger
    text = unicodedata.normalize('NFKC', str(text or ''))
    if any('\u3400' <= char <= '\u9fff' for char in text):
        try:
            if _tagger is None:
                from fugashi import Tagger
                _tagger = Tagger()
            text = ''.join(getattr(token.feature, 'kana', '') or token.surface for token in _tagger(text))
        except (ImportError, RuntimeError):
            return ''
    text = ''.join(chr(ord(char)-0x60) if 'ァ' <= char <= 'ヶ' else char for char in text)
    result, index, double = '', 0, False
    while index < len(text):
        char = text[index]
        if char == 'っ':
            double = True
            index += 1
            continue
        if char == 'ー':
            result += result[-1:] if result[-1:] in 'aeiou' else ''
            index += 1
            continue
        pair = text[index:index+2]
        part = _KANA.get(pair) if len(pair) == 2 else None
        index += 2 if part else 1
        part = part or _KANA.get(char, char)
        if double and part[:1] not in 'aeioun':
            result += 't' if part.startswith('ch') else part[:1]
        result += part
        double = False
    return result.casefold().replace(' ', '')
