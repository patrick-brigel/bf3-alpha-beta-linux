"""Read-only views over the database, for the ``--show`` command line."""

from __future__ import annotations

from .storage import Storage

INTERESTING_CORE_STATS = ("rank", "sc_general", "sc_team", "sc_assault",
                          "sc_engineer", "sc_support", "sc_recon", "sc_vehicle")


def players_overview(storage: Storage, title: str | None = None) -> str:
    query = (
        "SELECT p.title, p.persona_id, p.name, p.created_at, p.last_seen, "
        "(SELECT COUNT(*) FROM awards a WHERE a.title = p.title "
        " AND a.persona_id = p.persona_id) AS awards, "
        "(SELECT COUNT(*) FROM game_players g JOIN games gg ON gg.id = g.game_row "
        " WHERE gg.title = p.title AND g.persona_id = p.persona_id) AS games "
        "FROM players p "
    )
    parameters: tuple = ()
    if title:
        query += "WHERE p.title = ? "
        parameters = (title,)
    rows = list(storage.db.execute(query + "ORDER BY p.title, p.last_seen DESC",
                                   parameters))
    if not rows:
        return "No players yet."
    lines = [f"{'title':<8} {'persona':>10}  {'name':<20} {'games':>5} {'awards':>6}"
             "  last seen", "-" * 82]
    for row in rows:
        lines.append(f"{row['title']:<8} {row['persona_id']:>10}  {row['name']:<20} "
                     f"{row['games']:>5} {row['awards']:>6}  {row['last_seen']}")
    return "\n".join(lines)


def player_detail(storage: Storage, name: str, title: str | None = None) -> str:
    """Every career this name has, or just the one in ``title``."""
    rows = storage.accounts_named(name, title)
    if not rows:
        where = f" in {title!r}" if title else ""
        return f"No player named {name!r}{where}."
    return "\n\n".join(_one_career(storage, row) for row in rows)


def _one_career(storage: Storage, row) -> str:
    """One player's career within a single title."""
    persona_id = row["persona_id"]
    title = row["title"]
    lines = [f"{row['name']} — {title} (persona {persona_id})",
             f"  first seen {row['created_at']}, last seen {row['last_seen']}"]

    core = {
        entry["name"]: entry["value"]
        for entry in storage.db.execute(
            "SELECT name, value FROM stats WHERE title = ? AND persona_id = ? "
            "AND value != 0 AND category = 'player_core'", (title, persona_id))
    }
    if core:
        lines.append("  core stats:")
        for stat in INTERESTING_CORE_STATS:
            if stat in core:
                lines.append(f"    {stat:<14} {core[stat]:.2f}")
        for stat, value in sorted(core.items()):
            if stat not in INTERESTING_CORE_STATS:
                lines.append(f"    {stat:<14} {value:.2f}")

    awards = storage.awards(title, persona_id)
    lines.append(f"  awards earned: {len(awards)}")
    for code, value, when in awards[:20]:
        lines.append(f"    {code:<16} {value:>8.2f}   first {when}")
    if len(awards) > 20:
        lines.append(f"    ... and {len(awards) - 20} more")

    games = list(storage.db.execute(
        "SELECT g.name, g.level, g.mode, p.joined_at, p.left_at FROM game_players p "
        "JOIN games g ON g.id = p.game_row WHERE g.title = ? AND p.persona_id = ? "
        "ORDER BY p.joined_at DESC LIMIT 10", (title, persona_id)))
    if games:
        lines.append("  recent games:")
        for game in games:
            lines.append(f"    {game['joined_at']}  {game['name']} "
                         f"({game['level']} / {game['mode']})")
    return "\n".join(lines)


def games_overview(storage: Storage, limit: int = 20,
                   title: str | None = None) -> str:
    rows = storage.recent_games(limit, title)
    if not rows:
        return "No games recorded yet."
    # The Blaze game id, not the row id: that is the number a client is
    # launched with (GAME_ID=...), so that is the one printed.
    lines = [f"{'game':>4} {'title':<8} {'started':<22} {'players':>7}  "
             "server / map / mode", "-" * 88]
    for row in rows:
        state = "running" if row["ended_at"] is None else "ended"
        lines.append(f"{row['blaze_game_id']:>4} {row['title']:<8} "
                     f"{row['started_at']:<22} {row['players']:>7}  {row['name']} "
                     f"({row['level']} / {row['mode']}) [{state}]")
    return "\n".join(lines)


def summary(storage: Storage) -> str:
    """Totals per game title, so alpha and beta are never conflated."""
    rows = list(storage.db.execute(
        "SELECT t.title, "
        "(SELECT COUNT(*) FROM players p WHERE p.title = t.title) AS players, "
        "(SELECT COUNT(*) FROM games g WHERE g.title = t.title) AS games, "
        "(SELECT COUNT(*) FROM awards a WHERE a.title = t.title) AS awards, "
        "(SELECT COUNT(*) FROM stats s WHERE s.title = t.title AND s.value != 0) "
        "AS stats FROM (SELECT DISTINCT title FROM players "
        "UNION SELECT DISTINCT title FROM games) t ORDER BY t.title"))
    if not rows:
        return f"Nothing recorded yet.\ndatabase: {storage.database_path}"
    lines = [f"{'title':<10} {'players':>7} {'games':>6} {'awards':>7} {'stats':>7}",
             "-" * 42]
    for row in rows:
        lines.append(f"{row['title']:<10} {row['players']:>7} {row['games']:>6} "
                     f"{row['awards']:>7} {row['stats']:>7}")
    lines.append(f"database: {storage.database_path}")
    return "\n".join(lines)
