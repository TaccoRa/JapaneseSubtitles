"""Indexed English JMdict lookups for the hover worker."""
import json
from contextlib import closing
from pathlib import Path
import unicodedata


DATABASE = Path(__file__).parents[1] / "data" / "jmdict-en.sqlite3"


def lookup_entries(query: str) -> list[dict]:
    # Import and open SQLite on demand. Loading a subtitle never opens the dictionary.
    import sqlite3

    term = "".join(unicodedata.normalize("NFKC", query).split())
    if not term:
        return []
    try:
        with closing(sqlite3.connect(DATABASE.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            row = db.execute(
                "SELECT word, reading, glosses, suru FROM forms "
                "JOIN entries ON entries.id = forms.entry_id WHERE forms.term = ?",
                (term,),
            ).fetchone()
        if row:
            word, reading, glosses, suru = row
            return [{
                "japanese": [{"word": word, "reading": reading}],
                "senses": [{"english_definitions": json.loads(glosses),
                            "parts_of_speech": ["Suru verb"] if suru else []}],
            }]
    except (sqlite3.Error, ValueError):
        # A missing or damaged optional data file can fall back to Jisho.
        pass
    return []
