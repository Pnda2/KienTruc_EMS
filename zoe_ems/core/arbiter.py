"""Operating authority and the only PCS write path."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from uuid import uuid4

from zoe_ems.modbus import Tcp, WriteCancelled, words32

from . import model
from .model import COUNTS, Model, Quality, decode
from .safety import Finding, Safety
from .store import Store

LOG = logging.getLogger(__name__)


class Mode(StrEnum):
    AUTO = "AUTO"
    LOCAL = "LOCAL"
    REMOTE = "REMOTE"
    MAINTENANCE = "MAINTENANCE"


class Action(StrEnum):
    STOP = "STOP"
    START = "START"
    SET_P = "SET_P"
    KEEPALIVE = "KEEPALIVE"


def pcs_write() -> tuple[int, dict]:
    """PCS command block (address, opcode per action) from the device profile (M5)."""
    write = model.PROFILE.components["pcs"].write
    return int(write["address"]), write["codes"]


@dataclass(frozen=True, slots=True)
class Lease:
    source: str
    token: str
    expires: float


@dataclass(frozen=True, slots=True)
class Proposal:
    power: int
    source: str
    lease: str | None
    generation: int
    expires: float
    request_id: str | None = None


class Arbiter:
    def __init__(self, pcs: Tcp, model: Model, safety: Safety, store: Store, limits: dict, saved: dict):
        self._pcs = pcs
        self.model, self.safety, self.store, self.limits = model, safety, store, limits
        self.mode = Mode.MAINTENANCE
        self.lease: Lease | None = None
        self.fault: str | None = saved.get("fault")
        self.nmag = bool(saved.get("nmag"))
        self.generation = 0
        self.arm_token: str | None = None
        self.guard_armed: str | None = None
        self.guard_seen = 0.0
        self.reconciled = False
        self.stop_pending = True
        self.unknown = False
        self.pending: Proposal | None = None
        self.manual: Proposal | None = None
        self.last_result: dict = {}
        self.decision: dict = {}
        self.last_applied: int | None = None
        self.started = False
        self.changed = asyncio.Event()
        self.writer_progress = 0.0
        self.last_write = 0.0
        self.sequence = 0
        self.keepalive_lost = 0
        self.derate_since: float | None = None
        self.pcs_observed_at = 0.0
        self.storage_ready = True
        self.store.on_failure = lambda _: self.trip(Finding("STORAGE_FAILURE"))

    def _state(self) -> dict:
        return {"fault": self.fault, "nmag": self.nmag,
                "recovery": "operator_enable_required" if self.arm_token is None else "enabled_before_restart"}

    def _audit(self, event: str, **details: object) -> None:
        self.store.record(event, details, self._state())

    def _hold(self, renew_authority: bool) -> None:
        self.pending = self.manual = None
        self.arm_token = self.guard_armed = None
        self.reconciled = False
        self.stop_pending = True
        self.derate_since = None
        self.generation += 1
        if renew_authority:
            self.lease = None
        self.changed.set()

    def stop(self, reason: str, *, renew_authority: bool = False) -> None:
        self._hold(renew_authority)
        self._audit("stop_requested", reason=reason)

    def trip(self, finding: Finding) -> None:
        first = self.fault is None
        new_nmag = finding.nmag and not self.nmag
        self.nmag |= finding.nmag
        if first:
            self.fault = finding.reason
            self._hold(renew_authority=True)
            LOG.warning("FAULT %s", self.fault)
        if first or new_nmag:
            self._audit("fault", reason=finding.reason, nmag=self.nmag)

    def evaluate(self, *, missing_ok: bool = False) -> Finding | None:
        image = self.model.image()
        finding = self.safety.inspect(image)
        # Missing data latches a FAULT only when there is something to protect. Stopped, reconciled and
        # not enabled, it just means "not ready": enable() re-inspects and refuses until data is GOOD.
        idle = self.arm_token is None and not self.started and not self.stop_pending and not self.unknown
        if finding and not ((missing_ok or idle) and finding.reason.endswith("_DATA_INVALID")):
            self.trip(finding)
        if self.lease and self.lease.expires <= monotonic():
            self.stop("lease_expired", renew_authority=True)
        if finding is None and self.started and self.arm_token:
            applied = int(image.value("pcs.g4"))
            safe, _, reason = self.safety.clamp(image, applied)
            if safe != applied:
                # The envelope moved under a running setpoint (BMS derate, SOC limit, backflow headroom).
                # L3 clamps at once through the single write path; FAULT only if the PCS stays outside.
                now = monotonic()
                if self.derate_since is None:
                    self.derate_since = now
                    self._derate(safe, applied, reason)
                elif now - self.derate_since > self.limits["derate_grace_s"]:
                    self.trip(Finding("APPLIED_POWER_OUTSIDE_ENVELOPE"))
            else:
                self.derate_since = None
            if safe == applied and image.value("pcs.status") != 1:
                # A sample taken before a START read-back can arrive late.
                status = image.channels["pcs.status"]
                if status.timestamp_monotonic >= self.last_write:
                    self.trip(Finding("PCS_STOPPED_UNEXPECTEDLY"))
        return finding

    def _derate(self, power: int, applied: int, reason: str | None) -> None:
        now = monotonic()
        manual = self.manual if self.manual and self.manual.expires > now else None
        if self.mode == Mode.AUTO:
            proposal = Proposal(power, "AUTO", None, self.generation, now + self.limits["command_ttl_s"])
        elif manual is not None:
            proposal = Proposal(power, manual.source, manual.lease, manual.generation,
                                now + self.limits["command_ttl_s"], manual.request_id)
        else:
            return  # no authority left: the expiry path stops the PCS
        self.pending = proposal
        self.changed.set()
        self._audit("derate", applied_w=applied, approved_w=power, clamp_reason=reason)

    def set_mode(self, mode: Mode) -> None:
        if self.mode != mode:
            self.mode = mode
            self.stop("mode_changed", renew_authority=True)
            self._audit("mode", mode=mode)

    def grant(self, source: str, seconds: float, renew: str | None = None) -> tuple[Lease, bool]:
        """New lease (renew=None) = handover (PCS stops). The holder presenting its valid token only extends it."""
        if self.mode.value != source or self.mode not in (Mode.LOCAL, Mode.REMOTE):
            raise ValueError("source forbidden in current mode")
        if renew is not None:
            # M4: renewing a lease that is no longer ours must not silently hand over (no master
            # may take a lease back by accident); a takeover is an explicit grant without token.
            if not self._authorized(source, renew):
                raise ValueError("lease to renew is no longer valid")
            self.lease = Lease(source, renew, monotonic() + seconds)
            self._audit("lease_renewed", source=source, seconds=seconds)
            return self.lease, True
        self.stop("lease_handover", renew_authority=True)
        self.lease = Lease(source, uuid4().hex, monotonic() + seconds)
        self._audit("lease_granted", source=source, seconds=seconds)
        return self.lease, False

    def reset_fault(self) -> None:
        self._require_safe_stop()
        self.fault, self.nmag = None, False
        self._audit("fault_reset")

    def _require_safe_stop(self) -> None:
        image = self.model.image()
        finding = self.safety.inspect(image)
        if (finding or self.arm_token or not self.reconciled or self.stop_pending or self.unknown or self.store.failed
                or not self.storage_ready
                or image.value("pcs.status") != 0 or image.value("pcs.g4") != 0 or image.value("pcs.g2") != 0
                or image.value("pcs.p_ac") != 0):
            raise ValueError(f"safe stop not established: {finding.reason if finding else 'check PCS and storage'}")

    def enable(self) -> None:
        self._require_safe_stop()
        if self.fault or self.mode == Mode.MAINTENANCE or self.guard_seen + self.limits["guard_timeout_s"] <= monotonic():
            raise ValueError("clear FAULT, choose operating mode and check guard")
        if self.mode in (Mode.LOCAL, Mode.REMOTE) and not self._authorized(self.mode.value, self.lease.token if self.lease else None):
            raise ValueError("active lease required")
        self.arm_token = uuid4().hex
        self._audit("enable")
        self.changed.set()

    def _authorized(self, source: str, token: str | None) -> bool:
        if self.mode == Mode.AUTO:
            return source == "AUTO" and token is None
        if self.mode.value != source or self.mode == Mode.MAINTENANCE:
            return False
        return bool(self.lease and self.lease.source == source and self.lease.token == token
                    and monotonic() < self.lease.expires)

    def _check(self, proposal: Proposal) -> int | None:
        if (not self.arm_token or self.fault or self.store.failed
                or proposal.generation != self.generation or monotonic() >= proposal.expires
                or not self._authorized(proposal.source, proposal.lease)
                or proposal.request_id is not None and (self.manual is None or self.manual.request_id != proposal.request_id)):
            return None
        power, finding, reason = self.safety.clamp(self.model.image(), proposal.power)
        if finding:
            self.trip(finding)
        else:
            self.decision = {"source": proposal.source, "requested_w": proposal.power,
                             "approved_w": power, "clamp_reason": reason}
        return power

    def submit_manual(self, power: int, source: str, token: str, ttl: float) -> None:
        candidate = Proposal(power, source, token, self.generation, monotonic() + ttl)
        if self._check(candidate) is None:
            self._audit("manual_rejected", source=source, requested_w=power)
            raise ValueError("command locked, invalid, or lease denied")
        current = self.manual
        if (current is not None and current.power == power and current.source == source
                and current.lease == token and current.generation == candidate.generation):
            # Same command re-sent by the holder: a keep-alive, extend TTL without a new audit row.
            self.manual = Proposal(power, source, token, current.generation, candidate.expires, current.request_id)
            return
        self.pending = None
        self.manual = Proposal(power, source, token, candidate.generation, candidate.expires, uuid4().hex)
        self._audit("manual_request", source=source, requested_w=power, ttl_s=ttl)

    def offer(self, power: int, manual: Proposal | None) -> None:
        expires = monotonic() + self.limits["command_ttl_s"]
        candidate = (Proposal(power, manual.source, manual.lease, manual.generation,
                              min(expires, manual.expires), manual.request_id)
                     if manual else Proposal(power, "AUTO", None, self.generation, expires))
        if self._check(candidate) is not None:
            self.pending = candidate
            self.changed.set()

    def guard_response(self, token: str | None, *, denied: bool = False) -> None:
        self.guard_seen = monotonic()
        self.guard_armed = token if self.arm_token == token else None
        if denied and self.arm_token is not None:
            self.trip(Finding("GUARD_TRIPPED"))
        self.changed.set()

    async def read_pcs(self) -> dict:
        requested_at = monotonic()
        registers = await self._pcs.read(0, COUNTS["pcs"])
        if requested_at >= self.pcs_observed_at:
            self.pcs_observed_at = requested_at
            self.model.components["pcs"].update(registers, monotonic())
        return {key: value[0] for key, value in decode("pcs", registers).items()}

    async def _execute(self, action: Action, power: int = 0, proposal: Proposal | None = None) -> bool:
        self.sequence = (self.sequence + 1) & 65535
        generation = self.generation
        result: dict = {"action": action, "requested_w": proposal.power if proposal else None, "sent_w": power, "ack": False}

        def allow_send() -> bool:
            if action != Action.STOP:
                finding = self.evaluate()
                if (finding or generation != self.generation or self.stop_pending or self.fault
                        or self.store.failed or self.unknown or not self.arm_token
                        or self.guard_armed != self.arm_token
                        or monotonic() - self.guard_seen >= self.limits["guard_timeout_s"]):
                    return False
                if proposal is not None and self._check(proposal) != power:
                    return False
                if action == Action.KEEPALIVE and self.mode in (Mode.LOCAL, Mode.REMOTE) and self.last_applied:
                    if self.manual is None or self.manual.expires <= monotonic():
                        return False
            self.last_write = monotonic()
            return True

        try:
            address, codes = pcs_write()
            await self._pcs.write_multiple(address, (self.sequence, int(codes[action.value]), *words32(power)),
                                           allow_send)
            result["ack"] = True
            if action == Action.KEEPALIVE:
                return True
            actual = await self.read_pcs()
            result.update(g2=actual["g2"], g4=actual["g4"], actual_w=actual["p_ac"], pcs_status=actual["status"],
                          actual_matches_setpoint=actual["p_ac"] == power)
            expected_status = 0 if action == Action.STOP else 1
            if (actual["command_echo"] != self.sequence or actual["status"] != expected_status
                    or actual["g2"] != power or actual["g4"] != power):
                result["result"] = "COMMAND_FAILED"
                self.unknown = True
                self.trip(Finding("PCS_READBACK_MISMATCH"))
                return False
            result["result"] = "CONFIRMED"
            return True
        except WriteCancelled:
            result["result"] = "DISCARDED_BEFORE_SEND"
            return False
        except (OSError, ValueError) as exc:
            if action == Action.KEEPALIVE:
                # A lost keep-alive changes no setpoint: delivered or not, the PCS state is unchanged.
                # If they keep failing, L1 stops the PCS and L3 trips PCS_STOPPED_UNEXPECTEDLY.
                self.keepalive_lost += 1
                result.update(result="KEEPALIVE_LOST", error=str(exc))
                return False
            result.update(result="UNKNOWN", error=str(exc))
            self.unknown = True
            self.trip(Finding("PCS_COMMAND_UNKNOWN"))
            return False
        finally:
            if action != Action.KEEPALIVE or result.get("result"):
                if result.get("result") != "KEEPALIVE_LOST":
                    self.last_result = result
                stop_result = (generation, result.get("result"))
                if action != Action.STOP or stop_result != getattr(self, "_last_stop_result", None):
                    self._audit("pcs_result", **result)
                if action == Action.STOP:
                    self._last_stop_result = stop_result

    async def _step(self) -> None:
        if self.unknown:
            try:
                await self.read_pcs()
            except (OSError, ValueError):
                return
            self.unknown = False
            self.stop_pending = True
        if self.stop_pending:
            generation = self.generation
            confirmed = await self._execute(Action.STOP)
            if confirmed and generation == self.generation:
                self.started = self.stop_pending = False
                self.reconciled = True
                self.last_applied = 0
            return
        if self.arm_token is None or self.guard_armed != self.arm_token:
            return
        if self.evaluate():
            return
        if self.stop_pending or self.arm_token is None or self.guard_armed != self.arm_token:
            return
        if not self.started:
            generation = self.generation
            if await self._execute(Action.START) and generation == self.generation:
                self.started = True
                self.last_applied = 0
            return
        proposal, self.pending = self.pending, None
        if proposal is not None:
            power = self._check(proposal)
            if power is not None and power != self.last_applied and await self._execute(Action.SET_P, power, proposal):
                self.last_applied = power
            if self.stop_pending:
                return
        if self.mode in (Mode.LOCAL, Mode.REMOTE) and (self.manual is None or self.manual.expires <= monotonic()):
            if self.last_applied:
                self.stop("manual_setpoint_expired")
                return
        if monotonic() - self.last_write >= .3:
            await self._execute(Action.KEEPALIVE)

    async def run(self) -> None:
        while True:
            self.changed.clear()
            self.writer_progress = monotonic()
            await self._step()
            self.writer_progress = monotonic()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=.08)
            except TimeoutError:
                pass
