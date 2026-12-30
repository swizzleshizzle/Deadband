"""Turn a symbol typed by hand into the instrument an import would mint."""

from __future__ import annotations

import re

from importers.fidelity import parse_option_symbol
from ledger.types import AssetClass, Instrument

# OCC spells a strike as eight digits of thousandths; Fidelity prints it plainly.
_OCC_RE = re.compile(r"^(?P<contract>[A-Z]+\d{6}[CP])(?P<strike>\d{8})$")


def typed_instrument(symbol: str) -> Instrument:
    """The option or share that `symbol` names. Raises ValueError if unreadable.

    An option typed by hand used to be stored as a share: counted 100 times too
    small, and as a second position beside the imported one. So the usual
    spellings all reduce to Fidelity's own, and anything that looks like an
    attempt at an option but cannot be read is refused, never guessed."""
    text = symbol.strip().upper()
    if not text:
        raise ValueError("must not be blank")

    compact = "".join(text.split()).removeprefix("-")
    if occ := _OCC_RE.match(compact):
        compact = f"{occ['contract']}{int(occ['strike'][:5])}.{occ['strike'][5:]}"
    if "." in compact and re.search(r"\d{6}[CP]\d+\.\d+$", compact):
        compact = compact.rstrip("0").rstrip(".")
    option = parse_option_symbol(f"-{compact}")
    if option is not None:
        return option

    if text.startswith("-") or " " in text or re.search(r"\d{6}[CP]\d", text):
        raise ValueError(
            f"{symbol.strip()!r} is not a symbol Deadband can read. Type an option "
            "like -SPY261120C500 (ticker, expiry as YYMMDD, C or P, strike)"
        )
    return Instrument(id=None, asset_class=AssetClass.EQUITY, symbol=text, quote_currency="USD")
