"""Storage tests: accounts, stats, awards, settings and game history."""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from blaze.state import FIRST_GAME_ID, GameServer, Registry
from blaze.storage import Storage, title_for_service


@contextlib.contextmanager
def make_store(tmp_path, **group_files):
    """A Storage whose default stat list is the given ``file.txt=body`` set."""
    templates = tmp_path / "templates"
    templates.mkdir()
    for name, body in group_files.items():
        (templates / f"{name}.txt").write_text(body)
    store = Storage(tmp_path / "state")
    try:
        store.import_templates(templates)
        yield store
    finally:
        store.close()


@pytest.fixture()
def storage(tmp_path):
    with make_store(
        tmp_path,
        player_awards="r01_00=0.00\nr05_00=0.00\n",
        player_core="rank=0.00\nsc_general=0.00\n",
        player_weapons1="c_arM16__kwa_g=0.00\n",
        userstats="r01_00=0.00\n",
    ) as store:
        yield store.for_title("alpha")


@pytest.fixture()
def database(tmp_path):
    """The unscoped Storage, for tests that span titles."""
    store = Storage(tmp_path / "state")
    yield store
    store.close()


# -- accounts --------------------------------------------------------------

def test_login_creates_then_reuses_an_account(storage):
    first = storage.login("patrick")
    second = storage.login("patrick")
    assert first.persona_id == second.persona_id
    assert first.name == "patrick"


def test_persona_ids_are_order_sensitive(storage):
    """The original summed character codes, so "ab" and "ba" collided."""
    assert Storage.persona_id_for("ab") != Storage.persona_id_for("ba")


def test_colliding_names_get_distinct_ids(storage, monkeypatch):
    monkeypatch.setattr(Storage, "persona_id_for", staticmethod(lambda name: 424242))
    assert storage.login("one").persona_id != storage.login("two").persona_id


def test_a_bare_name_finds_the_machines_it_plays_from(database):
    """The client logs in as "patrick@laptop"; the admin commands take names.

    An exact lookup would answer "no player named patrick" for the name the
    README tells you to type.
    """
    beta = database.for_title("beta")
    for name in ("patrick", "patrick@laptop", "patrick@desktop", "patricia@laptop"):
        beta.login(name)

    assert [row["name"] for row in database.accounts_named("patrick")] == [
        "patrick", "patrick@desktop", "patrick@laptop"]
    # Names are stored NOCASE, so the qualified ones match that way too.
    assert len(database.accounts_named("PATRICK")) == 3
    assert [row["name"] for row in database.accounts_named("patrick@laptop")] == [
        "patrick@laptop"]


def test_new_account_starts_with_the_full_stat_list(storage):
    account = storage.login("fresh")
    stats = dict(storage.stats(account.persona_id))
    assert stats["rank"] == "0.00"
    assert len(stats) == len(storage.stat_definitions())


# -- stats and awards ------------------------------------------------------

def test_stats_come_back_in_group_order(storage):
    account = storage.login("ordered")
    names = [name for name, _ in storage.stats(account.persona_id)]
    assert names == [name for _, name in storage.stat_definitions()]


def test_report_replaces_and_accumulates(storage):
    account = storage.login("player")
    storage.apply_report(account.persona_id, {"rank": 5.0})
    assert dict(storage.stats(account.persona_id))["rank"] == "5.00"

    # A plain stat is replaced...
    storage.apply_report(account.persona_id, {"rank": 7.0})
    assert dict(storage.stats(account.persona_id))["rank"] == "7.00"

    # ...while a cumulative one adds to what is stored.
    storage.save_stats(account.persona_id, [("c___k_g", "3")])
    storage.apply_report(account.persona_id, {"c___k_g": 4.0})
    assert dict(storage.stats(account.persona_id))["c___k_g"] == "7.00"


def test_report_matches_names_with_a_numeric_suffix(storage):
    account = storage.login("suffix")
    changed = storage.apply_report(account.persona_id, {"rank_0": 3.0})
    assert changed == 1
    assert dict(storage.stats(account.persona_id))["rank"] == "3.00"


def test_stats_outside_the_template_are_still_kept(storage):
    """The reference list does not cover everything the builds track.

    A recorded Alpha Trial round reports 15 names that are in no file the
    repack ships; dropping them threw away the only record of the round.
    """
    account = storage.login("unlisted")
    assert storage.apply_report(account.persona_id, {"c_kany__sa_g": 3.0}) == 1
    assert dict(storage.stats(account.persona_id))["c_kany__sa_g"] == "3.00"


def test_awards_are_recorded_when_earned(storage):
    account = storage.login("winner")
    storage.apply_report(account.persona_id, {"r01_00": 1.0, "rank": 2.0})
    awards = storage.awards(account.persona_id)
    assert [code for code, _, _ in awards] == ["r01_00"]  # rank is not an award

    first_time = awards[0][2]
    storage.apply_report(account.persona_id, {"r01_00": 3.0})
    updated = storage.awards(account.persona_id)
    assert updated[0][1] == 3.0
    assert updated[0][2] == first_time  # first-awarded time is kept


def test_a_failed_report_leaves_stats_untouched(storage, monkeypatch):
    """A crash mid-report must not half-write a career."""
    account = storage.login("safe")
    storage.apply_report(account.persona_id, {"rank": 4.0})

    class FailingConnection:
        """Passes everything through but fails the first bulk write."""

        def __init__(self, real):
            self._real = real
            self._failed = False

        def executemany(self, *args, **kwargs):
            if not self._failed:
                self._failed = True
                raise sqlite3.OperationalError("disk full")
            return self._real.executemany(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def __enter__(self):
            return self._real.__enter__()

        def __exit__(self, *args):
            return self._real.__exit__(*args)

    real = storage._storage.db
    storage._storage.db = FailingConnection(real)
    with pytest.raises(sqlite3.OperationalError):
        storage.apply_report(account.persona_id, {"rank": 99.0, "sc_general": 5.0})
    storage._storage.db = real
    assert dict(storage.stats(account.persona_id))["rank"] == "4.00"


def test_settings_round_trip(storage):
    account = storage.login("settings")
    assert storage.settings(account.persona_id) == ""
    storage.save_settings(account.persona_id, "blob-data")
    assert storage.settings(account.persona_id) == "blob-data"


def test_stats_survive_a_restart(storage, tmp_path):
    account = storage.login("persistent")
    storage.apply_report(account.persona_id, {"rank": 42.0})
    storage._storage.close()

    reopened = Storage(tmp_path / "state")
    try:
        alpha = reopened.for_title("alpha")
        assert dict(alpha.stats(account.persona_id))["rank"] == "42.00"
        assert alpha.login("persistent").persona_id == account.persona_id
    finally:
        reopened.close()


def test_a_report_adds_to_the_career_rather_than_replacing_it(storage):
    """Reports are deltas — the server says so: "Using delta stats processing".

    Treating them as absolute meant a career never grew past a single round.
    """
    account = storage.login("accumulating")
    storage.apply_report(account.persona_id, {"sc_general": 100.0})
    storage.apply_report(account.persona_id, {"sc_general": 250.0})
    assert dict(storage.stats(account.persona_id))["sc_general"] == "350.00"

    storage.apply_report(account.persona_id, {"c_arM16__kwa_g": 4.0})
    storage.apply_report(account.persona_id, {"c_arM16__kwa_g": 3.0})
    assert dict(storage.stats(account.persona_id))["c_arM16__kwa_g"] == "7.00"


def test_rank_is_absolute_not_a_delta(storage):
    account = storage.login("ranked")
    storage.apply_report(account.persona_id, {"rank": 12.0})
    storage.apply_report(account.persona_id, {"rank": 13.0})
    assert dict(storage.stats(account.persona_id))["rank"] == "13.00"


# -- unlocks ---------------------------------------------------------------

def test_unlock_all_uses_the_build_s_own_thresholds(tmp_path):
    """There is no "unlocked" flag; unlocks are gated on counters.

    The numbers are the build's own, read out of its data and shipped in
    progression/alpha.json: the score each ladder ends at, the kill count the
    last weapon gate wants, and the points the top rank needs.
    """
    from blaze.storage import progression

    ladders = progression("alpha")
    store = Storage(tmp_path)
    try:
        title = store.for_title("alpha")
        account = title.login("patrick")
        counts = title.unlock_all(account.persona_id)
        stats = dict(title.stats(account.persona_id))
    finally:
        store.close()

    assert counts["score"] and counts["progress"] and counts["ranks"]
    # A kit ladder ends where the build says it does: 41,000 for the alpha.
    assert float(stats["sc_assault"]) == ladders["score_buckets"]["sc_assault"]
    assert ladders["score_buckets"]["sc_assault"] == 41_000
    # And a weapon counter clears the last gate the build defines: 350 kills,
    # rather than the million it used to be given.
    assert float(stats["c_arM16__kwa_g"]) == 350.0
    assert max(max(g) for g in ladders["gates"].values()) == 350.0
    # A bucket that gates nothing carries the rank instead, which the client
    # works out from the score -- and that curve runs past the rank table.
    assert float(stats["sc_general"]) == 2_000_000
    assert stats["rank"] == "145.00"
    assert ladders["top_rank_points"] == 950_000   # where the data table ends
    assert stats["r03_00"] == "1.00"            # a rank's award row
    assert stats["r01_01"] == "0.00"            # not one


def test_unlock_all_falls_back_for_a_build_we_have_no_tables_for(tmp_path):
    """Retail has no extraction here, so it gets the blunt old numbers."""
    with make_store(
        tmp_path,
        player_core="rank=0.00\nsc_general=0.00\n",
        player_awards="r01_00=0.00\nr01_01=0.00\n",
        player_weapons1="c_arM16__kwa_g=0.00\n",
    ) as store:
        title = store.for_title("retail")
        account = title.login("patrick")
        title.unlock_all(account.persona_id)
        stats = dict(title.stats(account.persona_id))

        assert stats["rank"] == "145.00"
        assert float(stats["c_arM16__kwa_g"]) == 1_000_000
        assert float(stats["sc_general"]) == 2_000_000


# -- stat templates --------------------------------------------------------

def test_reporting_a_stat_widens_what_the_title_is_served(tmp_path):
    """A build only reports stats its own template defines.

    So a reported name we are not serving is proof the list is too narrow —
    until it is widened the value is stored and then never handed back, which
    reads as a career that resets every session.
    """
    with make_store(tmp_path, player_core="rank=0.00\n") as store:
        trial = store.for_title("trial")
        assert "c_kany__sa_g" not in [name for _, name in trial.stat_definitions()]

        trial.apply_report(4242, {"c_kany__sa_g": 5.0})

        # served exactly once, and with the value that was stored
        served = [name for _, name in trial.stat_definitions()]
        assert served.count("c_kany__sa_g") == 1
        values = dict(zip(served, trial.group_values(4242), strict=True))
        assert values["c_kany__sa_g"] == "5.00"

        # a second report of the same name does not duplicate it
        trial.apply_report(4242, {"c_kany__sa_g": 2.0})
        assert [name for _, name in trial.stat_definitions()].count(
            "c_kany__sa_g") == 1


def test_the_bundled_beta_list_is_installed(tmp_path):
    """The Open Beta build has no slot for most of the retail stat list."""
    store = Storage(tmp_path / "state")
    try:
        beta = [name for _, name in store.stat_definitions("beta")]
        assert "rank" in beta            # a stat that build does track
        assert "rs_time" not in beta     # two of the 739 it rejects by name
        assert "xp4ma05_00" not in beta
    finally:
        store.close()


# -- game history ----------------------------------------------------------

def test_game_history_records_players(storage):
    account = storage.login("gamer")
    row = storage.start_game(1, name="Test Server", level="MP_Subway",
                             mode="RushLarge", max_players=32, host="127.0.0.1")
    storage.record_join(row, account.persona_id, slot=1)
    storage.record_leave(row, account.persona_id)
    storage.end_game(row)

    games = storage._storage.recent_games()
    assert len(games) == 1
    assert games[0]["name"] == "Test Server"
    assert games[0]["level"] == "MP_Subway"
    assert games[0]["players"] == 1
    assert games[0]["ended_at"] is not None


def test_open_games_are_closed_on_startup(storage, tmp_path):
    storage.start_game(1, name="Crashed", level="", mode="", max_players=8,
                       host="127.0.0.1")
    storage._storage.close()
    reopened = Storage(tmp_path / "state")
    try:
        reopened.close_open_games()
        assert reopened.recent_games()[0]["ended_at"] is not None
    finally:
        reopened.close()


def test_game_ids_keep_counting_up(storage):
    """Each game gets its own id, and they survive a restart.

    Counting starts at 2: id 1 is the matchmaking request a client makes
    when it does not care which server it lands on, so no game may hold it.
    """
    database = storage._storage
    assert database.next_game_id() == FIRST_GAME_ID == 2
    first = storage.start_game(database.next_game_id(), name="One", level="",
                               mode="", max_players=8, host="127.0.0.1")
    assert database.next_game_id() == 3
    storage.start_game(3, name="Two", level="", mode="", max_players=8,
                       host="127.0.0.1")
    storage.end_game(first)
    # Ending a game does not release its id.
    assert database.next_game_id() == 4


def test_game_ids_continue_after_a_restart(storage, tmp_path):
    storage.start_game(storage.next_game_id(), name="Before restart", level="",
                       mode="", max_players=8, host="127.0.0.1")
    storage._storage.close()
    reopened = Storage(tmp_path / "state")
    try:
        assert reopened.next_game_id() == 3
    finally:
        reopened.close()


def test_ids_are_unique_across_titles(database):
    alpha = database.for_title("alpha")
    beta = database.for_title("beta")
    alpha.start_game(database.next_game_id(), name="A", level="", mode="",
                     max_players=8, host="127.0.0.1")
    beta.start_game(database.next_game_id(), name="B", level="", mode="",
                    max_players=8, host="127.0.0.1")
    ids = [row["blaze_game_id"] for row in database.recent_games()]
    assert sorted(ids) == [2, 3]   # 1 is reserved for matchmaking


def test_a_live_game_never_loses_its_id():
    """The registry steps past an id a running game still holds."""
    registry = Registry()

    class LiveConnection:
        alive = True
        title = "beta"

    running = GameServer(game_id=5, connection=LiveConnection())
    registry.add_server(running)
    assert registry.new_game_id(5) == 6   # 5 is in use
    assert registry.new_game_id(9) == 9   # anything else is taken as offered


# -- migration -------------------------------------------------------------

def test_legacy_player_directories_are_imported(tmp_path):
    state = tmp_path / "state"
    legacy = state / "users" / "750"
    legacy.mkdir(parents=True)
    (legacy / "name.txt").write_text("oldtimer")
    (legacy / "userstats.txt").write_text("rank=12.00\nsc_general=3.50\n")
    (legacy / "usersettings.txt").write_text("old-settings")

    store = Storage(state)
    try:
        alpha = store.for_title("alpha")
        stats = dict(alpha.stats(750))
        assert stats["rank"] == "12.00"
        assert alpha.settings(750) == "old-settings"
        assert alpha.login("oldtimer").persona_id == 750
        assert not (state / "users").exists()  # moved aside after importing
    finally:
        store.close()


# -- per-title separation ---------------------------------------------------

@pytest.mark.parametrize("service,expected", [
    ("battlefield-3-pc-trial", "alpha"),
    ("battlefield-3-pc-beta", "beta"),
    ("battlefield-3-pc", "retail"),
    ("", "alpha"),
    ("Some Other Title!", "some-other-title"),
])
def test_service_names_map_to_titles(service, expected):
    assert title_for_service(service) == expected


def test_alpha_and_beta_careers_are_separate(database):
    """The two builds have different stat sets; a shared career corrupts both."""
    alpha = database.for_title("alpha")
    beta = database.for_title("beta")

    in_alpha = alpha.login("patrick")
    in_beta = beta.login("patrick")
    alpha.save_stats(in_alpha.persona_id, [("rank", "0")])
    beta.save_stats(in_beta.persona_id, [("rank", "0")])

    alpha.apply_report(in_alpha.persona_id, {"rank": 10.0})
    beta.apply_report(in_beta.persona_id, {"rank": 3.0})

    assert dict(alpha.stats(in_alpha.persona_id))["rank"] == "10.00"
    assert dict(beta.stats(in_beta.persona_id))["rank"] == "3.00"

    alpha.save_settings(in_alpha.persona_id, "alpha-settings")
    assert beta.settings(in_beta.persona_id) == ""


def test_awards_do_not_leak_between_titles(database, tmp_path):
    templates = tmp_path / "t"
    templates.mkdir()
    (templates / "player_awards.txt").write_text("r01_00=0.00\n")
    database.import_templates(templates)

    alpha = database.for_title("alpha")
    beta = database.for_title("beta")
    account = alpha.login("shared-name")
    beta.login("shared-name")

    alpha.apply_report(account.persona_id, {"r01_00": 1.0})
    assert len(alpha.awards(account.persona_id)) == 1
    assert beta.awards(account.persona_id) == []


def test_game_history_is_per_title(database):
    alpha = database.for_title("alpha")
    beta = database.for_title("beta")
    alpha.start_game(1, name="Alpha Server", level="MP_Subway", mode="RushLarge",
                     max_players=32, host="127.0.0.1")
    beta.start_game(1, name="Beta Server", level="MP_007", mode="ConquestLarge",
                    max_players=64, host="127.0.0.1")

    assert [row["name"] for row in database.recent_games(title="alpha")] == ["Alpha Server"]
    assert [row["name"] for row in database.recent_games(title="beta")] == ["Beta Server"]
    assert len(database.recent_games()) == 2
    assert sorted(database.titles()) == []  # no players logged in yet


# -- command line ----------------------------------------------------------

@pytest.mark.parametrize("argv,expected", [
    (["--show", "summary"], 0),
    (["--show", "players"], 0),
    (["--show", "games"], 0),
    (["--unlock", "nobody"], 1),        # no such player
    (["--unlock", "patrick"], 0),
])
def test_one_shot_commands_run(argv, expected, tmp_path, capsys):
    """Every --flag reaches a function that exists.

    Cheap, and it is the failure a deletion pass produces: the flag survives
    while what it calls does not, which no other test here notices.
    """
    from blaze.__main__ import main

    Storage(tmp_path).for_title("beta").login("patrick")
    assert main(argv + ["--data", str(tmp_path)]) == expected
    assert capsys.readouterr().out or expected  # said something, or failed loudly


def test_show_player_honours_title(tmp_path, capsys):
    """--show <name> --title scopes to that career.

    A name has one career per title, and they hold different progress; the
    filter used to be accepted and dropped, so the beta career of a player
    who also has an alpha one could not be printed at all.
    """
    from blaze.__main__ import main

    storage = Storage(tmp_path)
    for title in ("alpha", "beta"):
        storage.for_title(title).login("patrick")
    storage.close()

    assert main(["--show", "patrick", "--title", "beta",
                 "--data", str(tmp_path)]) == 0
    scoped = capsys.readouterr().out
    assert "— beta" in scoped
    assert "— alpha" not in scoped

    assert main(["--show", "patrick", "--data", str(tmp_path)]) == 0
    both = capsys.readouterr().out
    assert "— alpha" in both and "— beta" in both


def test_scoped_matches_the_methods_that_take_a_title():
    """TitleStore.SCOPED must name exactly the title-first methods.

    The set is written by hand and binds the title as the first argument.
    Adding a title-first method to Storage without listing it here calls it
    with the persona id where the title belongs — a silent cross-title write
    that no other test would notice.  Listing one that is not title-first is
    just as wrong, and eats its real first argument.
    """
    import inspect

    from blaze.storage import TitleStore

    title_first = {
        name for name, member in inspect.getmembers(Storage, inspect.isfunction)
        if not name.startswith("_")
        and list(inspect.signature(member).parameters)[1:2] == ["title"]
    }
    # for_title is the factory that makes a TitleStore, not an operation on
    # one; binding it would hand back a store for the title it already has.
    assert title_first - {"for_title"} == TitleStore.SCOPED


def test_a_database_from_another_schema_is_refused(tmp_path):
    """An unreadable database says so instead of half-working.

    There is nothing to migrate from — the schema has only ever had one
    released version — so a stamp that is neither 0 nor current means the
    file was written by a build that is not this one.
    """
    import sqlite3 as sql

    state = tmp_path / "state"
    state.mkdir(parents=True)
    old = sql.connect(state / "blaze.db")
    old.execute("PRAGMA user_version = 99")
    old.commit()
    old.close()

    with pytest.raises(RuntimeError, match="schema version 99"):
        Storage(state)
