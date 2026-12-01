#!/usr/bin/env python3
"""EXECUTE the new build_team_context functions against a stubbed connection.

py_compile proves the file parses; it does not prove a name resolves. The
2026-08-30 'import re' miss would have aborted step 2 for all 138 teams and
py_compile was clean.
"""
import sys, types, os
for n in ('pymysql', 'pymysql.cursors'):
    sys.modules[n] = types.ModuleType(n)
sys.modules['pymysql'].cursors = sys.modules['pymysql.cursors']
sys.modules['pymysql.cursors'].DictCursor = object
d = types.ModuleType('dotenv'); d.load_dotenv = lambda *a, **k: None
sys.modules['dotenv'] = d
sys.path.insert(0, os.path.expanduser('~/mnt/cfb-research/scripts'))
import build_team_context as B

ROWS = {}
def fake_one(conn, sql, params=None):
    s = ' '.join(sql.split())
    for key, val in ROWS.items():
        if key in s:
            return val(params) if callable(val) else val
    return None
def fake_all(conn, sql, params=None):
    # Keyed like fake_one so a builder issuing MORE THAN ONE query_all (e.g.
    # build_notes: team_notes + games) can be stubbed per statement. Only list
    # values are eligible; dict values in ROWS belong to query_one.
    s = ' '.join(sql.split())
    for key, val in ROWS.items():
        if key == '__all__':
            continue
        if key in s:
            v = val(params) if callable(val) else val
            if isinstance(v, list):
                return v
    return ROWS.get('__all__', [])
B.query_one, B.query_all = fake_one, fake_all

fails = []
def check(label, got, want):
    ok = got == want
    print(("  PASS  " if ok else "  FAIL  ") + label)
    if not ok:
        print(f"          got:  {got!r}\n          want: {want!r}")
        fails.append(label)

print("\n=== build_coaching: staff_tenure actually executes ===")
ROWS = {
 'FROM coachingstaff WHERE school = %s AND year = %s':
   lambda p: ({'headcoach':'Lincoln Riley','oc':'Greg Roman','cooc':'','dc':'Gary Patterson',
               'codc':'','st':'','staff_rating':None,'hc_rating':None,'oc_rating':None,'dc_rating':None}
              if p[1] == 2026 else
              {'headcoach':'Lincoln Riley','oc':'Greg Roman','dc':"D'Anton Lynn"}),
}
out = B.build_coaching(None, 'USC', 2026)
tenure = {e['role']: e['first_season_with_team'] for e in out['staff_tenure']}
check("DC flagged first season", tenure['defensive coordinator'], True)
check("HC not flagged", tenure['head coach'], False)
check("OC not flagged", tenure['offensive coordinator'], False)

print("\n=== build_division_history: new-to-FBS detection ===")
ROWS = {'FROM powerrating WHERE team = %s AND year = %s LIMIT 1':
        lambda p: None if p[1] == 2025 else {'rating': 3.0}}
sac = B.build_division_history(None, 'Sacramento State', 2026)
check("Sac State flagged new to FBS", sac.get('new_to_fbs_this_season'), True)
check("note mentions FCS", 'FCS' in sac.get('division_history_note', ''), True)

ROWS = {'FROM powerrating WHERE team = %s AND year = %s LIMIT 1': {'rating': 9.0}}
check("an established program is NOT flagged", B.build_division_history(None, 'USC', 2026), {})

print("\n=== build_opponent_snapshots: last_game strength executes ===")
CAL = {
 'SELECT rating FROM powerrating WHERE team = %s AND year = %s LIMIT 1': {'rating': 5.0},
 'FROM powerrating WHERE team = %s AND year = %s': {'rating': 4.0},
 'COUNT(*) + 1 AS rnk FROM powerrating': {'rnk': 97},
 'SUM(CASE WHEN home_team': {'wins': 0, 'losses': 1},
}
ROWS = dict(CAL)
ROWS['__all__'] = [{'id': 1, 'start_date': '2026-08-29', 'home_team': 'Stanford',
                    'away_team': "Hawai'i", 'home_points': 37, 'away_points': 27,
                    'week': 1, 'season_type': 'regular'}]
res = B.build_opponent_snapshots(None, 'Stanford', 2026)
lg = res['opponent_snapshots']['last_game']
check("last_game keeps its display echo", lg['display'].startswith('W 37-27'), True)
check("last_game now carries an opponent snapshot", 'opponent_snapshot' in lg, True)
check("...with a strength label", lg['opponent_snapshot'].get('strength'),
      'comparable to this team')
check("...and the rank-is-not-quality note",
      'NOT quality' in lg['opponent_snapshot'].get('strength_note', ''), True)

print("\n=== build_notes: every team note carries a game anchor (2026-09-06) ===")
# Two completed games; a third row is an UNPLAYED future game (0/0 points),
# which must never become an anchor -- future schedule rows carry 0/0, not NULL.
GAMES = [
    {'start_date': '2026-08-30', 'home_team': 'Auburn',  'away_team': 'Baylor',
     'home_points': 24, 'away_points': 10, 'neutral_site': '0'},
    {'start_date': '2026-09-05', 'home_team': 'Oklahoma', 'away_team': 'Auburn',
     'home_points': 28, 'away_points': 21, 'neutral_site': '0'},
    {'start_date': '2026-09-12', 'home_team': 'Auburn',  'away_team': 'Tulane',
     'home_points': 0,  'away_points': 0,  'neutral_site': '0'},
]
NOTES = [
    {'month': 9, 'date': 12, 'category': 'team',   'important': 'N',
     'note': 'Rush Off only 3.2 ypc on 41 rush. QB Brown 3 INT'},
    {'month': 9, 'date': 6,  'category': 'injury', 'important': 'N',
     'note': 'WR Nimrod left with a hamstring'},
    {'month': 9, 'date': 1,  'category': 'team',   'important': 'Y',
     'note': 'Survived a scare, allowed 333 yds pass'},
    {'month': 6, 'date': 28, 'category': 'team',   'important': 'N',
     'note': 'WR unit good, top 4 were big weapons'},
    {'month': 0, 'date': 0,  'category': 'team',   'important': 'N',
     'note': 'junk stamp row'},
]
ROWS = {'FROM team_notes': NOTES, 'FROM games': GAMES}
N = B.build_notes(None, 'Auburn', 2026)

check("a note typed AFTER the latest game anchors to that game",
      N['team_notes'][0],
      '(9/12 - last final as of this date: L 21-28 at Oklahoma on 9/5; most recent game) '
      'Rush Off only 3.2 ypc on 41 rush. QB Brown 3 INT')
check("a note typed BETWEEN games anchors to the earlier one, not the newest",
      N['team_notes'][1],
      '[!] (9/1 - last final as of this date: W 24-10 vs Baylor on 8/30; 1 game ago) '
      'Survived a scare, allowed 333 yds pass')
check("an unplayed 0/0 future row is never an anchor",
      any('Tulane' in n for n in N['team_notes']), False)
check("the newest note is tagged as the most recent game",
      'most recent game' in N['team_notes'][0], True)
check("an older note carries its age so it can be decayed",
      '1 game ago' in N['team_notes'][1], True)
check("a preseason note gets NO anchor",
      N['team_notes'][2], '(6/28) WR unit good, top 4 were big weapons')
check("...and lands in the preseason list",
      N['team_notes_preseason'],
      ['(6/28) WR unit good, top 4 were big weapons', '(0/0) junk stamp row'])
check("in-season list is the anchored ones only",
      len(N['team_notes_inseason']), 2)
check("the two partitions are exactly the flat list",
      sorted(N['team_notes_inseason'] + N['team_notes_preseason']),
      sorted(N['team_notes']))
check("a junk (0/0) stamp does not crash and is treated as unanchored",
      N['team_notes'][3], '(0/0) junk stamp row')
check("injury notes are NOT anchored",
      N['injury_notes'], ['(9/6) WR Nimrod left with a hamstring'])

print("\n=== build_notes: no notes / no games ===")
ROWS = {'FROM team_notes': [], 'FROM games': GAMES}
check("no rows returns the empty shape, not a crash",
      B.build_notes(None, 'Auburn', 2026)['team_notes_inseason'], [])
ROWS = {'FROM team_notes': NOTES, 'FROM games': []}
check("no completed games means every note is preseason",
      len(B.build_notes(None, 'Auburn', 2026)['team_notes_inseason']), 0)

print("\n=== build_current_season_player_stats: the tall table pivots correctly ===")
# The REAL Jacksonville State rows as playerstats stores them: one row per
# (player, category, statType). The writeup said Creel threw 4 TD on 5 attempts.
def _rows(pairs):
    out = []
    for player, pid, cat, stats in pairs:
        for st, v in stats.items():
            out.append({'player': player, 'playerId': pid, 'category': cat,
                        'statType': st, 'stat': v})
    return out

JX = _rows([
    ('Caden Creel',     101, 'passing',   {'COMPLETIONS': 21, 'ATT': 28, 'YDS': 327, 'TD': 5, 'INT': 1}),
    ('Caden Creel',     101, 'rushing',   {'CAR': 10, 'YDS': 54, 'TD': 0, 'LONG': 20}),
    ('Jalen Likely',    102, 'rushing',   {'CAR': 5,  'YDS': 73, 'TD': 1, 'LONG': 45}),
    ('Jamill Williams', 103, 'receiving', {'REC': 7,  'YDS': 144,'TD': 4, 'LONG': 55}),
    ('David Alpers III',104, 'receiving', {'REC': 2,  'YDS': 34, 'TD': 0, 'LONG': 25}),
])
ROWS = {'FROM playerstats': JX}
out = B.build_current_season_player_stats(None, 'Jacksonville State', 2026)
blk = out.get('current_season_player_stats', {})

check("emits under the expected key", 'current_season_player_stats' in out, True)
check("all three categories present", sorted(blk), ['passing', 'receiving', 'rushing'])
check("Creel's passing line is exact",
      blk['passing'][0],
      {'player': 'Caden Creel', 'COMPLETIONS': 21, 'ATT': 28, 'YDS': 327, 'TD': 5, 'INT': 1})
check("...and it is the line the writeup got wrong (5 TD on 28 ATT — not 4 on 5)",
      (blk['passing'][0]['TD'], blk['passing'][0]['ATT']), (5, 28))
check("Williams's receiving line is exact",
      blk['receiving'][0],
      {'player': 'Jamill Williams', 'REC': 7, 'YDS': 144, 'TD': 4, 'LONG': 55})
check("a QB with rushing rows appears in BOTH categories",
      [r['player'] for r in blk['rushing']], ['Jalen Likely', 'Caden Creel'])
check("...sorted by yards within a category",
      [r['YDS'] for r in blk['rushing']], [73, 54])
check("receiving is sorted by yards too",
      [r['player'] for r in blk['receiving']], ['Jamill Williams', 'David Alpers III'])
check("statType order is stable for the prompt",
      list(blk['receiving'][0]), ['player', 'REC', 'YDS', 'TD', 'LONG'])

print("\n=== ...and it degrades instead of crashing ===")
ROWS = {'FROM playerstats': []}
check("no rows -> empty dict, not a partial block",
      B.build_current_season_player_stats(None, 'Nobody', 2026), {})
ROWS = {'FROM playerstats': _rows([('Whole Numbers', 1, 'rushing', {'CAR': 3, 'YDS': 12.0})])}
check("whole floats print as ints (12, not 12.0)",
      B.build_current_season_player_stats(None, 'X', 2026)['current_season_player_stats']['rushing'][0]['YDS'], 12)
ROWS = {'FROM playerstats': _rows([('Real Ypc', 1, 'rushing', {'CAR': 3, 'YDS': 12, 'YPC': 4.5})])}
check("a genuine decimal survives",
      B.build_current_season_player_stats(None, 'X', 2026)['current_season_player_stats']['rushing'][0].get('YPC'), None)
ROWS = {'FROM playerstats': [
    {'player': '', 'playerId': 9, 'category': 'rushing', 'statType': 'CAR', 'stat': 5},
    {'player': 'Kept', 'playerId': 8, 'category': 'kicking', 'statType': 'FGM', 'stat': 2},
    {'player': 'Kept', 'playerId': 8, 'category': 'rushing', 'statType': 'CAR', 'stat': 4}]}
_o = B.build_current_season_player_stats(None, 'X', 2026)['current_season_player_stats']
check("a blank player name is dropped", [r['player'] for r in _o['rushing']], ['Kept'])
check("an unlisted category is ignored", 'kicking' in _o, False)

print("\n=== mid-season coaching change (coaching_changes, 2026-10-25) ===")
import datetime as _dt
def _cc_rows(changes):
    staff26 = {'headcoach':'Joe Klanderman','oc':'Jake Spavital','cooc':'','dc':'Joe Klanderman','codc':'','st':'',
               'staff_rating':None,'hc_rating':None,'oc_rating':None,'dc_rating':None,
               'yearhired':2026,'wins':3,'losses':5,'careerwins':40,'careerlosses':38,'careerwinper':.51}
    return {
     "SHOW TABLES LIKE 'coaching_changes'": {'t': 'coaching_changes'},
     'FROM coaching_changes': changes,
     'FROM coachingstaff WHERE school = %s AND year = %s':
       lambda p: staff26 if p[1] == 2026 else {'headcoach':'Dave Aranda','oc':'Jake Spavital','dc':'Joe Klanderman'},
    }
B._CC_TABLE_EXISTS = None
ROWS = _cc_rows([{'role':'HC','outgoing':'Dave Aranda','incoming':'Joe Klanderman','effective_date':_dt.date(2026,10,25),
                  'change_type':'fired','is_interim':1,'incoming_prev_role':'Defensive coordinator'}])
_t = {e['role']: e for e in B.build_coaching(None, 'Baylor', 2026)['staff_tenure']}
check("interim DC-promoted HC is NOT a first-year outsider", _t['head coach']['first_season_with_team'], False)
check("interim flag set", _t['head coach'].get('interim'), True)
check("replaced coach named", _t['head coach'].get('replaced_mid_season'), 'Dave Aranda')
check("since date", _t['head coach'].get('in_charge_since'), '2026-10-25')
check("unchanged OC untouched", 'changed_mid_season' in _t['offensive coordinator'], False)
_h = B.build_header(None, 'Baylor', 2026)
check("header coach_years says interim", _h.get('coach_years'), 'interim head coach since Oct 25, replaced Dave Aranda; no games coached yet')
check("predecessor's career record dropped", 'coach_record' in _h, False)

# promoted from an UNTRACKED job (position coach) with no prior role typed -> unknown, not 'first season'
B._CC_TABLE_EXISTS = None
ROWS = _cc_rows([{'role':'HC','outgoing':'Dave Aranda','incoming':'Pat Position','effective_date':'2026-10-19',
                  'change_type':'fired','is_interim':1,'incoming_prev_role':None}])
ROWS['FROM coachingstaff WHERE school = %s AND year = %s'] = lambda p: (
    {'headcoach':'Pat Position','oc':'Jake Spavital','dc':'Joe Klanderman'} if p[1] == 2026 else
    {'headcoach':'Dave Aranda','oc':'Jake Spavital','dc':'Joe Klanderman'})
_t = {e['role']: e for e in B.build_coaching(None, 'Baylor', 2026)['staff_tenure']}
check("untracked promotion -> tenure unknown (None)", _t['head coach']['first_season_with_team'], None)

# TCU 2026: fired after the Nov 21 Utah loss, ONE game since (Texas Tech, Nov 26)
B._CC_TABLE_EXISTS = None
ROWS = _cc_rows([{'role':'HC','outgoing':'Sonny Dykes','incoming':'Andy Avalos','effective_date':_dt.date(2026,11,21),
                  'change_type':'fired','is_interim':1,'incoming_prev_role':'Defensive coordinator'}])
ROWS['FROM coachingstaff WHERE school = %s AND year = %s'] = lambda p: (
    {'headcoach':'Andy Avalos','oc':'Kendal Briles','dc':'Andy Avalos','yearhired':2022,'careerwins':40,'careerlosses':20}
    if p[1] == 2026 else {'headcoach':'Sonny Dykes','oc':'Kendal Briles','dc':'Andy Avalos'})
ROWS['FROM games'] = [
    {'start_date':'2026-11-14','home_team':'TCU','away_team':'Baylor','neutral_site':'0','home_points':24,'away_points':20},
    {'start_date':'2026-11-21 19:30:00','home_team':'TCU','away_team':'Utah','neutral_site':'0','home_points':17,'away_points':31},
    {'start_date':'2026-11-26','home_team':'Texas Tech','away_team':'TCU','neutral_site':'0','home_points':48,'away_points':27},
    {'start_date':'2026-12-05','home_team':'TCU','away_team':'Future','neutral_site':'0','home_points':0,'away_points':0},
]
_t = {e['role']: e for e in B.build_coaching(None, 'TCU', 2026)['staff_tenure']}
check("TCU: Avalos has coached ONE game", _t['head coach'].get('games_in_charge'), 1)
check("TCU: the game ON the firing date is the predecessor's", _t['head coach'].get('took_over_after'), 'L 17-31 vs Utah')
check("TCU: record in charge", _t['head coach'].get('record_in_charge'), '0-1')
check("TCU: unplayed game not counted", _t['head coach'].get('games_in_charge_list'), ['L 27-48 at Texas Tech'])
_h = B.build_header(None, 'TCU', 2026)
check("TCU header shows the count", _h.get('coach_years'), 'interim head coach since Nov 21, replaced Sonny Dykes; 1 game as interim (0-1)')

# no table at all -> behaviour identical to before
B._CC_TABLE_EXISTS = None
ROWS = _cc_rows([])
del ROWS["SHOW TABLES LIKE 'coaching_changes'"]
_t = {e['role']: e for e in B.build_coaching(None, 'Baylor', 2026)['staff_tenure']}
check("no table: old-style swap still reads as first season", _t['head coach']['first_season_with_team'], True)
B._CC_TABLE_EXISTS = None

print("\n" + "=" * 50)
print(f"{len(fails)} FAILURE(S): {fails}" if fails else "ALL CHECKS PASSED")
sys.exit(1 if fails else 0)
