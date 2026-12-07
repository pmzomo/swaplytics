"""Limit replay: what tighter price limits ("slippage") would have done to one of your own swaps.

How a limit works: your app shows you what a swap should give you, from the pool's price at that moment, with your own
swap's price impact already in it. Your limit lets the swap run only if, when it runs, it gives at most that share less
(or costs at most that share more). If other people's trades have moved the price further than that in between, the
swap fails and nothing is traded.

So for each setting we ask: had your limit been 0.5%, 1%, 2% or 3% from the price your app showed you, would this swap
have gone through? That needs two things that only some swaps show:
- What the trader fixed: the tokens wanted, or the amount spent or sold. It is in the instruction the wallet called, so
  only swaps that called PumpSwap or pump.fun themselves are replayed. A router, such as Jupiter, checks one limit for
  a whole route and may have priced other pools too.
- The pool as it was when the app worked out the price. The pool's own records give it exactly for any moment, but
  which moment did the app use? We replay two: just before the swap's block, the freshest price any app could show, and
  about 10 seconds earlier, the same moment as market movement.

The trader's own limit sometimes says which moment it was. Apps use settings like 1% or 5%, so when the limit is
exactly such a setting (to 0.0001%) from one moment's price and not from the other's, that moment is the price the app
used, and the replay uses it alone. Settings above 50% are left out, because a limit of 100% (no limit at all) says
nothing about when the app checked the price. This rule was written after looking at real swaps, not before: of 131
swaps in the final test's sample that called PumpSwap directly and could be replayed, the limit was exactly a round
setting from the price just before the block for 22, from the earlier price for 1, from both for 2 (nobody traded in
between), and from neither for the other 106, whose app used another moment or another kind of setting (6 of them
could be replayed at only one moment, so their results are not known). When neither
matches, both moments are shown, and a setting where they disagree "depends" on how old the app's price was.

Sometimes only one moment can be replayed: the trades in the swap's block could not be read, or the pool was too small
at one moment for this trade. Unless the trader's own limit shows that this moment was the app's price, the results are
then "not known": the other moment could have said anything. What the one moment says is still shown, as what would
have happened if the app had used that price.

For each moment, "needed" is how much worse the trade was when it ran than at that moment. A limit at least that big
lets the swap through; a smaller one refuses it. A refused swap is a missed trade, never money saved: nobody can know
what the price did next. And we replay the trades that really happened. With another limit, other traders might have
acted differently.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext

from .exact import PRECISION, Fill
from .jupiter import REASONS as JUPITER_REASONS
from .jupiter import Route
from .movement import Movement, NoMovement

SETTINGS = (Decimal('0.005'), Decimal('0.01'), Decimal('0.02'), Decimal('0.03'))
MATCH = Decimal('0.000001')  # 0.0001%: a limit this close to a round setting was worked out from that moment's price
ROUND = (Decimal('0.001'), Decimal('0.002'), Decimal('0.003'), *(Decimal(n) / 200 for n in range(1, 101)))
BLOCK, EARLIER = 'block', 'earlier'

REASONS = {
    'route': 'Only for swaps through a single pool.',
    'router': 'Your swap went through a router or a trading app\'s own program other than Jupiter. It checks one limit '
              'for the whole swap, which we cannot read yet, so we do not replay it.',
    'orca': 'Not yet for Orca pools: their price moves in steps, and replaying a trade needs more of the pool than its '
            'record shows.',
    'unknown': 'Your swap used an instruction whose limit we cannot read yet.',
    'not_checked': 'Not replayed: we replay the largest swaps first, and stop after a time limit.',
    'before': 'Not replayed: we could not see the pool as it was before your swap (see "Before your swap").',
    'too_big': 'Not replayed: the pool did not hold enough tokens then for this trade.',
    **JUPITER_REASONS,
}


@dataclass(frozen=True)
class Moment:
    name: str          # BLOCK or EARLIER
    needed: Decimal    # how much worse the trade was when it ran than at this moment. Below 0: better
    setting: Decimal   # the setting that the trader's own limit works out to, from this moment's price


@dataclass(frozen=True)
class Replay:
    moments: tuple[Moment, ...]   # the moments replayed, BLOCK first
    used: str | None              # the moment that the trader's own limit shows their app used, if it does
    seconds: int | None           # how long before the swap the earlier moment was

    @property
    def chosen(self) -> tuple[Moment, ...]:
        return tuple(m for m in self.moments if self.used is None or m.name == self.used)

    @property
    def known(self) -> bool:
        """Whether the results cover the app's price: it was found, or both moments were replayed."""
        return self.used is not None or len(self.moments) == 2

    def result(self, setting: Decimal) -> str:
        """'through', 'refused', 'depends' on which moment the app used, or 'unknown' when only one moment was
        replayed and nothing shows that the app used it."""
        return self.seen(setting) if self.known else 'unknown'

    def seen(self, setting: Decimal) -> str:
        """What the moments replayed say, whether or not they include the app's price."""
        through = {max(m.needed, Decimal(0)) <= setting for m in self.chosen}
        return 'through' if through == {True} else 'refused' if through == {False} else 'depends'


@dataclass(frozen=True)
class NoReplay:
    reason: str

    @property
    def message(self) -> str:
        return REASONS[self.reason]


@dataclass(frozen=True)
class RouteReplay:
    """A swap through Jupiter, replayed exactly: Jupiter's own quote and limit are in its instruction, and a tighter
    limit would only have changed Jupiter's final check (see jupiter.py)."""
    route: Route
    used = 'jupiter'
    known = True
    seconds = None

    def result(self, setting: Decimal) -> str:
        return 'through' if self.route.passes(int(setting * 10_000)) else 'refused'

    seen = result


def outcome(kind: str, forward: bool, amount: int, state: tuple[int, ...]) -> Decimal | None:
    """The fixed trade in a pool holding (tokens, quote), before fees: what the tokens wanted cost, or what the amount
    spent or sold gives. PumpSwap and pump.fun's curve both keep tokens x quote the same."""
    tokens, quote = state
    if kind == 'most':
        return Decimal(quote) * amount / (tokens - amount) if forward and 0 < amount < tokens else None
    if forward:
        return Decimal(tokens) * amount / (quote + amount)
    return Decimal(quote) * amount / (tokens + amount)


def round_setting(setting: Decimal) -> Decimal | None:
    """The round setting that `setting` is, if it is one: 0.1%, 0.2%, 0.3%, then every 0.5% up to 50%. Wider limits are
    left out: a limit of 100% (no limit at all) says nothing about when the app checked the price."""
    nearest = min(ROUND, key=lambda r: abs(r - setting))
    return nearest if abs(nearest - setting) <= MATCH else None


def replay(fill: Fill | None, movement: Movement | NoMovement | None) -> Replay | NoReplay:
    """`fill` is the pool's part of a single pool swap, or None for a route through several pools."""
    if fill is None:
        return NoReplay('route')
    if fill.program == 'Orca':
        return NoReplay('orca')
    if not fill.direct:
        return NoReplay('router')
    if fill.fixed is None or fill.room is None:
        return NoReplay('unknown')
    if not isinstance(movement, Movement):
        looked = isinstance(movement, NoMovement) and movement.reason != 'not_checked'
        return NoReplay('before' if looked else 'not_checked')
    kind, amount = fill.fixed
    moments = []
    with localcontext() as context:
        context.prec = PRECISION
        now = outcome(kind, fill.forward, amount, fill.state_before)
        for name, state in ((BLOCK, movement.block_state), (EARLIER, movement.state)):
            then = outcome(kind, fill.forward, amount, state) if state else None
            if not now or not then:
                continue
            needed = now / then - 1 if kind == 'most' else 1 - now / then
            setting = (1 + needed) * (1 + fill.room) - 1 if kind == 'most' else 1 - (1 - needed) * (1 - fill.room)
            moments.append(Moment(name, needed, setting))
    if not moments:
        return NoReplay('too_big' if movement.state or movement.block_state else 'before')
    matched = [m for m in moments if round_setting(m.setting) is not None]
    used = matched[0].name if len(matched) == 1 else None
    if len(matched) == 2 and abs(matched[0].needed - matched[1].needed) <= MATCH:
        used = BLOCK  # nobody traded in between, so both moments had the same price
    return Replay(tuple(moments), used, movement.seconds)


def replay_swap(fill: Fill | None, movement: Movement | NoMovement | None,
                route: Route | str | None) -> Replay | RouteReplay | NoReplay:
    """A measured swap: through Jupiter, replayed from Jupiter's own check; otherwise as `replay` does."""
    if isinstance(route, Route):
        return RouteReplay(route)
    if isinstance(route, str):
        return NoReplay(route)
    return replay(fill, movement)


__all__ = ['BLOCK', 'EARLIER', 'REASONS', 'SETTINGS', 'Moment', 'NoReplay', 'Replay', 'RouteReplay', 'outcome',
           'replay', 'replay_swap', 'round_setting']
