"""Persistence: accounts, statistics, awards and game history in SQLite.

Everything lives in one database file (``blaze.db`` under the state
directory).  The original emulator kept a directory per player with a
1400-line ``userstats.txt`` that it rewrote wholesale after every round —
a crash mid-write cost a career, two players reporting at once raced, and
nothing recorded which games had ever been played.  Here each stat is a row,
updates run in a transaction, and finished games keep their history.

Layout
    players        one row per account, keyed by persona id
    stats          (persona, name) -> value, with its stat-group category
    awards         stats from the award categories that a player has earned
    settings       the opaque per-player settings blob the client stores
    games          every game a dedicated server has registered
    game_players   who played in which game, and when

The stat *definitions* are each build's own, read out of the game rather
than copied from the repack's server files, and shipped as
``stats/<title>.list``.  A title with no list of its own falls back to the
per-group files under ``stats/default/`` — see "Stat definitions" in
../README.md.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from .state import FIRST_GAME_ID, FIRST_PLAYER_PERSONA_ID

log = logging.getLogger(__name__)

SCHEMA_VERSION = 3

#: Stat groups the client asks for, in the order the reply must list them.
STAT_GROUPS = (
    ("player_awards", "player_awards.txt"),
    ("player_awards2", "player_awards2.txt"),
    ("player_weapons1", "player_weapons1.txt"),
    ("player_statcategory", "player_statcategory.txt"),
    ("player_core", "player_core.txt"),
    ("coopplayer_coop", "coopplayer_coop.txt"),
    ("player_reset", "player_reset.txt"),
)

#: Where a stat goes when its group is not one of :data:`STAT_GROUPS` — an
#: older career, or a name learnt from a round report.
UNGROUPED_STAT_GROUP = "player_statcategory"

#: Stat lists shipped with this backend: ``stats/<title>.list``, read out of
#: the games themselves, plus the ``stats/default/`` group files that a title
#: with no list of its own falls back to.
BUNDLED_TEMPLATES = Path(__file__).resolve().parent / "stats"

#: Rank table and unlock ladders per title, from the same extraction.  Static
#: reference data, so it is read where it is rather than copied into the
#: state directory.
BUNDLED_PROGRESSION = Path(__file__).resolve().parent / "progression"

#: Service name (CDAT.SVCN in PreAuth) -> the title slug we store data under.
#: BF3's alpha and beta are different games with different stat sets, so each
#: keeps its own accounts, careers and game history.
TITLES = {
    "battlefield-3-pc-trial": "alpha",
    "battlefield-3-pc-beta": "beta",
    "battlefield-3-pc": "retail",
}
DEFAULT_TITLE = "alpha"

#: The stat list a title without its own falls back to.  Also refused as a
#: title in its own right — see :func:`title_for_service`.
DEFAULT_STATS_DIR = "default"


def title_for_service(service_name: str) -> str:
    """Map a Blaze service name onto a short, filesystem-safe title slug.

    Replacing every non-alphanumeric character is what keeps the result
    inside the stats directory: a separator, a dot or a NUL cannot survive
    it, so no service name reaches a sibling of that directory.

    ``default`` is the one slug refused outright.  It is the fallback stat
    list every title without its own falls back to, so a peer that claimed
    it could write into the shipped reference data and have the additions
    served to every other title.
    """
    name = (service_name or "").strip().lower()
    if not name:
        return DEFAULT_TITLE
    if name in TITLES:
        return TITLES[name]
    slug = "".join(char if char.isalnum() else "-" for char in name).strip("-")
    if not slug or slug == DEFAULT_STATS_DIR:
        return DEFAULT_TITLE
    return slug


#: Categories whose stats are awards/ribbons rather than counters.
AWARD_CATEGORIES = ("player_awards", "player_awards2")

#: What gates an unlock.  BF3 has no "unlocked" flag: an attachment appears
#: once its weapon's kill counter passes a threshold, a rank once the score
#: does.  Unlocking everything means putting these counters past every one.
UNLOCK_SUFFIXES = (
    "__kwa_g",   # kills with a weapon — gates that weapon's attachments
    "__sw_g",    # the same weapon's service star
    "__ki_g",    # kills in a vehicle — gates that vehicle's unlocks
)
#: Score counters gate ranks and the per-kit unlock trees.
UNLOCK_PREFIX = "sc_"
#: The award rows for ranks, ``r01_00`` .. ``r45_00``.
RANK_AWARD = re.compile(r"r\d+_00")

#: What to push a counter to when a build ships no gate list of its own:
#: past any threshold one is likely to hold.  The alpha and beta both do ship
#: one, and use it instead — see :func:`progression`.
UNLOCK_COUNTER_VALUE = 1_000_000.0

#: The score to hand a bucket that gates nothing.  Not from the data: the
#: rank table there ends at rank 45, and the client keeps computing Colonel
#: service stars past it, up to Colonel 100 at two million.  Overshooting
#: does not clamp — a hundred million shows no rank at all — so this is the
#: measured top of that curve.  See "Unlocks" in blaze/README.md.
UNLOCK_SCORE_VALUE = 2_000_000.0
#: The rank that score reaches.  The stat is cosmetic (the client works the
#: rank out from the score), but a career should not disagree with itself.
MAX_RANK = 145

#: Prefixes of stats that accumulate across rounds rather than replacing the
#: old value.  A report carries what happened *this round* — the server logs
#: "Using delta stats processing" and means it — so score and counters are
#: added; rank, elo and the award rows are absolute and are replaced.
CUMULATIVE_PREFIXES = ("c_", "sc_")

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    title      TEXT    NOT NULL,
    persona_id INTEGER NOT NULL,
    name       TEXT    NOT NULL COLLATE NOCASE,
    created_at TEXT    NOT NULL,
    last_seen  TEXT    NOT NULL,
    PRIMARY KEY (title, persona_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_players_name ON players(title, name);

CREATE TABLE IF NOT EXISTS stats (
    title      TEXT    NOT NULL,
    persona_id INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    category   TEXT    NOT NULL DEFAULT '',
    value      REAL    NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (title, persona_id, name)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS awards (
    title            TEXT    NOT NULL,
    persona_id       INTEGER NOT NULL,
    code             TEXT    NOT NULL,
    value            REAL    NOT NULL,
    first_awarded_at TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    PRIMARY KEY (title, persona_id, code)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS settings (
    title      TEXT    NOT NULL,
    persona_id INTEGER NOT NULL,
    blob       TEXT    NOT NULL DEFAULT '',
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (title, persona_id)
);

CREATE TABLE IF NOT EXISTS games (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT    NOT NULL DEFAULT '',
    blaze_game_id INTEGER NOT NULL,
    name          TEXT    NOT NULL DEFAULT '',
    level         TEXT    NOT NULL DEFAULT '',
    mode          TEXT    NOT NULL DEFAULT '',
    max_players   INTEGER NOT NULL DEFAULT 0,
    host          TEXT    NOT NULL DEFAULT '',
    started_at    TEXT    NOT NULL,
    ended_at      TEXT
);

CREATE TABLE IF NOT EXISTS game_players (
    game_row   INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    persona_id INTEGER NOT NULL,
    slot       INTEGER NOT NULL DEFAULT 0,
    joined_at  TEXT    NOT NULL,
    left_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_game_players_game ON game_players(game_row);
CREATE INDEX IF NOT EXISTS idx_game_players_persona ON game_players(persona_id);
CREATE INDEX IF NOT EXISTS idx_games_started ON games(started_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@functools.lru_cache(maxsize=None)
def progression(title: str) -> dict:
    """A build's rank table and unlock ladders, or {} for a build we lack.

    Read out of each build's own data rather than out of the repack's server
    files; see "Unlocks" in ../README.md for what each number is.
    """
    try:
        data = json.loads((BUNDLED_PROGRESSION / f"{title}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("thresholds", {})


def _read_stat_list(path: Path) -> list[tuple[str, str]]:
    """``(category, name)`` per line, in file order; empty when there is none."""
    entries: list[tuple[str, str]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        category, _, name = line.partition(" ")
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            entries.append((category, name))
    return entries


def _read_pairs(path: Path) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return pairs
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        name, _, value = line.partition("=")
        pairs.append((name.strip(), value.strip()))
    return pairs


@dataclass(slots=True)
class Account:
    persona_id: int
    name: str


class Storage:
    """SQLite-backed accounts, stats, awards and game history."""

    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir)
        self.stats_dir = self.root / "stats"
        self.default_dir = self.stats_dir / DEFAULT_STATS_DIR
        self.database_path = self.root / "blaze.db"
        try:
            # 0700/0600 throughout: the database holds every player's career
            # and settings, and the default modes leave it readable by every
            # local account on a shared host.
            self.default_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            existed = self.database_path.exists()
            self.db = sqlite3.connect(self.database_path, check_same_thread=False)
            if not existed:
                self.database_path.chmod(0o600)
        except (OSError, sqlite3.Error) as error:
            raise RuntimeError(
                f"cannot open the state directory {self.root} ({error}). "
                "In a container, mount a volume there and run as a user that "
                'owns it (podman run --userns keep-id --user "$(id -u)").'
            ) from error
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._check_schema()
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.db.commit()
        self._stat_names: dict[str, list[tuple[str, str]]] = {}
        #: {title: {stat name: category}} — the inverted view every writer wants
        self._stat_categories: dict[str, dict[str, str]] = {}
        # The lists bundled under stats/: a <title>.list read out of that
        # build, or the older group files for a title we have no build of.
        for bundled in sorted(BUNDLED_TEMPLATES.iterdir()):
            if bundled.is_dir():
                self.import_templates(bundled, into=bundled.name)
            elif bundled.suffix == ".list":
                self.import_stat_list(bundled)
        self._import_legacy_users()

    def _check_schema(self) -> None:
        """Refuse a database this build cannot read, rather than corrupt it.

        The stamp only ever matches or is 0 (a fresh file): the schema has
        never been released under a different version, so there is nothing to
        migrate *from*.  When there is, the migration belongs here.
        """
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version in (0, SCHEMA_VERSION):
            return
        raise RuntimeError(
            f"{self.database_path} has schema version {version}, and this "
            f"build speaks version {SCHEMA_VERSION}. It cannot be read "
            "safely: move it aside to start a fresh career, or run the build "
            "that wrote it."
        )

    def for_title(self, title: str) -> TitleStore:
        """A view of this database scoped to one game title."""
        return TitleStore(self, title)

    def titles(self) -> list[str]:
        return [row["title"] for row in self.db.execute(
            "SELECT DISTINCT title FROM players ORDER BY title")]

    def close(self) -> None:
        try:
            self.db.commit()
            self.db.close()
        except sqlite3.Error:  # pragma: no cover
            pass

    # -- accounts ----------------------------------------------------------

    @staticmethod
    def persona_id_for(name: str) -> int:
        """Derive a stable persona id from the login name.

        A checksum that sums character codes would give "ab" and "ba" the
        the same player.  This mixes in position, and starts above the id the
        dedicated server reserves for itself.
        """
        digest = 0
        for index, char in enumerate(name.encode("utf-8")):
            digest = (digest * 131 + char + index) & 0xFFFFFF
        return FIRST_PLAYER_PERSONA_ID + digest

    def accounts_named(self, name: str, title: str | None = None) -> list[sqlite3.Row]:
        """Every career this name has, one row per title.

        A player name carries the machine it plays from ("patrick@laptop"),
        so a bare name finds the qualified careers it stands for as well as
        its own: one per machine that person has played from, plus whatever
        they earned before names carried a machine at all.  The prefix test
        is spelled with the column's own NOCASE collation, which a function
        result would otherwise drop.
        """
        query = ("SELECT title, persona_id, name, created_at, last_seen "
                 "FROM players WHERE (name = ? "
                 "OR substr(name, 1, ?) = ? COLLATE NOCASE)")
        parameters: tuple = (name, len(name) + 1, name + "@")
        if title:
            query += " AND title = ?"
            parameters += (title,)
        return list(self.db.execute(query + " ORDER BY title, name", parameters))

    def account_exists(self, title: str, name: str) -> bool:
        """Whether ``name`` already has a career in ``title``.

        Lets the login path tell "returning player" from "this will create an
        account", which is the only case that needs rate limiting.
        """
        return self.db.execute(
            "SELECT 1 FROM players WHERE title = ? AND name = ?",
            (title, name),
        ).fetchone() is not None

    def login(self, title: str, name: str) -> Account:
        """Look up or create the account for ``name`` within ``title``."""
        row = self.db.execute(
            "SELECT persona_id, name FROM players WHERE title = ? AND name = ?",
            (title, name),
        ).fetchone()
        if row is not None:
            self.db.execute(
                "UPDATE players SET last_seen = ? WHERE title = ? AND persona_id = ?",
                (_now(), title, row["persona_id"]),
            )
            self.db.commit()
            log.info("authenticated %r (persona %d, %s)",
                     row["name"], row["persona_id"], title)
            return Account(persona_id=row["persona_id"], name=row["name"])

        persona_id = self.persona_id_for(name)
        while self.db.execute(
            "SELECT 1 FROM players WHERE title = ? AND persona_id = ?",
            (title, persona_id),
        ).fetchone():
            persona_id += 1  # hash collision between two different names
        now = _now()
        self.db.execute(
            "INSERT INTO players (title, persona_id, name, created_at, last_seen) "
            "VALUES (?, ?, ?, ?, ?)",
            (title, persona_id, name, now, now),
        )
        self._seed_stats(title, persona_id)
        self.db.commit()
        log.info("created %s account %r (persona %d)", title, name, persona_id)
        return Account(persona_id=persona_id, name=name)

    def _ensure_player(self, title: str, persona_id: int, name: str = "") -> None:
        if self.db.execute("SELECT 1 FROM players WHERE title = ? AND persona_id = ?",
                           (title, persona_id)).fetchone():
            return
        now = _now()
        self.db.execute(
            "INSERT INTO players (title, persona_id, name, created_at, last_seen) "
            "VALUES (?, ?, ?, ?, ?)",
            (title, persona_id, name or f"persona-{persona_id}", now, now),
        )
        self._seed_stats(title, persona_id)

    def _seed_stats(self, title: str, persona_id: int) -> None:
        """Give a new account the full stat list at its default value."""
        now = _now()
        self.db.executemany(
            "INSERT OR IGNORE INTO stats (title, persona_id, name, category, value, "
            "updated_at) VALUES (?, ?, ?, ?, 0, ?)",
            [(title, persona_id, name, category, now)
             for category, name in self.stat_definitions(title)],
        )

    # -- stats -------------------------------------------------------------

    def import_stat_list(self, source: Path) -> bool:
        """Install a ``<title>.list`` unless the state directory has one."""
        target = self.stats_dir / source.name
        if target.exists():
            return False
        self.stats_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        self._stat_names.clear()
        self._stat_categories.clear()
        log.info("installed the %s stat list into %s", source.stem, target)
        return True

    def _template_dir(self, title: str | None = None) -> Path:
        """Where a title's stat definitions live.

        ``stats/<title>/`` if that build has its own list (the alpha and beta
        stat sets differ), otherwise the shared ``stats/default/``.
        """
        if title:
            specific = self.stats_dir / title
            if specific.is_dir() and any(specific.glob("*.txt")):
                return specific
        return self.default_dir

    def stat_definitions(self, title: str | None = None) -> list[tuple[str, str]]:
        """``(category, name)`` for every stat, in the order BF3 expects.

        A ``stats/<title>.list`` is that build's own list, in the order the
        build itself keeps it -- read out of its data rather than copied from
        the repack's server files, which match neither build.  Without one,
        the older per-group files stand in.
        """
        key = title or ""
        cached = self._stat_names.get(key)
        if cached is not None:
            return cached
        if title:
            listed = _read_stat_list(self.stats_dir / f"{title}.list")
            if listed:
                self._stat_names[key] = listed
                return listed
        directory = self._template_dir(title)
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for category, filename in STAT_GROUPS:
            for name, _ in _read_pairs(directory / filename):
                if name not in seen:
                    seen.add(name)
                    entries.append((category, name))
        if not entries and directory is not self.default_dir:
            entries = self.stat_definitions(None)
        self._stat_names[key] = entries
        return entries

    def stat_categories(self, title: str | None = None) -> dict[str, str]:
        """``{stat name: category}`` — the inverted view writers need."""
        key = title or ""
        categories = self._stat_categories.get(key)
        if categories is None:
            categories = {name: category
                          for category, name in self.stat_definitions(title)}
            self._stat_categories[key] = categories
        return categories

    def _extend_stats(self, title: str, names: list[str]) -> list[str]:
        """Widen a title's stat list by names its build has proved it knows.

        A build only ever *reports* stats its own template defines, so a
        reported name we are not serving is both safe to add and has to be —
        otherwise the value is stored and then never handed back, and the
        career appears to reset every session.  Returns the names added.
        """
        listed = self.stat_categories(title)
        fresh = [name for name in dict.fromkeys(names) if name not in listed]
        if not fresh:
            return []
        self._write_title_template(
            title, list(self.stat_definitions(title)) + [("", n) for n in fresh])
        shown = ", ".join(fresh[:12])
        log.info("title %r reported %d stat(s) it was not being served; added "
                 "them to stats/%s/%s.txt and serving them from now on: %s%s",
                 title, len(fresh), title, UNGROUPED_STAT_GROUP, shown,
                 f" and {len(fresh) - 12} more" if len(fresh) > 12 else "")
        return fresh

    def _write_title_template(self, title: str,
                              entries: list[tuple[str, str]]) -> None:
        """Write one title's stat list to ``stats/<title>/``.

        Every group gets a file, including the empty ones, so the directory is
        a complete statement of what that title is served.  A stat whose
        category is not one of the groups — an older career, a name learnt
        from a report — still has to land somewhere it will be read back.
        """
        known = {category for category, _ in STAT_GROUPS}
        buckets: dict[str, list[str]] = {}
        for category, name in entries:
            bucket = category if category in known else UNGROUPED_STAT_GROUP
            buckets.setdefault(bucket, []).append(name)
        directory = self.stats_dir / title
        directory.mkdir(parents=True, exist_ok=True)
        for category, filename in STAT_GROUPS:
            (directory / filename).write_text(
                "".join(f"{name}=0.00\n" for name in buckets.get(category, [])),
                encoding="utf-8")
        # Only this title's list changed; the others keep their cache, and
        # with it the encoded stat-group reply built from it.
        self._stat_names.pop(title, None)
        self._stat_categories.pop(title, None)

    def _stored(self, title: str, persona_id: int) -> dict[str, float]:
        return {
            row["name"]: row["value"]
            for row in self.db.execute(
                "SELECT name, value FROM stats WHERE title = ? AND persona_id = ?",
                (title, persona_id),
            )
        }

    def stats(self, title: str, persona_id: int) -> list[tuple[str, str]]:
        """Every stat a player has, group order first, then anything extra."""
        stored = self._stored(title, persona_id)
        listed = [name for _, name in self.stat_definitions(title)]
        result = [(name, f"{stored.get(name, 0.0):.2f}") for name in listed]
        known = set(listed)
        result.extend((name, f"{value:.2f}")
                      for name, value in stored.items() if name not in known)
        return result

    def group_values(self, title: str, persona_id: int) -> list[str]:
        """Just the values, in stat-group order — what the client reads.

        The client matches this array positionally against the stat-group
        definition it fetched, so it must contain exactly those stats in
        exactly that order.
        """
        stored = self._stored(title, persona_id)
        return [f"{stored.get(name, 0.0):.2f}"
                for _, name in self.stat_definitions(title)]

    def unlock_all(self, title: str, persona_id: int) -> dict[str, int]:
        """Put every progression counter past the threshold that gates it.

        Two of the three numbers are the build's own, read out of its data:
        the score each unlock ladder ends at, and the kill count the last
        weapon gate asks for.  The third, what to give a bucket that gates
        nothing, is measured rather than read -- the rank the client shows
        runs past the end of the rank table in the data.

        Returns how many stats were set in each group.  Safe to re-run: the
        values are absolute, not added.
        """
        ladders = progression(title)
        buckets = {name: float(points)
                   for name, points in ladders.get("score_buckets", {}).items()}
        gates = [value for gate in ladders.get("gates", {}).values() for value in gate]
        counter_value = max(gates) if gates else UNLOCK_COUNTER_VALUE
        score_value = UNLOCK_SCORE_VALUE
        top_rank = MAX_RANK

        definitions = self.stat_definitions(title)
        ranks = sorted(name for _, name in definitions if RANK_AWARD.fullmatch(name))
        counts = {"score": 0, "progress": 0, "ranks": len(ranks)}
        pairs: list[tuple[str, str]] = []
        for _, name in definitions:
            if name.startswith(UNLOCK_PREFIX):
                counts["score"] += 1
                # A bucket with a ladder gets exactly what its last rung
                # asks; one without carries the rank instead, which the
                # client reads off the score rather than off the rank stat.
                pairs.append((name, f"{buckets.get(name, score_value):.2f}"))
            elif name.endswith(UNLOCK_SUFFIXES):
                counts["progress"] += 1
                pairs.append((name, f"{counter_value:.2f}"))
        # Every rank's award row, and the rank stat itself.
        pairs.extend((name, "1.00") for name in ranks)
        pairs.append(("rank", f"{float(top_rank):.2f}"))
        self.save_stats(title, persona_id, pairs)
        return counts

    def save_stats(self, title: str, persona_id: int,
                   pairs: list[tuple[str, str]]) -> None:
        """Replace a player's stats wholesale (used by tests and imports)."""
        self._ensure_player(title, persona_id)
        categories = self.stat_categories(title)
        now = _now()
        self.db.executemany(
            "INSERT INTO stats (title, persona_id, name, category, value, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(title, persona_id, name) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            [(title, persona_id, name, categories.get(name, ""), _to_float(value), now)
             for name, value in pairs],
        )
        self.db.commit()

    def _merge_report(self, title: str, persona_id: int,
                      reported: dict[str, float],
                      ) -> tuple[list[tuple], list[tuple], list[str]]:
        """Work out the rows one report produces, touching nothing.

        Returns the stat rows, the award rows, and the names the title is not
        being served yet.  Kept apart from the write so the merge rules — the
        cumulative ones, the trimmed suffixes — can be read and tested without
        a transaction in the way.
        """
        categories = self.stat_categories(title)
        current = self._stored(title, persona_id)
        # A stat counts as known if the templates list it or the player
        # already has it stored (imported careers, or templates added later).
        known = set(categories) | set(current)
        now = _now()
        updates: list[tuple] = []
        award_updates: list[tuple] = []
        unlisted: list[str] = []

        for raw_name, raw_value in reported.items():
            value = float(raw_value)
            name = raw_name
            if name not in known:
                # Reports suffix some names with "_<n>"; stored names do not.
                trimmed = raw_name[:-2]
                if trimmed in known:
                    name = trimmed
                elif name not in categories:
                    # A stat this build tracks that the reference list never
                    # had.  Keep it, and serve it from now on.
                    unlisted.append(name)
            if name.startswith(CUMULATIVE_PREFIXES):
                value += current.get(name, 0.0)
            category = categories.get(name, "")
            updates.append((title, persona_id, name, category, value, now))
            if category in AWARD_CATEGORIES and value > 0:
                award_updates.append((title, persona_id, name, value, now, now))
        return updates, award_updates, unlisted

    def apply_report(self, title: str, persona_id: int,
                     reported: dict[str, float]) -> int:
        """Merge one game report into a player's stats; returns rows changed.

        Values whose name marks them cumulative are added to what is stored,
        everything else replaces it.  The whole report is one transaction, so
        a crash halfway cannot leave a player's stats half-updated.

        A name the templates do not list is still stored, and added to what
        the title is served: the shipped list does not cover everything the
        builds track, and an unserved stat is stored and never handed back.
        """
        if not reported:
            return 0
        self._ensure_player(title, persona_id)
        updates, award_updates, unlisted = self._merge_report(
            title, persona_id, reported)

        with self.db:  # one transaction for the whole report
            self.db.executemany(
                "INSERT INTO stats (title, persona_id, name, category, value, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(title, persona_id, name) DO UPDATE SET "
                "value = excluded.value, category = excluded.category, "
                "updated_at = excluded.updated_at",
                updates,
            )
            if award_updates:
                self.db.executemany(
                    "INSERT INTO awards (title, persona_id, code, value, "
                    "first_awarded_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(title, persona_id, code) DO UPDATE SET "
                    "value = excluded.value, updated_at = excluded.updated_at",
                    award_updates,
                )
        # A reported name is proof this build knows it, so widen what the
        # title is served: a value we store but never hand back reads as a
        # career that resets every session.
        self._extend_stats(title, unlisted)
        return len(updates)

    def awards(self, title: str, persona_id: int) -> list[tuple[str, float, str]]:
        """Awards a player has earned: ``(code, value, first awarded)``."""
        return [
            (row["code"], row["value"], row["first_awarded_at"])
            for row in self.db.execute(
                "SELECT code, value, first_awarded_at FROM awards "
                "WHERE title = ? AND persona_id = ? ORDER BY first_awarded_at",
                (title, persona_id),
            )
        ]

    # -- settings ----------------------------------------------------------

    def settings(self, title: str, persona_id: int) -> str:
        row = self.db.execute(
            "SELECT blob FROM settings WHERE title = ? AND persona_id = ?",
            (title, persona_id),
        ).fetchone()
        return row["blob"] if row else ""

    def save_settings(self, title: str, persona_id: int, blob: str) -> None:
        self._ensure_player(title, persona_id)
        self.db.execute(
            "INSERT INTO settings (title, persona_id, blob, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(title, persona_id) DO UPDATE SET blob = excluded.blob, "
            "updated_at = excluded.updated_at",
            (title, persona_id, blob, _now()),
        )
        self.db.commit()

    # -- games -------------------------------------------------------------

    def next_game_id(self) -> int:
        """The next game id to hand out, continuing across restarts.

        Ids keep counting up for the life of the database (they are shared
        across titles so two builds running side by side never collide), and
        start at :data:`~blaze.state.FIRST_GAME_ID`: id 1 is reserved as the
        "any running game" request — see Game.joinGame.
        """
        row = self.db.execute("SELECT MAX(blaze_game_id) FROM games").fetchone()
        return max((row[0] or 0) + 1, FIRST_GAME_ID)

    def start_game(self, title: str, blaze_game_id: int, *, name: str, level: str,
                   mode: str, max_players: int, host: str) -> int:
        """Record a game a dedicated server just registered; returns its row id."""
        cursor = self.db.execute(
            "INSERT INTO games (title, blaze_game_id, name, level, mode, max_players, "
            "host, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (title, blaze_game_id, name, level, mode, max_players, host, _now()),
        )
        self.db.commit()
        return int(cursor.lastrowid)

    def end_game(self, game_row: int) -> None:
        ended = _now()
        self.db.execute("UPDATE games SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                        (ended, game_row))
        self.db.execute(
            "UPDATE game_players SET left_at = ? WHERE game_row = ? AND left_at IS NULL",
            (ended, game_row),
        )
        self.db.commit()

    def record_join(self, title: str, game_row: int, persona_id: int,
                    slot: int) -> None:
        self._ensure_player(title, persona_id)
        self.db.execute(
            "INSERT INTO game_players (game_row, persona_id, slot, joined_at) "
            "VALUES (?, ?, ?, ?)",
            (game_row, persona_id, slot, _now()),
        )
        self.db.commit()

    def record_leave(self, game_row: int, persona_id: int) -> None:
        self.db.execute(
            "UPDATE game_players SET left_at = ? "
            "WHERE game_row = ? AND persona_id = ? AND left_at IS NULL",
            (_now(), game_row, persona_id),
        )
        self.db.commit()

    def recent_games(self, limit: int = 20,
                     title: str | None = None) -> list[sqlite3.Row]:
        query = ("SELECT g.*, (SELECT COUNT(*) FROM game_players p "
                 "WHERE p.game_row = g.id) AS players FROM games g ")
        parameters: tuple = ()
        if title:
            query += "WHERE g.title = ? "
            parameters = (title,)
        return list(self.db.execute(
            query + "ORDER BY g.started_at DESC LIMIT ?", parameters + (limit,)))

    def close_open_games(self, note: str = "left open by a previous run") -> None:
        """Mark games still recorded as running as ended.

        Called at startup, where an open game is one a crash left behind,
        and again at shutdown as a safety net for anything the connection
        teardown did not close.  ``note`` says which, so the line does not
        blame a previous run for a game this one was playing.
        """
        changed = self.db.execute(
            "UPDATE games SET ended_at = ? WHERE ended_at IS NULL", (_now(),)
        ).rowcount
        self.db.commit()
        if changed:
            log.info("closed %d game(s) %s", changed, note)

    # -- reference data and import -----------------------------------------

    def import_templates(self, source: Path, into: str = "default") -> int:
        """Copy stat list files in, without overwriting what is already there.

        Used for the repack's ``Stats/default`` and, at startup, for the lists
        bundled with this backend — one file at a time, so a list that gains a
        group later still reaches an installation that has the rest of it.
        """
        source = Path(source)
        if not source.is_dir():
            return 0
        target_dir = self.stats_dir / into
        target_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for template in sorted(source.glob("*.txt")):
            target = target_dir / template.name
            if not target.exists():
                shutil.copy2(template, target)
                copied += 1
        if copied:
            self._stat_names.clear()
            self._stat_categories.clear()
            log.info("installed %d stat definition file(s) into %s", copied, target_dir)
        return copied

    def _import_legacy_users(self) -> None:
        """Adopt player data written by the file-based versions.

        Handles the ``users/<id>/`` layout and the ``Users/<name>/`` plus
        ``Stats/<id>/`` directories.
        """
        legacy = self.root / "users"
        if not legacy.is_dir():
            return
        imported = 0
        for directory in sorted(legacy.iterdir()):
            if not directory.is_dir():
                continue
            stats_file = directory / "userstats.txt"
            if not stats_file.is_file():
                continue
            # Everything below is read defensively: this runs unconditionally
            # at startup, so one unreadable or malformed directory left over
            # from an older install would otherwise stop the backend booting.
            name_file = directory / "name.txt"
            try:
                name = (name_file.read_text(encoding="utf-8", errors="replace").strip()
                        if name_file.is_file() else directory.name)
            except OSError as error:
                log.warning("skipping legacy user %s: %s", directory.name, error)
                continue
            # A directory named with something other than an id, or with a
            # number too big for SQLite's signed 64-bit integers (which would
            # raise at the first query rather than here), falls back to the
            # name-derived id.
            try:
                persona_id = int(directory.name)
            except ValueError:
                persona_id = -1
            if not 0 <= persona_id < 2 ** 63:
                persona_id = self.persona_id_for(name)
            if self.db.execute(
                "SELECT 1 FROM players WHERE title = ? AND persona_id = ?",
                (DEFAULT_TITLE, persona_id),
            ).fetchone():
                continue
            now = _now()
            self.db.execute(
                "INSERT OR IGNORE INTO players (title, persona_id, name, created_at, "
                "last_seen) VALUES (?, ?, ?, ?, ?)",
                (DEFAULT_TITLE, persona_id, name, now, now))
            self.save_stats(DEFAULT_TITLE, persona_id, _read_pairs(stats_file))
            settings_file = directory / "usersettings.txt"
            if settings_file.is_file():
                self.save_settings(
                    DEFAULT_TITLE, persona_id,
                    settings_file.read_text(encoding="utf-8", errors="replace").strip(),
                )
            imported += 1
        if imported:
            self.db.commit()
            marker = legacy.with_name("users.imported")
            try:
                legacy.rename(marker)
                log.info("imported %d player(s) from the old file layout "
                         "(moved to %s)", imported, marker.name)
            except OSError:
                log.info("imported %d player(s) from the old file layout", imported)


def _to_float(value: str | float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class TitleStore:
    """Everything a connection needs, already scoped to its game title.

    Handlers get one of these so they cannot accidentally read or write
    another title's careers: the alpha and beta builds have different stat
    lists and progression, and a shared career would corrupt both.  Methods
    listed in :data:`SCOPED` take the title as their first argument and are
    bound to it here; anything else on :class:`Storage` passes straight
    through.
    """

    #: Storage methods whose first parameter is the title.
    SCOPED = frozenset({
        "login", "account_exists", "stats", "group_values", "save_stats",
        "apply_report", "awards", "settings", "save_settings", "start_game",
        "record_join", "stat_definitions", "stat_categories", "unlock_all",
    })

    __slots__ = ("_storage", "title")

    def __init__(self, storage: Storage, title: str) -> None:
        self._storage = storage
        self.title = title

    def __getattr__(self, name: str):
        attribute = getattr(self._storage, name)
        if name in TitleStore.SCOPED:
            return partial(attribute, self.title)
        return attribute

    def __repr__(self) -> str:
        return f"TitleStore({self.title!r})"
