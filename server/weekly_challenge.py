"""Challenge of the Week from this server: one matchup of our own per calendar week, and the player's own best.

One batter against one pitcher of the computer until nine strikes. The game asks for the week's challenge
(challenge.current), sends its numbers after every strike (challenge.post_stats) and shows two lists
(challenge.view_leaderboard and leaderboard.view_challenge). Nothing here needs the internet, and nothing is
sent anywhere: the only name in the lists is the player's own.

The matchups are in content/<title>/weekly/challenges.json. They name players by their number in the disc
roster. A number the roster doesn't have gives no error in the game, just another player, so a matchup whose
players are missing or in the wrong role is passed over for the next one.

The best rounds are kept in the progress file, under "weekly_challenge": {"weeks": {"<year><week>": {"best",
"open", "tries"}}}. An open round is one that was left; the game goes on with it and counts a strike for it.
Addresses are the 01.00 program's: challenge reader 0xac1c00, upload 0x95fe80, page list 0xd60730.
"""
import datetime
import json
import xml.etree.ElementTree as ET

FIRST_MONDAY = datetime.date(2026, 12, 28)      # the week of the first matchup in the list
KEPT_WEEKS = 60
STRIKES = 9
NUMBERS = ('points', 'hits', 'pitches', 'longest_hit', 'strikes', 'high_momentum', 'streak', 'perfect_perfects',
           'perfect_streak', 'high_points', 'home_runs')
LIMIT = 2**31 - 1
RESULTS = {'Put In Play', 'Weak Hit', 'Line Drive', 'Deep Fly', 'Home Run', 'Ball', 'Foul', 'Miss', 'Strike', 'Pitches',
           'Distance', 'Hit LF', 'Hit CF', 'Hit RF'}      # any other word makes a bonus unreachable (0xac3290)
WITHIN = {'Strike', 'Out', 'Session'}
TIMES = (1305, 1905)                            # the game turns everything else into 1305
# Like the game's own list after a round. The page draws the name column itself, between the first two of these.
COLUMNS = (('rank', 'RANK'), ('points', 'POINTS'), ('hits', 'HITS'), ('longest_hit', 'LONG'), ('attempts', 'ATTEMPTS'),
           ('high_momentum', 'MOMENTUM'), ('streak', 'STREAK'))


def check(entry):
    """Why a matchup of the content file can't be used, or None. The game copies a bonus name as a format string
    into 64 bytes (0x1a6f937), so it is short and has no percent sign."""
    def text(value, most):
        return isinstance(value, str) and value.strip() == value and 0 < len(value.encode()) <= most and '%' not in value

    def number(value, low, high):
        return type(value) is int and low <= value <= high
    if not isinstance(entry, dict):
        return 'not an object'
    if not (number(entry.get('batter'), 1, 65535) and number(entry.get('pitcher'), 1, 65535)):
        return 'batter or pitcher'
    if not number(entry.get('stadium'), 0, 29) or entry.get('time') not in TIMES or not number(entry.get('clouds'), 0, 3):
        return 'park, time or clouds'
    if not text(entry.get('text'), 160):
        return 'text'
    bonuses = entry.get('bonuses')
    if not isinstance(bonuses, list) or not 1 <= len(bonuses) <= 4:
        return 'one to four bonuses are needed'
    for bonus in bonuses:
        if not isinstance(bonus, dict) or not text(bonus.get('name'), 30) or not text(bonus.get('text'), 60):
            return 'bonus text'
        if bonus.get('within') not in WITHIN or not number(bonus.get('points'), 1, 10000) or not number(bonus.get('multiplier'), 0, 10):
            return 'bonus value'
        hits = bonus.get('hits')
        if not isinstance(hits, dict) or not 1 <= len(hits) <= 10 or not all(k in RESULTS and number(v, 1, 1000) for k, v in hits.items()):
            return 'bonus results'
    return None


def read_content(path, log=print):
    """The usable matchups of the content file. A bad one is left out and named, a bad file gives none."""
    try:
        with open(path, encoding='utf-8') as file:
            entries = json.load(file)['challenges']
        good = []
        for index, entry in enumerate(entries):
            why = check(entry)
            if why:
                log(f'weekly challenge: matchup {index + 1} is left out ({why})')
            else:
                good.append(entry)
        return good
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f'weekly challenge: no matchups ({type(error).__name__})')
        return []


def monday(day):
    return day - datetime.timedelta(days=day.weekday())


def week_number(day):
    """The challenge's id in the game: year and calendar week, so it's never 0 and never comes twice."""
    year, week, _ = day.isocalendar()
    return year * 100 + week


def matchup(entries, day, players):
    """This week's matchup with its two players, or None. `players` is {roster number: card} of the loaded disc roster."""
    start = (monday(day) - FIRST_MONDAY).days // 7
    for step in range(len(entries)):
        entry = entries[(start + step) % len(entries)]
        batter, pitcher = players.get(entry['batter']), players.get(entry['pitcher'])
        if batter and pitcher and batter.get('is_hitter') and not pitcher.get('is_hitter'):
            return entry, batter, pitcher
    return None


def whole(value, high=LIMIT):
    """A number of the upload as a whole number from 0 to high; the game sends numbers, and nothing else counts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return 0
    return int(min(max(value, 0), high))


def weeks_of(state):
    """The kept weeks of the progress, repaired in place where they can't be read."""
    kept = state.get('weekly_challenge')
    if not isinstance(kept, dict) or not isinstance(kept.get('weeks'), dict):
        kept = state['weekly_challenge'] = {'weeks': {}}
    return kept['weeks']


def round_of(value):
    return {name: whole(value.get(name)) for name in NUMBERS} if isinstance(value, dict) else None


def week_of(state, number):
    """A copy of one week: {"best": round or None, "open": round or None, "tries": number}."""
    week = weeks_of(state).get(str(number))
    week = week if isinstance(week, dict) else {}
    return dict(best=round_of(week.get('best')), open=round_of(week.get('open')), tries=whole(week.get('tries')))


def take_upload(state, day, batter, params):
    """One challenge.post_stats into the progress. Returns what it was, or None if it doesn't belong to a known week.

    Only a finished round can become the best. The first upload of a round has no strikes and starts a new try; a
    round that goes on comes with one strike more. The game sends the end of a round twice."""
    number = whole(params.get('id'))
    known = str(number) in weeks_of(state)
    if number != week_number(day) and not known:
        return None
    if number == week_number(day) and whole(params.get('roster_id')) != batter:
        return None
    week, now = week_of(state, number), round_of(params)
    now['strikes'] = min(now['strikes'], STRIKES)
    if params.get('is_complete') is True:
        again = week['open'] is None and week['tries'] > 0
        week['tries'] = max(week['tries'], 1)
        week['open'] = None
        better = week['best'] is None or now['points'] > week['best']['points']
        if again and not better:
            return 'the same end again'
        if better:
            week['best'] = now
        what = 'finished, the best so far' if better else 'finished'
    else:
        fresh = week['open'] is None or (now['strikes'] == 0 and now['pitches'] == 0 and week['open']['pitches'] > 0)
        if fresh:
            week['tries'] = min(week['tries'] + 1, LIMIT)
        week['open'] = now
        what = 'started' if fresh else 'going on'
    weeks = weeks_of(state)
    weeks[str(number)] = week
    # This week stays, also when the PC's clock stands before every week kept so far.
    others = sorted((key for key in weeks if key != str(number)), key=lambda key: int(key) if key.isdigit() else 0)
    for old in others[:max(0, len(weeks) - KEPT_WEEKS)]:
        del weeks[old]
    return what


def last_name(card):
    first, _, last = card['name'].strip().partition(' ')
    return (last or first).strip().upper()


def picture_name(day):
    """The box's texture; a name of its own each week, so the game never shows a picture it kept from another one."""
    return f'WEEKLY_MATCHUP_{week_number(day)}'


def element(parent, tag, /, **values):
    """A child element; the game wants "true" and "false" and leaves out nothing it knows."""
    def text(value):
        return 'true' if value is True else 'false' if value is False else str(value)
    return ET.SubElement(parent, tag, {key: text(value) for key, value in values.items()})


def text_of(root):
    return ET.tostring(root, encoding='unicode')


def own_row(user, week, *, rank=None, pitches=True):
    row = {'username': user, 'attempts': week['tries']}
    row.update({name: value for name, value in week['best'].items() if name != 'strikes' and (pitches or name != 'pitches')})
    if rank is not None:
        row['rank'] = rank
    return row


def ratings(batter, pitcher):
    """The three numbers under each name: the players' ratings from the roster, not season statistics."""
    side = 'left' if pitcher.get('throw_hand') == 'L' else 'right'
    return ((('OVR', pitcher.get('ovr')), ('K/9', pitcher.get('k_per_bf')), ('BB/9', pitcher.get('bb_per_bf'))),
            (('OVR', batter.get('ovr')), ('CON', batter.get(f'contact_{side}')), ('POW', batter.get(f'power_{side}'))))


def current(state, day, chosen, user, picture=''):
    """The answer to challenge.current. Without a picture the box stays dark, as it is without the attribute."""
    entry, batter, pitcher = chosen
    number = week_number(day)
    week = week_of(state, number)
    root = ET.Element('response')
    challenge = element(root, 'challenge', id=number, attendance='1.0', description=entry['text'], stadium_id=entry['stadium'],
                        time_of_day=entry['time'], cloud_cover=entry['clouds'])
    if picture:
        challenge.set('matchup_info_texture', picture)
    home = batter.get('team_id') == entry['stadium']
    thrown, hit = ratings(batter, pitcher)
    for name, card, at_home, numbers in (('pitcher', pitcher, not home, thrown), ('batter', batter, home, hit)):
        player = element(challenge, name, mlb_player_id=card['roster_player_id'], team_id=card['team_id'], is_home=at_home)
        stat = element(player, 'stat')
        for label, value in numbers:
            if value is not None:
                element(stat, 'PlayerStat', name=label, value=value)
    parlays = element(challenge, 'parlays')
    for bonus in entry['bonuses']:
        parlay = element(parlays, 'parlay', name=bonus['name'], description=bonus['text'], time_criteria=bonus['within'],
                         points=bonus['points'], momentum=bonus['multiplier'])
        criterias = element(parlay, 'hit_criterias')
        for result, count in bonus['hits'].items():
            element(criterias, 'hit_criteria', count=count, result=result)
    if week['open'] is not None and week['open']['strikes'] < STRIKES:
        element(challenge, 'in_progress', challenge_id=number, **week['open'])
    first = monday(day)
    lists = element(element(challenge, 'leaderboard_lists'), 'individual_list')
    element(lists, 'item', start_date=first.strftime('%m/%d/%Y'), end_date=(first + datetime.timedelta(days=6)).strftime('%m/%d/%Y'),
            is_current='Y', offset=0)
    top = element(challenge, 'leaderboard_top_ten')
    if week['best'] is not None:
        element(top, 'challenger', level=1, **own_row(user, week, rank=1, pitches=False))
    return text_of(root)


def board(state, day, user):
    """The answer to challenge.view_leaderboard: the list after a round."""
    week = week_of(state, week_number(day))
    root = ET.Element('response')
    rows = element(root, 'leaderboard')
    if week['best'] is not None:
        element(rows, 'player', **own_row(user, week, rank=1))
        element(root, 'my_stats', **own_row(user, week, rank=1, pitches=False))
    return text_of(root)


def page(state, day, user, account):
    """The answer to leaderboard.view_challenge: the page behind "Leaderboard" in front of the challenge.

    The same page and form as the Diamond Dynasty event standings. The reader wants all three children, also when
    they are empty (0xd60820), and takes the counts from the leaderboard element (0xd608e1)."""
    week = week_of(state, week_number(day))
    there = week['best'] is not None
    root = ET.Element('response')
    rows = element(root, 'leaderboard', total=int(there), page=1, total_pages=1, total_challenges=1)
    columns, mine = element(root, 'leaderboard_columns'), element(root, 'my_stats')
    for name, label in COLUMNS:
        element(columns, 'column', name=name, display_name=label)
    if there:
        row = own_row(user, week, rank=1)
        element(rows, 'player', player_id=account, platform='PS4', platform_acct_id=account, **row)
        mine.attrib.update({name: str(value) for name, value in row.items()})      # the line under the list
    return text_of(root)
