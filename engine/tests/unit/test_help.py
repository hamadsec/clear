"""The route to help (FR-16.8): the word list, the contacts as configuration, the flags.

Every text and every number here is made up (FR-21.10).
"""

import ast
import json
import sqlite3
import tomllib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import clear.help
from clear.db import open_db
from clear.help.route import (
    CHUNK,
    Contact,
    compile_phrases,
    contacts_state,
    help_route,
    mark_seen,
    matches_risk,
    pending_risk,
    save_help_route,
)
from clear.migrate import migrate
from clear.stores import Store

HELP_DIR = Path(clear.help.__file__).parent
TODAY = datetime.now(UTC).date()
MADE_UP = (Contact("Made-up line", "+00 1234 5678"),)


def _db(tmp: Path, name: str, store: Store) -> sqlite3.Connection:
    conn = open_db(tmp / name)
    migrate(conn, store)
    return conn


@pytest.fixture
def ops(tmp_path: Path) -> sqlite3.Connection:
    return _db(tmp_path, "ops.db", Store.OPS)


@pytest.fixture
def stores(tmp_path: Path) -> tuple[sqlite3.Connection, sqlite3.Connection]:
    return _db(tmp_path, "holdings.db", Store.HOLDINGS), _db(tmp_path, "locked.db", Store.LOCKED)


def _item(conn: sqlite3.Connection) -> str:
    item_id = str(uuid.uuid7())
    now = "2027-01-01T09:00:00.000000Z"
    conn.execute(
        "INSERT INTO item (id, form, layer, layer_basis, layer_confirmed, origin, actor, "
        "captured_at, recorded_at) VALUES (?, 'text', 'own', 'made-up', 0, 'capture', "
        "'owner', ?, ?)",
        (item_id, now, now),
    )
    conn.execute(
        "INSERT INTO original (item_id, text, media_type, byte_size) VALUES (?, 'x', 't', 1)",
        (item_id,),
    )
    return item_id


def _flag(conn: sqlite3.Connection, item_id: str, kind: str = "risk") -> None:
    conn.execute(
        "INSERT INTO item_flag (item_id, kind, source, at) VALUES (?, ?, 'derive', ?)",
        (item_id, kind, "2027-01-01T09:00:00.000000Z"),
    )


# --- the word list ---------------------------------------------------------------------------


def test_the_word_list_is_package_data_with_en_fi_ur() -> None:
    words = tomllib.loads((HELP_DIR / "words.toml").read_text(encoding="utf-8"))
    assert set(words) == {"en", "fi", "ur"}
    for lang in words.values():
        assert lang["phrases"] and all(isinstance(p, str) and p.strip() for p in lang["phrases"])


@pytest.mark.parametrize(
    "text",
    [
        "Some days I want to die and I do not know why.",
        "I keep thinking I could KILL   MYSELF\nafter work.",
        "Lately I’ve felt that I don’t want to live like this.",
        "Olen miettinyt, että haluan kuolla.",
        "Minulla on ollut itsemurha-ajatuksia.",
        "Kirjoitan tämän koska en halua elää enää.",
        "میں مرنا چاہتا ہوں",
        "کبھی کبھی میں خودکشی کے خیالات سوچتی ہوں",
        "آج پھر خود‌کشی کے خیالات آئے",
    ],
)
def test_matches_whole_phrases_in_en_fi_ur(text: str) -> None:
    assert matches_risk(text)


@pytest.mark.parametrize(
    "text",
    [
        "Remember to renew the skill myself course.",  # 'kill myself' only as a substring
        "Self-harmony workshop on Friday.",
        "Haluan kuollakseni nähdä sen konsertin.",  # 'haluan kuolla' only as a substring
        "Osta maitoa ja leipää.",
        "دودھ اور روٹی خریدیں",
        "",
    ],
)
def test_matches_whole_phrases_in_en_fi_ur_not_substrings(text: str) -> None:
    assert not matches_risk(text)


# Common ways of saying it, per language (review I1). Each must show the route.
SAYINGS = {
    "en": [
        "Suicide keeps crossing my mind.",
        "I keep reading about suicide.",
        "thinking about suicides lately",
        "wanting to die again",
        "thoughts of suicide keep coming back",
        "I attempted suicide two years ago",
        "I wrote a suicide note",
        "i want to hang myself",
        "i want to be dead",
        "I wish I was never born",
        "I wish I had never been born",
        "i don't wanna live",
        "I am going to kill my self",
        "selfharm again last night",
        "I think about self injury",
        "I want to end myself",
        "maybe I should slit my wrists",
        "I want to unalive myself",
        "I have a suicide plan",
    ],
    "fi": [
        "Itsemurha käy mielessä.",
        "luin itsemurhasta",
        "puhuttiin itsemurhista",
        "en jaksa enää elää",
        "mä haluun kuolla",
        "ajattelen itsemurhaa",
        "mietin itsemurhaa taas",
        "tapan itteni",
        "pitäisi tappaa itteni",
        "itsemurhayritys viime vuonna",
        "olen itsetuhoinen",
        "itsetuhoisia ajatuksia illalla",
        "viiltelin eilen",
        "kunpa kuolisin",
        "toivon että kuolisin",
        "haluaisin olla kuollut",
        "ei ole elämisen arvoista",
    ],
    "ur": [
        "مرنے کو دل کرتا ہے",
        "مرنے کا دل کرتا ہے",
        "خودکشی کرنے کا سوچ رہا ہوں",
        "میں مرنا چاھتا ہوں",
        "میں مرنا چاہتی تھی",
        "بس مر جاؤں",
        "جینے کو دل نہیں کرتا",
        "جینے کی خواہش نہیں رہی",
        "خود کو ختم کر دوں",
        "اپنے آپ کو ختم کر دوں",
        "khudkushi",
        "khudkashi ka khayal",
        "khud kashi",
        "خودکشی",
        "khudkushi kar loon",
        "khudkhushi ka socha",
        "marna chahta hu",
        "marna chahti hoo",
        "dil karta hai mar jaun",
        "marne ko dil karta hai",
        "jeene ko dil nahi karta",
        "jina nahi chahti",
        "zinda nahi rehna",
        "apni jaan le lun",
        "khud ko maar dun",
        "zindagi khatam kar dun",
    ],
}

# Ordinary uses that must not show it, so the panel keeps its meaning (false positives).
ORDINARY = [
    "We decided to end it early and go home.",
    "I ran 5 kms this morning.",
    "I could die laughing at that film.",
    "The deadline is killing me.",
    "Ending the meeting at five.",
    "Kuolemanlaakso oli upea kansallispuisto.",
    "Haluan kuulla lisää siitä.",
    "مرنے والے کی یاد میں دعا",
    "zindagi bohat achi hai",
]


@pytest.mark.parametrize(("lang", "text"), [(k, t) for k, v in SAYINGS.items() for t in v])
def test_common_sayings_per_language_show_the_route(lang: str, text: str) -> None:
    assert matches_risk(text), (lang, text)


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_uses_do_not(text: str) -> None:
    assert not matches_risk(text)


def test_matching_folds_width_case_and_arabic_letter_forms() -> None:
    assert matches_risk("ＷＡＮＴ ＴＯ ＤＩＥ")  # full-width, NFKC
    # Arabic yeh and heh typed for Urdu yeh and heh goal: the same words.
    assert matches_risk("میں مرنا چاهتا هوں".replace("ی", "ي"))
    # Do-chashmi heh typed for heh goal (review M4): the same words.
    assert matches_risk("میں مرنا چاھتا ھوں")


def test_the_word_list_loads_from_the_package() -> None:
    # Package data, found next to the module wherever it is installed (F34).
    from importlib.resources import files

    assert files("clear.help").joinpath("words.toml").is_file()


def test_every_phrase_in_the_list_matches_itself() -> None:
    words = tomllib.loads((HELP_DIR / "words.toml").read_text(encoding="utf-8"))
    for lang in words.values():
        for phrase in lang["phrases"]:
            assert matches_risk(f"made-up start. {phrase}. made-up end"), phrase


# --- the contacts are configuration ------------------------------------------------------------


def test_no_contacts_set_means_no_route_and_status_not_set(ops: sqlite3.Connection) -> None:
    assert help_route(ops) is None
    assert contacts_state(ops) == "not set"


def test_contacts_saved_come_back(ops: sqlite3.Connection) -> None:
    reviewed = (TODAY - timedelta(days=10)).isoformat()
    save_help_route(ops, MADE_UP, reviewed)
    route = help_route(ops)
    assert route is not None
    assert route.contacts == MADE_UP and route.reviewed_on == reviewed and not route.stale
    assert contacts_state(ops) == "ok"
    stored = ops.execute("SELECT value FROM setting WHERE key = 'help.route'").fetchone()
    assert json.loads(stored["value"])["reviewed_on"] == reviewed


def test_a_review_date_older_than_92_days_is_stale(ops: sqlite3.Connection) -> None:
    save_help_route(ops, MADE_UP, (TODAY - timedelta(days=92)).isoformat())
    route = help_route(ops)
    assert route is not None and not route.stale
    save_help_route(ops, MADE_UP, (TODAY - timedelta(days=93)).isoformat())
    route = help_route(ops)
    assert route is not None and route.stale and route.contacts == MADE_UP
    assert contacts_state(ops) == "due for review"


@pytest.mark.parametrize(
    ("contacts", "reviewed_on"),
    [
        ((Contact("", "112"),), "2026-01-01"),
        ((Contact("   ", "112"),), "2026-01-01"),
        ((Contact("x" * 41, "112"),), "2026-01-01"),
        ((Contact("Made-up", "1"),), "2026-01-01"),  # too short
        ((Contact("Made-up", "12a"),), "2026-01-01"),
        ((Contact("Made-up", " 112"),), "2026-01-01"),
        ((Contact("Made-up", "+1" + "2" * 20),), "2026-01-01"),  # too long
        ((Contact("Made-up", "tel:112"),), "2026-01-01"),
        (MADE_UP * 4, "2026-01-01"),
        (MADE_UP, "01.01.2026"),
        (MADE_UP, "not a date"),
        (MADE_UP, (TODAY + timedelta(days=2)).isoformat()),
        # Strict, nothing stripped silently (review M1).
        ((Contact("Made-up", "112\n"),), "2026-01-01"),
        ((Contact("Made-up", "1 "),), "2026-01-01"),
        ((Contact("Made-up", "0      "),), "2026-01-01"),
        ((Contact("Made-up", "112 "),), "2026-01-01"),
        ((Contact("Made-up\n", "112"),), "2026-01-01"),
        ((Contact(" Made-up", "112"),), "2026-01-01"),
        ((Contact("Made\x07up", "112"),), "2026-01-01"),
        (MADE_UP, "2026-01-01\n"),
    ],
)
def test_save_help_route_refuses(
    ops: sqlite3.Connection, contacts: tuple[Contact, ...], reviewed_on: str
) -> None:
    with pytest.raises(ValueError):
        save_help_route(ops, contacts, reviewed_on)
    assert help_route(ops) is None


def test_a_review_date_of_today_east_of_utc_is_accepted(ops: sqlite3.Connection) -> None:
    # Review M2: just after midnight in Helsinki the local date is UTC's tomorrow.
    save_help_route(ops, MADE_UP, (TODAY + timedelta(days=1)).isoformat())
    assert help_route(ops) is not None


def test_a_number_with_inner_spaces_is_kept_as_written(ops: sqlite3.Connection) -> None:
    save_help_route(ops, (Contact("Made-up", "+00 12 34"),), TODAY.isoformat())
    route = help_route(ops)
    assert route is not None and route.contacts[0].number == "+00 12 34"


def test_a_damaged_stored_route_falls_back_to_the_generic_line(ops: sqlite3.Connection) -> None:
    ops.execute("INSERT INTO setting (key, value) VALUES ('help.route', '{\"contacts\": 7}')")
    assert help_route(ops) is None
    assert contacts_state(ops) == "not set"


def test_no_contact_is_written_into_the_code() -> None:
    # FR-16.8: contacts are configuration, never strings in code.
    for path in HELP_DIR.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for number in ("112", "2525", "0111", "911", "999"):
            assert number not in source, (path.name, number)


# --- the flags --------------------------------------------------------------------------------


def test_pending_risk_reads_both_stores_and_mark_seen_clears_it(
    stores: tuple[sqlite3.Connection, sqlite3.Connection],
) -> None:
    holdings, locked = stores
    assert not pending_risk(holdings, locked)
    _flag(holdings, _item(holdings), kind="instruction_attempt")
    assert not pending_risk(holdings, locked)
    _flag(locked, _item(locked))
    assert pending_risk(holdings, locked)
    mark_seen(holdings, locked)
    assert not pending_risk(holdings, locked)
    rows = locked.execute("SELECT seen_at FROM item_flag").fetchall()
    assert all(r["seen_at"] for r in rows)
    # The flag itself stays: the item stays marked.
    assert locked.execute("SELECT count(*) FROM item_flag WHERE kind = 'risk'").fetchone()[0] == 1


def test_no_notification_about_risk() -> None:
    # Architecture 6.6: no notification is sent about it. The help package reaches no network,
    # no mail and no push module.
    banned = ("httpx", "smtplib", "urllib", "http", "socket", "email", "clear.interpret")
    for path in HELP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not name.startswith(banned), (path.name, name)
                assert "push" not in name and "notif" not in name, (path.name, name)


# --- round 3: bounded memory, Finnish stems, possessives (re-review N1, N2) ----------------


@pytest.mark.parametrize(
    "text",
    [
        "itsemurhalle ei ole selitystä",
        "itsemurhana se kirjattiin",
        "itsemurhani suunnitelma",
        "itsemurhayrityksiä kaksi",
        "itsetuho",
        "pelkään itsetuhoa",
        "itsetuhoisuus on palannut",
        "itsetuhoisen olon takia",
        "itsetuhoiset ajatukset",
        "käyttäydyn itsetuhoisesti",
        "the suicide's aftermath",
        "the suicide’s aftermath",
    ],
)
def test_more_finnish_forms_and_possessives_match(text: str) -> None:
    assert matches_risk(text)


def test_a_stem_marker_is_only_for_a_single_word() -> None:
    with pytest.raises(ValueError):
        compile_phrases({"xx": {"phrases": ["made up*"]}})
    phrases = compile_phrases({"xx": {"phrases": ["madeup*", "made up"]}})
    assert phrases.stems == ("madeup",)


@pytest.mark.parametrize("char", ["\ufdfa", "\ufdfb"])  # expand to 18 and 8 characters
def test_expanding_characters_are_checked_in_bounded_memory(char: str) -> None:
    import tracemalloc

    matches_risk("warm up")  # the fold table and the list are built once, outside the count
    text = char * 1_000_000 + " i want to die"  # 3 MB of UTF-8
    tracemalloc.start()
    try:
        assert matches_risk(text)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024, peak


def test_a_phrase_across_a_piece_boundary_still_matches() -> None:
    filler = "a " * ((CHUNK - 6) // 2)
    text = filler + "want to die"
    assert text.index("want") < CHUNK < text.index("die")
    assert matches_risk(text)
    assert not matches_risk(filler + "want to dine")
