"""Build the bundled lookup index from a full jmdict-simplified English ZIP."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
from zipfile import ZipFile


OUTPUT = Path(__file__).resolve().parents[1] / "SubtitlePlayer" / "data" / "jmdict-en.sqlite3"


def words(archive):
    # The simplified release puts one word on each line. Stream it so that
    # rebuilding the dictionary does not require keeping the full JSON in RAM.
    with ZipFile(archive) as zipped:
        (member,) = [name for name in zipped.namelist() if name.endswith(".json")]
        with zipped.open(member) as source:
            for line in source:
                if line.strip() == b'"words": [':
                    break
                if line.strip().startswith(b'"languages"') and b'"eng"' not in line:
                    raise ValueError("Use the full English JMdict release")
                if line.strip().startswith(b'"commonOnly": true'):
                    raise ValueError("Use the full dictionary, including uncommon words")
            for line in source:
                line = line.strip().removesuffix(b",")
                if line in (b"]", b"]}"):
                    return
                if line.endswith(b"}]"):
                    yield json.loads(line[:-1])
                    return
                yield json.loads(line)
    raise ValueError("Incomplete JMdict words array")


def applies(restriction, form):
    return "*" in restriction or form in restriction


def add_word(db, forms, entry):
    for reading_index, kana in enumerate(entry["kana"]):
        reading = kana["text"]
        spellings = [k for k in entry["kanji"] if applies(kana["appliesToKanji"], k["text"])]
        for spelling_index, kanji in enumerate(spellings or [None]):
            word = kanji["text"] if kanji else ""
            senses = [
                sense for sense in entry["sense"]
                if applies(sense["appliesToKanji"], word) and applies(sense["appliesToKana"], reading)
            ]
            glosses = list(dict.fromkeys(
                gloss["text"] for sense in senses for gloss in sense["gloss"] if gloss["lang"] == "eng"
            ))[:6]
            if not glosses:
                continue
            suru = any(tag in {"vs", "vs-i", "vs-s"} for s in senses for tag in s["partOfSpeech"])
            usually_kana = not word or any("uk" in s["misc"] for s in senses)
            entry_id = db.execute(
                "INSERT INTO entries(word, reading, glosses, suru) VALUES (?, ?, ?, ?)",
                (word, reading, json.dumps(glosses, ensure_ascii=False, separators=(",", ":")), suru),
            ).lastrowid

            # Prefer exact written matches and common forms. For homophones,
            # prefer the usual kana spelling, then the source's primary form.
            for form, written, common in [(reading, False, kana["common"]),
                                           (word, True, kanji and kanji["common"])]:
                if not form:
                    continue
                term = "".join(unicodedata.normalize("NFKC", form).split())
                keys = [(term, True)]
                if suru and not term.endswith("する"):
                    keys.append((term + "する", False))
                for key, exact in keys:
                    rank = (exact, written, common, usually_kana if not written else False,
                            bool(kanji and kanji["common"]), kana["common"],
                            -spelling_index, -reading_index)
                    if key not in forms or rank > forms[key][0]:
                        forms[key] = (rank, entry_id)


def build(archive: Path, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as stage:
        staged = Path(stage) / "jmdict.sqlite3"
        with closing(sqlite3.connect(staged)) as db:
            db.executescript("""
                CREATE TABLE entries (id INTEGER PRIMARY KEY, word TEXT, reading TEXT,
                                      glosses TEXT, suru INTEGER);
                CREATE TABLE forms (term TEXT PRIMARY KEY, entry_id INTEGER) WITHOUT ROWID;
            """)
            forms = {}
            count = 0
            for entry in words(archive):
                add_word(db, forms, entry)
                count += 1
            if not forms:
                raise ValueError("No English headwords found")
            db.executemany("INSERT INTO forms VALUES (?, ?)",
                           ((term, forms[term][1]) for term in sorted(forms)))
            db.execute("DELETE FROM entries WHERE id NOT IN (SELECT entry_id FROM forms)")
            db.commit()
            db.execute("VACUUM")
        staged.replace(output)
    print(f"Indexed {count:,} JMdict entries into {len(forms):,} searchable forms.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    build(args.archive, args.output)
