"""Which address your Tiiny is reached at: its usual one, or its Tailscale one when the usual one doesn't answer.

Once remote access is on, the panel remembers your Tiiny's Tailscale address (tailnet.py). When the Tiiny doesn't answer
at its usual address, because you're away or it moved to another cable or network, requests go to the Tailscale address,
and back to the usual one as soon as that works again. Everything in the panel gets the address from
DeviceConn.resolve(), so chat, Studio, routines and the gateway for other apps all follow.

The API key travels over plain HTTP, so it must only ever reach your own Tiiny:
  - before an address is used, the panel asks who answers there, without the key, and compares the serial number and
    device id with the ones it remembers;
  - Tailscale's addresses (100.64.0.0/10) are also used by some internet providers, so the Tailscale address only counts
    while this computer's own address towards it is a Tailscale address too;
  - to an address where something else answers (192.168.1.50 can be a printer in a hotel's network), or nobody, nothing
    is sent.

None of this happens while no Tailscale address is known: the usual address is then used as it always was.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import queue
import socket
import threading
import time

NETWORKS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))   # Tailscale's addresses
TIINY_PORT, DISCOVERY = 80, 39218
GOOD_FOR = 20     # seconds a choice is used before the panel asks again; its sampler asks every 5, so requests hardly wait
USUAL_AGAIN = 30  # while on Tailscale: how often the usual address is asked, unless this computer changes networks
CONNECT_WAIT = 8  # seconds to connect, before the panel looks where the Tiiny is now
CONNECT_MOST = 20  # and where it can only be in one place: a Tiiny that's there has answered by then
USUAL_WAIT, AWAY_WAIT = 1.5, 5.0   # seconds to answer "who are you?" (the first contact over Tailscale can be slow)
BUSY_FOR = 60     # a Tiiny that was there a moment ago and is now too busy to answer that in time stays in use this long


def in_tailnet(address) -> bool:
    try:
        ip = ipaddress.ip_address(str(address or "").split("%")[0])
    except ValueError:
        return False
    return any(ip.version == net.version and ip in net for net in NETWORKS)


def own_address(target: str) -> str:
    """This computer's own address on its way to `target`, "" when there is no way. Nothing is sent, and no name is
    looked up: for a host name it's the address on the way out."""
    try:
        ip = ipaddress.ip_address(str(target or "").split("%")[0])
    except ValueError:
        ip, target = ipaddress.ip_address("192.0.2.1"), "192.0.2.1"
    try:
        with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 9))
            return s.getsockname()[0]
    except (OSError, ValueError):
        return ""


SLOW = {"slow": True}


def _ask(address, port, path, wait, method="GET", host="", body=None, conns=None):
    """One question without the key: the JSON object that came back, {} for any other answer, {"slow": True} when
    someone is there but hasn't answered in time, None for nobody."""
    conn = http.client.HTTPConnection(address, port, timeout=wait)
    if conns is not None:
        conns.append(conn)
    headers = {"Accept": "application/json"}
    if host:
        headers["Host"] = host
    if body is not None:
        headers["Content-Type"] = "application/json"
    there = False
    try:
        conn.connect()
        there = True
        conn.request(method, path, body=body, headers=headers)
        raw = conn.getresponse().read(200_000)
    except (socket.timeout, TimeoutError):
        return dict(SLOW) if there else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def who_answers(address, port=TIINY_PORT, wait=USUAL_WAIT):
    """Who answers at an address, asked without the key: {"id", "serial"} (one of them may be empty) when it says who it
    is, {"unsure": True} for a Tiiny that doesn't say which one, {"slow": True} for someone who hasn't answered in time,
    {} for anything else that answers, None for nobody."""
    answers, conns, asked, said = queue.Queue(), [], 0, []
    start = time.monotonic()

    def ask(p, path, **more):
        nonlocal asked
        asked += 1
        threading.Thread(target=lambda: answers.put(_ask(address, p, path, wait, conns=conns, **more)), daemon=True).start()

    def listen(until):
        """The answers that come in until then, as long as one is still missing."""
        while len(said) < asked:
            try:
                said.append(answers.get(timeout=max(0.01, start + until - time.monotonic())))
            except queue.Empty:
                return
            yield said[-1] or {}

    def who(replies):
        for a in replies:
            known = {"id": str(a.get("device_id") or ""), "serial": str(a.get("serial_number") or a.get("sn") or "")}
            if known["id"] or known["serial"]:
                return known
        return None

    try:
        ask(DISCOVERY, "/device.json")   # it says both, also while the Tiiny is locked: usually all that's asked
        found = who(listen(0.4))
        if not found:
            ask(port, "/api/v1/sys/device_info")   # that other port may not be open on the way here
            found = who(listen(wait * 2))
        if found:
            return found
        if not any(a is not None and a != SLOW for a in said):
            return dict(SLOW) if len(said) < asked or SLOW in said else None
        ask(port, "/api/v1/connect", method="POST", host="auth.api.tiiny.local", body=b"{}")
        return {"unsure": True} if any("data_state" in a for a in listen(wait * 4)) else {}
    finally:
        for c in conns:   # whoever is still talking gets hung up on
            try:
                c.sock.shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError):
                pass


def why(hold, usual, away="") -> str:
    """Why nothing is sent now, for people. `away` is the Tailscale address, if this computer could use it."""
    help_ = ("It doesn't answer over Tailscale either." if away and in_tailnet(own_address(away)) else
             "Away from home? Turn on Tailscale on this computer, and the panel reaches your Tiiny that way.")
    if hold == "other":
        return f"Something else answers at {usual}, your Tiiny's usual address, so the panel sent nothing there. {help_}"
    if hold == "slow":
        return (f"Something answers at {usual}, your Tiiny's usual address, but doesn't say in time whether it is your Tiiny, "
                f"so the panel sends it nothing. {help_}")
    if hold == "unsure":
        return (f"A Tiiny answers at {usual} but doesn't say yet which one it is; it may still be starting. The panel asks again "
                "every few seconds and sends it nothing until then.")
    return f"Your Tiiny doesn't answer at {usual}. {help_}"


class Route:
    """Picks the address for DeviceConn.resolve(), and keeps what the panel knows about the Tailscale one."""

    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.asking = threading.Lock()   # one round of questions at a time; the others wait for its answer
        self.choice = None

    # -- what the panel remembers about your Tiiny -------------------------------------------------------------------
    def known(self, usual) -> str:
        """The Tailscale address of the Tiiny whose usual address this is, "" when none is known."""
        away = self.settings.get("tailscale_address")
        return away if away and away != usual and self.settings.get("tailscale_home") == usual else ""

    def keep(self, usual, away, who=None):
        """Remember the Tailscale address that goes with a usual address, or forget it (away = "")."""
        who = who or {}
        if away and not (who.get("id") or who.get("serial")):
            return   # without knowing who your Tiiny is, the panel couldn't tell it from a stranger
        new = {"tailscale_address": away, "tailscale_home": usual if away else "",
               "tailscale_id": who.get("id", "") if away else "", "tailscale_serial": who.get("serial", "") if away else ""}
        if any(self.settings.get(k) != v for k, v in new.items()):
            self.settings.update(new)
            with self.lock:
                self.choice = None

    def is_mine(self, who) -> bool:
        """Is this the Tiiny the panel remembers? Its id or its serial number says so (a stranger knows neither)."""
        who = who or {}
        return any(who.get(k) and who[k] == self.settings.get(name) for k, name in (("id", "tailscale_id"), ("serial", "tailscale_serial")))

    # -- choosing ----------------------------------------------------------------------------------------------------
    def pick(self, usual, port, good_for=None) -> dict:
        """Where requests go now: {"address", "port", "via", "hold"}. via is "" (nothing to choose from), "usual" or
        "tailscale". On hold nothing may be sent (see why): "silent" (nobody answers), "other" (something else does),
        "slow" (someone who doesn't say who they are in time), or "unsure" (a Tiiny that doesn't say yet which one it is:
        it may be starting)."""
        away = self.known(usual)
        if not away or not self.settings.get("tailscale_auto"):
            return {"address": usual, "port": port, "via": "", "hold": ""}
        here = own_address(usual)
        found = self._recent(usual, port, away, here, GOOD_FOR if good_for is None else good_for)
        if not found:
            asked = time.monotonic()
            with self.asking:
                found = self._recent(usual, port, away, here, GOOD_FOR)
                if not found or found["done"] < asked:   # (someone else may have asked just now)
                    found = self._look(usual, port, away, here)
                    with self.lock:
                        self.choice = found
        return {k: found[k] for k in ("address", "port", "via", "hold")}

    def _recent(self, usual, port, away, here, good_for):
        """The last choice, unless it's old (time.time() also counts the time this computer slept, also in the middle
        of asking) or this computer is now on another network."""
        with self.lock:
            c = self.choice
        if not c or (c["usual"], c["usual_port"], c["away"], c["here"]) != (usual, port, away, here):
            return None
        return c if 0 <= time.time() - c["at"] < good_for else None

    def again(self, at) -> bool:
        """Connecting there failed, and nothing was sent yet: look where the Tiiny is now. True when that's elsewhere."""
        with self.lock:
            c = self.choice
        if not c:
            return False
        now = self.pick(c["usual"], c["usual_port"], good_for=0)
        return not now["hold"] and now["address"] != at["address"]

    def _look(self, usual, port, away, here) -> dict:
        with self.lock:
            last = self.choice
        now = time.time()
        out = {"address": usual, "port": port, "via": "usual", "hold": "",
               "usual": usual, "usual_port": port, "away": away, "here": here, "at": now, "usual_asked": now, "sure": now}
        same = bool(last) and not last["hold"] and (last["usual"], last["away"], last["here"]) == (usual, away, here)   # still the same network

        def over_tailscale():
            if not in_tailnet(own_address(away)) or not self.is_mine(who_answers(away, TIINY_PORT, AWAY_WAIT)):
                return False
            out.update(address=away, port=TIINY_PORT, via="tailscale")
            return True

        if same and last["via"] == "tailscale" and 0 <= now - last["usual_asked"] < USUAL_AGAIN and over_tailscale():
            out["usual_asked"] = last["usual_asked"]   # still away: whatever is at the usual address here is left alone
        else:
            who = who_answers(usual, port, USUAL_WAIT)
            if not self.is_mine(who) and not over_tailscale():
                if who and who.get("slow") and same and last["via"] == "usual" and 0 <= now - last["sure"] < BUSY_FOR:
                    out["sure"] = last["sure"]   # it was yours a moment ago: busy, so requests wait for it as they always did
                else:
                    out["hold"] = "silent" if who is None else next((k for k in ("slow", "unsure") if who.get(k)), "other")
        out["done"] = time.monotonic()
        return out
