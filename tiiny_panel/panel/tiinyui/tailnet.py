"""Tailscale on your Tiiny: signing it in, remote access on and off, and the addresses it then has.

TiinyOS has brought Tailscale along since service 0.1.60, and Tiiny announced it with 0.1.64. The panel offers it from
0.1.62, the oldest version it was tried on. Tiiny doesn't document these requests (core service, with the API key):
  GET  /api/v1/sys/tailscale                        signed in? on? the addresses, and the sign-in that's under way
  POST /api/v1/sys/tailscale/login                  {"return_login_url": true}: a sign-in, with a link to Tailscale's page
  POST /api/v1/sys/tailscale/operations/ID/cancel   give up that sign-in
  POST /api/v1/sys/tailscale/enable, /disable       remote access on, off
  POST /api/v1/sys/tailscale/logout
Asked over Tailscale itself, switching off and signing out want {"confirmed": true}: they cut the connection they came by.

You sign in on Tailscale's own page; the panel never sees that login. Which address the panel then uses is route.py's
business; watch() keeps it up to date, also when remote access was switched on or off somewhere else.
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse

from . import device, firmware
from .common import BadRequest, DeviceError, error_message
from .route import in_tailnet, own_address, who_answers

BASE = "/api/v1/sys/tailscale"
OLDEST = "0.1.62"
LOGIN_PAGE = "https://login.tailscale.com/"   # the only place a sign-in link may lead to
OVER = ("completed", "succeeded", "failed", "timeout", "cancelled", "canceled")   # a change that's finished. In any other
#        state it's still going on: "running", "waiting_for_login", "cancelling", or one a later TiinyOS may add
LEARN_EVERY = 600     # how often the Tiiny is asked for its Tailscale state when nobody looks at the Network page...
LEARN_AGAIN = 60      # ...after it couldn't be reached
LEARN_NONE = 3600     # ...when it has no Tailscale
ACTIONS = {"login": "/login", "on": "/enable", "off": "/disable", "logout": "/logout"}

_LEARNED = {"next": 0.0, "usual": None}
_LOCK = threading.Lock()


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _texts(v) -> list:
    return [x for x in v if isinstance(x, str) and x] if isinstance(v, list) else []


def _code(data) -> str:
    """The device's error code: at the top, or inside "detail" or "error"."""
    data = _dict(data)
    for d in (data, _dict(data.get("detail")), _dict(data.get("error"))):
        if isinstance(d.get("code"), str):
            return d["code"]
    return ""


def _said(data, text, status) -> str:
    """The device's own words for an error."""
    detail = _dict(_dict(data).get("detail"))
    return str(detail.get("message") or "") or error_message(data, text, status)


def _call(info, method, path="", body=None, timeout=15):
    status, data, text = device.call(info, "core", method, BASE + path, body=body, timeout=timeout)
    if status == 401:
        raise DeviceError("Your Tiiny didn't accept the API key. Log in again under Account.")
    return status, data, text


def _operation(op):
    op = _dict(op)
    if not op:
        return None
    state = str(op.get("state") or "").lower()
    active = bool(state) and state not in OVER
    url = op.get("login_url") if active and isinstance(op.get("login_url"), str) else ""
    return {"id": str(op.get("operation_id") or "")[:80], "type": str(op.get("type") or "")[:40], "state": state,
            "active": active, "url": url if url.startswith(LOGIN_PAGE) else "",
            "odd_url": bool(url) and not url.startswith(LOGIN_PAGE), "error": str(op.get("error") or "")[:400]}


def status(info) -> dict:
    """What the Tiiny says about its Tailscale. {"supported": False} when it has none. Raises DeviceError when it can't
    be reached or can't say."""
    code, data, text = _call(info, "GET")
    if code == 404:
        return {"supported": False}
    if not 200 <= code < 300 or not isinstance(data, dict):
        raise DeviceError(_said(data, text, code))
    account, me = _dict(data.get("account")), _dict(data.get("self"))
    v4 = [a for a in _texts(data.get("ipv4")) if in_tailnet(a)]
    v6 = [a for a in _texts(data.get("ipv6")) if in_tailnet(a)]
    given = _dict(data.get("api_base_urls"))
    urls = {}
    if v4:
        for name, tail in (("openai", "/v1"), ("anthropic", ""), ("ollama", "")):
            u = given.get(name)
            urls[name] = u if isinstance(u, str) and re.match(r"^https?://[^\s/]+", u) else f"http://{v4[0]}{tail}"
    return {
        "supported": True,
        "signed_in": bool(data.get("authenticated")),
        "on": bool(data.get("enabled")),
        "account": str(account.get("login_name") or account.get("display_name") or ""),
        "name": str(me.get("dns_name") or "").split(".")[0] or str(me.get("hostname") or data.get("device_name") or ""),   # as Tailscale's own list calls it
        "ipv4": v4, "ipv6": v6, "urls": urls,
        "over_tailscale": bool(data.get("via_tailscale")),
        "approval": data.get("backend_state") == "NeedsMachineAuth",   # signed in, but the network lets new devices in by hand
        "operation": _operation(data.get("operation")),
    }


def _under_way(info) -> bool:
    try:
        return bool((status(info).get("operation") or {}).get("active"))
    except DeviceError:
        return False


def networks(info) -> list:
    """The Tiiny's network connections besides its USB cable ("wlan0", ...), or None when it didn't say. With none it
    has no internet, so it can't reach Tailscale."""
    r = device.device_json(info, "discovery", "GET", "/device.json", timeout=5)
    found = _dict(r.get("json")).get("ipv4_addresses")
    if not isinstance(found, list):
        return None
    names = [str(_dict(a).get("interface") or "") for a in found if _dict(a).get("address")]
    return [n for n in names if n and not re.match(r"^(usb|lo|docker|br-|veth|tailscale)", n)]


def overview(devconn) -> dict:
    """Everything the Tailscale card shows: the Tiiny's side, and this computer's."""
    info = devconn.resolve()
    out = status(info)
    version = firmware.current_version(info)
    out["version"], out["needs"] = version, OLDEST
    if out["supported"] and firmware.older(version, OLDEST):
        out = {"supported": False, "version": version, "needs": OLDEST}
    if not out["supported"]:
        return out
    remember(devconn, info, out)
    if not out["signed_in"]:
        nets = networks(info)
        out["no_network"] = nets is not None and not nets
    out.update(this_side(devconn))
    return out


def this_side(devconn) -> dict:
    """What the card shows about this computer: also when the Tiiny can't be reached."""
    info = devconn.resolve()
    away = devconn.route.known(info["usual"])
    return {"auto": bool(devconn.settings.get("tailscale_auto")), "known": bool(away), "via": info["via"],
            "usual": info["usual"], "here": running_here(away)}


def running_here(away="") -> bool:
    """Does Tailscale run on the computer the panel runs on? (Its own page, 100.100.100.100, is always on that route.)"""
    return in_tailnet(own_address(away or "100.100.100.100"))


def reach(devconn) -> dict:
    """Would it work from here? Asks the Tiiny's Tailscale address who it is, whatever address is in use now."""
    away = devconn.route.known(devconn.place()["usual"])
    here = running_here(away)
    return {"here": here, "works": bool(away and here and devconn.route.is_mine(who_answers(away, wait=3)))}


def remember(devconn, info, st):
    """Keep the Tiiny's Tailscale address while remote access is on, and forget it when it's off (see route.py)."""
    route, usual = devconn.route, info.get("usual") or ""
    away = st["ipv4"][0] if st.get("signed_in") and st.get("on") and st.get("ipv4") else ""
    if usual and away != usual and away != route.known(usual):   # (you can also make the Tailscale address its usual one)
        route.keep(usual, away, who_answers(info["address"], info["port"]) if away else None)


def act(devconn, action, *, confirmed=False, operation="") -> dict:
    """Sign in ("login"), "cancel" that, switch remote access "on" or "off", or "logout". Returns {"ok": True}, or
    {"confirm": True} when the Tiiny wants to know first that it's fine to cut the connection this came by."""
    info = devconn.resolve()
    if action == "cancel":
        if not re.fullmatch(r"[\w.:-]{1,80}", str(operation or "")):
            raise BadRequest("That sign-in is over already.")
        path, body = f"/operations/{urllib.parse.quote(operation)}/cancel", {"confirmed": bool(confirmed)}
    elif action in ACTIONS:
        path = ACTIONS[action]
        body = {"return_login_url": True} if action == "login" else {"confirmed": bool(confirmed)} if action in ("off", "logout") else {}
    else:
        raise BadRequest("Unknown Tailscale action.")
    code, data, text = _call(info, "POST", path, body, timeout=40)
    why = _code(data)
    if code == 409 and why == "remote_disconnect_confirmation_required":
        return {"confirm": True}
    if action == "cancel" and why in ("operation_not_found", "operation_not_cancellable"):
        return {"ok": True}   # it has just finished by itself
    if code == 409 and why == "tailscale_busy":
        if action == "login" and _under_way(info):
            return {"ok": True}   # pressed twice, or in another window: the card shows the sign-in that's under way
        raise BadRequest("Your Tiiny is still busy with the last change to Tailscale. Try again in a moment.")
    if code == 404 and not why:
        raise BadRequest(f"Your Tiiny has no Tailscale. It comes with TiinyOS service {OLDEST}: update it under System → Firmware.")
    if not 200 <= code < 300:
        raise BadRequest(_said(data, text, code))
    with _LOCK:
        _LEARNED["next"] = 0.0   # look again soon: the address to remember may have changed
    if action in ("off", "logout"):
        devconn.route.keep(info.get("usual") or "", "")
    return {"ok": True}


def watch(devconn):
    """Called by the panel's sampler every few seconds: keeps the choice of address fresh, so that requests don't have to
    wait for it, and now and then asks the Tiiny whether its Tailscale address has changed."""
    p = devconn.place()
    usual = p["usual"]
    if not usual:
        return
    devconn.route.pick(usual, p["usual_port"], good_for=0)   # (asks nobody while no Tailscale address is known)
    now = time.time()
    with _LOCK:
        if _LEARNED["usual"] == usual and 0 < _LEARNED["next"] - now < LEARN_NONE + 1:
            return
        _LEARNED.update(usual=usual, next=now + LEARN_AGAIN)
    info = devconn.resolve()
    if not info["key"] or info["hold"]:
        return
    try:
        st = status(info)
    except DeviceError:
        return
    if st["supported"]:
        remember(devconn, info, st)
    with _LOCK:
        _LEARNED["next"] = now + (LEARN_EVERY if st["supported"] else LEARN_NONE)
