"""Named DD lineups. The active slot lives in the old keys, including after a beta.3 edit."""

from copy import deepcopy
import time


LIMIT = 4
NAME_LIMIT = 10
FIELDS = ('squad', 'unlocked_squad', 'captains', 'unlocked_captains')
ACTIONS = frozenset('arena_squad.' + action for action in ('change', 'dupe', 'rename', 'delete', 'generate_lineup'))
EDITS = ACTIONS | frozenset('arena_squad.' + action for action in (
    'assign_player', 'swap_player', 'swap_position', 'assign_captain'))


def number(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value in ('-1', '0', '1', '2', '3', '4'):
        return int(value)
    raise ValueError('Invalid squad number')


def checked_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > NAME_LIMIT or not name.isprintable():
        raise ValueError('Invalid squad name')
    return name.strip()


class Squads:
    def __init__(self, state, default, validate):
        self.team_name = state.get('arena_team', {}).get('name', 'Squad 1')
        self.damaged = False
        self.active, self.slots = 0, [{}]
        if 'saved_squads' in state:
            try:
                self.read(state['saved_squads'], validate)
            except (KeyError, TypeError, ValueError):
                self.damaged = True
                self.active, self.slots = 0, [{}]
        current = self.slots[self.active]
        current.update({key: state[key] for key in FIELDS if key in state})
        current.setdefault('squad', default)

    def read(self, saved, validate):
        if not isinstance(saved, dict) or not isinstance(saved.get('slots'), list):
            raise ValueError('Invalid saved squads')
        self.active = saved['active']
        if not 1 <= len(saved['slots']) <= LIMIT:
            raise ValueError('Invalid squad count')
        self.slots = []
        for slot in saved['slots']:
            if not isinstance(slot, dict) or slot.keys() - {'name', *FIELDS}:
                raise ValueError('Invalid saved squad')
            self.slots.append(dict(slot))
        self.check(self.active)
        for index, slot in enumerate(self.slots):
            if 'name' in slot:
                checked_name(slot['name'])
            if index == self.active:
                if slot.keys() - {'name'}:
                    raise ValueError('Duplicate active squad')
                continue
            validate(slot['squad'])
            if 'unlocked_squad' in slot:
                validate(slot['unlocked_squad'])
            for key in ('captains', 'unlocked_captains'):
                if key in slot and not isinstance(slot[key], dict):
                    raise ValueError('Invalid captains')

    def check(self, index):
        if type(index) is not int or not 0 <= index < len(self.slots):
            raise ValueError('Unknown squad')

    def name(self, index):
        return self.slots[index].get('name', self.team_name)

    def change(self, query):
        if query.keys() == {'index'}:
            index = number(query['index'])
            self.check(index)
            self.active = index
        elif query.keys() == {'amount'} and (amount := number(query['amount'])) in (-1, 1):
            self.active = (self.active + amount) % len(self.slots)
        else:
            raise ValueError('Choose a squad or direction')

    def add(self, index, query, fresh):
        count = len(self.slots)
        duplicate = number(query['duplicate'])
        if (count >= LIMIT or number(query.get('num_squads', count)) != count or duplicate not in (0, 1)
                or number(query.get('gen_season', 0)) not in (0, 1)):
            raise ValueError('Invalid squad creation')
        source = self.slots[index]
        slot = deepcopy(source) if duplicate else {'squad': fresh()}
        taken = {self.name(i).casefold() for i in range(count)}
        slot['name'] = next(f'Squad {n}' for n in (2, 3, 4, 1) if f'squad {n}' not in taken)
        self.slots.append(slot)
        self.active = count

    def apply(self, state, action, params, fresh, generate):
        query = dict(params)
        if number(query.pop('squad_type', 0)) != 0:
            raise ValueError('Only regular DD squads can be changed here')
        result = dict(state)
        if action == 'change':
            self.change(query)
        else:
            index = number(query.pop('squad_index', self.active))
            self.check(index)
            if action == 'dupe' and query.keys() <= {'duplicate', 'num_squads', 'gen_season'}:
                self.add(index, query, fresh)
            elif action == 'rename' and query.keys() == {'name'}:
                self.slots[index]['name'] = checked_name(query['name'])
            elif action == 'delete' and not query and 'squad_index' in params and len(self.slots) > 1:
                name = self.name(index)
                removed = self.slots.pop(index)
                kept = state.get('deleted_squads')
                result['deleted_squads'] = ([dict(removed, name=name, time=int(time.time()))]
                                            + (kept if isinstance(kept, list) else []))[:LIMIT]
                if index < self.active or self.active == len(self.slots):
                    self.active -= 1
            elif (action == 'generate_lineup' and index == self.active
                  and query.keys() <= {'gen_season'} and number(query.get('gen_season', 0)) in (0, 1)):
                key, roster = generate()
                self.slots[index][key] = roster
            else:
                raise ValueError('Invalid squad request')

        slots = [dict(slot) for slot in self.slots]
        active = slots[self.active]
        for key in FIELDS:
            result.pop(key, None)
            if key in active:
                result[key] = active.pop(key)
        result['saved_squads'] = dict(active=self.active, slots=slots)
        return result

    def inactive_rosters(self):
        for index, slot in enumerate(self.slots):
            if index != self.active:
                for key in ('squad', 'unlocked_squad'):
                    if key in slot:
                        yield slot[key]
