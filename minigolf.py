"""Live mini golf scoring that everyone can update from their own phone.

Each score is its own row, so teams on different holes never overwrite each
other. Rows live in the Supabase `minigolf` table when it exists; otherwise in
a SQLite file on the app server, which every visitor still shares, but which is
lost if the app is rebooted.
"""
import json
import sqlite3
import time
import uuid
from contextlib import closing
from html import escape
from pathlib import Path

import streamlit as st

DB_FILE = Path("local_data") / "minigolf.db"
SETUP_KEY = "setup"
TEAM_MODE = "team"
PLAYER_MODE = "player"
DEFAULT_STROKES = 3
MAX_STROKES = 20
REFRESH_SECONDS = 5

CSS = """
<style>
.mg-row { display:flex; justify-content:space-between; align-items:center; gap:.75rem; }
.mg-name { font-size:1.2rem; font-weight:800; overflow-wrap:anywhere; }
.mg-total { font-size:1.9rem; font-weight:850; line-height:1; text-align:right; }
.mg-small { font-size:.85rem; opacity:.7; }
.mg-wrap { overflow-x:auto; margin-bottom:1rem; }
.mg-table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }
.mg-table th, .mg-table td {
    padding:.45rem .5rem; text-align:center; border-bottom:1px solid rgba(128,128,128,.25);
}
.mg-table tfoot td { font-weight:800; }
.st-key-mg_save button, .st-key-mg_start button { width:100%; min-height:3.2rem; }
</style>
"""


# -----------------------------
# Storage
# -----------------------------
class SQLiteStore:
    persistent = False

    def __init__(self, path=DB_FILE):
        self.path = Path(path)
        self.path.parent.mkdir(exist_ok=True)
        with closing(self._connect()) as con, con:
            con.execute("create table if not exists minigolf (key text primary key, value text not null)")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def read(self, prefix):
        with closing(self._connect()) as con:
            rows = con.execute(
                "select key, value from minigolf where substr(key, 1, ?) = ?", (len(prefix), prefix)
            ).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def write(self, items):
        with closing(self._connect()) as con, con:
            con.executemany(
                "insert into minigolf (key, value) values (?, ?) "
                "on conflict(key) do update set value = excluded.value",
                [(k, json.dumps(v)) for k, v in items.items()],
            )

    def delete(self, keys):
        with closing(self._connect()) as con, con:
            con.executemany("delete from minigolf where key = ?", [(k,) for k in keys])


class SupabaseStore:
    persistent = True

    def __init__(self, client):
        self.client = client

    def _table(self):
        return self.client.table("minigolf")

    def read(self, prefix):
        rows = self._table().select("key,value").like("key", f"{prefix}%").execute().data
        return {r["key"]: r["value"] for r in rows or []}

    def write(self, items):
        self._table().upsert([{"key": k, "value": v} for k, v in items.items()]).execute()

    def delete(self, keys):
        self._table().delete().in_("key", list(keys)).execute()


@st.cache_resource(show_spinner=False)
def get_store(_client):
    """Pick one store per server process, so a round never splits across two."""
    if _client is not None:
        store = SupabaseStore(_client)
        for attempt in range(3):
            try:
                # Write as well as read: row level security can allow only one.
                store.write({"probe": 1})
                if store.read("probe"):
                    return store
            except Exception:
                pass
            time.sleep(0.5 * attempt)
    return SQLiteStore()


# -----------------------------
# Round logic
# -----------------------------
def load_round(store):
    return store.read(SETUP_KEY).get(SETUP_KEY)


def score_key(rnd, team, player, hole):
    return f"score:{rnd['id']}:{team}:{player}:{hole}"


def load_scores(store, rnd):
    """{(team, player, hole): strokes}"""
    scores = {}
    for key, strokes in store.read(f"score:{rnd['id']}:").items():
        team, player, hole = (int(x) for x in key.split(":")[2:])
        scores[(team, player, hole)] = int(strokes)
    return scores


def scorers(rnd, team):
    """Who gets a score on each hole: the team itself, or each player on it."""
    t = rnd["teams"][team]
    return t["players"] if rnd["mode"] == PLAYER_MODE else [t["name"]]


def holes_done(scores, team):
    return {h for (t, _, h) in scores if t == team}


def next_hole(rnd, scores, team, after=0):
    """Next unscored hole going forward from `after`, wrapping past the last."""
    done = holes_done(scores, team)
    order = [(after + i) % rnd["holes"] + 1 for i in range(rnd["holes"])]
    return next((h for h in order if h not in done), order[0])


def standings(rnd, scores):
    """Rank by average strokes, which is fair while teams are on different
    holes and when teams have different numbers of players. Lowest wins."""
    rows = []
    for t, team in enumerate(rnd["teams"]):
        vals = [v for (team_idx, _, _), v in scores.items() if team_idx == t]
        rows.append({
            "team": t,
            "name": team["name"],
            "players": team["players"],
            "total": sum(vals),
            "thru": len(holes_done(scores, t)),
            "avg": sum(vals) / len(vals) if vals else None,
        })
    rows.sort(key=lambda r: (r["avg"] is None, r["avg"] or 0, r["team"]))
    for i, r in enumerate(rows):
        tied = i and r["avg"] is not None and r["avg"] == rows[i - 1]["avg"]
        r["rank"] = None if r["avg"] is None else rows[i - 1]["rank"] if tied else i + 1
    return rows


# -----------------------------
# Callbacks
# -----------------------------
def stroke_widget(rnd, team, player, hole):
    return f"mg_strokes_{rnd['id']}_{team}_{player}_{hole}"


def save_hole(store, rnd, team, hole, hole_widget):
    widgets = [stroke_widget(rnd, team, p, hole) for p in range(len(scorers(rnd, team)))]
    strokes = [int(st.session_state[w]) for w in widgets]
    try:
        store.write({score_key(rnd, team, p, hole): s for p, s in enumerate(strokes)})
        scores = load_scores(store, rnd)
    except Exception:
        st.session_state["mg_message"] = (False, f"Hole {hole} may not have saved. Tap Save again.")
        return
    for w in widgets:
        del st.session_state[w]
    st.session_state[hole_widget] = next_hole(rnd, scores, team, after=hole)
    name = rnd["teams"][team]["name"]
    st.session_state["mg_message"] = (True, f"Saved {name}, hole {hole}: {sum(strokes)}")


def clear_hole(store, rnd, team, hole):
    players = range(len(scorers(rnd, team)))
    try:
        store.delete([score_key(rnd, team, p, hole) for p in players])
    except Exception:
        st.session_state["mg_message"] = (False, f"Hole {hole} was not cleared. Try again.")
        return
    for p in players:
        st.session_state.pop(stroke_widget(rnd, team, p, hole), None)
    st.session_state["mg_message"] = (True, f"Cleared hole {hole}")


# -----------------------------
# Screens
# -----------------------------
def setup_screen(store, current):
    st.markdown("**Set up the round.** One person does this, then everyone sees the scorecard.")
    c1, c2 = st.columns(2)
    holes = int(c1.number_input("Holes", 1, 36, 18, key="mg_holes"))
    n_teams = int(c2.number_input("Teams", 1, 8, 2, key="mg_n_teams"))
    mode = st.radio(
        "How are you scoring?",
        [TEAM_MODE, PLAYER_MODE],
        format_func={
            TEAM_MODE: "One score per team on each hole",
            PLAYER_MODE: "Every player's score, added up by team",
        }.get,
        key="mg_mode",
    )
    teams = []
    for i in range(n_teams):
        name = st.text_input(f"Team {i + 1} name", placeholder=f"Team {i + 1}", key=f"mg_name_{i}", max_chars=30)
        who = st.text_input(f"Team {i + 1} players", placeholder="Names separated by commas", key=f"mg_who_{i}")
        teams.append({
            "name": name.strip() or f"Team {i + 1}",
            "players": [p.strip()[:30] for p in who.split(",") if p.strip()],
        })

    if st.button("Start round", type="primary", key="mg_start"):
        if mode == PLAYER_MODE and not all(t["players"] for t in teams):
            st.error("Add at least one player to every team.")
            return
        live = load_round(store)
        if (live or {}).get("id") == (current or {}).get("id"):
            store.write({SETUP_KEY: {
                "id": uuid.uuid4().hex[:12], "holes": holes, "mode": mode, "teams": teams,
            }})
        # Otherwise someone else just started a round: join theirs.
        st.session_state.pop("mg_new_round", None)
        st.rerun()


@st.fragment(run_every=REFRESH_SECONDS)
def wait_for_round(store):
    if load_round(store):
        st.rerun()
    st.caption("If someone else starts the round, it will show up here on its own.")


@st.fragment
def entry_panel(store, rnd):
    st.subheader("Enter a score")
    team_ids = list(range(len(rnd["teams"])))
    team_widget = f"mg_team_{rnd['id']}"
    if team_widget not in st.session_state:
        # The team is kept in the URL so a phone that reconnects stays on it.
        saved = st.query_params.get("team", "")
        st.session_state[team_widget] = int(saved) if saved in map(str, team_ids) else 0
    team = st.selectbox(
        "Your team", team_ids, format_func=lambda i: rnd["teams"][i]["name"], key=team_widget
    )
    if st.query_params.get("team") != str(team):
        st.query_params["team"] = str(team)

    scores = load_scores(store, rnd)
    hole_widget = f"mg_hole_{rnd['id']}_{team}"
    if hole_widget not in st.session_state:
        st.session_state[hole_widget] = next_hole(rnd, scores, team)
    hole = st.selectbox(
        "Hole", list(range(1, rnd["holes"] + 1)), format_func=lambda h: f"Hole {h}", key=hole_widget
    )

    for p, name in enumerate(scorers(rnd, team)):
        widget = stroke_widget(rnd, team, p, hole)
        if widget not in st.session_state:
            st.session_state[widget] = min(scores.get((team, p, hole), DEFAULT_STROKES), MAX_STROKES)
        label = f"{name}: strokes" if rnd["mode"] == PLAYER_MODE else "Team strokes"
        st.number_input(label, 1, MAX_STROKES, step=1, key=widget)

    already = hole in holes_done(scores, team)
    st.button(
        f"Update hole {hole}" if already else f"Save hole {hole}",
        type="primary", key="mg_save",
        on_click=save_hole, args=(store, rnd, team, hole, hole_widget),
    )
    if already:
        st.caption(f"Hole {hole} already has a score. Saving replaces it.")
        st.button(f"Clear hole {hole}", key="mg_clear", on_click=clear_hole, args=(store, rnd, team, hole))

    ok, text = st.session_state.pop("mg_message", (None, None))
    if text:
        (st.success if ok else st.error)(text)


def score_table(headers, body, footer=None):
    def row(cells, tag="td"):
        return "<tr>" + "".join(f"<{tag}>{escape(str(c))}</{tag}>" for c in cells) + "</tr>"

    foot = f"<tfoot>{row(footer)}</tfoot>" if footer else ""
    st.markdown(
        f'<div class="mg-wrap"><table class="mg-table"><thead>{row(headers, "th")}</thead>'
        f'<tbody>{"".join(row(r) for r in body)}</tbody>{foot}</table></div>',
        unsafe_allow_html=True,
    )


@st.fragment(run_every=REFRESH_SECONDS)
def scoreboard(store, rnd):
    try:
        live = load_round(store)
        scores = load_scores(store, rnd)
    except Exception:
        st.caption("Reconnecting to the scoreboard…")
        return
    if (live or {}).get("id") != rnd["id"]:
        st.rerun()
    rows = standings(rnd, scores)

    st.subheader("Scoreboard")
    for r in rows:
        medal = {None: "⛳", 1: "🥇", 2: "🥈", 3: "🥉"}.get(r["rank"], f"#{r['rank']}")
        people = escape(", ".join(r["players"]))
        detail = f"{r['avg']:.2f} avg · thru {r['thru']} of {rnd['holes']}" if r["thru"] else "No scores yet"
        st.markdown(
            f'<div class="card mg-row"><div><div class="mg-name">{medal} {escape(r["name"])}</div>'
            f'<div class="mg-small">{people}</div></div>'
            f'<div><div class="mg-total">{r["total"] if r["thru"] else "–"}</div>'
            f'<div class="mg-small">{detail}</div></div></div>',
            unsafe_allow_html=True,
        )
    st.caption("Lowest wins. Ranked by average strokes, so teams on different holes compare fairly.")

    st.markdown("**Scorecard**")
    teams = range(len(rnd["teams"]))

    def team_hole(t, h):
        vals = [v for (team, _, hole), v in scores.items() if team == t and hole == h]
        return sum(vals) if vals else "–"

    totals = {r["team"]: r["total"] if r["thru"] else "–" for r in rows}
    score_table(
        ["Hole"] + [t["name"] for t in rnd["teams"]],
        [[h] + [team_hole(t, h) for t in teams] for h in range(1, rnd["holes"] + 1)],
        ["Total"] + [totals[t] for t in teams],
    )

    if rnd["mode"] == PLAYER_MODE:
        st.markdown("**Players**")
        people = []
        for t in teams:
            for p, name in enumerate(scorers(rnd, t)):
                vals = [v for (team, player, _), v in scores.items() if (team, player) == (t, p)]
                avg = sum(vals) / len(vals) if vals else None
                people.append((avg is None, avg or 0, name, rnd["teams"][t]["name"], sum(vals), len(vals)))
        people.sort(key=lambda x: x[:2])
        score_table(
            ["Player", "Team", "Strokes", "Thru"],
            [[name, team, total if thru else "–", thru] for _, _, name, team, total, thru in people],
        )


def render(client=None):
    st.markdown(CSS, unsafe_allow_html=True)
    st.subheader("⛳ Mini Golf")
    try:
        store = get_store(client)
        rnd = load_round(store)
        if not rnd:
            wait_for_round(store)
            setup_screen(store, None)
            return
        if st.session_state.get("mg_new_round") == rnd["id"]:
            st.warning("Starting a new round replaces the current scoreboard for everyone.")
            if st.button("Keep the current round", key="mg_cancel"):
                st.session_state.pop("mg_new_round")
                st.rerun()
            setup_screen(store, rnd)
            return
        entry_panel(store, rnd)
        st.divider()
        scoreboard(store, rnd)
        with st.expander("Start a new round"):
            sure = st.checkbox("Everyone is done with this round", key=f"mg_sure_{rnd['id']}")
            if st.button("Set up a new round", disabled=not sure, key="mg_reset"):
                st.session_state["mg_new_round"] = rnd["id"]
                st.rerun()
        if not store.persistent:
            st.caption("Scores are shared live, but are lost if the app is rebooted.")
    except Exception as e:
        # Streamlit's own rerun/stop signals are not Exception subclasses.
        st.error(f"Mini golf hit a problem. Refresh the page to try again. ({type(e).__name__})")
