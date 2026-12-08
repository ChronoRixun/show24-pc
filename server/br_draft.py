"""Four-choice Battle Royale drafts with a roster completion check."""

from collections import Counter, defaultdict
from random import Random


VERSION = 2
OFFER_SIZE = 4
FIELD = ('C', '2B', 'LF', '1B', '3B', 'SS', 'CF', 'RF')
SLOTS = {**dict.fromkeys(FIELD, 1), 'DH': 1, 'bench': 4, 'SP': 5, 'RP': 8}
# Inferred from the five counters in the one recorded Show 24 draft.
RARITY_COUNTS = {'Diamond': 3, 'Gold': 4, 'Silver': 9, 'Bronze': 9, 'Common': 1}
DIAMOND_SEASONS = (1, 2, 4)


def rarity_plan(seed):
    plan = list(Counter(RARITY_COUNTS).elements())
    Random(seed).shuffle(plan)
    return plan


def placements(card):
    primary = card['display_position']
    if primary == 'SP':
        return ('SP',)
    if primary in ('RP', 'CP'):
        return ('RP',)
    secondaries = {pos.strip() for pos in str(card.get('display_secondary_positions') or '').split(',')}
    return (*(pos for pos in FIELD if pos == primary),
            *(pos for pos in FIELD if pos != primary and pos in secondaries), 'DH', 'bench')


def roster_can_fill(lanes, demand, slots):
    """Integer flow: rarity demand -> athlete pools -> roster slots."""
    total = sum(slots.values())
    if sum(demand.values()) != total:
        return False
    if not total:
        return True

    source, sink = 0, 1
    rarities = {rarity: index for index, rarity in enumerate(demand, 2)}
    places = {slot: index for index, slot in enumerate(slots, 2 + len(rarities))}
    pools = [(rarities[rarity], capacity, [places[slot] for slot in eligible if slots.get(slot)])
             for rarity, capacity, eligible in lanes if capacity and demand.get(rarity)]
    first_pool = 2 + len(rarities) + len(places)
    edges = [{} for _ in range(first_pool + len(pools))]

    def connect(start, end, capacity):
        edges[start][end] = capacity
        edges[end][start] = 0

    for rarity, quantity in demand.items():
        connect(source, rarities[rarity], quantity)
    for slot, quantity in slots.items():
        connect(places[slot], sink, quantity)
    for pool, (rarity, capacity, eligible) in enumerate(pools, first_pool):
        if eligible:
            connect(rarity, pool, capacity)
            for place in eligible:
                connect(pool, place, capacity)

    def augment(node, seen):
        if node == sink:
            return True
        seen.add(node)
        for child, capacity in edges[node].items():
            if capacity and child not in seen and augment(child, seen):
                edges[node][child] -= 1
                edges[child][node] += 1
                return True
        return False

    return all(augment(source, set()) for _ in range(total))


class Catalogue:
    """Index card editions and build an athlete-disjoint supply for feasibility.

    Every pool contains cards from one rarity and, for Diamond, a single OVR.
    A pool can back N picks with N+3 unused athletes. After any pool member is
    picked and assigned to a matched slot, both supply and demand fall by one.
    Thus a full matching guarantees a four-choice round in any remaining rarity.
    Other editions can be offered if spending their athlete still leaves a full
    matching. Field placement tests each edition's primary and secondaries.
    """

    def __init__(self, cards):
        self.cards = cards
        self.eligible = {item: placements(card) for item, card in cards.items()}
        self.buckets = defaultdict(list)
        self.owner = {}
        self.pools = Counter()
        # Prefer the Live edition for the proof when the same athlete has several
        # editions. Every eligible edition remains available to the offer generator.
        ordered = sorted(cards, key=lambda item: (not is_live(cards[item]), item))
        for item in ordered:
            card = cards[item]
            rarity = card['rarity']
            ovr = card['ovr'] if rarity == 'Diamond' else 0
            self.buckets[rarity, ovr].append(item)
            athlete = card['roster_player_id']
            if athlete in self.owner:
                continue
            eligible = self.eligible[item]
            if len(eligible) > 1 and rarity == 'Diamond':
                # Small same-OVR hitter pools can share DH/bench. An individual
                # offer can still fill a defensive slot if the check permits it.
                eligible = ('DH', 'bench')
            pool = (rarity, ovr, eligible)
            self.owner[athlete] = pool
            self.pools[pool] += 1
        self.diamond_ovrs = sorted(ovr for (rarity, ovr), items in self.buckets.items()
                                   if rarity == 'Diamond' and len({cards[item]['roster_player_id']
                                                                  for item in items}) >= OFFER_SIZE)

    def available(self, picks):
        supply = self.pools.copy()
        used = {self.cards[item]['roster_player_id'] for item in picks}
        for athlete in used:
            supply[self.owner[athlete]] -= 1
        return supply, used

    @staticmethod
    def can_finish(supply, demand, slots, consumed=None):
        lanes = []
        for pool, count in supply.items():
            rarity, _, eligible = pool
            capacity = count - (pool == consumed) - (OFFER_SIZE - 1)
            if capacity > 0:
                lanes.append((rarity, capacity, eligible))
        return roster_can_fill(lanes, demand, slots)

    def round(self, seed, plan, picks, assigned):
        """Return (item, slot) offers and an OVR fallback, if one was needed."""
        index = len(picks)
        if index == len(plan):
            return [], None
        rarity = plan[index]
        demand = Counter(plan[index + 1:])
        slots = Counter(SLOTS)
        slots.subtract(assigned)
        supply, used = self.available(picks)
        proof = {}
        rng = Random(f'{seed}:{index}')
        ovrs = [0]
        if rarity == 'Diamond' and self.diamond_ovrs:
            preferred = rng.choice(self.diamond_ovrs)
            ovrs = sorted(self.diamond_ovrs, key=lambda ovr: (abs(ovr - preferred), -ovr))
        for ovr in ovrs:
            candidates = self.buckets[rarity, ovr][:]
            rng.shuffle(candidates)
            offers, athletes, positions = [], set(), set()
            for item in candidates:
                card = self.cards[item]
                athlete, primary = card['roster_player_id'], card['display_position']
                if athlete in used or athlete in athletes or (len(offers) == OFFER_SIZE and primary in positions):
                    continue
                pool = self.owner[athlete]
                for slot in self.eligible[item]:
                    if not slots[slot]:
                        continue
                    key = (pool, slot)
                    if key not in proof:
                        slots[slot] -= 1
                        proof[key] = self.can_finish(supply, demand, slots, pool)
                        slots[slot] += 1
                    if proof[key]:
                        if len(offers) == OFFER_SIZE:
                            previous, _ = offers.pop()
                            athletes.remove(self.cards[previous]['roster_player_id'])
                        offers.append((item, slot))
                        athletes.add(athlete)
                        positions.add(primary)
                        break
                if len(offers) == OFFER_SIZE and len(positions) > 1:
                    break
            if len(offers) == OFFER_SIZE:
                return offers, (ovrs[0], ovr) if ovr != ovrs[0] else None
        raise ValueError(f'The card catalogue cannot fill four feasible {rarity} offers.')


def is_live(card):
    return str(card.get('series') or '').strip().lower() in ('live', 'live series')


def eligible_card(card):
    if is_live(card):
        return card.get('rarity') in RARITY_COUNTS
    if card.get('rarity') != 'Diamond':
        return False
    season = ''.join(char for char in str(card.get('set_name') or '').lower() if char.isalnum())
    return any(season in (f's{number}', f'set{number}', f'season{number}') for number in DIAMOND_SEASONS)
