"""Build importable Anki decks with cached pronunciation media."""

import hashlib
import io
import itertools
import json
import sqlite3
import time
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import genanki

from .anki_csv import card_identity, render_card, unique_cards
from .audio_cache import AudioCache
from .cards import Card
from .deepseek import Voice
from .languages import LANGUAGE_LABELS
from .voicevox import CREDIT


# Stable Anki identifiers allow subsequent exports to update the same notes and decks.
# Japanese bumped to 1738634073 when switching afmt to "{{Back}}" so existing Anki
# collections install the independent-back template instead of keeping FrontSide.
MODEL_IDS = {"en": 1738634071, "ja": 1738634073}
MODEL_NAMES = {"en": "英语材料卡片", "ja": "日语材料卡片 v2"}
DECK_IDS = {"en": 1738634091, "ja": 1738634092}


def _deck_id(name: str) -> int:
    for language, label in LANGUAGE_LABELS.items():
        if name == f"{label}材料整理":
            return DECK_IDS[language]
    digest = hashlib.sha256(("anki-app-deck:" + name.casefold()).encode("utf-8")).digest()
    return (1 << 30) + (int.from_bytes(digest[:4], "big") % (1 << 30))


def export_package(
    cards: list[Card], voice: Voice, cache: AudioCache, *, deck_name: str | None = None,
    include_example: bool = True,
) -> tuple[bytes, int, int, int]:
    """Return the APKG, duplicate count, attached clip count and missing clip count."""
    cards, skipped = unique_cards(cards)
    if deck_name is not None:
        deck_name = deck_name.strip()
        if not deck_name or any(not part.strip() for part in deck_name.split("::")):
            raise ValueError("请填写有效的目标牌组名称，子牌组名称请使用 :: 分隔。")
    decks = {}
    models = {}
    media: dict[str, Path] = {}
    audio_count = missing = 0
    for card in cards:
        language = card.language
        if language not in models:
            models[language] = genanki.Model(
                MODEL_IDS[language], MODEL_NAMES[language],
                fields=[{"name": "Front"}, {"name": "Back"}],
                templates=[{
                    "name": "词汇",
                    "qfmt": "{{Front}}",
                    "afmt": "{{Back}}" if language == "ja" else '{{FrontSide}}<hr id="answer">{{Back}}',
                }],
                css=(
                    '.card { font-family: Arial, "Hiragino Sans", "Yu Gothic", "Meiryo", "Noto Sans JP", sans-serif; font-size: 18px; text-align: center; }'
                    + (' ruby { ruby-align: center; ruby-overhang: none; } rt { font-size: .5em; text-align: center; }'
                       if language == "ja" else "")
                ),
            )
        target = deck_name or f"{LANGUAGE_LABELS[language]}材料整理"
        if target not in decks:
            decks[target] = genanki.Deck(_deck_id(target), target)

        status, legacy = cache.lookup_card(card, voice, include_example=include_example)
        for kind, filename in status.items():
            path = cache.media_path(filename) if filename else None
            if path:
                media[filename] = path
                audio_count += 1
            else:
                missing += 1
                status[kind] = None
        front, back = render_card(card, entry_audio=status["entry"], example_audio=status.get("example"))
        if language == "ja" and status["entry"] and "entry" not in legacy:
            back += f'<div style="margin-top:12px; font-size:12px;">词条发音 · {CREDIT}</div>'
        decks[target].add_note(genanki.Note(
            model=models[language], fields=[front, back],
            guid=genanki.guid_for("anki-app", *card_identity(card)),
            sort_field=card.entry,
        ))

    package = genanki.Package(list(decks.values()))
    output = io.BytesIO()
    # Use a scoped temporary database because genanki 0.13 leaves its temporary DB on disk.
    with TemporaryDirectory(prefix="anki-package-") as folder:
        database = Path(folder) / "collection.anki2"
        timestamp = time.time()
        with closing(sqlite3.connect(database)) as connection, connection:
            package.write_to_db(connection.cursor(), timestamp, itertools.count(int(timestamp * 1000)))
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(database, "collection.anki2")
            manifest = {}
            for index, (filename, path) in enumerate(sorted(media.items())):
                identifier = str(index)
                archive.write(path, identifier, compress_type=zipfile.ZIP_STORED)
                manifest[identifier] = filename
            archive.writestr("media", json.dumps(manifest))

    return output.getvalue(), skipped, audio_count, missing


def make_transfer_zip(contents: bytes, language: str) -> tuple[bytes, str]:
    """Wrap one unchanged APKG for messaging-app transfer with an ASCII file name."""
    digest = hashlib.sha256(contents).hexdigest()[:8]
    stem = f"anki-{language}-{digest}"
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(f"{stem}.apkg", contents)
    return output.getvalue(), f"{stem}-transfer.zip"
