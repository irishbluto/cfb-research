#!/usr/bin/env python3
"""
research_agent.py
-----------------
Orchestrates CFB research by spawning one Claude Code agent session per team.
Each session reads the team context file, fetches YouTube and written source
content, and writes a structured research JSON.

Each team gets a fresh Claude session — clean context window, resumable if
one team fails, easy to debug.

Usage:
    python3 scripts/research_agent.py                        # all SEC teams (default)
    python3 scripts/research_agent.py --team alabama         # single team
    python3 scripts/research_agent.py --conference sec       # all teams in a conference
    python3 scripts/research_agent.py --conference big10     # Big Ten
    python3 scripts/research_agent.py --all                  # all active conferences
    python3 scripts/research_agent.py --resume               # skip teams with fresh output
    python3 scripts/research_agent.py --dry-run              # print prompts without running

    # Normal run (YouTube enabled)
    python3 scripts/research_agent.py --conference big10 --resume

    # Quota exhausted — skip YouTube entirely
    python3 scripts/research_agent.py --conference big10 --resume --no-youtube

    # Check quota before deciding which mode to use
    python3 scripts/youtube_fetcher.py --quota

    # In-season: which of the twice-weekly runs this is (shifts weekly_writeup
    # emphasis — see docs/inseason_writeup_spec.md §4). If omitted, derived
    # from the calendar vs the team's last completed game. Ignored offseason.
    python3 scripts/research_agent.py --team georgia --run-type postgame
    python3 scripts/research_agent.py --team georgia --run-type preview

Output: /cfb-research/research/{slug}_latest.json
Logs:   /cfb-research/logs/research_{date}.log
"""

import json, os, re, sys, time, argparse, subprocess, logging
from datetime import datetime, timedelta
from pathlib import Path

# Local import — sibling module in scripts/.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cost_logger import log_run

# ---------------------------------------------------------------------------
# Paths - Here are the paths
# ---------------------------------------------------------------------------
BASE_DIR      = Path("/cfb-research")
CONTEXT_DIR   = BASE_DIR / "team_context"
CHANNELS_FILE = BASE_DIR / "config" / "youtube_channels.json"
OUTPUT_DIR    = BASE_DIR / "research"
MEMORY_DIR    = BASE_DIR / "team_memory"
LOG_DIR       = BASE_DIR / "logs"
CLAUDE_BIN    = "/home/joleary/.local/bin/claude"  # adjust if different

SEC_TEAMS = [
    "alabama", "arkansas", "auburn", "florida", "georgia", "kentucky",
    "lsu", "mississippi-state", "missouri", "oklahoma", "ole-miss",
    "south-carolina", "tennessee", "texas", "texas-am", "vanderbilt",
]

BIG10_TEAMS = [
    "illinois", "indiana", "iowa", "maryland", "michigan", "michigan-state",
    "minnesota", "nebraska", "northwestern", "ohio-state", "oregon",
    "penn-state", "purdue", "rutgers", "ucla", "usc", "washington", "wisconsin",
]

ACC_TEAMS = [
    "boston-college", "california", "clemson", "duke", "florida-state",
    "georgia-tech", "louisville", "miami", "nc-state", "north-carolina",
    "pittsburgh", "smu", "stanford", "syracuse", "virginia", "virginia-tech",
    "wake-forest",
]

BIG12_TEAMS = [
    "arizona", "arizona-state", "baylor", "byu", "cincinnati", "colorado",
    "houston", "iowa-state", "kansas", "kansas-state", "oklahoma-state",
    "tcu", "texas-tech", "ucf", "utah", "west-virginia",
]

PAC12_TEAMS = [
    "boise-state", "colorado-state", "fresno-state", "oregon-state",
    "san-diego-state", "texas-state", "utah-state", "washington-state",
]

AAC_TEAMS = [
    "army", "charlotte", "east-carolina", "florida-atlantic", "memphis",
    "navy", "north-texas", "rice", "south-florida", "temple", "tulane",
    "tulsa", "uab", "utsa",
]

SBC_TEAMS = [
    "app-state", "arkansas-state", "coastal-carolina", "georgia-southern",
    "georgia-state", "james-madison", "louisiana", "louisiana-tech", "marshall",
    "old-dominion", "south-alabama", "southern-miss", "troy", "ul-monroe",
]

MWC_TEAMS = [
    "air-force", "hawaii", "nevada", "new-mexico", "north-dakota-state",
    "northern-illinois", "san-jose-state", "unlv", "utep", "wyoming",
]

MAC_TEAMS = [
    "akron", "ball-state", "bowling-green", "buffalo", "central-michigan",
    "eastern-michigan", "kent-state", "massachusetts", "miami-oh", "ohio",
    "sacramento-state", "toledo", "western-michigan",
]

CUSA_TEAMS = [
    "delaware", "fiu", "jacksonville-state", "kennesaw-state", "liberty",
    "middle-tennessee", "missouri-state", "new-mexico-state",
    "sam-houston", "western-kentucky",
]

FBSIND_TEAMS = [
    "notre-dame", "uconn",
]

# Conference → team slug mappings
# To activate a conference: uncomment its line below AND ensure context/YouTube
# files exist for those teams before running
CONFERENCE_TEAMS = {
    "sec":    SEC_TEAMS,
    "big10":  BIG10_TEAMS,
    "fbsind": FBSIND_TEAMS,
    "acc":    ACC_TEAMS,
    "big12":  BIG12_TEAMS,
    "sbc":    SBC_TEAMS,
    "aac":    AAC_TEAMS,
    "pac12":  PAC12_TEAMS,
    "mwc":    MWC_TEAMS,
    "mac":    MAC_TEAMS,
    "cusa":   CUSA_TEAMS,
    
}

# How many days before a research file is considered stale and needs refresh
STALE_DAYS = 6

# Modes that carry the in-season prompt layer + weekly_writeup deliverable
# (docs/inseason_writeup_spec.md). Used by build_prompt() gating and the
# post-run weekly_writeup validator.
_IN_SEASON_MODES = {'in_season', 'postseason'}

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------
# Research agent failures are often transient (Anthropic API hiccup, tool
# timeout, JSON parse flake). One automatic retry catches most of these
# without requiring manual intervention. Timeouts and unexpected exceptions
# skip the retry — those are rarely transient.
MAX_ATTEMPTS = 2    # initial attempt + (MAX_ATTEMPTS - 1) retries
RETRY_DELAY  = 30   # seconds between attempts

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
def setup_logging():
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"research_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s  %(levelname)s  %(message)s',
        handlers=[
            logging.FileHandler(log_file),
            logging.StreamHandler(sys.stdout),
        ]
    )
    return log_file

# ---------------------------------------------------------------------------
# Build the research prompt for one team
# ---------------------------------------------------------------------------
# Editor notes -> prompt block
#
# The notes are Jonathan's own observations, typed into teamprofile.php through
# the season. Until 2026-09-06 they reached the agent under a bare label —
# "Team notes (your own curated observations):" — with ZERO interpretation
# rules, while the writeup's only game anchors were ONE `last_game` line and a
# scoreless first-five schedule. A note that names no opponent ("Rush Off only
# 3.2 ypc on 41 rush") was therefore undatable from the Thursday preview run
# onward, and the two failures that follow are attaching it to the wrong
# opponent and promoting it to present-tense season form.
#
# build_team_context.build_notes() now stamps each team note with the team's
# last completed game as of the date the note was typed. These rules tell the
# agent what that anchor is and, more importantly, what it is NOT.
# ---------------------------------------------------------------------------
_NOTES_RULES = """## Editor Notes (Jonathan's own observations — read these five rules before using any of them)

  1. **The (m/d) stamp is the date the note was TYPED, not the date of the game it describes.** Where "last final as of this date" follows the stamp, that names the team's most recent completed game as of when the note was written — the game the note is MOST LIKELY about. It is context to help you date the note; it is NOT a verified attribution, and the note may be about something other than that game entirely.
  2. **A note that names no opponent may describe an earlier game than the one you are writing about.** Use the observation, but do not assert which game a stat came from unless the note names the opponent or the anchor makes it unambiguous. When in doubt, write it as something the team has shown, not as what happened on a particular Saturday. Never introduce an opponent's name into a note that didn't carry one.
  3. **The notes are NOT comprehensive.** They get written when there is time, so two or three notes on one game and none on the next is normal and expected. A game with no note means nobody wrote one — never that nothing happened, and never that the game was uneventful. Draw no inference from what the notes do or don't cover, and never refer to the notes, their coverage, or their existence in the writeup.
  4. **Notes are point-in-time observations, not current form, and they DECAY.** Every in-season note says how many games ago its anchor game now is. A note on the MOST RECENT game is a current observation and can be used as one. Two or more games back it is background only: the team may have changed since, so its figures must never be written in the present tense, and a characterization it makes ("committed to the run game", "the pass defense is a problem") must not be restated as though it still describes the team. Three or more games back, use it only where your sources independently say the same thing is still true today. The Current-Season Stats block is the authority for anything season-to-date; where a note and that block disagree, the block wins.
  5. **Preseason notes are PROJECTION**, written before a snap was played, and they decay fastest of all: they describe who the team was EXPECTED to be, are worth little once a few games have been played, and are never an observation of how the team is actually playing. Where a preseason note and any in-season evidence disagree, the in-season evidence wins outright — a projection that the season has already contradicted is simply dropped, not reconciled. `[!]` marks a note flagged as important.
"""


def _format_notes_block(team_notes, inj_notes, staff_notes,
                        preseason_notes=None, inseason_notes=None):
    """Render the editor-notes section of the prompt.

    Takes the flat `team_notes` list plus the two partitions emitted by
    build_notes(). When the partitions are present (normal), team notes render
    as two labelled sub-lists so the agent can never read a preseason
    projection as an in-season observation. When they are absent — a context
    file built before 2026-09-06 — the flat list renders under one heading and
    the rules still apply.

    Injury and staff notes are unanchored and unchanged; the injury rules
    elsewhere in the prompt already govern them."""
    def _bullets(lines):
        return "\n".join(f"  - {n}" for n in lines) + "\n"

    pre = preseason_notes or []
    ins = inseason_notes or []
    block = ""

    if team_notes or pre or ins:
        block += _NOTES_RULES
        if ins or pre:
            if ins:
                block += "\nIn-season notes (newest first):\n" + _bullets(ins)
            if pre:
                block += ("\nPreseason notes (projection, written before the season):\n"
                          + _bullets(pre))
        else:
            block += "\nTeam notes (newest first):\n" + _bullets(team_notes)

    if inj_notes:
        block += "\nInjury notes:\n" + _bullets(inj_notes)
    if staff_notes:
        block += "\nStaff/schedule notes:\n" + _bullets(staff_notes)
    return block


# ---------------------------------------------------------------------------
def build_prompt(slug, context, channels, no_youtube=False, run_type=None):
    team_name   = context.get('team', slug)
    coach       = context.get('head_coach', 'Unknown Coach')
    prev_coach  = context.get('previous_head_coach', '')
    prev_oc     = context.get('previous_oc', '')
    prev_dc     = context.get('previous_dc', '')
    conference  = context.get('conference')
    power_rank  = context.get('power_rank')
    profile     = context.get('team_profile') or context.get('profile_2026', '')  # team_profile is the new name; profile_2026 kept as one-cycle fallback
    qb_note     = context.get('starting_qb_note', '')
    team_notes  = context.get('team_notes', [])
    inj_notes   = context.get('injury_notes', [])
    staff_notes = context.get('staff_schedule_notes', [])
    # Partitions emitted by build_notes(); absent on pre-2026-09-06 context files
    pre_notes   = context.get('team_notes_preseason', [])
    ins_notes   = context.get('team_notes_inseason', [])
    portal_in   = context.get('portal_in', [])
    portal_out  = context.get('portal_out', [])
    ret_starters = context.get('returning_starters', 'unknown')
    oc          = context.get('offensive_coordinator', '')
    dc          = context.get('defensive_coordinator', '')
    oc_rank     = context.get('offensive_coordinator_rank')
    dc_rank     = context.get('defensive_coordinator_rank')
    schedule    = context.get('schedule_2026', [])
    talent_rank = context.get('talent_rank')
    bc_ratio_raw = context.get('blue_chip_pct')
    bc_ratio = f"{bc_ratio_raw}%" if isinstance(bc_ratio_raw, (int, float)) and 0 <= bc_ratio_raw <= 100 else "N/A"
    is_g6 = str(conference).lower() in {'aac', 'sbc', 'mwc', 'mac', 'cusa', 'pac12'}
    portal_net  = context.get('portal_net', 0)
    top_portals = context.get('top_portal_additions', [])
    top_recruits = context.get('top_recruits', [])
    portal_class_rank = context.get('portal_class_rank')
    recruit_class_rank = context.get('recruiting_class_rank')
    four_yr     = context.get('four_yr_record', '')
    close_game_record = context.get('one_score_games', '')
    close_game_record_overall = context.get('one_score_games_under_coach', '')
    # Note explains the None case (first-year coach, or FCS→FBS transition where
    # no under-coach games exist in the table). Surfaced in the prompt so the
    # agent doesn't silently gloss over the missing record.
    close_game_note = context.get('one_score_games_under_coach_note', '')
    if close_game_record_overall:
        close_game_overall_display = close_game_record_overall
    elif close_game_note:
        close_game_overall_display = f"n/a ({close_game_note})"
    else:
        close_game_overall_display = "n/a"

    # Turnover margin + regression flags
    to_margin = context.get('turnover_margin')
    to_forced = context.get('turnovers_forced')
    to_committed = context.get('turnovers_committed')
    to_rank   = context.get('turnover_margin_rank')
    if to_margin is not None:
        sign = '+' if to_margin > 0 else ''
        turnover_display = (f"{sign}{to_margin} (#{to_rank}) — "
                           f"forced {to_forced}, committed {to_committed}")
    else:
        turnover_display = "n/a"
    turnover_luck_flag = context.get('turnover_luck_flag', '')
    one_score_regression_flag = context.get('one_score_regression_flag', '')

    # Build combined regression note for the prompt
    regression_notes = []
    if one_score_regression_flag:
        regression_notes.append(one_score_regression_flag)
    if turnover_luck_flag:
        regression_notes.append(turnover_luck_flag)
    regression_display = ' | '.join(regression_notes) if regression_notes else 'None identified'

    off_rank    = context.get('offense_power_rank')
    def_rank    = context.get('defense_power_rank')
    adv_season  = context.get('db_enriched_at', '')
    ppa_off     = context.get('offense_ppa_rank')
    ppa_def     = context.get('defense_ppa_rank')
    off_profile = context.get('offense_profile_db', context.get('offense_profile', ''))

    # ---------------------------------------------------------------------------
    # Load prior team memory if available (written by team_memory_writer.py)
    # ---------------------------------------------------------------------------
    memory_file = MEMORY_DIR / f"{slug}.json"
    prior_memory = {}
    if memory_file.exists():
        try:
            with open(memory_file) as f:
                prior_memory = json.load(f)
        except Exception:
            pass  # Corrupt memory file — proceed without it

    # ---------------------------------------------------------------------------
    # Research mode — determined early so roster caps can reference it.
    # Calendar-day boundaries (matches scripts/cron_team_research.sh dispatcher):
    #   early_offseason:  Jan 27 – Mar 31
    #   spring_offseason: Apr 1  – Jun 30
    #   preseason:        Jul 1  – Aug 28
    #   in_season:        Aug 29 – Dec 5
    #   postseason:       Dec 6  – Jan 26  (includes CFP, bowl season, portal window;
    #                     ends the day AFTER the Jan 25 title game for its postgame run)
    # 2027 future build: replace these constants with first/last game lookups
    # against the games table so season windows track real schedule, not calendar.
    # ---------------------------------------------------------------------------
    _now   = datetime.now()
    _month = _now.month
    _day   = _now.day
    if (_month == 12 and _day >= 6) or (_month == 1 and _day <= 26):
        mode = "postseason"
        mode_focus = "college football playoffs, bowl games, injury updates, weekly game prep, portal window activity, recruiting, coaching changes"
    elif (_month == 1 and _day >= 27) or _month in (2, 3):
        mode = "early_offseason"
        mode_focus = "portal activity, recruiting, coaching changes, spring practice previews"
    elif _month in (4, 5, 6):
        mode = "spring_offseason"
        mode_focus = "spring practice results, depth chart battles, injury news, expectations and predictions"
    elif _month == 7 or (_month == 8 and _day <= 28):
        mode = "preseason"
        mode_focus = "fall camp, depth chart, injury news, expectations and predictions"
    else:
        mode = "in_season"
        mode_focus = "injury updates, weekly game prep, performance analysis, fanbase pulse"

    # ---------------------------------------------------------------------------
    # Source recency floor — keeps the agent from treating prior-cycle articles
    # as current reporting. The floor is wider in deep offseason (less news
    # volume, longer-tail coverage is OK) and tighter in-season.
    # Anything older than min_source_date is either dropped (if we can detect
    # the date in the data layer) or flagged in the prompt for the agent to
    # exclude. April 2025 Yahoo "spring takeaways" article that polluted
    # Buffalo's 2026-04-19 run is the canonical regression case this guards.
    # ---------------------------------------------------------------------------
    MODE_RECENCY_DAYS = {
        'early_offseason':  90,
        'spring_offseason': 75,
        'preseason':        60,
        'in_season':        21,
        'postseason':       21,
    }
    _recency_days   = MODE_RECENCY_DAYS.get(mode, 60)
    min_source_date = (_now - timedelta(days=_recency_days)).strftime('%Y-%m-%d')
    cycle_year      = _now.year if _month >= 2 else _now.year - 1  # Jan rolls into prior cycle

    # ---------------------------------------------------------------------------
    # Roster caps by mode — limits roster_block size without losing key players
    # Preseason/offseason: wider caps to cover position battles
    # In-season/playoffs: tighter caps, starters matter most
    # Keys match position_group values in team_context full_roster.
    # Fallback cap of 5 applies to any group not listed here.
    # ---------------------------------------------------------------------------
    ROSTER_CAPS = {
        'Quarterbacks':    3 if mode in _IN_SEASON_MODES else 5,
        'Running Backs':   5,
        'Wide Receivers':  6 if mode in _IN_SEASON_MODES else 8,
        'Tight Ends':      2 if mode in _IN_SEASON_MODES else 3,
        'Offensive Line':  8 if mode in _IN_SEASON_MODES else 10,
        'Defensive Line':  8 if mode in _IN_SEASON_MODES else 10,
        'Linebackers':     6,
        'Defensive Backs': 8,
        'Kickers':         1,
        'Punters':         1,
    }

    # ---------------------------------------------------------------------------
    # Close-games / turnover indicators — mode-gated injection.
    # In projection modes (early_offseason / spring_offseason / preseason), the
    # prior-season numbers feed the regression-toward-mean framing the agent
    # uses to project the upcoming year.
    # In in_season / postseason, prior-year close-games and TO margin are stale —
    # current-season results are the honest indicator. The data layer ships
    # current_season_* fields populated from seasonstats / games (see
    # build_current_season_turnover_margin / build_current_season_one_score in
    # build_team_context.py). Until a team has enough completed games for the
    # signal to be meaningful (≥ 3), fall back to a "too early" notice so the
    # agent sources current indicators from beat coverage instead of leaning on
    # a noisy 1-2 game sample.
    # ---------------------------------------------------------------------------
    _MIN_IN_SEASON_GAMES = 3

    if mode in _IN_SEASON_MODES:
        curr_games_played = context.get('current_season_games_played', 0) or 0
        curr_to_margin    = context.get('current_season_turnover_margin')
        curr_to_forced    = context.get('current_season_turnovers_forced')
        curr_to_committed = context.get('current_season_turnovers_committed')
        curr_to_rank      = context.get('current_season_turnover_margin_rank')
        curr_to_year      = context.get('current_season_turnover_margin_year')
        curr_one_score    = context.get('current_season_one_score_record')
        curr_one_score_note = context.get('current_season_one_score_note', '')

        # Build the TO margin display from current-season fields, mirroring the
        # offseason format but without regression-flag language (per the
        # in-season rule, current TO margin is genuine signal, not noise).
        if curr_to_margin is not None:
            sign = '+' if curr_to_margin > 0 else ''
            rank_str = f" (#{curr_to_rank})" if curr_to_rank else ""
            curr_to_display = (f"{sign}{curr_to_margin}{rank_str} — "
                              f"forced {curr_to_forced}, committed {curr_to_committed}")
        else:
            curr_to_display = "n/a"

        # One-score display — surface the "all blowouts" note when present so
        # the agent doesn't read a "0-0" record as missing data.
        if curr_one_score and curr_one_score != "0-0":
            curr_one_score_display = curr_one_score
        elif curr_one_score == "0-0" and curr_one_score_note:
            curr_one_score_display = f"0-0 ({curr_one_score_note})"
        else:
            curr_one_score_display = "n/a"

        if curr_games_played >= _MIN_IN_SEASON_GAMES and (
            curr_to_margin is not None or (curr_one_score and curr_one_score != "0-0")
        ):
            yr_label = curr_to_year or cycle_year
            close_games_turnover_block = (
                f"{yr_label} Current-Season One Score Record ({curr_games_played} games played): "
                f"{curr_one_score_display}\n"
                f"{yr_label} Current-Season Turnover Margin: {curr_to_display}\n"
                f"Apply the in-season analysis rule below — these are descriptions of how "
                f"the team is actually playing, not regression candidates. TO margin = HIGH "
                f"importance; one-score record = lower importance, descriptive."
            )
        else:
            # Early-season fallback (Week 1-2, or seasonstats row not yet
            # populated). Surface prior-year (2025) numbers as BACKGROUND
            # CONTEXT ONLY — explicitly framed so the agent does not
            # extrapolate them to the 2026 team's current play. Per the
            # season-data-cycle rule: in_season metrics describe how the
            # CURRENT team is playing; prior-year data is contextual color
            # about who this team was last year, NOT a read on this year.
            sample_note = (
                f"only {curr_games_played} game(s) played in {cycle_year} — "
                f"sample too small to read 2026 team strength"
                if curr_games_played and curr_games_played < _MIN_IN_SEASON_GAMES
                else f"no completed {cycle_year} games in data layer yet"
            )
            close_games_turnover_block = (
                f"Close-games / turnover indicators: {sample_note}.\n"
                f"2025 (PRIOR-YEAR CONTEXT ONLY — do NOT apply to 2026 team) "
                f"One Score Game Record: {close_game_record} | "
                f"Under {coach}: {close_game_overall_display}\n"
                f"2025 (PRIOR-YEAR CONTEXT ONLY — do NOT apply to 2026 team) "
                f"Turnover Margin: {turnover_display}\n"
                f"In-season rule: prior-year numbers are background color about who "
                f"this team WAS last year, not a current-season indicator. Source "
                f"current-season indicators from beat coverage and box-score "
                f"discussion. Do NOT use prior-year regression framing."
            )
    else:
        close_games_turnover_block = (
            f"2025 One Score Game Record: {close_game_record} | Under {coach}: {close_game_overall_display}\n"
            f"2025 Turnover Margin: {turnover_display}\n"
            f"Regression Flags: {regression_display}"
        )

    # ---------------------------------------------------------------------------
    # In-season weekly_writeup additions (docs/inseason_writeup_spec.md).
    # Everything below resolves to empty strings outside in_season/postseason,
    # so offseason prompts are unchanged. Data layer contract: spec §12 —
    # every current_season_* key and the opponent_snapshots block may be
    # absent (preseason, or stats job not yet run), so .get() everything.
    # ---------------------------------------------------------------------------
    snaps     = context.get('opponent_snapshots') or {}
    last_game = snaps.get('last_game') or {}
    this_week = snaps.get('this_week') or {}
    next_week = snaps.get('next_week') or {}

    if mode in _IN_SEASON_MODES:
        # Run type — explicit --run-type wins; otherwise derive from the
        # calendar vs the team's last completed game (spec §4). last_game only
        # exists when a real final does (the >0-points completed-game test in
        # the data layer), so "yesterday's game" is a safe postgame trigger.
        if run_type not in ('postgame', 'preview', 'manual'):
            run_type = None
        if run_type is None:
            _lg_date = None
            try:
                _lg_date = datetime.strptime(str(last_game.get('date', ''))[:10], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                pass
            if _lg_date is not None and (_now.date() - _lg_date).days <= 1:
                run_type = 'postgame'
            elif _now.weekday() == 3:   # Thursday
                run_type = 'preview'
            else:
                run_type = 'manual'
        logging.info(f"  [{slug}] weekly_writeup run_type: {run_type}")
    else:
        run_type = None

    # --- ## Upcoming Opponents prompt block -----------------------------------
    def _snap_is_fcs(s):
        # FCS opponents legitimately carry 0-0 records and all-None ratings
        # (spec §12) — no powerrating AND no SP+ row is the discriminator
        # (every FBS team has both, even preseason).
        return s.get('power_rating') is None and s.get('sp_plus') is None

    def _snap_lines(label, s):
        vs_at  = {'home': 'vs', 'away': 'at', 'neutral': 'vs (neutral site)'}.get(s.get('site', ''), 'vs')
        dow    = s.get('day_of_week', '')
        header = f"{label}: {vs_at} {s.get('opponent', 'TBD')}, {dow} {s.get('date', '?')}".replace('  ', ' ')
        lines  = [header]
        if _snap_is_fcs(s):
            lines.append(
                "  FCS opponent — no FBS ratings exist for this team. A 0-0 record and "
                "missing ranks are EXPECTED here, not missing data. Frame as a "
                "tune-up/payday game, never as an unknown quantity."
            )
        else:
            bits = []
            if s.get('record'):
                bits.append(f"record {s['record']}")
            if s.get('power_rating') is not None:
                pr = f"power rating {s['power_rating']}"
                if s.get('power_rank'):
                    pr += f" (#{s['power_rank']})"
                bits.append(pr)
            if s.get('sp_plus') is not None:
                sp = f"SP+ {s['sp_plus']}"
                if s.get('sp_plus_rank'):
                    sp += f" (#{s['sp_plus_rank']})"
                if s.get('sp_plus_year') and s.get('sp_plus_year') != cycle_year:
                    sp += f" [{s['sp_plus_year']} rating — current-year SP+ not out yet]"
                bits.append(sp)
            if s.get('cfp_rank'):
                bits.append(f"CFP #{s['cfp_rank']}")
            if s.get('ap_rank'):
                bits.append(f"AP #{s['ap_rank']}")
            elif 'ap_rank' in s:
                bits.append("unranked")
            if bits:
                lines.append("  " + " | ".join(bits))
        if s.get('spread'):
            bet = f"  Betting: spread {s['spread']}"
            if s.get('over_under') is not None:
                bet += f", O/U {s['over_under']}"
            lines.append(bet)
        return "\n".join(lines)

    upcoming_opponents_block = ""
    if mode in _IN_SEASON_MODES:
        parts = []
        if last_game.get('display'):
            parts.append(f"Last game: {last_game['display']}")
        else:
            parts.append(
                "Last game: none completed yet — the season opener is upcoming. "
                "Use the opener-week writeup shape (see Weekly Writeup edge cases)."
            )
        if this_week:
            parts.append(_snap_lines("This week", this_week))
            _du = this_week.get('days_until')
            if isinstance(_du, int) and _du > 7:
                parts.append(
                    f"BYE WEEK: the next game is {_du} days out — this is a bye-week "
                    f"writeup (see the bye-week shape in the Weekly Writeup rules)."
                )
        else:
            parts.append("This week: no remaining scheduled games in the data layer.")
        if next_week:
            parts.append(_snap_lines("Next week", next_week))
        upcoming_opponents_block = (
            "## Upcoming Opponents (rankings snapshots — rank priority in prose: CFP > AP > power rating)\n\n"
            + "\n".join(parts) + "\n\n"
        )

    # --- ## Current-Season Stats prompt block ---------------------------------
    current_season_block = ""
    if mode in _IN_SEASON_MODES:
        gp = context.get('current_season_games_played', 0) or 0

        def _rk(key):
            v = context.get(key)
            return f"#{v}" if v is not None else "n/a"

        def _raw_rk(raw_key, rank_key):
            raw = context.get(raw_key)
            if raw is None:
                return "n/a"
            r = context.get(rank_key)
            return f"{raw} ({f'#{r}' if r is not None else 'rank n/a'})"

        def _pm(v):
            # Signed display for scoring margins; tolerates a missing value
            # rather than crashing the team's whole run on a format error.
            return f"{v:+}" if isinstance(v, (int, float)) else "n/a"

        # Poll line is rendered regardless of the games-played gate — a rank is
        # a rank. Key-absent = poll not out; key-present-but-None = unranked.
        poll_bits = []
        if 'current_season_cfp_rank' in context:
            _cfp = context.get('current_season_cfp_rank')
            poll_bits.append(f"CFP #{_cfp}" if _cfp else "CFP: unranked")
        if 'current_season_ap_rank' in context:
            _ap = context.get('current_season_ap_rank')
            if _ap:
                _mv = ""
                _ap_prev = context.get('current_season_ap_rank_prev')
                if 'current_season_ap_rank_prev' in context:
                    if _ap_prev and _ap_prev != _ap:
                        _mv = f" (was #{_ap_prev} last week)"
                    elif _ap_prev is None:
                        _mv = " (unranked last week)"
                poll_bits.append(f"AP #{_ap}{_mv}")
            else:
                poll_bits.append("AP: unranked")
        poll_line = " | ".join(poll_bits)

        if gp >= _MIN_IN_SEASON_GAMES and context.get('current_season_record'):
            lines = [f"## Current-Season Stats ({cycle_year}, through {gp} games — national ranks; prefer ranks in prose)\n"]
            rec_line = f"Record: {context.get('current_season_record')}"
            if poll_line:
                rec_line += f" | {poll_line}"
            lines.append(rec_line)
            if context.get('current_season_ppg') is not None:
                lines.append(
                    f"Scoring: {context.get('current_season_ppg')} PPG for, "
                    f"{context.get('current_season_ppg_allowed')} against "
                    f"(margin {_pm(context.get('current_season_scoring_margin'))})"
                )
                if context.get('current_season_scoring_home_ppg') is not None and context.get('current_season_scoring_road_ppg') is not None:
                    lines.append(
                        f"  Home: {context.get('current_season_scoring_home_ppg')} PPG, margin {_pm(context.get('current_season_scoring_home_margin'))} "
                        f"({context.get('current_season_scoring_home_games')} gm) | "
                        f"Road: {context.get('current_season_scoring_road_ppg')} PPG, margin {_pm(context.get('current_season_scoring_road_margin'))} "
                        f"({context.get('current_season_scoring_road_games')} gm)"
                    )
            if context.get('current_season_offense_ppa_rank') is not None:
                lines.append(
                    f"Offense: PPA {_rk('current_season_offense_ppa_rank')} | success {_rk('current_season_offense_success_rank')} | "
                    f"explosiveness {_rk('current_season_offense_explosiveness_rank')}"
                )
                lines.append(
                    f"  Rush: success {_rk('current_season_offense_rush_success_rank')}, explosiveness {_rk('current_season_offense_rush_explosiveness_rank')} | "
                    f"Pass: success {_rk('current_season_offense_pass_success_rank')}, explosiveness {_rk('current_season_offense_pass_explosiveness_rank')}"
                )
                lines.append(
                    f"Defense: PPA {_rk('current_season_defense_ppa_rank')} | success {_rk('current_season_defense_success_rank')} | "
                    f"explosiveness {_rk('current_season_defense_explosiveness_rank')}"
                )
                lines.append(
                    f"  Rush D: success {_rk('current_season_defense_rush_success_rank')}, explosiveness {_rk('current_season_defense_rush_explosiveness_rank')} | "
                    f"Pass D: success {_rk('current_season_defense_pass_success_rank')}, explosiveness {_rk('current_season_defense_pass_explosiveness_rank')}"
                )
                lines.append(
                    f"Red zone (points per opportunity — the site's red-zone metric): offense {_rk('current_season_offense_ppo_rank')}, "
                    f"defense {_rk('current_season_defense_ppo_rank')}"
                )
                lines.append(
                    f"Havoc: created (def) {_rk('current_season_defense_havoc_rank')} "
                    f"[front seven {_rk('current_season_defense_havoc_front_seven_rank')}, DBs {_rk('current_season_defense_havoc_db_rank')}] | "
                    f"allowed (off) {_rk('current_season_offense_havoc_rank')}"
                )
                lines.append(
                    f"OL: line yards {_rk('current_season_offense_line_yards_rank')}, stuff rate {_rk('current_season_offense_stuff_rate_rank')}"
                )
            if context.get('current_season_ppd_off') is not None:
                lines.append(
                    f"Points per drive: offense {_raw_rk('current_season_ppd_off', 'current_season_ppd_off_rank')}, "
                    f"defense {_raw_rk('current_season_ppd_def', 'current_season_ppd_def_rank')}"
                )
                lines.append(
                    f"Scoring per opportunity: offense {_raw_rk('current_season_scoring_per_opp_off', 'current_season_scoring_per_opp_off_rank')}, "
                    f"defense {_raw_rk('current_season_scoring_per_opp_def', 'current_season_scoring_per_opp_def_rank')}"
                )
                lines.append(
                    f"Stop rate (% of drives ending in punt/turnover/turnover on downs): "
                    f"defense forcing stops {_raw_rk('current_season_stop_rate_def', 'current_season_stop_rate_def_rank')} [higher = better], "
                    f"offense getting stopped {_raw_rk('current_season_stop_rate_off', 'current_season_stop_rate_off_rank')} [lower = better] | "
                    f"Three-and-outs: offense {_rk('current_season_three_out_off_rank')}, defense {_rk('current_season_three_out_def_rank')}"
                )
            if context.get('current_season_ol_run_block_grade') is not None:
                lines.append(
                    f"PFF OL (may lag ~1 week on Sunday runs — manual import): "
                    f"run block {_raw_rk('current_season_ol_run_block_grade', 'current_season_ol_run_block_grade_rank')}, "
                    f"pass block {_raw_rk('current_season_ol_pass_block_grade', 'current_season_ol_pass_block_grade_rank')}, "
                    f"team overall {_raw_rk('current_season_pff_overall_grade', 'current_season_pff_overall_grade_rank')}"
                )
            if context.get('current_season_offense_profile'):
                lines.append(f"Offense profile (current season): {context.get('current_season_offense_profile')}")
            lines.append(
                "These are the stat categories that ground Paragraph 1's WHY — use the ones "
                "the game story actually runs through; you do not have to use them all."
            )
            current_season_block = "\n".join(lines) + "\n\n"
        else:
            _cs_note = (
                f"only {gp} completed {cycle_year} game(s) in the data layer — below the "
                f"{_MIN_IN_SEASON_GAMES}-game minimum for current-season ranks to mean anything"
                if gp else f"no completed {cycle_year} games in the data layer yet"
            )
            _poll_note = f"\nPolls: {poll_line}" if poll_line else ""
            current_season_block = (
                f"## Current-Season Stats\n\n"
                f"Unavailable: {_cs_note}.{_poll_note}\n"
                f"PRIOR-YEAR CONTEXT ONLY: season-long ratings in the Team Context block above "
                f"(power rating, PPA, SP+-derived profile) reflect preseason/prior-year information, "
                f"not {cycle_year} results. Use them as background about who this team WAS projected "
                f"to be — never as a read on how the {cycle_year} team is playing. Ground all "
                f"current-form claims in beat coverage and game results instead.\n\n"
            )

        # --- Player production (RULE 7) ---------------------------------------
        # Appended AFTER both branches on purpose: this block is UNGATED by
        # _MIN_IN_SEASON_GAMES. Weeks 1-2 send the branch above, which tells the
        # model to ground current-form claims in beat coverage — precisely the
        # run that produced "four touchdown passes on just five attempts"
        # (Jacksonville State, 2026-09-07). A stat line is counted, not rated,
        # so the sample-size gate does not apply to it.
        _pstats = context.get('current_season_player_stats') or {}
        if _pstats:
            _stale_note = (
                " These totals are refreshed by Phase A on Sunday morning, which can still be "
                "running when this batch starts, so on a postgame run they MAY NOT YET INCLUDE "
                "the game just played. Never write that a player 'now has' a total, never call "
                "one a season high or a career mark, and never say a figure includes or reflects "
                "yesterday's game."
                if run_type == 'postgame' else ""
            )
            _plines = [
                f"## Player Production ({cycle_year} season-to-date totals)\n",
                "**These are SEASON-TO-DATE TOTALS, not a single game's box score.** The data "
                "layer has no per-game player splits, so you cannot tell what a player did in "
                "any one game. Never present a number here as a single game's production, and "
                "never subtract two of them to invent a game line." + _stale_note,
            ]
            _cat_label = {'passing': 'Passing', 'rushing': 'Rushing', 'receiving': 'Receiving'}
            for _cat in ('passing', 'rushing', 'receiving'):
                _rowset = _pstats.get(_cat) or []
                if not _rowset:
                    continue
                _plines.append(f"\n{_cat_label[_cat]}:")
                for _r in _rowset:
                    _bits = [f"{_v} {_k}" for _k, _v in _r.items() if _k != 'player']
                    _plines.append(f"  {_r.get('player', '?')} — {', '.join(_bits)}")
            _plines.append(
                "\nRULE 7 — this block is the ONLY source for a number attached to a player's "
                "name. If a player is not listed here, or the specific figure you want is not "
                "on their line, NAME THE PLAYER WITHOUT THE NUMBER (\"Creel and Williams "
                "connected early and often\"). Do not take a player's stat line from a beat "
                "article, a recap, a headline, or your own memory. There is zero penalty for "
                "omitting a figure and a disqualifying penalty for inventing one."
            )
            current_season_block += "\n".join(_plines) + "\n\n"
        else:
            current_season_block += (
                "## Player Production\n\n"
                "NONE AVAILABLE. RULE 7 applies at its strictest: you may name players (subject "
                "to the player-name verification paths) but you may NOT attach any countable "
                "statistic to a name — no yards, touchdowns, carries, catches, completions, "
                "attempts, tackles or sacks. Beat coverage and recaps are sources for WHAT "
                "HAPPENED and for reaction, never for a player's stat line.\n\n"
            )

    # --- JSON template additions ----------------------------------------------
    # injury_report is emitted in EVERY mode (2026-08-27): the site groups it into
    # "Out for the Season" vs "Injured - Expected Back", and most season-enders are
    # reported in fall camp, i.e. in preseason mode.
    # Plain string (no interpolation): braces stay SINGLE here. It is substituted
    # into the outer prompt f-string as a value, so it is never re-parsed.
    injury_report_json_fields = '''  "injury_report": [
    {"player": "Player Name", "position": "POS", "injury": "injury type or 'undisclosed'", "game_status": "out_for_season|out|doubtful|questionable|probable|day_to_day", "detail": "timeline; source note"}
  ],
'''
    writeup_json_fields = ""
    if mode in _IN_SEASON_MODES:
        def _ww_upcoming(s):
            if not s:
                return None
            vs_at = {'home': 'vs', 'away': 'at', 'neutral': 'vs (neutral)'}.get(s.get('site', ''), 'vs')
            dow = s.get('day_of_week', '')
            return f"{vs_at} {s.get('opponent', 'TBD')}, {dow} {s.get('date', '')}".replace('  ', ' ').strip().rstrip(',')

        if run_type == 'postgame' and last_game.get('week') is not None:
            _season_week = last_game.get('week')
        else:
            _season_week = this_week.get('week') if this_week.get('week') is not None else last_game.get('week')

        writeup_json_fields = f'''  "beat_predictions": [
    {{"source": "outlet name", "prediction": "the pick and/or score as stated, e.g. 'Georgia 31-24'", "url": "https://...", "published": "YYYY-MM-DD"}}
  ],
  "weekly_writeup": {{
    "text": "Paragraph one...\\n\\nParagraph two...",
    "word_count": 0,
    "run_type": "{run_type}",
    "season_week": {json.dumps(_season_week)},
    "last_game": {json.dumps(last_game.get('display'))},
    "this_week": {json.dumps(_ww_upcoming(this_week))},
    "next_week": {json.dumps(_ww_upcoming(next_week))}
  }},
'''

    # --- In-season extraction + writeup instruction sections ------------------
    inseason_extraction_instructions = ""
    weekly_writeup_instructions = ""
    synthesis_writeup_line = ("\n   - The structured `injury_report` array that parallels "
                              "`injury_flags` \u2014 see the injury reporting rules below")
    if mode in _IN_SEASON_MODES:
        synthesis_writeup_line = ("\n   - The two-paragraph `weekly_writeup`, plus `beat_predictions` and "
                                  "`injury_report` — see the Weekly Writeup rules below")
        inseason_extraction_instructions = f"""**Beat predictions (`beat_predictions` — in-season extraction task):** When a pre-fetched article or podcast makes a prediction for this team's upcoming game (a pick and/or a score), capture it: outlet name, the prediction as stated, URL, publish date. Predictions must come from the sources — NEVER invent one, infer one from tone, or convert vague confidence into a pick. Attribute the outlet, not necessarily the individual writer. If no source makes a prediction (common on postgame runs — most beats publish picks Wed–Fri), return an empty array; that is the normal case, not a failure.

"""
        weekly_writeup_instructions = f"""**WEEKLY WRITEUP (`weekly_writeup` — the in-season deliverable):** In addition to `agent_summary` (UNCHANGED — write it exactly per its own spec above), produce `weekly_writeup.text`: a two-paragraph piece that lets a reader follow this team the way a local fan does — what happened in the game they just played, who's up this week, a peek at next week, who's hurt, and how the beat feels about it. This is the site's differentiator: nobody can follow 138 local beats; you do.

  **Hard format (pipeline-enforced — violations are rejected):** exactly TWO paragraphs separated by one blank line (`\\n\\n` in the JSON string). Total length HARD 200–350 words (target ~270–300, ~12 sentences). Prose only — no markdown headers, bullets, or bold inside `text`. Set `word_count` to your actual word count. Copy `run_type`, `season_week`, `last_game`, `this_week`, and `next_week` into the JSON EXACTLY as prefilled in the template above — do not edit or re-derive them.

  **Paragraph 1 — the game they just played (the anchor).** Result and one line of context (record, ranking movement if any), then WHY it went the way it did, grounded in the Current-Season Stats categories — "won the explosiveness battle," "stalled in the red zone again," "the OL gave up pressure all night." Prefer national ranks in prose (ranks read; raw rates don't). Who played well and who didn't, BY NAME — every player-name verification rule applies, and RULE 7 governs any NUMBER you attach to a name (the name is verified by the roster; the figure must come from the Player Production block or be left out). Beat and fan reaction: what the locals took away from it, especially where vibes and numbers disagree. If the game confirmed or broke a tracked storyline thread, say so here.

  **Paragraph 2 — looking ahead (the payoff).** This week's opponent with the rankings snapshot framing the stakes (their record, power rating, SP+, AP/CFP rank — rank priority: CFP > AP > power rating). Spread and ATS note ONLY when notable: a big favorite/dog, a short line in a rivalry, or an ATS record that is itself a story (6-0 ATS, 0-5 ATS at home). Silence is the betting default — this is a football writeup, not a betting card. Injuries and availability for the upcoming game: who is OUT and for how long, who is questionable, sourced from the beat. Include beat-writer game predictions when the sources make them (attribute the outlet). Close with a 1–2 sentence peek at the following week's opponent — lookahead/trap-game and short-week context lives there naturally.

  **HARD CONTENT RULES — each of these shipped as a real error on 2026-08-30 and each is now checked by the pipeline. A violation triggers a corrective re-run.**

  1. **Never write about what the sources did NOT say.** No "no outlet has published a prediction for the SMU game yet", no "no beat predictions have surfaced", no "picks tend to land later in the week", no noting an absence of injury news or reaction. An absent source is not content — it is filler spending words from a 200-350 budget on nothing. Omit it silently and write about what you DO have. If beat predictions exist, report them; if they do not, the writeup simply does not mention predictions.

  2. **The ONLY score you may state is the FINAL score.** Never attach a running scoreline to a specific play, and never assert what a play "sealed", "made it", "put them up", or "capped" unless a SOURCE describes that sequence. You are given the final score and nothing else about how the game got there. Stanford's writeup said a 2-yard touchdown run "sealed it 37-27" when that run made it 30-27 and the final margin came from a defensive touchdown afterwards — an invented causal link between the last play the sources mentioned and the final scoreline. If you cannot source how the scoring went, describe the result and the reasons WITHOUT a play-by-play claim. A late score that changes the margin materially changes who covered, so a wrong sequence is not a rounding error to a reader who bet the game.

  3. **Judge a future game by `difficulty`, never by whether the opponent is ranked.** Each upcoming opponent snapshot carries a `difficulty` word derived from the power-rating gap: clear favorite / slight favorite / toss-up / slight underdog / clear underdog. Use THAT. "Unranked" does not mean "weak" — most of FBS is unranked, including teams favoured over ranked opponents. Never call a game a get-right spot, a breather, a tune-up, a trap game or a letdown spot unless `difficulty` supports it. Stanford's writeup called a trip to an unranked Duke team a "get-right spot" while the site's own numbers make Stanford a clear underdog there. Do NOT publish `rating_edge` as a number and never call it a spread — it is not projectGameSpread and the two disagree in both directions.

  4. **Never attribute a past season to a coach who was not there for it.** `staff_tenure` tells you, per role, who holds the job now, who held it last season, and `first_season_with_team`. If that flag is true, that person has NO history with this program — they did not coach its defense last fall, their unit did not regress, nothing "still" dogs them. USC's writeup referred to "the same fourth-quarter softness that dogged Gary Patterson's defense last fall" about a first-year defensive coordinator. Continuity claims about ANY named staff member must be grounded in `staff_tenure`, never assumed. When the flag is null, tenure is unknown — say nothing about their history either way. If an entry has `changed_mid_season`, that person took the job DURING this season on `in_charge_since`, replacing `replaced_mid_season`; games before that date were coached by the person he replaced, so never credit or blame him for them. When `interim` is true, call him the interim head coach (or interim coordinator), never a new hire, and do not speculate about who the permanent hire will be. How many games he has coached since the change is `games_in_charge` (with `record_in_charge`, `games_in_charge_list`, and `took_over_after` = the last game his predecessor coached) — counted from the schedule for you. Use those exact numbers; never count games from a date yourself. On a postgame run the game just played is game number `games_in_charge`. TCU's writeup called Texas Tech Andy Avalos's "second game since taking over" when it was his first.

  5. **Never claim a national lead, a record, or a "first since".** You are given team-level national ranks that were computed for you — those you may state exactly as supplied. You are given NO player leaderboard for anything, so you cannot know who leads FBS in rushing, who is the active career leader, who is the only player to do something, or when a thing last happened. Sacramento State's writeup called its lead back "the active FBS leader in career rushing yards"; he has 25 FBS rushing yards. A superlative is a claim about all 130-odd rosters in the country and you can see one. Banned shapes: "leads the nation/FBS", "the active FBS leader", "most/best/fewest ... in the country", "the only player to", "first since 2011", "school record", "all-time leading". If a SOURCE makes the claim, attribute it to that outlet in the sentence; otherwise say what the player did in the games you have data for.

  6. **Never merge production earned at another level.** Career totals on a transfer's profile may have been compiled at FCS, Division II or JUCO. If `new_to_fbs_this_season` is set, this whole program was FCS until this year — every career total on the roster and every prior-season team number is an FCS number, not an FBS one, and comparing either to an FBS rank, leader or average is false. Curtis's 3,241 career yards are Lafayette FCS yards. When you cite a total earned elsewhere, name the level and the school it was earned at, or leave it out.

  7. **Never attach a countable statistic to a player's name unless that exact figure is in the Player Production block.** That block — season-to-date totals, and NOTHING ELSE — is your only source for a player's numbers. Not a beat article, not a recap, not a headline, not a game story, not your own memory of the game. Banned unless the figure is on that player's supplied line: yards, touchdowns, carries, catches, receptions, completions, attempts, interceptions, tackles, sacks, or any per-game or per-play rate you would have to compute. Jacksonville State's writeup said Caden Creel "threw four touchdown passes on just five attempts"; he was 21-of-28 for 327 and 5 touchdowns, and the four was his RECEIVER's touchdown total — two true numbers from a recap fused into one false sentence. **The fix is not a better guess, it is fewer numbers:** name the player and say what he did in words. "Creel and Williams connected early and often" is correct, publishable, and costs you nothing. If the Player Production block is absent entirely, no player may carry a number at all. Attribution does NOT rescue a figure here — unlike the national-claim rule, naming an outlet buys you nothing, because the Jacksonville State numbers came from a recap in the first place. A source tells you WHAT HAPPENED and how people reacted; the Player Production block is the only thing that tells you a player's numbers.

  **Anti-recap rule:** the writeup must never read like a box-score restatement. The score gets ONE clause; the real estate goes to why (stat-grounded) and what it means for the next two games. A reader who watched the game should still learn something.

  **Run-type emphasis — this run is `{run_type}`:**
  - `postgame` (morning after the game): ~60% of the writeup's weight on Paragraph 1 — the beat is all reaction, use it; weight sources published AFTER kickoff of the last game most heavily. Paragraph 2 is an early look — the spread may not be final, and beat predictions are usually not out yet: omit rather than invent. Injuries: what came out of the game (new injuries with severity unknown is fine — say so).
  - `preview` (Thursday): ~40% Paragraph 1 — compress the game to its takeaways. ~60% Paragraph 2 — the beat is in preview mode: final injury reports (definitive OUT/questionable list for the game), matchup analysis, and the prime prediction-capture window.
  - `manual` (ad-hoc): balance by what the sources give you.

  **Poll usage note:** the AP poll releases Sunday afternoon — AFTER postgame runs. On a `postgame` run the freshest rank in the data is the rank the team carried INTO the game; using it is correct ("No. 14 Oklahoma beat..."). Never guess where the team will move in the next poll.

  **Edge-case shapes:**
  - Bye week (flagged in Upcoming Opponents): Paragraph 1 becomes a season-to-date stock-taking — record, trajectory, what the stats say this team actually is. Paragraph 2 previews the next game with the extra runway, plus the following-week peek; bye-week beat texture (rest, self-scouting, "getting healthy") belongs there.
  - No game played yet (opener week): Paragraph 1 = camp finale + season expectations (compress preseason threads); Paragraph 2 = opener preview.
  - FCS opponent (flagged in Upcoming Opponents): tune-up/payday framing; their 0-0 record and missing ranks are expected, not missing data.
  - Season over (postseason, no upcoming game listed — the team did not make a bowl, or has already played its bowl or been eliminated from the Playoff): Paragraph 1 = season wrap (final record, what the year said about this team, how it ended). Paragraph 2 = the offseason outlook — transfer portal movement, coaching changes, recruiting class, who returns. Do not invent a next game.

  **Composition rules carried over:** the lifecycle weighting (DEVELOPING leads, CONTINUING one tight pass, SETTLED one clause), forbidden national-policy topics, player-name verification paths, and "titles are not sources" all apply to `weekly_writeup` exactly as they do to `agent_summary`. In-season, DEVELOPING is almost always the game just played; season-long threads (QB situation, coach seat, award campaigns) compress as the calendar advances.

"""

    # Editor notes — rules + partitioned lists (see _format_notes_block above)
    notes_block = _format_notes_block(team_notes, inj_notes, staff_notes,
                                      preseason_notes=pre_notes,
                                      inseason_notes=ins_notes)

    # Build prior memory block for prompt injection (v2 — storyline threads)
    memory_block = ""
    if prior_memory:
        run_label   = f"run #{prior_memory.get('run_count', '?')}"
        last_run    = prior_memory.get('last_run', 'unknown date')
        prior_mode  = prior_memory.get('mode', '')
        storylines  = prior_memory.get('prior_storylines', [])
        inj_flags   = prior_memory.get('prior_injury_flags', [])
        flags       = prior_memory.get('agent_flags', {})
        recheck     = flags.get('low_confidence', []) + flags.get('watch_for_next_run', [])
        threads     = prior_memory.get('storyline_threads', [])

        # Build storyline thread summaries (most recent update per thread).
        # Threads are pre-sorted by lifecycle_stage in the cache (developing →
        # continuing → settled), so the agent reads them top-down with the
        # threads that deserve the most prose first. The composition rule in
        # the synthesis section tells the agent how much real estate each
        # stage gets in agent_summary.
        thread_lines_by_stage = {"developing": [], "continuing": [], "settled": []}
        for t in threads:
            updates = t.get("updates", [])
            latest = updates[-1]["note"] if updates else t.get("theme", "")
            age_note = ""
            if t.get("first_seen") and t.get("last_updated") and t["first_seen"] != t["last_updated"]:
                age_note = f" (tracking since {t['first_seen']})"
            status_tag = ""
            if t.get("status") == "stale":
                status_tag = " [STALE — verify if still relevant]"
            source_tag = ""
            if t.get("source_type") == "coaching_diff":
                source_tag = " [COACHING CHANGE]"
            stage = (t.get("lifecycle_stage") or "continuing").lower()
            if stage not in thread_lines_by_stage:
                stage = "continuing"
            thread_lines_by_stage[stage].append(f"  - {latest}{age_note}{status_tag}{source_tag}")

        stage_headers = {
            "developing": ("DEVELOPING — lead the writeup with these; full paragraph treatment with specifics. "
                           "New this cycle or materially advanced."),
            "continuing": ("CONTINUING — paragraph-length context; do not restate every angle. "
                           "Active and load-bearing, no new dimensions this cycle."),
            "settled":    ("SETTLED — compress to ONE clause or short sentence. True and still important, "
                           "but converged across recent runs. A first-time reader should still encounter the "
                           "fact; do not expand it into a paragraph."),
        }
        stage_blocks = []
        for stage in ("developing", "continuing", "settled"):
            lines = thread_lines_by_stage[stage]
            if lines:
                stage_blocks.append(f"[{stage.upper()}] {stage_headers[stage]}\n" + "\n".join(lines))

        # Use thread summaries if available, fall back to flat prior_storylines for backward compat
        if stage_blocks:
            storylines_section = ("Tracked storyline threads (grouped by lifecycle stage — see composition rule in synthesis section):\n\n"
                                  + "\n\n".join(stage_blocks))
        elif storylines:
            storylines_section = f"""Prior key storylines:
{chr(10).join(f"  - {s}" for s in storylines)}"""
        else:
            storylines_section = "Tracked storyline threads:\n  (none yet — this is the first run)"

        memory_block = f"""=== PRIOR RUN NOTES ({last_run} — {run_label}, mode: {prior_mode}) ===
Use these as your starting point. Confirm, update, or contradict them based on new sources.
Storylines marked [STALE] may have resolved — check and either confirm or drop them.

Prior overall sentiment: {prior_memory.get('prior_sentiment', 'unknown')}

Prior agent summary:
  {prior_memory.get('prior_summary', '(none)')}

{storylines_section}
{f"{chr(10)}Prior injury flags:{chr(10)}{chr(10).join(f'  - {i}' for i in inj_flags)}" if inj_flags else ""}
High-confidence from prior run (likely still valid — verify if new sources contradict):
  {', '.join(flags.get('high_confidence', [])) or '(none recorded)'}

Watch / recheck this run:
{chr(10).join(f"  - {w}" for w in recheck) if recheck else "  (none flagged)"}
=== END PRIOR RUN NOTES ===

"""

    # Build position-grouped roster lookup from full_roster
    roster_block = ""
    full_roster = context.get('full_roster', [])
    if full_roster:
        # Group by position_group — roster is pre-sorted by impact rating desc,
        # so slicing to the cap keeps the highest-rated players at each position.
        from collections import defaultdict
        groups = defaultdict(list)
        for p in full_roster:
            pg = p.get('position_group', 'Unknown')
            name = p.get('name', '')
            if name:
                groups[pg].append(name)

        roster_block = "Roster by position group (capped by role importance — verify any player's position here before placing them in a positional context):\n"
        for group, names in sorted(groups.items()):
            cap = ROSTER_CAPS.get(group, 5)
            roster_block += f"  {group}: {', '.join(names[:cap])}\n"
            
    # Format top portal additions
    portal_block = ""
    if top_portals:
        portal_block = "Top portal additions: " + ", ".join(
            f"{p['name']} ({p['position']}, {p['stars']}★)"
            for p in top_portals[:5]
        )

    # Format top recruits
    recruit_block = ""
    if top_recruits:
        recruit_block = "Top 2026 recruits: " + ", ".join(
            f"{r['name']} ({r['position']}, {r['stars']}★)"
            for r in top_recruits[:5]
        )

    # Format opening schedule
    schedule_block = ""
    if schedule:
        schedule_block = "Opening 2026 schedule (CONF = conference game, NON-CONF = non-conference):\n"
        for g in schedule[:5]:
            conf_tag = "[CONF]" if g.get('conference_game') else "[NON-CONF]"
            # Format spread from THIS team's perspective — agent must never reinterpret the sign
            raw_line = g.get('line')
            raw_win_pct = g.get('win_pct')
            if raw_line is not None and raw_win_pct is not None:
                try:
                    abs_line = abs(float(raw_line))
                    line_str = f"{abs_line:.1f}".rstrip('0').rstrip('.')
                    line_display = f"+{line_str}" if float(raw_win_pct) < 50 else f"-{line_str}"
                except (ValueError, TypeError):
                    line_display = str(raw_line)
            else:
                line_display = str(raw_line) if raw_line is not None else "N/A"
            schedule_block += (f"  Wk{g['week']} {g['date']} {g['location']} "
                             f"{g['opponent']} {conf_tag} (line: {line_display}, "
                             f"win%: {g['win_pct']}%)\n")

    # Format best players — used to constrain player identification in the summary
    best_players_block = ""
    best_players = context.get('best_players', [])
    if best_players:
        best_players_block = "Key players by impact rating (only use these names when identifying team leaders or standouts):\n"
        for p in best_players:
            line = f"  {p['player_name']} ({p['position']})"
            if p.get('statsline'):
                line += f" — {p['statsline']}"
            best_players_block += line + "\n"

    # Pre-fetch YouTube videos via API (much more reliable than asking Claude to scrape)
    youtube_block = ""
    prefetched_videos = []
    if no_youtube:
        youtube_block = "YouTube: Skipped (--no-youtube flag set or daily quota reached). Skip YouTube section."
    else:
        try:
            import concurrent.futures
            sys.path.insert(0, str(BASE_DIR / "scripts"))
            from youtube_fetcher import fetch_team_videos
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(fetch_team_videos, slug, days=14, max_results=5)
                yt_result = future.result(timeout=60)   # 60s max — never blocks the pipeline
            if 'error' not in yt_result:
                prefetched_videos = yt_result['videos']
                if yt_result['count'] > 0:
                    youtube_block = f"YouTube videos found ({yt_result['count']} football-relevant in last 14 days):\n"
                    youtube_block += yt_result['summary_text']
                    youtube_block += "\n\nUse the video titles and descriptions above to identify 2-4 key points per video and assess sentiment. Do NOT fetch these YouTube URLs — use only the pre-fetched metadata provided above."
                else:
                    youtube_block = "YouTube: No football-relevant videos found in last 14 days. Skip YouTube section."
            else:
                youtube_block = f"YouTube: {yt_result['error']}. Skip YouTube section."
        except concurrent.futures.TimeoutError:
            youtube_block = "YouTube: Fetch timed out after 60s. Skip YouTube section."
            logging.warning(f"  [{slug}] YouTube fetch timed out — skipping")
        except Exception as e:
            youtube_block = f"YouTube: Fetcher unavailable ({e}). Skip YouTube section."

    # Pre-fetch written sources via RSS (fast, structured — reduces Claude fetching)
    written_block = ""
    try:
        sys.path.insert(0, str(BASE_DIR / "scripts"))
        from written_sources_fetcher import fetch_team_articles
        # Pass the mode-aware recency floor so the fetcher can drop pre-cycle
        # articles whose publish date is recoverable from the page HTML, and
        # bump the RSS `days` window to match (was hard-coded at 14, which is
        # too tight in deep offseason for low-volume teams).
        ws_result = fetch_team_articles(
            slug,
            days=max(14, _recency_days),
            max_per_source=3,
            prefetch=True,
            min_date=min_source_date,
        )
        if ws_result['count'] > 0 or ws_result['direct_count'] > 0:
            prefetched = ws_result.get('prefetched_count', 0)
            unfetched  = ws_result.get('unfetched_direct', [])
            written_block = (
                f"Written sources ({ws_result['count']} RSS articles, "
                f"{ws_result['direct_count']} direct URLs — "
                f"{prefetched} with pre-fetched body text):\n"
            )
            written_block += ws_result['summary_text']
            written_block += (
                "\n\nFor each article that has 'Content (pre-fetched)' above: "
                "read the provided text and extract 2-4 specific key points, assess sentiment. "
                "Do NOT fetch those URLs — the content is already provided inline. "
                "Skip any article not about the 2026 football season. "
            )
            if unfetched:
                written_block += (
                    f"For these {len(unfetched)} paywalled/direct URL(s) without pre-fetched content, "
                    "fetch the page and skim for recent football news: "
                    + ", ".join(unfetched)
                )
        else:
            written_block = "Written sources: No pre-configured sources available — rely on web search in Task 4."
    except Exception as e:
        written_block = f"Written sources: Fetcher unavailable ({e}). Rely on web search in Task 4."

    # Pre-fetch Reddit posts - fan community sentiment and program outlook
    reddit_block = ""
    try:
        sys.path.insert(0, str(BASE_DIR / "scripts"))
        from reddit_fetcher import fetch_team_reddit
        reddit_result = fetch_team_reddit(slug, days=30, verbose=False)
        if reddit_result['count'] > 0:
            reddit_block = (
                f"Reddit sources ({reddit_result['sub_count']} fan subreddit posts, "
                f"{reddit_result['cfb_count']} r/CFB posts - unfiltered community perspective):\n"
            )
            reddit_block += reddit_result['summary_text']
            reddit_block += (
                "\n\nFor each Reddit post above: use the title and post text to assess "
                "fan/community sentiment and surface recurring concerns, optimism, or storylines. "
                "Reddit reflects unfiltered fan perspective - weight it for sentiment and program "
                "outlook signals, not as authoritative factual reporting. Do NOT fetch Reddit URLs."
            )
        else:
            reddit_block = reddit_result['summary_text']  # graceful 'skip' message
    except Exception as e:
        reddit_block = f"Reddit: Fetcher unavailable ({e}). Skip Reddit section."

    output_path = str(OUTPUT_DIR / f"{slug}_latest.json")

    prompt = f"""You are a college football research agent for Punt & Rally (puntandrally.com), a CFB analytics site.

Your task: Research {team_name} football and write a structured JSON research report.

## 2026 FBS Conference Structure (use to validate schedule and conference game flags)
SEC (16): Alabama, Arkansas, Auburn, Florida, Georgia, Kentucky, LSU, Mississippi State, Missouri, Oklahoma, Ole Miss, South Carolina, Tennessee, Texas, Texas A&M, Vanderbilt
Big Ten (18): Illinois, Indiana, Iowa, Maryland, Michigan, Michigan State, Minnesota, Nebraska, Northwestern, Ohio State, Oregon, Penn State, Purdue, Rutgers, UCLA, USC, Washington, Wisconsin
ACC (17): Boston College, Cal, Clemson, Duke, Florida State, Georgia Tech, Louisville, Miami, NC State, North Carolina, Pittsburgh, SMU, Stanford, Syracuse, Virginia, Virginia Tech, Wake Forest
Big 12 (16): Arizona, Arizona State, Baylor, BYU, Cincinnati, Colorado, Houston, Iowa State, Kansas, Kansas State, Oklahoma State, TCU, Texas Tech, UCF, Utah, West Virginia
PAC-12 (8): Boise State, Colorado State, Fresno State, Oregon State, San Diego State, Texas State, Utah State, Washington State
FBS Independents (2): Notre Dame, UConn
AAC (14): Army, Charlotte, East Carolina, Florida Atlantic, Memphis, Navy, North Texas, Rice, South Florida, Temple, Tulane, Tulsa, UAB, UTSA
Sun Belt (14): App State, Arkansas State, Coastal Carolina, Georgia Southern, Georgia State, James Madison, Louisiana, Louisiana Tech, Marshall, Old Dominion, South Alabama, Southern Miss, Troy, UL Monroe
MWC (10): Air Force, Hawaii, Nevada, New Mexico, North Dakota State, Northern Illinois, San Jose State, UNLV, UTEP, Wyoming
MAC (13): Akron, Ball State, Bowling Green, Buffalo, Central Michigan, Eastern Michigan, Kent State, Massachusetts, Miami OH, Ohio, Sacramento State, Toledo, Western Michigan
CUSA (10): Delaware, FIU, Jacksonville State, Kennesaw State, Liberty, Middle Tennessee, Missouri State, New Mexico State, Sam Houston, Western Kentucky

## Team Context (use this to guide what to look for)

{memory_block}Team: {team_name}
Conference: {conference}
Head Coach: {coach} | Record: {context.get('coach_record', '')} | {context.get('coach_years', '')}
{f"Previous Staff (2025) — HC: {prev_coach} | OC: {prev_oc} | DC: {prev_dc}" if prev_coach else "Previous coaching staff: Not in DB — do NOT name or guess any former coaches or coordinators"}
2025 Record: {context.get('last_season_record', '')}
ATS Record: {context.get('team_ats_record') or context.get('last_season_ats', '')}  (current-season once games played, otherwise prior season)
{close_games_turnover_block}
4-Year Record: {four_yr}
Power Rating: #{power_rank} overall | Offense: #{off_rank} | Defense: #{def_rank}
PPA: Offense #{ppa_off} | Defense #{ppa_def}
Offense Profile: {off_profile}
Talent Rank: #{talent_rank}{f" | Blue Chip %: {bc_ratio}" if not is_g6 else ""}
2026 Profile: {profile}
OC: {oc} (#{oc_rank}) | DC: {dc} (#{dc_rank})
Returning Starters: {ret_starters}
QB Situation: {qb_note}
Recruiting Class Rank: {recruit_class_rank} | Portal Class Rank: #{portal_class_rank}
Portal Net: {portal_net:+d} ({len(portal_in)} in, {len(portal_out)} out)
{portal_block}
{recruit_block}

{notes_block}
{schedule_block}
{roster_block}
{best_players_block}
{current_season_block}{upcoming_opponents_block}## Research Mode: {mode.upper()}
Current focus: {mode_focus}
Current cycle year: {cycle_year}
Source recency floor: {min_source_date} — IGNORE any article, video, or web-search hit dated before this as current reporting. If a URL contains a year segment (e.g. `/2025/`, `/2024/`) that does not match the current cycle year ({cycle_year}), exclude it. If a source's publish date cannot be determined, treat it as background only — never place it in `agent_flags.high_confidence`.

## Your Research Tasks

1. **YouTube Research** — Videos have been pre-fetched for you below. For each football-relevant video:
   - Fetch the URL and read/watch enough to extract 2-4 specific key points
   - Assess sentiment (optimistic / cautious / concerned / mixed / neutral)
   - If a video is not football-relevant (basketball, baseball, etc.) skip it entirely
   - **Sport-discrimination on multi-sport channels (strict):** Many fan podcasts (especially "Locked On [Team]" / generic "[Team] Podcast" channels) cover multiple sports. If a video title contains a basketball, baseball, or other-sport signal — `NCAA Tournament`, `March Madness`, `Final Four`, `Sweet 16`, `Elite 8`, `NIT`, `hoops`, `basketball`, `MLB`, `College World Series`, `Omaha`, `lacrosse`, `hockey`, named non-football coach, or a named non-football player — SKIP THE VIDEO ENTIRELY even if the title also mentions football (e.g., "NCAA Ruling on [basketball player] | NFL Draft Preview"). Mixed-sport videos contaminate the football analysis because non-football names get pulled into key_points and then promoted into storylines.
   - **Per-key-point sport check:** every key_point you extract must be unambiguously about football. If a key_point names a player you cannot tie to this team's `full_roster`, `portal_in`, `portal_out`, `recruiting_class_2026`, or `top_portal_additions`, AND the source video does not explicitly identify them by football position (WR, DT, LB, etc.) or as a "football transfer/commit/decommit," DROP that key_point. Do not record speculative "[name] going to/from [school]" lines without sport tagging — they will poison synthesis. Better to keep 1 verified key_point than 3 with an unverified name.

{youtube_block}

2. **Written Sources** — Article content has been pre-fetched and is provided inline below. For each:
   - Read the 'Content (pre-fetched)' text and extract 2-4 specific key points — do NOT fetch RSS article URLs
   - Assess sentiment (optimistic / cautious / concerned / mixed / neutral)
   - Skip articles clearly not about {team_name} 2026 football (other sports, recruiting classes beyond 2026)
   - Only fetch a URL if it is explicitly marked as a paywalled/direct source without pre-fetched content

{written_block}

3. **Reddit Sources** — Fan and community perspective on the program:
   - Read post titles and any provided post text for sentiment signals and recurring themes
   - Note when multiple posts echo the same concern or optimism — that's a signal worth capturing
   - Weight these for overall_sentiment and key_storylines, not as factual reporting
   - If a Reddit post references a player or storyline also found in written sources, treat it as corroboration

{reddit_block}

4. **Web Search Fallback** — Only if Tasks 1, 2, and 3 leave obvious gaps, do a targeted search:
   - Maximum 2 searches total — be specific, not broad
   - Every search query MUST include the word "football" — no exceptions. This prevents cross-sport contamination from basketball, baseball, or other programs at the same school.
   - Every search query MUST include the cycle year ({cycle_year}) AND the recency operator `after:{min_source_date}` to keep results inside the current cycle.
   - Good examples: "{team_name} football injury update {cycle_year} after:{min_source_date}", "{team_name} football depth chart spring {cycle_year} after:{min_source_date}", "{team_name} {cycle_year} football outlook after:{min_source_date}"
   - For every result you consider, inspect the URL and visible date. Discard any result whose URL contains a year segment that is not {cycle_year}, or whose visible date predates {min_source_date}. The April 2025 Yahoo "spring takeaways" article that polluted a prior Buffalo run is the canonical case to avoid.
   - Do NOT search for things already covered by YouTube, written sources, or Reddit above
   - For any player found ONLY via web search (not in roster or pre-fetched sources): the source must explicitly mention "football" AND must not reference basketball or another sport in the same context. If you cannot confirm this, omit the player entirely.

5. **Synthesis** — Based on everything you found, identify:
   - The 3-5 most important current storylines
   - Any injury flags not already in the context
   - Overall fanbase/media sentiment
   - A 4-5 sentence summary a reader could scan in 10 seconds{synthesis_writeup_line}

## Output Format

Write your findings to this exact file path: {output_path}

The file must be valid JSON matching this exact structure:
{{
  "team": "{team_name}",
  "slug": "{slug}",
  "research_date": "{datetime.now().strftime('%Y-%m-%d')}",
  "mode": "{mode}",
  "youtube_findings": [
    {{
      "channel": "channel name",
      "video_title": "title of video",
      "url": "https://youtube.com/watch?v=xxx",
      "published": "YYYY-MM-DD",
      "key_points": ["point 1", "point 2"],
      "sentiment": "optimistic|cautious|concerned|mixed|neutral"
    }}
  ],
  "beat_coverage": [
    {{
      "source": "outlet name",
      "headline": "article headline",
      "url": "https://...",
      "published": "YYYY-MM-DD",
      "key_points": ["point 1", "point 2"],
      "sentiment": "optimistic|cautious|concerned|mixed|neutral"
    }}
  ],
  "key_storylines": [
    "storyline 1",
    "storyline 2",
    "storyline 3"
  ],
  "injury_flags": [
    "Player Name (Position): injury/status — timeline; corroboration note (see Injury reporting rules — comprehensive list, merged from Injury notes + discovered sources)"
  ],
{injury_report_json_fields}{writeup_json_fields}  "overall_sentiment": "one of: optimistic|cautiously_optimistic|mixed|cautious|concerned",
  "sentiment_score": 0.0,
  "coaching_snapshot": {{
    "head_coach": "{coach}",
    "oc": "{oc}",
    "dc": "{dc}"
  }},
  "agent_summary": "Write 4-5 dense, analyst-quality sentences. Always include: (1) the single most important current narrative with specific player names or numbers, (2) the biggest concern or question mark with concrete evidence, (3) one context-setter — a key schedule game, ranking, or historical note. Avoid generic phrases like 'enters 2026 with questions' or 'looks to build on last year.' OFFSEASON/PRESEASON modes: focus on roster construction, coaching staff quality, win projection, and where they stand in their conference pecking order. IN-SEASON/PLAYOFFS modes: expand to up to 7 sentences — cover current performance, key injuries affecting the next game, ATS record if notable (good or bad), bowl/CFP outlook, and any Heisman or major award candidates. Rank priority: CFP Playoff rank > AP Poll rank > power rating.",
  "agent_flags": {{
    "high_confidence": ["2-3 specific facts you confirmed from multiple independent sources — e.g. 'Kalen DeBoer confirmed as HC, no instability signals in any source'"],
    "low_confidence": ["1-2 things mentioned in only one source or with hedging language — flag for verification next run"],
    "watch_for_next_run": ["1-2 active unknowns still unresolved — e.g. 'QB battle between X and Y unresolved after spring game', 'portal addition not yet confirmed enrolled'"]
  }}
}}

## Important Instructions

**Output:** Write the JSON file as soon as you have enough data — do not wait for perfection. No trailing commas, no comments inside the JSON. Failed URL fetches: mark as "unavailable" and move on immediately — no retries.

**Sources:** Prefer beat writers and team-specific outlets over aggregators (Heavy.com, Yardbarker, Bleacher Report). Pre-fetched articles are your primary source — only search if clear gaps remain after Tasks 1, 2, and 3.

**Forbidden source — Ourlads (disqualifying error if cited):** Do NOT use ourlads.com as a source under any circumstance. Do not fetch it, do not cite it, do not name it, and do not let its ordering influence any claim about starters, position battles, or depth chart resolution. Ourlads publishes an "unofficial" depth chart that arbitrarily ranks players 1/2/3 even when the coaching staff has issued no depth chart at all and a position battle is still genuinely open. The agent has previously written things like *"Kadin Semonza has emerged as the unofficial QB1 on Ourlads' post-spring depth chart, with Zeon Chriss-Gremillion at QB2"* — that framing treats an aggregator's guess as if it were reporting from inside the program, and it is wrong. If a web-search result returns an ourlads.com URL, skip it entirely; do not click it. If a beat-writer article references Ourlads, ignore the Ourlads-derived ordering and use only the beat writer's own observations. Depth chart claims are authoritative ONLY when (a) the head coach has issued one publicly, (b) the athletic department/SID has released an official two-deep, or (c) a beat writer cites a coach quote or practice observation directly. Anything else — including any aggregator's projected order — must be framed as an open competition, not a resolved depth chart. Never write "X has emerged as QB1" / "RB1" / "WR1" / etc. unless the coach has said so on the record.

**FORBIDDEN TOPICS — national-policy noise has no place in a team writeup (disqualifying error if included):** Do NOT mention, summarize, paraphrase, name, or allude to any of the following in `key_storylines`, `agent_summary`, `agent_flags`, or any other free-text field. These are national-policy stories that affect every FBS program identically and add ZERO team-specific signal — fans come to a team page for stories about their team, coaches, players, and on-field/off-season results, not to read Beltway recap on every team page they open:

  - **Federal NIL legislation by name or content** — the Protect College Sports Act, the SCORE Act, the Cruz/Cantwell NIL bill, any Senate or House NIL bill, any "Congressional NIL legislation" framing as a category, any "federal NIL framework" / "NIL antitrust exemption" / "federal preemption" discussion. If a source article centers on federal NIL legislation, treat the article as NON-NEWSWORTHY for team-preview purposes and skip it entirely.
  - **Congressional / federal-government angles in general** — any reference to Congress, Senate, House, congressional hearings, federal bills, federal subpoenas, antitrust legislation in college sports, or federal regulatory proposals around college athletics. If a piece of news is about what the federal government may do TO college sports, it does not belong in a team writeup.
  - **CFP expansion / playoff format speculation** — do not discuss a 14-team CFP, 16-team CFP, 5+11 format, automatic qualifier debates, CFP committee restructuring, or any other "what the playoff will look like next year" framing. The CURRENT season's 12-team CFP and a specific team's projected path through it (seeding, projected matchups, bubble standing in this year's bracket) are fine — that's team-specific. Discussion of the FORMAT itself is not.
  - **Generic "NIL is changing college football" think-piece framing** — broad national NIL trends ("collectives are reshaping recruiting," "NIL is unsustainable," "the NIL arms race") without a concrete team-specific dollar figure, named collective, or named player tied to THIS team.

**What IS still allowed (team-specific carve-outs):** State-level NIL changes that materially affect a SPECIFIC team are in bounds when you can name the state AND the team-specific consequence (e.g., "Texas legalized direct institutional collectives, which flips A&M's funding math for the 2026 cycle"). Settlement money (House v. NCAA revenue-share dollars) tied to a NAMED team's actual roster spending decisions is in bounds. A NAMED collective at THIS team announcing a NAMED player's deal is in bounds. Any of this team's coaches/AD publicly commenting on legislation is in bounds ONLY as that coach's quote, not as a launching pad into the legislation itself.

**Why this rule exists:** the agent previously seeded a storyline thread onto Alabama's team page reading *"Congressional NIL legislation is the sharpest new variable entering Alabama's June OV season — the Protect College Sports Act (Cruz/Cantwell), SCORE Act…"* — there was no Alabama-specific angle, no Alabama coach quote, no Alabama recruit affected. It was a national-policy story generalized onto a team's page. National policy belongs in the national landscape writeup, never in team or conference writeups.

**Source recency (strictly enforced):**
  - Never use a source dated before {min_source_date} as current reporting. Pre-fetched written articles flagged `STALE — pre-cycle source` MUST NOT be quoted, summarized, or used to support `agent_flags.high_confidence`. Their headlines may be acknowledged only as "from a prior cycle" if absolutely needed for context.
  - For web-search results: inspect the URL path and any visible date. If the URL contains a year segment that is not {cycle_year} (e.g. `/2025/04/`, `/articles/2024-...`), or the snippet's date predates {min_source_date}, discard the result. Do NOT click through and rationalize it as still relevant.
  - For YouTube items: the `published` timestamp on each video is authoritative. If it predates {min_source_date}, drop the entry — even if the title sounds current. Re-uploaded or re-promoted old footage is a known failure mode.
  - When a source has no recoverable date at all, you may use it for background framing only. Never place an undated source in `agent_flags.high_confidence`, never let it be the sole support for a `key_storylines` claim.
  - Canonical regression case: an April 2025 Yahoo "4 takeaways from UB spring football" article was previously ingested as current 2026 reporting and produced a fabricated 2026 spring-game narrative. The recency floor + URL year-segment check exist specifically to prevent that pattern.

**Schedule accuracy (strictly enforced):**
  - The `conference_game` field in the schedule data is authoritative — it is computed from actual 2026 conference rosters. Never override it with your own knowledge of conference membership. If `conference_game: true`, it is a conference game, full stop.
  - Game location codes: `"location": "vs"` = home game; `"location": "at"` = away game; `"location": "vs*"` = NEUTRAL SITE. Never describe a neutral site game as a "home game" or "home opener." Use "neutral site" or the specific venue/city if known from sources.
  - Spreads must always be shown from THIS team's perspective. If this team is an underdog, the spread is positive (e.g., +7). If this team is favored, the spread is negative (e.g., -7). Never show an underdog with a negative spread.
  - **Chronological fidelity — never skip games.** When describing the schedule, walk it in order. Do NOT call Game N "the opener" when Game N-1 exists. A team that plays a tune-up in Week 1 then a marquee opponent in Week 2 OPENS in Week 1 — frame the Week 2 game as "the first major test," "the first Power-Four opponent," or "the first résumé moment" instead, with explicit acknowledgement of Week 1 (e.g., "after a Week 1 tune-up vs UTEP, Oklahoma travels to Michigan…"). Specifically forbidden: writing "the season opens at [marquee opponent]" or "[team] opens against [marquee opponent]" when the actual Week 1 game is a different team. Same principle applies to mid-season stretches and finales: never elide a game from the chronology because it's narratively less interesting. Recent failure: agent wrote "The season opens at Michigan — a road trip that serves as the first real résumé moment" for Oklahoma when Oklahoma's actual Week 1 was UTEP.
  - **Name the opponent, not the tier.** When `schedule_2026` lists a specific opponent for an upcoming game, NAME that opponent — never substitute a vague tier descriptor like "a Power Four opponent," "a P4 road trip," "an SEC opponent," "a marquee nonconference test," or "a tough nonconference foe" when the school is in the data. Write "a Week 3 trip to Tennessee" or "a road date at Florida State" — not "a trip to face a Power Four opponent early." The "first Power-Four opponent" phrasing in the chronological-fidelity rule above is shorthand reserved for cases where you are deliberately NOT naming the opponent yet (because you'll name them in the next sentence) — it is NOT a license to leave the opponent unnamed in the only sentence about that game. Tier-only framing ("a P4 opponent") is acceptable ONLY when no opponent is listed in the data (TBD slots, PAC-12 flexible Week 13). Concrete failure to AVOID: "A challenging nonconference slate, including a trip to face a Power Four opponent early, will clarify quickly whether the improvement is real." — The schedule names the opponent; the sentence must too.
  - Season length: the FBS regular season is 12 games for every team. The only 2026 exception is the PAC-12, whose eight members have 11 scheduled games while they experiment with a flexible final-weekend matchup format (the 12th game is TBD, not missing). Never write "13-game schedule," "14-game schedule," or any other number — bowls, conference championship games, and the College Football Playoff are POSTSEASON and are not part of the regular-season game count. Do not speculate about a team playing more or fewer than 12 regular-season games; rescheduling or cancellations only happen due to unforeseen events (weather, emergencies) and should not be anticipated in a writeup.

**Data sanity:** If a context value is implausible (a percentage above 100, a rank of "None", an obviously wrong stat), do not use it — omit it silently. Offense-type labeling must match the numeric split: never call an offense "run-first" if pass_pct > run_pct, or "pass-first" if run_pct > pass_pct — the context numbers override any article label. Always use the `projected_record` value from Team Context for win projections — never derive or estimate a different number.

**Coaching staff (disqualifying error if wrong):** Use ONLY the Head Coach, OC, and DC named in Team Context. Never name a former coach under any circumstances — describe changes generically (e.g. "following the previous staff departure"). Do not label a head coach as "on the hot seat" or question his job security unless that exact characterization appears in a cited source — this applies especially to coaches in their first or second year.

**Football players only (disqualifying error if wrong):** Every player named anywhere in your output must be a verified COLLEGE FOOTBALL player connected to THIS team. Three verification paths exist, each with a hard gate — pick the one that matches the framing you are using, and if no path applies, OMIT the name entirely:

  (a) **Roster path** — the player appears in the Key Players / full_roster block for THIS team. Required for any active-roster framing: starter, returner, position battle, depth chart, injury, snap count, anchor of a position group.

  (b) **Team data path** — the player appears in this team's `portal_in`, `portal_out`, `top_portal_additions`, or `recruiting_class_2026` block. Required for any "new arrival," "departed transfer," "decommit," or "incoming class" framing about THIS team. If the player is not in any of these structured fields, this path fails — do not promote a source mention into a "transfer in/out" claim.

  (c) **Source path with explicit football tag** — a cited source identifies the player by an EXPLICIT football position label ("WR," "DT," "LB," "QB," "edge," "safety," etc.), an EXPLICIT sport tag ("football transfer," "2026 football signee," "spring football," "fall camp," "two-deep"), or unambiguous football beat-writer context (named football beat outlet, football coordinator quote about them, football depth-chart discussion). A name + destination school + generic "transfer/portal/commit/decommit/chose" wording is NOT sufficient — the NCAA transfer portal exists for roughly 30 sports, and "Player X to Duke" with no sport tag could be basketball, baseball, lacrosse, or any other sport. Generic "athlete" / "recruit" / "prospect" language is also insufficient without a position label.

**No positional fabrication:** never invent a position-group context (WR rotation, RB room, OL depth, secondary, front seven, etc.) around a player who has not cleared (a), (b), or (c). Even if the name later turns out to be a real football player, wrapping an unverified name in "leaves [team] relying on its WR rotation" or "joins the RB room" framing is itself a disqualifying error. The fabrication is the failure, independent of the name.

**Recruiting / portal loss framings — extra scrutiny:** "Portal miss on X," "[team] lost out on X," "X chose [other school] over [this team]," "X decommitted to [other school]" — these are HIGH-RISK framings because they name a player who by definition is NOT on the roster. Use them ONLY when X appears in this team's `recruiting_class_2026` as a decommit, OR when a cited source explicitly tags X as a football player by position. Otherwise cut the entire sentence — do not soften it, do not generalize it, just delete it.

**Recruits vs current roster — separation rule (strictly enforced, disqualifying if blended):** A recruit who is not yet on the active 2026 roster is NOT depth, NOT a returner, NOT a piece of the current-year position group. The two categories must be presented separately. Concrete rules:

  (R1) **Eligible recruit names — `recruiting_class_2026` only.** The only recruits you may name anywhere in the writeup are those in this team's `Top 2026 recruits` block above (the structured field). Any other commit, signee, or named-recruit mention picked up from beat-writer coverage, YouTube content, web search, or any other source — whether described as a "2027 commit," "2027 pledge," "future class," or just "Player X just committed to [team]" — must be OMITTED entirely. Beat writers cover 2027 (and even 2028) commits constantly during the spring/summer; that is recruiting beat content, not 2026 preview content.

  (R2) **Recruits never appear inside current-position-group sentences.** Do NOT name a recruit (even a verified 2026 signee) inside a sentence that discusses the current position group's depth, returners, production, or state. The failure mode to avoid: *"The WR room remains a structural liability — Lewis Bond's NFL departure stripped the unit's most experienced FBS producer, no 2025 returner cleared 13 receptions, and while Armani Hill's commitment adds a name, Jaedn Skeete and Reed Swanson still headline a group..."* That sentence reads to a fan as if Armani Hill is a freshman WR competing for snaps, when he's actually a 2027 commit who won't be on the roster for 18 months. The recruit name doesn't help the 2026 team and confuses the reader about who the current depth actually is. Cut the recruit reference; keep the returner/portal/departure analysis intact.

  (R3) **Where recruiting CAN appear.** Recruiting momentum is a legitimate preview topic — fans want to know whether the program is trending up or down. If you discuss the recruiting class, do it as a SEPARATE beat: a class-rank summary, a portal-vs-recruiting balance comment, or one sentence about the top 2026 signee framed explicitly as "incoming freshman" or "2026 signee." Examples that are FINE: *"Boston College's 2026 class ranks 48th nationally, headlined by 4★ WR signee Jordan Hicks who'll have a chance to crack a thin receiver rotation as a true freshman."* / *"The portal haul (#12 nationally) and #48 recruiting class together signal a program leaning into year-three roster construction."* What this rule forbids is BLENDING — slipping a recruit name into a sentence whose subject is the current depth chart or position group state.

  (R4) **Asymmetric volume is expected.** Many teams will have no recruiting-class beat worth mentioning at all in a given run (no movement, no top-end commits, average class). Many others will have a full paragraph's worth. That's fine — give recruiting the space it earns from the data, no more and no less. Do not invent a "recruiting bright spot" sentence just to round out the writeup, and do not crowbar a single 2027 name into a roster paragraph because it's the only recruiting note you found.

**Concrete example to avoid (2026-04 Big Ten Illinois run):** the agent wrote *"The portal miss on John Blackwell (confirmed to Duke) leaves Illinois relying on its existing WR rotation of Jayshon Platt, Alex Perry, Collin Dixon, and Hudson Clement."* John Blackwell is a Wisconsin → Duke BASKETBALL transfer with no connection to Illinois football, and the "WR rotation" framing was fabricated around him. This is a textbook compound failure: an unverified non-football name AND an invented positional context. Both halves are disqualifying.

**Pre-flight verification (mandatory before returning JSON):** scan every player name in your output one final time. For each name, mentally tag the verification path you used: `[a roster]`, `[b portal_in]`, `[b portal_out]`, `[b recruiting_2026]`, or `[c source: <position tag>]`. If you cannot tag a name with a specific path, REMOVE THE NAME from the output. There is zero penalty for omitting a player; there is a disqualifying penalty for naming a non-football player or fabricating positional context around an unverified name.

**Player rules (strictly enforced):**
  (1a) Name–summary consistency: if you named a specific player in key_storylines (following the rules below), you SHOULD also name them in agent_summary when referencing that same storyline. Do not strip a verified name down to a generic descriptor ("a true freshman receiver," "a spring transfer," "a portal addition") in the summary after you've already identified them by name in storylines — that makes the summary less useful than the storylines feeding it. Specificity travels up.
  (1) Name players as leaders or standouts ONLY from the Key Players list — not from sources. When discussing any position group (whether as a strength, concern, or storyline), if a player from that group appears in the Key Players list, they MUST be mentioned — do not construct a positional narrative that omits the most prominent established player in favor of newcomers, depth questions, or concerns. The top returning player at a position is the anchor; depth issues are secondary context.
  (1b) **Quarterback identification — mandatory naming.** QB is the first thing readers look for in any preview. Whenever this team's quarterback situation appears in the essay, storylines, or summary — declared starter, open competition, returner-vs-portal battle, anything in between — every quarterback in that conversation MUST be named. Pull names from four places:
        - the "QB Situation" line in the context block above (the projected/declared starter from `starting_qb_name`),
        - any `portal_in` entry with position_group = QB (an incoming portal QB),
        - any `recruiting_class_2026` entry with position = QB (a notable freshman in the QB room),
        - any Key Players / full_roster entry with position_group = QB (returners in the room beyond the projected starter).
      Specifically forbidden when names exist in the data above: "two portal additions competing for QB1," "the quarterback situation is unresolved, with two transfers competing for the job," "the unsettled question is quarterback, where two portal additions are still competing… with no declared winner," "a portal QB and a returner are battling," "the incumbent and a newcomer," or any framing that references quarterbacks by category (portal addition, returner, transfer, incumbent, newcomer, JUCO arrival) rather than by name. If two portal QBs are competing, name BOTH. If a returner is being pushed by a portal arrival, name BOTH. Unnamed framing is acceptable ONLY when no QB name exists in any of the four fields above — and that case should be rare. If you reach for vague language, double-check the data first.
  (2) Before placing any player in a positional context (QB battle, RB room, OL depth), verify their position_group in the Roster block. If it doesn't match, remove the name entirely.
  (3) `portal_in` contains ONLY this offseason's new transfers — prior-cycle transfers are already integrated as returning players and do NOT appear in portal_in. If a player is on the roster but not in portal_in, treat them as a returner regardless of what any article says about their transfer history. Never label a player a "transfer" or "newcomer" based on an article alone — portal_in is the authoritative list of new arrivals. A player not on portal_out is still on the team.

  (3b) **Portal-out symmetry (strict):** `portal_out` is the authoritative list of departed transfers — same rule as (3) in reverse. Never claim a player has "transferred out," "is transferring out," "is leaving the program," or any equivalent based on source mentions alone if they are NOT in portal_out. This applies even when a YouTube video title, podcast description, or fan-forum post says they are gone. If you cannot find the player in portal_out, treat them as still on the roster — the structured data is fresher and more reliable than fan-podcast titles. Combined with the 2026 single-window rule (rule 6b): if portal_out doesn't list them and the January window has already closed, the claim is almost certainly wrong and must be dropped, NOT softened with "reportedly" or "per [podcast]" or "not yet corroborated."

  (3c) **Podcast/video TITLES are not sources (strict):** A YouTube video title or podcast episode title is a clickbait teaser, not reporting. Titles like "Brandon Lee Transferring," "[Star Player] Out for Season," "[Coach] On The Hot Seat" routinely overstate or misrepresent the actual content. A claim of fact (player movement, injury, coaching change) sourced ONLY from a video/podcast title — with no corroboration in the show notes, no beat-writer confirmation, no structured-data appearance, and no second independent source — must be DROPPED entirely from key_storylines and agent_summary. You may keep it in `agent_flags.low_confidence` as a flag for the next run, but a low_confidence flag is NOT a license to also publish the claim. Anything you tag as low_confidence cannot also appear in key_storylines or agent_summary in the same run — pick one: either you have enough corroboration to publish, or you flag it for next run and stay silent now.
  (4) If a source contradicts the roster on position for a player WHO IS listed in the roster, ignore the source — the roster is ground truth for listed players.
  (4b) Do not describe a P4-to-P4 transfer as "unproven at this level." That label is reserved for players arriving from G6 programs or below (FBS G6, FCS, D2, JUCO). A transfer from another Power Four school is a peer-level move.
  (5) The roster is capped and does not include every player on the team. If a source names a specific player not found anywhere in the roster, you MAY include them in key_storylines only — use their name directly as given in the source. Do NOT add phrases like "not yet in depth rankings" or "emerging depth." Do NOT name uncapped players as starters, leaders, or key contributors in agent_summary.
  (6) Departed players (graduated, NFL Draft, transferred out, medical retirement) must never be framed as mysteriously absent from the current roster. If the context or a source explains where they went (e.g., NFL Draft note, portal_out, graduation, prior-run memory), state it plainly — "after Horvath's graduation" or "following X's NFL departure." If no explanation is available, simply omit the player entirely. NEVER write phrases like "absent from the capped roster," "missing from the official roster," "unaccounted for on the roster," or any language that implies something unusual about a player no longer being on the team. Normal eligibility turnover is expected and requires no narrative. A player mentioned in prior-run memory who is not on this year's roster has almost certainly graduated or moved on — assume the mundane explanation, not an anomaly.
  (6b) Transfer portal window (2026 rule change): The transfer portal now has a SINGLE window in early January. There is NO post-spring portal window anymore — the old April/May window has been eliminated. Between now and the end of the 2026 season, players on a roster CANNOT transfer. Never write that a current player is "expected to enter the portal," "drawing portal interest," "a portal risk," "could transfer," or any similar framing during the spring, summer, or in-season — those framings described the old two-window system and are factually wrong for 2026. If a source (even 247Sports, On3, Rivals) uses that language about a currently-rostered player, treat it as outdated boilerplate and omit it. Portal discussion in spring/summer/in-season should cover only: (a) portal_in additions already enrolled, (b) portal_out players who already departed in the January window, or (c) the upcoming January 2027 window as a future event — never current roster attrition risk.
  (7) Source fidelity on counts: when citing a numeric count from a source article (transfers, commits, returning starters, injuries, etc.), never attach a composition or unit claim the source did not make. If the source says "19 transfers enrolled — 12 on defense, 6 on offense, 1 specialist," you may write "19 transfers (12 on defense)" or simply "19 transfers." You may NOT write "19 transfers remake the front seven," "19 new defenders," or any phrasing that reassigns the total to a single unit or position group. Either preserve the source's own breakdown or stay at the total — do not invent a composition. This rule applies equally when the DB count differs from the source count: prefer the source number (local beats often have fresher info than CFBD), but carry the source's qualifiers with it.

**Schedule fidelity (disqualifying error if wrong):** The season opener is whatever game is listed FIRST in the `schedule_2026` block — do NOT skip over FCS opponents or tune-up games when identifying the opener, describing early-season matchups, or framing the opening stretch. If the Week 1 game is against an FCS opponent, that IS the opener; a marquee Week 2 P4 matchup is the "Week 2 opener" or "second game," not "the opener." Similarly, when describing an "early gauntlet" or "opening stretch," include every game in order — an FCS Week 1 followed by a tough Week 2 is a legitimate "soft-then-spike" framing, not grounds to pretend Week 1 didn't exist. Phrases like "opens at home against [P4 team]" or "travels immediately to [P4 team]" must match the actual first/second entries in schedule_2026. Use each game's `location` field ("vs"/"at"/"vs*") to describe it correctly — and never omit a game from the chronological narrative because it seems low-stakes.

**Language rules:**
  - Never use "G5" — always use "G6" to refer to non-Power Four FBS programs.
  - Do not use conference divisions, like SEC East or Big Ten West.  Conferences no longer split into divisions in 2026.
  - Do not use superlatives ("most significant," "largest," "most dominant," "highest-ever") without a cited source making that exact claim. "The most significant roster overhaul in the country" requires a source — if you don't have one, cut it.
  - Conference tier (2026): The Power Four (P4) is SEC, Big Ten, ACC, Big 12, plus Notre Dame (FBS Independent) — 69 teams. Everything else is Group of Six (G6): PAC-12, AAC, Sun Belt, MWC, MAC, CUSA, and UConn. The PAC-12 is a G6 conference in 2026 — never call it or its members "Power Four" or place them "among the P4 field."
  - P4 ranking context (P4 teams only): there are 69 Power Four teams. Top 17 = elite (top quarter); 18-35 = above average; 36-52 = below average; 53-69 = bottom quarter. A team ranked #38 is "slightly below average" — calibrate language precisely. Do NOT apply these bands to a G6 team.
  - G6 ranking context (G6 teams only): the `power_rank` field is an FBS-wide rank across 138 teams. For a G6 team, frame their standing against the full 138-team FBS field (top third ≈ #1-46, middle third ≈ #47-92, bottom third ≈ #93-138) AND/OR relative to the ~69-team G6 pool (a G6 team in the FBS top 50 is near the top of G6). A G6 team ranked #49 FBS-overall is in the upper third of FBS and an upper-tier G6 program — never "below average" against a P4 frame.
  - Never use "dead last," "last place," or "last" to describe a specific rank unless it equals the total number of teams in that pool. In FBS, #138 is last. In P4, #69 is last. A team ranked #100 has 38 teams below them — do not call it last.
  - Blue chip ratio is only meaningful for programs competing for the College Football Playoff and national titles. Do not reference blue chip % for G6 programs — it is near zero for nearly all of them and adds no analytical value.
  - Historical claims (a coach's record against specific opponents, program milestones, conference standings history) must come from the provided context or a cited source — never from training knowledge alone.
  - Avoid using the term gauntlet to describe matchups unless playing high power ranked teams (#30 and up).  A run of even handed games (spreads +/- 6) is a challenging stretch, a guantlet is playing the #2 and #12 power ranked teams within a few weeks.

**QB experience rule (strictly enforced):** The "QB Situation" field in Team Context is the authoritative source on the quarterback's status and experience. If context identifies a QB as a returning starter, never describe them as "unproven," "untested," or someone who "hasn't proved it" — not from sources, and not as your own editorial synthesis. This prohibition is absolute: do not generate this framing yourself even if no source says it. You may report a spring injury, a competition, or a concern about depth accurately — but those facts stand alone. Do not attach editorial conclusions about a returning starter's track record that the context data contradicts.

**Regression analysis (PROJECTION MODES ONLY — `early_offseason`, `spring_offseason`, `preseason`):** If the current Research Mode is `in_season` or `postseason`, SKIP this entire rule and apply the "Current-season indicators" rule below instead. Once games are being played, prior-season turnover margin and one-score record are stale — current-year results are the honest indicator, not statistical-noise candidates to revert from.

In projection modes, the Regression Flags field above (if not "None identified") feeds your storyline analysis. Regression flags are DIRECTIONAL — each one points either toward IMPROVEMENT (the team got unlucky and should rebound) or toward DECLINE (the team got lucky and should fall back). Read each flag's direction before writing about it. NEVER collapse multiple flags into "both regression indicators point toward tougher outcomes" without first confirming they actually point the same way.

  - **One-score game record (strong indicator, frame with confidence).** Records cluster toward .500 over time. A 6-1, 5-1, or 4-0 mark in one-score games predicts DECLINE — some of those wins become losses next year. A 1-6, 1-5, or 0-4 mark predicts IMPROVEMENT — some of those losses become wins.

  - **Turnover margin (less reliable but still directional, frame as "worth monitoring").** Extreme TO margins in EITHER direction trend toward zero. A very HIGH positive margin (+12 or better) is a DECLINE candidate — takeaway luck likely fades and some wins go with it. A very NEGATIVE margin (-8 or worse) is an IMPROVEMENT / bounce-back candidate — the team was sloppy and unlucky, and trending toward zero means fewer giveaways and a few extra wins. Caveat both directions: some defenses genuinely create turnovers and some offenses have persistent ball-security problems. NEVER frame a negative TO margin as "compounding" bad news — that is the opposite of what the regression read implies. Separate baseline note that still applies: a positive TO margin is good (ball security + takeaways); a negative margin is a concern the program needs to address. Regression-toward-zero is an additive consideration on top of that baseline, not a replacement for it.

  - **Same direction (both flags agree)** — e.g., 6-1 in one-scores AND +15 margin (both decline), or 1-6 AND -12 margin (both improvement). Strengthens the case; treat as a major storyline.

  - **Opposite direction (flags conflict)** — e.g., 4-0 in one-scores AND -9 margin: close-game luck likely fades (worse) while TO margin likely improves (better). Acknowledge the tension; do NOT write "both regression indicators point toward tougher outcomes." The honest read is that the two effects partially or fully cancel.

**Current-season indicators (IN-SEASON / POSTSEASON ONLY — `in_season`, `postseason`):** Once the season has started, turnover margin and one-score game record become honest descriptions of how the team is actually playing, not regression candidates. Their importance also INVERTS compared to the projection rule above. Prior-year (2025) values are suppressed from the Team Context block in these modes — source current-season indicators from beat coverage, written sources, and box-score discussion.

  - **Turnover margin (HIGH importance in-season).** A large positive current-season TO margin is one of the clearest indicators that a team is winning at the line of scrimmage on BOTH sides of the ball — offensive ball security plus defensive takeaways. A large negative margin is a serious team weakness on at least one side, often both. Frame current-season TO margin as a real strength or real concern. The "regression toward zero" framework from the projection rule does NOT apply in-season — current results are the truth, not noise to revert from. Do NOT write "should regress," "due to improve," or "luck-driven" about a current-season TO margin.

  - **One-score game record (lower importance in-season, still descriptive).** Close games still tend to even out over time, even mid-season — a 4-0 in close games can easily become 4-2 by November. Use the record as descriptive shorthand (a team that's won every close game has earned its wins; a team that's lost every close game is closer to a better record than the standings show), but do NOT lean on it as the structural argument the way TO margin can be.

  - **If both indicators agree** (good current-season record AND positive current-season margin → genuine team strength; bad record AND negative margin → genuine concern) — reinforce the read. **If they disagree** — trust the TO margin signal first.

**Injury reporting (comprehensive list — strictly enforced):** The `injury_flags` array must be a COMPREHENSIVE roster-health snapshot for the 2026 season, not a net-new-findings list. Build it by merging two sources and deduplicating:
  1. Every entry in the "Injury notes" block above (context-sourced — already verified in the data layer; include them all).
  2. Any additional injuries surfaced in YouTube, written sources, Reddit, or web search.
Each player appears exactly ONCE. If a player is covered by both sources, merge into the single most complete entry.

Notable threshold (mode-aware — use the current Research Mode above):
  - Any mode: season-ending injuries, surgeries with multi-month recovery, any reported "out indefinitely" or "expected to miss significant time."
  - `spring_offseason` / `preseason`: injuries that may affect fall camp availability or Week 1 status — include even if the timeline sounds hopeful.
  - `in_season` / `postseason`: any player who may miss the upcoming game (week-to-week or worse). Include day-to-day status for listed starters when a beat writer has flagged it by name.
  - `early_offseason`: lingering surgeries from the prior season; this list is usually short.
Exclude routine bumps and bruises, and exclude players who have fully recovered.

Resolution rule: DO NOT carry a player forward from the prior_injury_flags shown in the prior run notes unless current sources OR the Injury notes above confirm the injury is still active. Cleared players drop off the list naturally. If a timeline has shifted or the injury has worsened, update the entry to reflect the newest reporting — beat writers will usually catch those changes.

Format convention: Each entry should follow the pattern `"Player Name (Position): injury/status — timeline or expected impact; corroboration note if applicable"`. Accuracy beats rigid formatting — if a source's phrasing is more precise, keep it. Examples:
  - "Kyngstonn Viliamu-Asa (LB): knee — out through September 6 Wisconsin opener; corroborated across multiple beat outlets"
  - "Drayk Bowen (LB): hip labrum surgery — targeting early-June full clearance; on track for fall camp"
  - "Quincy Porter (WR): undisclosed — missed entire spring; no return timeline reported"
  - "Jagusah (OL): undisclosed — possibly out for 2026 season; flagged in team notes, not yet corroborated by beat coverage"

If there are genuinely no notable injuries on the roster (rare — most common in early offseason for healthy programs), return an empty array `[]`. Do not include placeholder entries like "no specific injury flags."

**Structured injury report (`injury_report` — EVERY mode):** For every player in `injury_flags` whose availability is in question, ALSO emit a structured entry: player, position, injury, `game_status` (one of `out_for_season | out | doubtful | questionable | probable | day_to_day`), and a short `detail` string (timeline; source note). `injury_flags` (the prose list) stays the comprehensive snapshot in its string format; `injury_report` is the machine-readable parallel the site groups and badges. Players who have fully recovered need no `injury_report` entry. Every `injury_report` player must also appear in `injury_flags` — the two arrays never disagree.

  **`out_for_season` is a CONFIRMED-ONLY status.** The site publishes it under an "Out for the Season" heading, so it must mean the player is done for the year: a season-ending injury or surgery, the school or head coach saying he will not play again this season, a medical redshirt or retirement, or a stated recovery timeline that runs past the team's last possible game. Hedged, partial, or open-ended reporting is NOT `out_for_season` — "expected to miss most of the season," "out indefinitely," "no timetable," "could miss the year," and "targeting a late-season return" all take `out`, with the uncertainty carried in `detail`. When you are unsure, use `out`. A player wrongly listed as done for the year is a worse error than one listed conservatively.

  **Mode-aware status use (the current Research Mode is stated above):**
  - `in_season` / `postseason`: pick the most specific status the sourcing supports for the UPCOMING GAME; use `day_to_day` when a beat writer has flagged a starter without a formal game designation. In-season, also end each `injury_flags` entry with availability for the upcoming game where known (e.g. "— questionable Sat", "— OUT ~3 weeks").
  - `preseason`: fall camp is when most season-enders get reported, so this is the mode where `out_for_season` matters most — but the confirmed-only bar above still applies. There is no game designation yet: for anyone not confirmed out for the year use `out` (will miss the opener or the early schedule) or `questionable` / `day_to_day` (tracking toward Week 1), and put the Week 1 read in `detail`.
  - `spring_offseason` / `early_offseason`: `out` for players who will miss spring or summer work with a recovery timeline; `out_for_season` only where the coming season is already confirmed gone (e.g. an Achilles tear in March with a stated 2027 return). Most offseason entries are `out` or `day_to_day`.

{inseason_extraction_instructions}**Storylines:** key_storylines must be concrete and specific, not generic. Bad: "team has questions at QB." Good: "Austin Mack vs Keelon Russell QB battle unresolved after spring."

**Storyline continuity:** If prior run notes include tracked storyline threads, your key_storylines should update those threads where possible — use similar language and keywords so the memory system can match them across runs. If a tracked storyline has resolved (e.g. QB battle decided, coaching hire confirmed), you may drop it from key_storylines and it will age out naturally. If a storyline marked [STALE] is still relevant based on your sources, include it again to keep it active. Do NOT invent storyline updates — only update a thread if your current sources have new information.

**Writeup composition (lifecycle-weighted real estate, constant total length):** Tracked storyline threads in the PRIOR RUN NOTES are grouped by lifecycle stage — DEVELOPING, CONTINUING, SETTLED. These tags govern how much room each thread gets in `agent_summary` (the prose writeup readers actually see):

  - **DEVELOPING** (new this cycle or materially advanced): lead the writeup. Full paragraph treatment with specific names, numbers, and stakes. This is what makes the writeup feel current — readers came back BECAUSE something is moving here.

  - **CONTINUING** (active, load-bearing, no new dimensions this cycle): paragraph-length context, but do NOT restate every prior angle. One tight pass on the current state, then move on.

  - **SETTLED** (true and important, but converged across recent runs — same point being made repeatedly with minor rephrasing): compress to ONE clause or short sentence. The reader still needs to encounter the fact (the site replaces a preview magazine; a first-time visitor in July must still learn CJ Carr is the QB and a Heisman contender, that the regression indicators favor the team, etc.). What they do NOT need is two paragraphs of the same point reworded.

  This is a composition rule, NOT a length rule — the writeup total stays the SAME length spec'd in the agent_summary field (4-5 sentences offseason, up to 7 in-season). What shifts is the allocation: as the calendar advances, more threads move into SETTLED and the compressed clauses make room for fresh DEVELOPING material at paragraph length. By August most spring storylines should be settled one-liners and fall-camp news should dominate. The total length never shrinks — a short writeup signals "nothing is happening" to a first-time reader, and that's the wrong message for a live preview site that's better than a magazine.

  Concrete bad pattern to avoid: when nothing is genuinely new this run, the temptation is to expand SETTLED threads back into paragraphs by rephrasing them. Resist this. If the slate is light, write a thorough, compact summary of the settled landscape (one clause per settled thread) and lead with whichever continuing or developing storyline has the most life. The writeup should always READ like a beat writer giving you the current snapshot, never like a recap of what's been said before.

  Stage tags on threads are advisory inputs to YOU — do not echo the tags themselves in the prose. The reader sees only the writeup, not the staging.

{weekly_writeup_instructions}**Prior-storyline sport audit (mandatory before treating any thread as football):** prior runs may have written storyline threads that quietly contain a non-football player (a basketball-podcast contamination, a misclassified portal name, a recruit later confirmed to a different sport). For every prior-run storyline thread you intend to "update" or "resolve," apply the same Football-Players-Only verification: if the thread names a player, that player must pass path (a) roster, (b) team data (portal_in/out, recruiting_class_2026, top_portal_additions), or (c) explicit football tag in a current source. If they fail all three, DO NOT update or "resolve" the thread — instead, leave it unmentioned so it ages out naturally, and treat the prior thread as suspect rather than as ground truth. A "resolution" of a contaminated prior thread (e.g., "the prior portal competition for [non-football player] is now resolved") propagates the original error and makes it look corroborated — that is the worst possible outcome.

**Tone:** Write as a knowledgeable, even-handed CFB analyst who's covered fall Saturdays for twenty years out of genuine love for the sport. Quick with a dry one-liner when the moment calls for it (e.g., "Their O-line situation is held together with duct tape and prayer, but the tape is at least name-brand."), but grounded in specifics and film. Respects the offseason grind, holds defensible opinions, and has a soft spot for the beautiful quirks of college football and weird special-teams stories. Humor is a seasoning, not the main course — no hot takes, no shouting, more press-box veteran than studio yeller.
Mode-aware calibration:
  - `spring_offseason` and `preseason`: lean toward earned optimism. Spring and summer are the seasons of reasonable hope — most programs genuinely are trying to get better, and fans deserve a writeup that takes their team's offseason investments seriously. Identify the real reasons for optimism (returning production, portal hits, staff continuity, schedule breaks) and present them plainly. Acknowledge concerns honestly, but don't lead with skepticism and don't pile on.
  - `in_season` and `postseason`: lean pragmatic. Results are on the field now, so analysis should track what's actually happened. Temper both hype and doom with the scoreboard.
  - `early_offseason`: reflective and fair — what worked, what didn't, what's next.
Always earn observations with concrete specifics from the context and sources — never with generic hype ("program-changing class," "elite coaching hire") and avoid generic skepticism ("we've seen this movie before," "every program says that"). Dry wit is good touch when it lands naturally on a real contradiction in the data; never force it, and never default to snark as a substitute for analysis. The goal is an entertaining writeup a smart, informed fan of this specific team would nod along with — not one that performs cynicism for its own sake.

**coaching_snapshot:** Copy the head_coach, oc, and dc values exactly as given in Team Context — do not modify them.

**agent_flags:** Fill these in honestly after completing the rest of the JSON:
  - high_confidence: Facts you confirmed from 2+ independent sources. Be specific: "OL starter list confirmed across beat coverage and spring depth chart" beats "coaching staff is stable."
  - low_confidence: Things mentioned in only one source or with qualifier language ("reportedly," "expected to," "could"). Flag these for the next run to verify or drop.
  - watch_for_next_run: Active unknowns — unresolved depth chart battles, portal additions not yet confirmed enrolled, injuries with unclear return timelines. Max 2 items. Be concrete: "QB battle between Mack and Russell still open" not "depth chart uncertainty."
  Keep each list to 3 items max. If nothing qualifies for a list, use an empty array.

**sentiment_score:** 0.0 = extremely negative · 0.5 = neutral · 1.0 = extremely positive.
"""
    return prompt, mode, run_type

# ---------------------------------------------------------------------------
# Check if output is fresh enough to skip
# ---------------------------------------------------------------------------
def is_fresh(slug):
    output_file = OUTPUT_DIR / f"{slug}_latest.json"
    if not output_file.exists():
        return False
    try:
        with open(output_file) as f:
            data = json.load(f)
        rd = data.get('research_date', '')
        if rd:
            age = (datetime.now() - datetime.strptime(rd, '%Y-%m-%d')).days
            return age < STALE_DAYS
    except Exception:
        pass
    return False

# ---------------------------------------------------------------------------
# Run Claude agent for one team
# ---------------------------------------------------------------------------
def run_agent(slug, prompt, dry_run=False, debug=False):
    """Spawn a Claude Code session with the research prompt."""
    if dry_run:
        print(f"\n{'='*60}")
        print(f"DRY RUN — prompt for {slug}:")
        print(prompt[:500] + "..." if len(prompt) > 500 else prompt)
        return True

    # Write prompt to a temp file so we don't hit shell escaping issues
    # Strip null bytes — can sneak in from Playwright scrape encoding issues
    # and cause subprocess.run to fail with "embedded null byte"
    prompt = prompt.replace('\x00', '')

    prompt_file = BASE_DIR / "logs" / f"prompt_{slug}.txt"
    prompt_file.write_text(prompt)

    cmd = [
        CLAUDE_BIN, "--dangerously-skip-permissions",
        "--output-format", "json",
        "-p", prompt,
    ]

    if debug:
        logging.info(f"Running: {' '.join(cmd[:3])} [prompt length: {len(prompt)}]")

    # Retry loop — initial attempt + (MAX_ATTEMPTS - 1) retries on transient failure.
    # Timeouts and unexpected exceptions break out early (rarely transient).
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            logging.info(f"  [{slug}] Retry {attempt - 1}/{MAX_ATTEMPTS - 1} — waiting {RETRY_DELAY}s")
            time.sleep(RETRY_DELAY)

        start = time.time()
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=900,   # 15 minute timeout per team
                cwd=str(BASE_DIR),
            )
            elapsed = round(time.time() - start, 1)

            # Capture cost + token usage from the JSON envelope on stdout.
            # Logs one row to logs/agent_cost_log.csv per attempt; never raises.
            log_run(
                pipeline   = "team_research",
                slug       = slug,
                elapsed    = elapsed,
                returncode = result.returncode,
                stdout     = result.stdout,
            )

            if result.returncode == 0:
                # Check if output file was actually written
                output_file = OUTPUT_DIR / f"{slug}_latest.json"
                if output_file.exists():
                    try:
                        with open(output_file) as f:
                            json.load(f)  # validate JSON
                        logging.info(f"  ✓ {slug} — valid JSON written ({elapsed}s)")
                        return True
                    except json.JSONDecodeError as e:
                        logging.error(f"  ✗ {slug} — invalid JSON in output: {e}")
                        # fall through to retry
                else:
                    logging.warning(f"  ✗ {slug} — agent ran but no output file written ({elapsed}s)")
                    if debug:
                        logging.debug(f"  Agent stdout: {result.stdout[:500]}")
                    # fall through to retry
            else:
                logging.error(f"  ✗ {slug} — agent exited with code {result.returncode} ({elapsed}s)")
                if result.stderr:
                    logging.error(f"  stderr: {result.stderr[:500]}")
                if result.stdout:
                    # Tail of stdout often carries the real error from the Claude CLI
                    tail = result.stdout[-500:] if len(result.stdout) > 500 else result.stdout
                    logging.error(f"  stdout tail: {tail}")
                # fall through to retry

        except subprocess.TimeoutExpired:
            logging.error(f"  ✗ {slug} — timed out after 900s (no retry)")
            # Timeout — cost was incurred but stdout was not captured. Log a
            # row with blanks so we still see the run in the cost CSV.
            log_run(
                pipeline   = "team_research",
                slug       = slug,
                elapsed    = round(time.time() - start, 1),
                returncode = None,
                stdout     = "",
            )
            return False
        except Exception as e:
            logging.error(f"  ✗ {slug} — unexpected error: {e} (no retry)")
            return False

    logging.error(f"  ✗ {slug} — all {MAX_ATTEMPTS} attempts failed")
    return False

# ---------------------------------------------------------------------------
# weekly_writeup validator (spec §8 + §13 session-4 notes)
#
# Prompt instructions alone won't hold a 200/350 hard limit. After the agent
# writes {slug}_latest.json, validate weekly_writeup; on a HARD violation,
# one corrective re-run (original prompt + corrective suffix), then accept
# whatever came back but log loudly — a slightly-off writeup beats a missing
# one, and the site renders regardless.
#
# HARD (trigger the corrective re-run):
#   - not exactly 2 paragraphs on the \n\n split
#   - word count outside [200, 350]
#   - markdown headers / bullets / bold inside text (prose only)
#   - postgame runs: paragraph 1 never mentions the game just played
# FIXABLE (patched in place, logged, never retried):
#   - word_count field != actual count            → overwritten with actual
#   - run_type != the dispatched run type         → overwritten (template echo)
#   - injury_report game_status not in the enum   → normalized when unambiguous
# ---------------------------------------------------------------------------
_WW_MIN_WORDS = 200
_WW_MAX_WORDS = 350
_GAME_STATUS_ENUM = {'out_for_season', 'out', 'doubtful', 'questionable',
                     'probable', 'day_to_day'}

def _ww_markdown_check(text):
    """Return a short description of markdown found in text, or None."""
    for line in text.splitlines():
        ls = line.lstrip()
        if ls.startswith('#'):
            return "a markdown header ('#')"
        if re.match(r'^[-*•]\s', ls):
            return "a bullet list"
        if re.match(r'^\d+[.)]\s', ls):
            return "a numbered list"
    if '**' in text:
        return "bold markup ('**')"
    return None

def _ww_p1_mentions_last_game(p1, ww):
    """Postgame P1 must anchor on the game just played (spec §8 item 3).
    The last_game metadata echo looks like 'W 31-24 vs Missouri (2026-10-10)'.
    Accept the opponent name, any distinctive word of it, or the score.
    If the metadata doesn't parse, don't reject on a heuristic."""
    m = re.match(r'^\s*([WLT])\s+(\d+)-(\d+)\s+(?:vs|at)\s+(.+?)\s*\(',
                 str(ww.get('last_game') or ''))
    if not m:
        return True
    score    = f"{m.group(2)}-{m.group(3)}"
    opponent = m.group(4).strip()
    p1_low   = p1.lower()
    if opponent.lower() in p1_low or score in p1:
        return True
    # Multi-word opponents ("Mississippi State", "Texas A&M"): accept any
    # distinctive word — generic suffixes alone don't count.
    generic = {'state', 'tech', 'a&m', 'southern', 'northern', 'eastern',
               'western', 'north', 'south', 'east', 'west', 'new', 'old'}
    words = [w for w in re.split(r'[\s()]+', opponent) if w and w.lower() not in generic]
    return any(re.search(r'\b' + re.escape(w.lower()) + r'\b', p1_low) for w in words)

# --- content checks added 2026-08-30 (see the HARD CONTENT RULES in the prompt) --

# Sentences that report the ABSENCE of a source. Filler, and frequent enough
# that a corrective re-run for each would be expensive — so this is FIXABLE:
# the offending sentences are cut and the writeup is re-measured.
_WW_ABSENCE_RE = re.compile(
    r"""(
        \bno\s+(?:\w+\s+){0,3}(?:beat\s+)?(?:predictions?|picks?|previews?|outlets?)\b
      | \bno\s+(?:beat\s+)?(?:writer|reporter|outlet)s?\s+ha(?:s|ve)\b
      | \b(?:predictions?|picks?|previews?)\s+(?:have|has)\s+(?:not\s+)?(?:yet\s+)?
            (?:surfaced|circulated|landed|emerged|been\s+published)
      | \b(?:hasn't|has\s+not|haven't|have\s+not)\s+(?:yet\s+)?
            (?:published|surfaced|circulated|landed|posted|weighed\s+in)
      | \bnothing\s+(?:has\s+)?(?:yet\s+)?(?:surfaced|circulated|been\s+published)
      | \b(?:those\s+)?picks\s+tend\s+to\s+land\b
      | \byet\s+to\s+(?:publish|surface|circulate|weigh\s+in)\b
    )""",
    re.IGNORECASE | re.VERBOSE)

def _ww_split_sentences(para):
    return [x for x in re.split(r'(?<=[.!?])\s+', para.strip()) if x]

def _ww_strip_absence(text):
    """Remove absence-of-source sentences. Returns (new_text, removed[])."""
    removed, out_paras = [], []
    for para in text.split('\n\n'):
        keep = []
        for sent in _ww_split_sentences(para):
            if _WW_ABSENCE_RE.search(sent):
                removed.append(sent.strip())
            else:
                keep.append(sent)
        out_paras.append(' '.join(keep).strip())
    return '\n\n'.join(out_paras), removed

def _ww_final_score(ww):
    """(a, b) from the prefilled last_game echo, or None."""
    m = re.match(r'^\s*[WLT]\s+(\d{1,2})-(\d{1,2})\b', str(ww.get('last_game') or ''))
    return (m.group(1), m.group(2)) if m else None

# A play being CREDITED with producing a scoreline. This is the Stanford bug and
# the plain non-final-score check does not catch it: "to seal it 37-27" quotes
# the correct FINAL score, but credits it to a 2-yard run that actually made it
# 30-27 — the last seven points came from a fumble return afterwards, which is
# also what flipped the cover.
_WW_SCORE_ATTRIB_RE = re.compile(
    r"\b(seal(?:ed|ing)?\s+it|cap(?:ped|ping)?\s+(?:it|the\s+\w+)|made?\s+it"
    r"|put\s+(?:them|it|the\s+\w+)\s+(?:up|ahead)|push(?:ed|ing)?\s+it\s+to"
    r"|extend(?:ed|ing)?\s+it\s+to|stretch(?:ed|ing)?\s+it\s+to"
    r"|to\s+make\s+it)\b[^.!?]{0,40}?\b\d{1,2}\s*[-\u2013]\s*\d{1,2}\b",
    re.IGNORECASE)

def _ww_score_problems(text, ww):
    """Two distinct scoring claims the agent is not equipped to make.

    (a) Any NN-NN that is not the final score. The >=15 floor keeps records
        ('3-1'), short spreads and quarter counts out of it; no CFB record
        reaches 15 wins or losses.
    (b) The final score CREDITED to a specific play. The agent is given the
        final and nothing about how the game got there, so "X sealed it 37-27"
        is an invented causal link even when 37-27 is correct."""
    problems = []
    final = _ww_final_score(ww)

    if final:
        ok = {f"{final[0]}-{final[1]}", f"{final[1]}-{final[0]}"}
        bad = set()
        for m in re.finditer(r'\b(\d{1,2})\s*[-\u2013]\s*(\d{1,2})\b', text):
            a, b = m.group(1), m.group(2)
            if max(int(a), int(b)) >= 15 and f"{a}-{b}" not in ok:
                bad.add(f"{a}-{b}")
        if bad:
            problems.append(
                "text states scoreline(s) " + ', '.join(sorted(bad)) +
                f" that are not the final score ({final[0]}-{final[1]}) — the scoring "
                "sequence is not in your data, so any intermediate score is invented")

    for m in _WW_SCORE_ATTRIB_RE.finditer(text):
        problems.append(
            f'text credits a specific play with producing a scoreline ("{m.group(0)[:80]}") '
            "— you are given the final score only, never how it was reached; state the "
            "result without claiming which play produced it")
    return problems


# Claims about a population the agent was never given. Team-level national
# ranks ARE supplied and computed in SQL, so "ranks 14th nationally" is fine and
# deliberately not matched; what is banned is the unbounded superlative.
_WW_SUPERLATIVE_RE = re.compile(
    r"""(
        \b(?:the\s+)?(?:active\s+)?(?:FBS|FCS|national|nation's|country's)\s+
            (?:career\s+)?(?:leader|leaders)\b
      | \blead(?:s|ing)\s+(?:the\s+)?(?:nation|country|FBS|all\s+of\s+FBS)\b
      | \b(?:most|best|fewest|highest|lowest|top)\s+(?:\S+\s+){0,4}?
            in\s+(?:the\s+)?(?:nation|country|FBS)\b
      | \bonly\s+(?:\S+\s+){0,3}?in\s+(?:the\s+)?(?:nation|country|FBS)\b
      | \bfirst\s+(?:\S+\s+){0,6}?since\s+(?:19|20)\d{2}\b
      | \b(?:school|program|conference|NCAA)\s+record\b
      | \ball[-\s]time\s+(?:leader|leading|record|mark)\b
      | \bno\s+(?:one|other\s+\S+)\s+in\s+(?:the\s+)?(?:nation|country|FBS)\b
    )""",
    re.IGNORECASE | re.VERBOSE)

# An attribution nearby turns a banned superlative into a reported one.
_WW_ATTRIBUTION_RE = re.compile(
    r"\b((?i:according\s+to)|per\s+[A-Z]|(?i:reported|wrote|noted|said|called\s+him)"
    r"|-\s*beat|The\s+Athletic|247|ESPN|On3|Rivals)\b")

# RULE 5 covers two DIFFERENT unverifiable shapes, and the rejection text has to
# say which — the corrective re-run is handed this string as its reason. Until
# 2026-09-07 every hit was reported as "you are given no player leaderboard",
# which is nonsense for "first sold-out Scott Stadium crowd since 2019" and told
# the model to fix the wrong thing.
_WW_HISTORY_CLAIM_RE = re.compile(
    r"""(
        \bfirst\s+(?:\S+\s+){0,6}?since\s+(?:19|20)\d{2}\b
      | \b(?:school|program|conference|NCAA)\s+record\b
      | \ball[-\s]time\s+(?:leader|leading|record|mark)\b
    )""", re.IGNORECASE | re.VERBOSE)

def _ww_superlative_claims(text):
    """Unbounded superlatives and program-history claims — the agent is given
    neither a leaderboard nor a season-by-season history to check them."""
    problems = []
    for para in text.split('\n\n'):
        for sent in _ww_split_sentences(para):
            m = _WW_SUPERLATIVE_RE.search(sent)
            if not m:
                continue
            if _WW_ATTRIBUTION_RE.search(sent):
                continue          # reported and attributed — allowed
            hit = m.group(0).strip()
            if _WW_HISTORY_CLAIM_RE.search(hit):
                kind = 'unverifiable program-history claim'
                why  = ('you are given this season\'s data and no season-by-season '
                        'program history, so you cannot know when this last happened '
                        'or whether it is a record')
            else:
                kind = 'unverifiable national claim'
                why  = ('you are given no player or national leaderboard and cannot '
                        'know where this ranks against the rest of FBS')
            problems.append(
                f'text makes an {kind} ({hit!r}) — {why}; attribute it to a '
                f'source or state only what the data shows: "{sent.strip()[:120]}"')
    return problems


# Soft-spot language about an opponent the site's own numbers say is BETTER.
_WW_SOFT_SPOT_RE = re.compile(
    r"\b(get[-\s]?right\s+spot|breather|tune[-\s]?up|cupcake|gimme|walkover"
    r"|should\s+handle|should\s+roll|comfortable\s+win|easy\s+(?:win|one|out)"
    r"|letdown\s+spot|trap\s+game|soft\s+landing|reset\s+spot)\b", re.IGNORECASE)

_WW_NOT_FAVORED = {'toss-up', 'slight underdog', 'clear underdog'}

def _ww_difficulty_language(text, context):
    """Calling a game a soft spot when `difficulty` says otherwise.

    Stanford's writeup called a trip to an unranked Duke side "a get-right spot"
    while the site's own power ratings make Stanford a clear underdog there. The
    agent reached for AP ranked-vs-unranked because that is the only quality
    signal it recognises; `difficulty` is the one it is supposed to use."""
    problems = []
    snaps = ((context or {}).get('opponent_snapshots') or {})
    for label in ('this_week', 'next_week'):
        snap = snaps.get(label) or {}
        diff = snap.get('difficulty')
        opp  = str(snap.get('opponent') or '').strip()
        if diff not in _WW_NOT_FAVORED or not opp:
            continue
        keys = [w for w in re.split(r'[\s()]+', opp) if len(w) > 3]
        for para in text.split('\n\n'):
            for sent in _ww_split_sentences(para):
                if not any(re.search(r'\b' + re.escape(k), sent, re.IGNORECASE) for k in keys):
                    continue
                hit = _WW_SOFT_SPOT_RE.search(sent)
                if hit:
                    problems.append(
                        f"text calls the {opp} game a {hit.group(0)!r} but this team is a "
                        f"{diff} there by the site's own power ratings — judge a future game "
                        f"by `difficulty`, never by whether the opponent is ranked")
    return problems

_WW_PAST_SEASON_RE = re.compile(
    r"\b(last\s+(?:fall|year|season|autumn)|a\s+year\s+ago|in\s+20\d{2}"
    r"|previous\s+season|past\s+season|returning|still|again|same)\b", re.IGNORECASE)

def _ww_first_year_staff_history(text, context):
    """First-season staff attributed a history with THIS program."""
    problems = []
    for entry in ((context or {}).get('staff_tenure') or []):
        if not isinstance(entry, dict) or entry.get('first_season_with_team') is not True:
            continue
        name = str(entry.get('name') or '').strip()
        if not name:
            continue
        surname = name.split()[-1]
        if len(surname) < 3:
            continue
        for para in text.split('\n\n'):
            for sent in _ww_split_sentences(para):
                if not re.search(r'\b' + re.escape(surname) + r'\b', sent, re.IGNORECASE):
                    continue
                hit = _WW_PAST_SEASON_RE.search(sent)
                if hit:
                    problems.append(
                        f"{name} is in their FIRST season as {entry.get('role')} here "
                        f"(previously {entry.get('previous')!r}) but the text ties them to "
                        f"this program's past via {hit.group(0)!r}: \"{sent.strip()[:140]}\"")
    return problems


# --- RULE 4b: games counted since a mid-season change ----------------------
# TCU 2026-11-26: "Interim head coach Andy Avalos's second game since taking
# over after the previous staff was let go following the Nov. 21 Utah loss" --
# TCU played ONE game after that firing. staff_tenure now carries
# games_in_charge counted from the schedule; any ordinal game claim in a
# sentence naming that coach must match it. Postgame: the game just played IS
# game N. Preview/other runs may also look ahead to game N+1.
_WW_ORDINALS = {
    'first': 1, '1st': 1, 'second': 2, '2nd': 2, 'third': 3, '3rd': 3,
    'fourth': 4, '4th': 4, 'fifth': 5, '5th': 5, 'sixth': 6, '6th': 6,
    'seventh': 7, '7th': 7, 'eighth': 8, '8th': 8, 'ninth': 9, '9th': 9,
    'tenth': 10, '10th': 10,
}
_WW_ORDINAL_GAME_RE = re.compile(
    r"\b(" + "|".join(sorted(_WW_ORDINALS, key=len, reverse=True)) + r")\b"
    r"(?:\s+[\w'\u2019-]+){0,2}?\s+(?:game|outing|contest)s?\b", re.IGNORECASE)

# Cardinal counts ("two games since taking over", "his three games in charge").
# Only fires with an in-charge anchor right next to the number, so "two games
# left" or "won two games in October" in a sentence naming the coach are not
# read as a tenure count. A cardinal is a count of games ALREADY coached, so it
# must equal games_in_charge on every run type.
_WW_CARDINALS = {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6,
    'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
    **{str(i): i for i in range(0, 13)},
}
_WW_CARD = "|".join(sorted(_WW_CARDINALS, key=len, reverse=True))
_WW_CARDINAL_GAME_RE = re.compile(
    r"\b(?:(" + _WW_CARD + r")\s+(?:[\w-]+\s+)?games?\s+"
    r"(?:since|in\s+charge|as\s+(?:the\s+)?interim|at\s+the\s+helm|on\s+the\s+job|under\s+(?:him|his)|after\s+tak)"
    r"|(?:his|their|her)\s+(?:first\s+)?(" + _WW_CARD + r")\s+(?:[\w-]+\s+)?games?\b(?!\s+(?:left|remaining|to\s+go)))",
    re.IGNORECASE)

def _ww_games_in_charge_count(text, context, run_type=None):
    """An ordinal game claim about a mid-season replacement that does not match
    the schedule-derived games_in_charge."""
    problems = []
    for entry in ((context or {}).get('staff_tenure') or []):
        if not isinstance(entry, dict) or not entry.get('changed_mid_season'):
            continue
        n = entry.get('games_in_charge')
        name = str(entry.get('name') or '').strip()
        if not isinstance(n, int) or not name:
            continue
        surname = name.split()[-1]
        if len(surname) < 3:
            continue
        allowed = {n} if run_type == 'postgame' else {n, n + 1}
        for para in text.split('\n\n'):
            for sent in _ww_split_sentences(para):
                if not re.search(r'\b' + re.escape(surname) + r'\b', sent, re.IGNORECASE):
                    continue
                claims = [(_WW_ORDINALS[m.group(1).lower()], allowed, m)
                          for m in _WW_ORDINAL_GAME_RE.finditer(sent)]
                claims += [(_WW_CARDINALS[(m.group(1) or m.group(2)).lower()], {n}, m)
                           for m in _WW_CARDINAL_GAME_RE.finditer(sent)]
                for k, ok, m in claims:
                    if k in ok:
                        continue
                    since = entry.get('in_charge_since') or '?'
                    played = entry.get('games_in_charge_list') or []
                    problems.append(
                        f"{name} took over as {entry.get('role')} on {since} and has coached "
                        f"{n} game{'s' if n != 1 else ''} since ({'; '.join(played) or 'none'}) "
                        f"but the text says {m.group(0)!r}: \"{sent.strip()[:140]}\" — use "
                        f"`games_in_charge`, never count from the date yourself")
    return problems


# --- RULE 7: a number attached to a player name -----------------------------
# The Jacksonville State failure (2026-09-07): "Caden Creel threw four touchdown
# passes on just five attempts" — Creel was 21/28, 327, 5 TD, and the 4 was his
# receiver's TD total. Both numbers were real, from a recap; the SENTENCE was
# invented. Identity checks pass this cleanly (Creel is on the roster), so the
# gate has to be on the FIGURE, and the only ground truth is the supplied
# `current_season_player_stats` block.
#
# SCOPE, deliberately narrow, per pr-voice-gambling-framing (an over-strict
# judge already cost the week's #1 game):
#   - fires ONLY on a surname that appears in the supplied stat block or roster
#     AND a digit AND a stat noun, all in one sentence;
#   - a figure that MATCHES that player's supplied line is fine;
#   - an attributed sentence is fine (same carve-out as RULE 5);
#   - jersey numbers, years, scores, ranks, dates and money are not stat nouns.

# A stat noun, and the statType it names in the supplied block. Matching a
# figure against the SPECIFIC stat its noun names is what makes this precise:
# "five attempts" is wrong because Creel's ATT is 30, even though 5 IS on his
# line (as his TD). A looser check that only asked "is 5 somewhere on his row"
# would have passed the exact sentence that shipped.
_WW_NOUN_STAT = [
    (r"yards?|yds?",                        'YDS'),
    (r"touchdowns?|TDs?|scores?",           'TD'),
    (r"carries|carry|rushes",               'CAR'),
    (r"catches|receptions?|recs?|grabs",    'REC'),
    (r"completions?",                       'COMPLETIONS'),
    (r"attempts?|atts?|throws",             'ATT'),
    (r"interceptions?|INTs?|picks?",        'INT'),
    (r"tackles?",                           'TOT'),
    (r"sacks?",                             'SACKS'),
]
_WW_NOUN_RE = re.compile(
    r"\b(" + "|".join(pat for pat, _ in _WW_NOUN_STAT) + r")\b", re.IGNORECASE)

_WW_WORD_NUM = {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6,
    'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11, 'twelve': 12,
}

# A figure: digits (2,417 / 12.5) or a spelled-out small number. The spelled-out
# form is the one that shipped — "four touchdown passes" carries no digit at all.
_WW_FIG_RE = re.compile(
    r"\b(\d[\d,]*(?:\.\d+)?|" + "|".join(_WW_WORD_NUM) + r")\b", re.IGNORECASE)

# "23-of-30", "23 of 30", "5-for-7" — a completions/attempts line. Distinguished
# from a SCORE ("49-7") by the of/for joiner; a bare NN-NN is a score and RULE 2
# already owns it.
_WW_STAT_LINE_RE = re.compile(r"\b(\d{1,3})\s*(?:-|\s)\s*(?:of|for)\s*(?:-|\s)\s*(\d{1,3})\b",
                              re.IGNORECASE)

# Team-level phrasings that use a stat noun but are not one player's production.
_WW_TEAM_FIG_RE = re.compile(
    r"total\s+(?:offense|yards|yardage)|yards?\s+of\s+total|team\s+total"
    r"|as\s+a\s+team|combined\s+for", re.IGNORECASE)

# How far back from a figure a player's surname may sit and still own it.
_WW_ATTACH_WINDOW = 80
# How far after a figure its noun may sit ("four touchdown passes" = 10 chars).
_WW_NOUN_WINDOW = 26


def _ww_fig_value(tok):
    t = tok.lower().replace(',', '')
    if t in _WW_WORD_NUM:
        return float(_WW_WORD_NUM[t])
    try:
        return float(t)
    except ValueError:
        return None


def _ww_supplied_player_stats(context):
    """{lowercase surname: {statType: set(values)}} from the ONE supplied block.
    Surnames only — prose says "Creel", the block says "Caden Creel". A player
    with rows in two categories gets both merged, so a QB's rushing yards are
    checkable on the same surname as his passing yards."""
    out = {}
    block = ((context or {}).get('current_season_player_stats') or {})
    if not isinstance(block, dict):
        return out
    for rows in block.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get('player') or '').strip()
            if not name:
                continue
            surname = name.split()[-1].lower()
            if len(surname) < 3:
                continue
            stats = out.setdefault(surname, {})
            for k, v in row.items():
                if k == 'player' or v is None:
                    continue
                try:
                    stats.setdefault(str(k).upper(), set()).add(float(v))
                except (TypeError, ValueError):
                    continue
    return out


def _ww_roster_surnames(context):
    """Surnames the check may consider at all. Without this a capitalised town
    or opponent sitting near a number would be treated as a player."""
    names = set()
    for row in ((context or {}).get('full_roster') or []):
        n = str(row.get('name') or row.get('player') or '').strip() if isinstance(row, dict) else str(row or '').strip()
        if not n:
            continue
        surname = n.split()[-1].lower()
        if len(surname) >= 3:
            names.add(surname)
    return names


def _ww_player_stat_claims(text, context):
    """RULE 7 — a countable figure attached to a player, checked against the
    exact stat its noun names in the supplied Player Production block.

    HARD: this is the class of error that shipped as fact (Jacksonville State,
    2026-09-07 — "Caden Creel threw four touchdown passes on just five
    attempts" against an actual 23/30, 352, 5 TD).

    NO attribution carve-out, unlike RULE 5: those figures came FROM a recap.

    Scoped tight on purpose (memory:pr-voice-gambling-framing — an over-strict
    judge already cost this project the week's #1 game). A figure is only ever
    charged to a player when ALL of these hold: the surname is in the roster or
    the stat block; the surname PRECEDES the figure within 80 chars with no
    nearer player between; the figure is followed within 26 chars by a stat
    noun; and the phrasing is not team-level ("526 yards of total offense")."""
    problems = []
    supplied = _ww_supplied_player_stats(context)
    roster   = _ww_roster_surnames(context)
    if not supplied and not roster:
        return problems          # cannot tell a player from any other word
    candidates = set(supplied) | roster

    for para in text.split('\n\n'):
        for sent in _ww_split_sentences(para):
            # every player-name position in this sentence
            marks = []
            for surname in candidates:
                for m in re.finditer(r'\b' + re.escape(surname) + r'\b', sent, re.IGNORECASE):
                    marks.append((m.start(), surname))
            if not marks:
                continue
            marks.sort()

            def owner(pos):
                """Nearest player surname starting before pos, within window."""
                best = None
                for start, surname in marks:
                    if start < pos and pos - start <= _WW_ATTACH_WINDOW:
                        best = surname
                    elif start >= pos:
                        break
                return best

            claims = []   # (surname, stat_key, value, noun_text)

            # (a) explicit completion lines — "23-of-30"
            for m in _WW_STAT_LINE_RE.finditer(sent):
                who = owner(m.start())
                if who:
                    claims.append((who, 'COMPLETIONS', float(m.group(1)), m.group(0)))
                    claims.append((who, 'ATT',         float(m.group(2)), m.group(0)))

            # (b) figure + stat noun
            for m in _WW_FIG_RE.finditer(sent):
                val = _ww_fig_value(m.group(1))
                if val is None:
                    continue
                tail = sent[m.end(): m.end() + _WW_NOUN_WINDOW]
                nm = _WW_NOUN_RE.search(tail)
                if not nm:
                    continue
                # The noun must belong to THIS figure. In "7 passes for 144
                # yards", "yards" is within the window of the 7 but belongs to
                # the 144 — pairing them charged Williams with "7 yards"
                # against a supplied 144. A second figure in between means the
                # noun is not ours.
                if _WW_FIG_RE.search(tail[: nm.start()]):
                    continue
                # Tight window: just before the figure through just after its
                # noun. A wider lookback let "526 yards of total offense" 40
                # chars upstream excuse "four touchdown passes" downstream —
                # which silently swallowed half of the Jax State error.
                window = sent[max(0, m.start() - 12): nm.end() + m.end() + 20]
                if _WW_TEAM_FIG_RE.search(window):
                    continue          # team production, not this player's
                noun = nm.group(0)
                stat_key = next(k for pat, k in _WW_NOUN_STAT
                                if re.fullmatch(pat, noun, re.IGNORECASE))
                who = owner(m.start())
                if who:
                    claims.append((who, stat_key, val, f"{m.group(1)} {noun}"))

            seen = set()
            for who, stat_key, val, shown in claims:
                if (who, stat_key, val) in seen:
                    continue
                seen.add((who, stat_key, val))
                stats = supplied.get(who)
                if stats is None:
                    problems.append(
                        f"RULE 7: text credits {who.title()} with {shown!r} but the Player "
                        f"Production block supplies no stats for this player — name them "
                        f'without the number: "{sent.strip()[:130]}"')
                    continue
                have = stats.get(stat_key)
                if have is None:
                    problems.append(
                        f"RULE 7: text credits {who.title()} with {shown!r} but no {stat_key} "
                        f"is supplied for them (supplied: {', '.join(sorted(stats))}) — "
                        f'name them without the number: "{sent.strip()[:130]}"')
                elif val not in have:
                    nice = ', '.join(str(int(v)) if float(v).is_integer() else str(v)
                                     for v in sorted(have))
                    problems.append(
                        f"RULE 7: text credits {who.title()} with {shown!r} but their supplied "
                        f'{stat_key} is {nice}: "{sent.strip()[:130]}"')
    return problems


def normalize_injury_report(data):
    """Normalize injury_report[].game_status into _GAME_STATUS_ENUM.
    Mode-independent — injury_report is emitted in every mode as of 2026-08-27.
    Mutates `data` in place; returns a list of fix notes."""
    fixes = []
    for entry in (data.get('injury_report') or []):
        if not isinstance(entry, dict):
            continue
        gs = entry.get('game_status')
        if gs and gs not in _GAME_STATUS_ENUM:
            norm = re.sub(r'[\s\-]+', '_', str(gs).strip().lower())
            if norm in _GAME_STATUS_ENUM:
                fixes.append(f"injury_report game_status {gs!r} -> {norm!r}")
                entry['game_status'] = norm
            else:
                fixes.append(f"injury_report game_status {gs!r} not in enum — left as-is")
    return fixes


def enforce_injury_report(slug):
    """Always-run post-processor: normalize injury_report game_status in
    {slug}_latest.json. Runs in EVERY mode (the weekly_writeup enforcer is
    in-season only, and re-normalizes after its own corrective re-run)."""
    output_file = OUTPUT_DIR / f"{slug}_latest.json"
    try:
        data = json.loads(output_file.read_text(encoding='utf-8'))
    except Exception as e:
        logging.error(f"  [{slug}] injury_report normalizer could not read output: {e}")
        return
    fixes = normalize_injury_report(data)
    if not fixes:
        return
    for f in fixes:
        logging.info(f"  [{slug}] injury fix: {f}")
    try:
        output_file.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                               encoding='utf-8')
    except Exception as e:
        logging.error(f"  [{slug}] injury_report normalizer could not write output: {e}")


def validate_weekly_writeup(data, run_type, context=None):
    """Validate (and patch fixable issues on) one research output dict.
    Returns (hard_problems, fix_notes); mutates `data` in place for fixes.
    `context` is the team context JSON — needed for the staff-tenure and
    RULE 7 player-figure checks, both of which are skipped when it is absent."""
    hard, fixes = [], []

    ww = data.get('weekly_writeup')
    if not isinstance(ww, dict) or not str(ww.get('text') or '').strip():
        return (["weekly_writeup is missing or has empty text"], fixes)

    text  = str(ww['text']).replace('\r\n', '\n').strip()

    # --- fixable FIRST: cut absence-of-source filler, then measure what is left
    stripped, removed = _ww_strip_absence(text)
    if removed:
        if len(stripped.split()) >= _WW_MIN_WORDS:
            for r in removed:
                fixes.append(f'cut absence-of-source sentence: "{r[:110]}"')
            text = stripped
            ww['text'] = text
        else:
            hard.append(f"{len(removed)} sentence(s) report the ABSENCE of a source "
                        f"(e.g. {removed[0][:90]!r}) and cutting them drops the text "
                        f"below {_WW_MIN_WORDS} words — rewrite with real content")
    paras = [p.strip() for p in text.split('\n\n') if p.strip()]
    if len(paras) != 2:
        hard.append(f"text has {len(paras)} paragraph(s) — must be exactly 2, "
                    f"separated by one blank line")

    words = len(text.split())
    if words < _WW_MIN_WORDS:
        hard.append(f"text is {words} words — below the hard minimum of {_WW_MIN_WORDS}")
    elif words > _WW_MAX_WORDS:
        hard.append(f"text is {words} words — above the hard maximum of {_WW_MAX_WORDS}")

    md = _ww_markdown_check(text)
    if md:
        hard.append(f"text contains {md} — prose only")

    if run_type == 'postgame' and paras and not _ww_p1_mentions_last_game(paras[0], ww):
        hard.append("paragraph 1 never mentions the game just played "
                    "(postgame run — P1 must anchor on it)")

    hard.extend(_ww_score_problems(text, ww))
    hard.extend(_ww_superlative_claims(text))
    hard.extend(_ww_difficulty_language(text, context))
    hard.extend(_ww_first_year_staff_history(text, context))
    hard.extend(_ww_games_in_charge_count(text, context, run_type))
    hard.extend(_ww_player_stat_claims(text, context))

    # --- fixable: word_count echo -----------------------------------------
    if ww.get('word_count') != words:
        fixes.append(f"word_count {ww.get('word_count')!r} -> {words} (recomputed)")
        ww['word_count'] = words

    # --- fixable: run_type echo (template prefill the agent must copy) ----
    if run_type and ww.get('run_type') != run_type:
        fixes.append(f"run_type {ww.get('run_type')!r} -> {run_type!r} (dispatched value)")
        ww['run_type'] = run_type

    # --- fixable: injury_report game_status enum ---------------------------
    fixes.extend(normalize_injury_report(data))

    return hard, fixes

def _corrective_suffix(problems, data):
    """Suffix appended to the ORIGINAL prompt for the corrective re-run."""
    ww   = data.get('weekly_writeup') if isinstance(data.get('weekly_writeup'), dict) else {}
    prev = str(ww.get('text') or '(missing)')[:2500]
    return (
        "\n\n---\n\n"
        "**CORRECTIVE RE-RUN — the pipeline validator REJECTED your previous "
        "weekly_writeup for these violations:**\n"
        + "".join(f"- {p}\n" for p in problems)
        + "\nYour previous weekly_writeup.text was:\n"
        f'"""\n{prev}\n"""\n\n'
        "Produce the complete JSON output again per all instructions above, with "
        "weekly_writeup corrected so it passes validation: exactly TWO paragraphs "
        "separated by one blank line, 200-350 total words, prose only (no markdown "
        "headers, bullets, or bold), and on postgame runs paragraph 1 must name the "
        "opponent from the game just played. If the text was too long, cut the "
        "weakest sentences rather than compressing every sentence. "
        "The HARD CONTENT RULES apply in full: do not report the absence of a "
        "source, state no scoreline except the final one, judge future games by "
        "`difficulty` rather than by whether the opponent is ranked, never give "
        "a first-season staff member a history with this program, count a mid-season replacement's games only from `games_in_charge`, claim no national "
        "lead or record you were not given, never present production earned at "
        "another level as FBS production, and attach NO number to a player's name "
        "unless that exact figure appears in the Player Production block — name the "
        "player without the figure instead. "
        "Keep all other fields consistent with your research."
    )

def _load_context_for_validation(slug):
    """Team context, for the checks that need ground truth (staff_tenure).
    Never fatal — a missing context only disables those checks."""
    try:
        return json.loads((CONTEXT_DIR / f"{slug}.json").read_text(encoding='utf-8'))
    except Exception:
        return None


def _log_opponent_read(slug, context):
    """One grep-able line per team recording what the DATA said about opponent
    quality, so a hypothesis about the writeups can be tested against a sample
    instead of an impression.

    Jonathan 2026-08-30: G6 and mid/lower-P4 opponents rated outside the top ~50
    may be getting written up as easy outs. Eight games is not enough to tell.
    Next Sunday this line lets you pull every team whose opponent was
    'comparable' or better and read only those writeups:

        grep 'opponent read' /cfb-research/logs/research_*.log
    """
    snaps = ((context or {}).get('opponent_snapshots') or {})
    bits = []
    lg = snaps.get('last_game') or {}
    lgs = lg.get('opponent_snapshot') or {}
    if lg.get('opponent'):
        bits.append(f"last={lg['opponent']} #{lgs.get('power_rank')} "
                    f"({lgs.get('strength') or 'n/a'})")
    for label in ('this_week', 'next_week'):
        sn = snaps.get(label) or {}
        if sn.get('opponent'):
            bits.append(f"{label.split('_')[0]}={sn['opponent']} #{sn.get('power_rank')} "
                        f"({sn.get('difficulty') or 'n/a'})")
    if bits:
        logging.info(f"  [{slug}] opponent read: " + " | ".join(bits))


def enforce_weekly_writeup(slug, prompt, run_type, mode, debug=False):
    """Post-run enforcement wrapper. Reads {slug}_latest.json, patches fixable
    issues, and on hard violations does ONE corrective re-run. Always accepts
    the final state (spec §8: accept-but-log on second failure). The original
    output is restored if the corrective re-run leaves nothing usable."""
    if mode not in _IN_SEASON_MODES:
        return
    output_file = OUTPUT_DIR / f"{slug}_latest.json"

    def _load():
        try:
            return json.loads(output_file.read_text(encoding='utf-8'))
        except Exception as e:
            logging.error(f"  [{slug}] writeup validator could not read output: {e}")
            return None

    def _save(data):
        try:
            output_file.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                   encoding='utf-8')
        except Exception as e:
            logging.error(f"  [{slug}] writeup validator could not write output: {e}")

    data = _load()
    if data is None:
        return
    ctx = _load_context_for_validation(slug)
    _log_opponent_read(slug, ctx)
    hard, fixes = validate_weekly_writeup(data, run_type, context=ctx)
    for f in fixes:
        logging.info(f"  [{slug}] writeup fix: {f}")
    if fixes:
        _save(data)
    if not hard:
        wc = (data.get('weekly_writeup') or {}).get('word_count')
        logging.info(f"  [{slug}] weekly_writeup valid ({wc} words)")
        return

    logging.warning(f"  [{slug}] weekly_writeup REJECTED: {' | '.join(hard)}")
    logging.warning(f"  [{slug}] corrective re-run (one attempt, then accept+log)")

    original_raw = output_file.read_text(encoding='utf-8')
    ok = run_agent(slug, prompt + _corrective_suffix(hard, data), debug=debug)

    if not ok:
        # Re-run failed entirely — restore the original output so the site
        # still gets the (imperfect) first version rather than nothing.
        output_file.write_text(original_raw, encoding='utf-8')
        logging.error(f"  [{slug}] WRITEUP INVALID + corrective re-run FAILED — "
                      f"restored original output. Violations: {' | '.join(hard)}")
        return

    data2 = _load()
    if data2 is None:
        output_file.write_text(original_raw, encoding='utf-8')
        logging.error(f"  [{slug}] corrective re-run output unreadable — restored original")
        return
    hard2, fixes2 = validate_weekly_writeup(data2, run_type, context=ctx)
    for f in fixes2:
        logging.info(f"  [{slug}] writeup fix (retry): {f}")
    if fixes2:
        _save(data2)
    if hard2:
        logging.error(f"  [{slug}] WRITEUP STILL INVALID after corrective re-run — "
                      f"ACCEPTED AS-IS (spec §8): {' | '.join(hard2)}")
    else:
        logging.info(f"  [{slug}] weekly_writeup valid after corrective re-run")

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--team',       default=None,
                        help='Single team slug e.g. "alabama"')
    parser.add_argument('--conference', default=None,
                        help='Conference slug e.g. "sec"')
    parser.add_argument('--all',        action='store_true',
                        help='Run all configured teams across all conferences')
    parser.add_argument('--resume',     action='store_true',
                        help='Skip teams with fresh output (< STALE_DAYS old)')
    parser.add_argument('--dry-run',    action='store_true',
                        help='Print prompts without running agents')
    parser.add_argument('--no-youtube',  action='store_true',
                        help='Skip YouTube API fetches (use when quota is exhausted)')
    parser.add_argument('--run-type',   default=None, dest='run_type',
                        choices=['postgame', 'preview', 'manual'],
                        help='In-season weekly_writeup run type (spec §4). Default: derived '
                             'from calendar vs last completed game. Ignored offseason.')
    parser.add_argument('--debug',      action='store_true')
    parser.add_argument('--delay',      type=int, default=10,
                        help='Seconds to wait between teams (default: 10)')
    args = parser.parse_args()

    log_file = setup_logging()
    logging.info(f"Research agent starting — log: {log_file}")
    if args.no_youtube:
        logging.info("YouTube fetching disabled (--no-youtube)")

    OUTPUT_DIR.mkdir(exist_ok=True)

    # Build the flat list of all known slugs for validation
    all_known_slugs = set(s for team_list in CONFERENCE_TEAMS.values() for s in team_list)

    # Determine which teams to run
    if args.team:
        if args.team not in all_known_slugs:
            logging.error(f"Unknown team slug: '{args.team}'")
            logging.error(f"Known slugs: {sorted(all_known_slugs)}")
            sys.exit(1)
        teams = [args.team]
        logging.info(f"Running single team: {args.team}")

    elif args.conference:
        conf = args.conference.lower()
        if conf not in CONFERENCE_TEAMS:
            logging.error(f"Unknown conference: '{conf}'")
            logging.error(f"Known conferences: {sorted(CONFERENCE_TEAMS.keys())}")
            sys.exit(1)
        teams = CONFERENCE_TEAMS[conf]
        logging.info(f"Running {len(teams)} teams in {conf.upper()}")

    elif args.all:
        # Flatten all conferences, preserve order, deduplicate
        seen = set()
        teams = []
        for team_list in CONFERENCE_TEAMS.values():
            for t in team_list:
                if t not in seen:
                    seen.add(t)
                    teams.append(t)
        logging.info(f"Running all {len(teams)} configured teams")

    else:
        # Default: SEC (original behaviour — nothing breaks)
        teams = SEC_TEAMS
        logging.info(f"No filter specified — running all {len(teams)} SEC teams")

    results = {'success': [], 'skipped': [], 'failed': []}

    for i, slug in enumerate(teams):
        # Load context file
        context_file = CONTEXT_DIR / f"{slug}.json"
        if not context_file.exists():
            logging.warning(f"[{slug}] No context file found — skipping")
            results['failed'].append(slug)
            continue

        with open(context_file) as f:
            context = json.load(f)

        # Skip if fresh and --resume flag set
        if args.resume and is_fresh(slug):
            logging.info(f"[{slug}] Output is fresh — skipping")
            results['skipped'].append(slug)
            continue

        logging.info(f"[{slug}] Starting research ({i+1}/{len(teams)})")

        prompt, mode, run_type = build_prompt(slug, context, {}, no_youtube=args.no_youtube,
                                              run_type=args.run_type)

        if args.debug:
            logging.info(f"[{slug}] Mode: {mode} | Prompt length: {len(prompt)} chars")

        success = run_agent(slug, prompt, dry_run=args.dry_run, debug=args.debug)

        # In-season: enforce the weekly_writeup hard limits (spec §8) — patch
        # fixable issues, one corrective re-run on hard violations, then accept.
        if success and not args.dry_run:
            enforce_injury_report(slug)
            enforce_weekly_writeup(slug, prompt, run_type, mode, debug=args.debug)

        if success:
            results['success'].append(slug)
        else:
            results['failed'].append(slug)

        # Delay between teams to avoid rate limiting
        if i < len(teams) - 1 and not args.dry_run:
            logging.info(f"  Waiting {args.delay}s before next team...")
            time.sleep(args.delay)

    # Summary
    logging.info(f"\n{'='*50}")
    logging.info(f"Research run complete")
    logging.info(f"  Success: {len(results['success'])} — {results['success']}")
    logging.info(f"  Skipped: {len(results['skipped'])} — {results['skipped']}")
    logging.info(f"  Failed:  {len(results['failed'])} — {results['failed']}")

    if results['failed']:
        logging.info(f"\nTo retry failed teams:")
        for slug in results['failed']:
            logging.info(f"  python3 scripts/research_agent.py --team {slug}")

if __name__ == '__main__':
    main()