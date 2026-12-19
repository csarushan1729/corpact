from ..models import CAType
from .base import Check, Handler, PlanError
from .dividend import CashDividendHandler
from .restructuring import (DelistingHandler, MergerHandler, RightsIssueHandler, SpinOffHandler,
                            SymbolChangeHandler)
from .share_events import ShareDistributionHandler

HANDLERS: dict[CAType, Handler] = {}
for _h in (ShareDistributionHandler(), CashDividendHandler(), RightsIssueHandler(), SpinOffHandler(),
           MergerHandler(), SymbolChangeHandler(), DelistingHandler()):
    for _t in _h.types:
        HANDLERS[_t] = _h

assert set(HANDLERS) == set(CAType), "every corporate action type needs a handler"

__all__ = ["HANDLERS", "Handler", "PlanError", "Check"]
