from __future__ import annotations

import re
import voluptuous as vol
from homeassistant.core import HomeAssistant

_THOUSANDS = re.compile(r"[ \u00A0\u202F'`]")  # space, nbsp, thin space, apostrophe, backtick

def parse_decimal_to_float(hass: HomeAssistant, text: str | int | float) -> float:
    """
    Parse a user-entered number respecting common locales.

    Accepted:
      - "1000", "1 000", "1'000", "1.000", "1,000"
      - "1000.25", "1000,25"
      - "1.234.567,89" / "1,234,567.89"
    Rule:
      - If both '.' and ',' occur → the LAST occurrence is the decimal separator.
      - The other becomes thousands and is stripped.
    """
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if not s:
        raise vol.Invalid("invalid_decimal")

    s = _THOUSANDS.sub("", s)  # remove spaces/apostrophes
    # Quick path: only digits
    if s.isdigit():
        return float(int(s))

    dot = s.rfind(".")
    com = s.rfind(",")

    if dot == -1 and com == -1:
        # No separators but not purely digits (e.g. weird char)
        try:
            return float(s)
        except ValueError as exc:
            raise vol.Invalid("invalid_decimal") from exc

    # Determine decimal sep: last of dot/comma
    if dot > com:
        dec = "."
        thou = ","
    else:
        dec = ","
        thou = "."

    s = s.replace(thou, "")
    if dec == ",":
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError as exc:
        raise vol.Invalid("invalid_decimal") from exc
