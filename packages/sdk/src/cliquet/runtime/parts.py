"""The parts of the runtime, wired together: each is given the ones it needs."""

from .arrivals import Arrivals
from .claims import CallerClaims
from .effects import Effects
from .history import History
from .items import Items
from .needs_you import WhatNeedsYou
from .reads import Reads
from .served import ServedApp
from .transactions import CallerTransactions
from .writes import Writes


class Parts:
    """The parts of the runtime of one app, one per concern."""

    def __init__(self, app: ServedApp) -> None:
        self.effects = Effects(app)
        self.items = Items(app)
        self.claims = CallerClaims(app, self.effects, self.items)
        self.needs_you = WhatNeedsYou(app, self.effects, self.items)
        self.writes = Writes(app, self.claims, self.effects, self.items)
        self.arrivals = Arrivals(app, self.items, self.writes)
        self.transactions = CallerTransactions(app, self.claims, self.effects, self.items)
        self.reads = Reads(app, self.claims, self.effects, self.needs_you)
        self.history = History(app, self.reads, self.writes)
