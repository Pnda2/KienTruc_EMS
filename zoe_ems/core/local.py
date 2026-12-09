"""Local operator commands.

Authorization
- No "token" field: socket access is the authorization (CLI on the gateway, as in Phase 1).
- "token" field present (the Web always sends one, M2): the configapi session must hold the role
  of CONTROL_ROLES; the audit record names the user.
- "origin" field (M3, northbound adapters on the gateway: "cloud", later "station"): only
  ORIGIN_ACTIONS, only with source REMOTE, and revoke only a REMOTE lease. Mode, Enable and Reset
  stay local: the site operator decides when the cloud may command (mode REMOTE).
"""
from __future__ import annotations

import asyncio
import math

from zoe_ems.ipc import peer_uid, receive, send

from .arbiter import Arbiter, Mode


def numeric(request: dict, key: str, low: float, high: float) -> float:
    value = request.get(key)
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"{key} must be in [{low}, {high}]")
    return value


# STOP needs no role: anyone who can reach the console may stop (fail-safe).
CONTROL_ROLES = {"status": "viewer", "events": "viewer", "mode": "operator", "grant": "operator",
                 "revoke": "operator", "set": "operator", "schedule": "operator", "reset": "operator",
                 "enable": "operator"}

ORIGINS = {"cloud", "station"}
ORIGIN_ACTIONS = {"status", "events", "stop", "grant", "set", "revoke"}


class LocalApi:
    def __init__(self, arbiter: Arbiter, status, events=None, set_schedule=None, configapi=None, updateapi=None):
        self.arbiter, self.status = arbiter, status
        self.configapi = configapi
        self.updateapi = updateapi
        self.set_schedule = set_schedule
        self.events = events or (lambda: {"schedule": [], "events": []})
        self.clients = 0
        self.on_unit_failed = None
        self.mutations = asyncio.Lock()

    async def dispatch(self, request: dict, actor: int) -> dict:
        action = request.get("action")
        arbiter = self.arbiter
        who = {"uid": actor}
        if "origin" in request:
            origin = request["origin"]
            if origin not in ORIGINS or action not in ORIGIN_ACTIONS or "token" in request:
                raise ValueError("action not allowed for this origin")
            if action in ("grant", "set") and request.get("source") != "REMOTE":
                raise ValueError("remote origin must use source REMOTE")
            if action == "revoke" and (arbiter.lease is None or arbiter.lease.source != "REMOTE"):
                raise ValueError("remote origin can only revoke a REMOTE lease")
            who["origin"] = origin
        if "token" in request and action in CONTROL_ROLES:
            if self.configapi is None:
                raise ValueError("login required")
            who["user"], _ = self.configapi.check(request["token"], CONTROL_ROLES[action])
        if action == "unit_failed":  # M7: zoe-ems-failed@<unit> runs as root
            if actor != 0 or "origin" in request or "token" in request:
                raise ValueError("unit_failed is reserved for systemd (root)")
            unit, result = str(request.get("unit", ""))[:64], str(request.get("result", ""))[:32]
            arbiter._audit("unit_failed", unit=unit, result=result)
            if self.on_unit_failed is not None:
                self.on_unit_failed(unit, result)
            return {}
        if action == "status":
            return self.status()
        if action == "events":
            return self.events()
        if action == "stop":
            arbiter.stop("operator_stop")
            arbiter._audit("operator", action=action, **who)
            return {}
        if self.updateapi is not None and action in self.updateapi.ACTIONS:
            if "origin" in request:
                raise ValueError("action not allowed for this origin")
            return await self.updateapi.handle(action, request)
        if self.configapi is not None and action in self.configapi.ACTIONS:
            async with self.mutations:
                return await self.configapi.handle(action, request, actor)
        async with self.mutations:
            result = {}
            if action == "mode":
                arbiter.set_mode(Mode(request.get("mode")))
            elif action == "grant":
                source = request.get("source")
                if source not in ("LOCAL", "REMOTE"):
                    raise ValueError("invalid lease source")
                renew = request.get("lease")
                if renew is not None and not isinstance(renew, str):
                    raise ValueError("invalid lease token")
                lease, renewed = arbiter.grant(source, numeric(request, "seconds", 1, arbiter.limits["lease_max_s"]), renew)
                result = {"lease": lease.token, "expires_monotonic": lease.expires, "renewed": renewed}
            elif action == "revoke":
                arbiter.stop("lease_revoked", renew_authority=True)
            elif action == "set":
                power = numeric(request, "power_w", -2_000_000, 2_000_000)
                token, source = request.get("lease"), request.get("source")
                if type(power) is not int or not isinstance(token, str) or source not in ("LOCAL", "REMOTE"):
                    raise ValueError("integer power, local/remote source and lease required")
                arbiter.submit_manual(power, source, token, numeric(request, "ttl", .1, arbiter.limits["manual_ttl_max_s"]))
            elif action == "schedule":
                if self.set_schedule is None:
                    raise ValueError("unknown action")
                self.set_schedule(request.get("windows"), actor)
            elif action == "reset":
                arbiter.reset_fault()
            elif action == "enable":
                if self.configapi is not None and self.configapi.apply_pending is not None:
                    raise ValueError("config apply pending: Core restarts with the new version")
                generation = arbiter.generation
                arbiter._audit("enable_requested", **who)
                await arbiter.store.pending.join()
                if generation != arbiter.generation:
                    raise ValueError("authority changed during enable")
                arbiter.enable()
            else:
                raise ValueError("unknown action")
            arbiter._audit("operator", action=action, **who)
            if action in ("enable", "reset"):
                await arbiter.store.pending.join()
                if arbiter.store.failed:
                    raise ValueError("storage failed")
            return result

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.clients >= 8:
            writer.close()
            return
        self.clients += 1
        try:
            try:
                request = await receive(reader, 1)
                async with asyncio.timeout(3):
                    response = await self.dispatch(request, peer_uid(writer))
                await send(writer, {"ok": True, **response}, .5)
            except (ValueError, KeyError, TypeError, TimeoutError) as exc:
                await send(writer, {"ok": False, "error": str(exc) or type(exc).__name__}, .5)
        except (OSError, EOFError):
            pass
        finally:
            self.clients -= 1
            writer.close()
