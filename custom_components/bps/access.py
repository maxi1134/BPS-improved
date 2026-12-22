"""Who may change BPS.

The panel and the map card are for every Home Assistant user, so the read
routes stay open to anyone who is logged in. Changing BPS is for administrators
only: the layout and map images, the zone clean-up preview, tracker icons,
tracker tuning, clearing the position history and calibration. Without this
any non-admin account could rewrite the floor plan, or upload a file that Home
Assistant then serves to everyone from /local.

A refusal is a 403 marked with DENIED_HEADER, so the panel can tell "not an
administrator" apart from a dead login (its fetch helper backs off and stops
sending on a plain 401/403).
"""
from __future__ import annotations

from functools import wraps

from aiohttp import web

DENIED_HEADER = "X-BPS-Access"
DENIED_TEXT = "Only Home Assistant administrators can change BPS."


def is_admin(request) -> bool:
    """True when the user behind this request is a Home Assistant admin."""
    user = request.get("hass_user")
    return bool(user is not None and getattr(user, "is_admin", False) is True)


def denied() -> web.Response:
    """403 marked as an access decision, not a bad token."""
    return web.json_response(
        {"error": DENIED_TEXT}, status=403, headers={DENIED_HEADER: "denied"}
    )


def admin_only(handler):
    """Refuse a view method to anyone who is not a Home Assistant admin.

    Checked before the body is read, so a refused request changes nothing and
    costs nothing.
    """

    @wraps(handler)
    async def wrapper(self, request, *args, **kwargs):
        if not is_admin(request):
            return denied()
        return await handler(self, request, *args, **kwargs)

    wrapper.bps_admin_only = True
    return wrapper
