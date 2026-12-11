"""What the dashboard may ask the desk to do, and the stream it asks on.

The dashboard cannot act. It publishes one of these onto an external message
stream and stops; an actor inside the node receives it, validates it and
decides. ADR 0007 has the reasoning and the four-part recipe that makes the
stream work at all.

**No `from __future__ import annotations` in this file.** `customdataclass`
resolves the annotations itself and cannot read them as strings - with the
import present it raises "Unsupported custom data annotation: 'str'" on a
field that is plainly supported.
"""

from nautilus_trader.core.data import Data
from nautilus_trader.model.custom import customdataclass
from nautilus_trader.model.identifiers import ClientId

#: The Redis stream the dashboard writes to and the node reads.
STREAM = "control"

#: The client id that registers the intent type for external streaming. A data
#: command naming it is what calls `add_streaming_type` - see ADR 0007 for why
#: nothing arrives without this exact piece.
CLIENT = ClientId("CONTROL")

#: What the desk will act on. Anything else is refused by name rather than
#: ignored, so an intent from a newer dashboard against an older desk says so.
ACTIONS = ("pause", "resume")


@customdataclass
class ControlIntent(Data):
    """One request from the dashboard. **A request, not a command.**

    The node decides whether to honour it, and the fields are deliberately
    thin: an action and what it applies to. Anything richer belongs in a
    configuration the node already validates, because an intent that carries
    its own parameters is a way to apply an unvalidated configuration live -
    which is what preflight exists to stop.
    """

    action: str = ""
    #: The rule this applies to, as `TRADING_STRATEGIES` names it.
    rule: str = ""
    #: Who asked, for the record. Not a credential and not trusted.
    actor: str = ""
