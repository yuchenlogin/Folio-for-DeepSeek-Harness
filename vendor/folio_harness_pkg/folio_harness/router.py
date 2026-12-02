"""Explicit Continue vs. Rebirth vs. Fork router with hysteresis and cold-archive-safe counting."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .store import FolioStore

VALID_ROUTES = ("continue", "rebirth", "fork")


@dataclass(frozen=True)
class RouteDecision:
    route: str
    reason: str
    signals: dict[str, Any]
    hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "reason": self.reason,
            "signals": self.signals,
            "hint": self.hint,
        }


class Router:
    def __init__(
        self,
        store: FolioStore,
        *,
        rebirth_threshold: int = 35,
        fork_threshold: int = 75,
        hysteresis_events: int = 5,
    ):
        self.store = store
        self.rebirth_threshold = rebirth_threshold
        self.fork_threshold = fork_threshold
        self.hysteresis_events = hysteresis_events

    def decide(
        self,
        *,
        session_id: str = "default",
        harness: str = "cli",
        model: str | None = None,
        phase_completed: bool = False,
        user_instruction: str | None = None,
        record: bool = False,
    ) -> RouteDecision:
        signals = self._gather_signals(session_id=session_id, harness=harness, model=model)

        if user_instruction:
            cmd = user_instruction.strip().lower()
            if cmd in ("rebirth", "compact", "handoff", "重生", "压缩", "换窗口"):
                decision = RouteDecision(
                    route="rebirth",
                    reason="Explicit user request to compact and rebirth into a fresh context.",
                    signals=signals,
                    hint="Run `folio rebirth` (or MCP `folio_rebirth`) to commit pkg_vN and hand off cleanly.",
                )
            elif cmd in ("fork", "subagent", "分支", "派生"):
                decision = RouteDecision(
                    route="fork",
                    reason="Explicit user request to fork isolated sub-work.",
                    signals=signals,
                    hint="Spawn a subagent with the current brief and splice its summary back via `folio inject`.",
                )
            else:
                decision = RouteDecision(
                    route="continue",
                    reason="Explicit user instruction to continue in the current context.",
                    signals=signals,
                    hint="Keep working; checkpoint when this phase completes.",
                )
        elif signals["unresolved_conflicts"] > 0:
            pressure = (
                f" (rebirth due at {signals['events_since_rebirth']}/{self.rebirth_threshold} events — resolve conflicts first)"
                if signals["events_since_rebirth"] >= self.rebirth_threshold
                else ""
            )
            decision = RouteDecision(
                route="continue",
                reason=f"{signals['unresolved_conflicts']} injection conflict(s) against Canon await adjudication{pressure}.",
                signals=signals,
                hint="Run `folio review <inj_id> --action resolve|dismiss` or open `folio map` before rebirthing.",
            )
        elif signals["events_since_rebirth"] < self.hysteresis_events and not phase_completed:
            decision = RouteDecision(
                route="continue",
                reason=f"Fresh window ({signals['events_since_rebirth']}/{self.rebirth_threshold} events since last rebirth).",
                signals=signals,
                hint="Window is fresh; keep building.",
            )
        elif phase_completed:
            decision = RouteDecision(
                route="rebirth",
                reason="Phase boundary reached — highest-fidelity moment to compact and rebirth.",
                signals=signals,
                hint="Commit a versioned rebirth package (`folio rebirth`) before starting the next phase.",
            )
        elif signals["events_since_rebirth"] >= self.fork_threshold:
            decision = RouteDecision(
                route="fork",
                reason=f"Window deeply saturated ({signals['events_since_rebirth']} >= {self.fork_threshold} events); fork isolated work or rebirth.",
                signals=signals,
                hint="Commit `folio rebirth` or isolate remaining work into a subagent with `folio inject`.",
            )
        elif signals["events_since_rebirth"] >= self.rebirth_threshold:
            decision = RouteDecision(
                route="rebirth",
                reason=f"Window approaching saturation ({signals['events_since_rebirth']}/{self.rebirth_threshold} events); rebirth recommended.",
                signals=signals,
                hint="Run `folio rebirth` to carry Canon, active Specs, Task, and Taste into a fresh window.",
            )
        else:
            extra = ""
            if signals["harness_switched"]:
                extra = f" Resumed cleanly from {signals['last_harness']}."
            decision = RouteDecision(
                route="continue",
                reason=f"Window healthy ({signals['events_since_rebirth']}/{self.rebirth_threshold} events).{extra}",
                signals=signals,
                hint="Continue working; propose Canon updates only at meaningful decisions.",
            )

        if record:
            self.store.record_route_decision(
                session_id=session_id,
                harness=harness,
                route=decision.route,
                reason=decision.reason,
                signals=decision.signals,
            )
        return decision

    def _gather_signals(
        self,
        *,
        session_id: str,
        harness: str,
        model: str | None,
    ) -> dict[str, Any]:
        last_rebirth = self.store.latest_rebirth()
        anchor_row = self.store.conn.execute(
            "SELECT MAX(rowid_seq) AS s FROM events WHERE event_type = 'rebirth.committed'"
        ).fetchone()
        anchor_seq = anchor_row["s"]

        if anchor_seq is not None:
            events_since = int(
                self.store.conn.execute(
                    "SELECT COUNT(*) AS n FROM events WHERE rowid_seq > ? "
                    "AND event_type NOT LIKE 'hook.session_start%'",
                    (int(anchor_seq),),
                ).fetchone()["n"]
            )
        elif last_rebirth is not None:
            # The rebirth.committed event was cold-archived; anchor on its timestamp!
            events_since = int(
                self.store.conn.execute(
                    "SELECT COUNT(*) AS n FROM events WHERE occurred_at > ? "
                    "AND event_type NOT LIKE 'hook.session_start%'",
                    (last_rebirth["created_at"],),
                ).fetchone()["n"]
            )
        else:
            events_since = int(
                self.store.conn.execute(
                    "SELECT COUNT(*) AS n FROM events WHERE event_type NOT LIKE 'hook.session_start%'"
                ).fetchone()["n"]
            )

        pending_reviews = len(self.store.list_entries(pending_only=True))
        active_injections = self.store.list_injections(active_only=True)
        unresolved_conflicts = sum(len(i["conflicts"]) for i in active_injections)

        last_act = self.store.last_activity()
        last_harness = last_act["harness"] if last_act else None
        harness_switched = bool(last_harness and harness and last_harness != harness and last_harness != "cli")

        return {
            "events_since_rebirth": events_since,
            "rebirth_threshold": self.rebirth_threshold,
            "fork_threshold": self.fork_threshold,
            "pending_reviews": pending_reviews,
            "active_injections": len(active_injections),
            "unresolved_conflicts": unresolved_conflicts,
            "last_rebirth_id": last_rebirth["id"] if last_rebirth else None,
            "last_harness": last_harness,
            "current_harness": harness,
            "current_model": model,
            "harness_switched": harness_switched,
            "session_id": session_id,
        }
