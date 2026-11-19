"""Append-only bitemporal evidence store (PRD §3, plan S3).

Envelope: id, type, recorded_at (when we learned it), effective_at (when it
happened per the source), producer, schema_version, explicit links. Both
timestamps UTC. Nothing overwrites history: corrections append a record with
`supersedes: <id>`; readers resolve the latest non-superseded record per
(type, subject). UPDATE/DELETE are blocked at the database level.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ..clock import now_utc, parse_utc, to_utc_iso
from .schemas import (
    DECISION_TRANSITIONS,
    ORDER_TRANSITIONS,
    RECORD_TYPES,
    SCHEMA_VERSION,
    TRADE_TRANSITIONS,
    SchemaError,
    validate_state_transition,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    id             TEXT NOT NULL UNIQUE,
    type           TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    effective_at   TEXT NOT NULL,
    producer       TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    supersedes     TEXT,
    subject        TEXT,
    payload        TEXT NOT NULL,
    links          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_type_subject ON records(type, subject);
CREATE INDEX IF NOT EXISTS idx_records_supersedes ON records(supersedes);
CREATE INDEX IF NOT EXISTS idx_records_recorded_at ON records(recorded_at);
CREATE INDEX IF NOT EXISTS idx_records_effective_at ON records(effective_at);

-- Append-only is enforced by the database, not by convention.
CREATE TRIGGER IF NOT EXISTS records_no_update
BEFORE UPDATE ON records
BEGIN SELECT RAISE(ABORT, 'evidence store is append-only: no updates'); END;
CREATE TRIGGER IF NOT EXISTS records_no_delete
BEFORE DELETE ON records
BEGIN SELECT RAISE(ABORT, 'evidence store is append-only: no deletes'); END;
"""


@dataclass(frozen=True)
class Record:
    id: str
    type: str
    recorded_at: datetime
    effective_at: datetime
    producer: str
    schema_version: int
    supersedes: str | None
    subject: str | None
    payload: dict[str, Any]
    links: list[dict[str, str]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "recorded_at": to_utc_iso(self.recorded_at),
            "effective_at": to_utc_iso(self.effective_at),
            "producer": self.producer,
            "schema_version": self.schema_version,
            "supersedes": self.supersedes,
            "subject": self.subject,
            "payload": self.payload,
            "links": self.links,
        }


class StoreError(Exception):
    pass


class EvidenceStore:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")  # write-ahead intents must flush (§10.1)
        # REPLACE's conflict-delete skips delete triggers unless recursive_triggers
        # is ON; the authorizer additionally denies the delete outright.
        self._db.execute("PRAGMA recursive_triggers=ON")
        self._db.set_authorizer(self._authorize)

    @staticmethod
    def _authorize(action: int, arg1: str | None, arg2: str | None,
                   dbname: str | None, source: str | None) -> int:
        if action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) and arg1 == "records":
            return sqlite3.SQLITE_DENY
        if action in (sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TRIGGER,
                      sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_ALTER_TABLE):
            # ALTER_TABLE passes the table name as arg2; drops pass it as arg1
            for name in (arg1, arg2):
                if name and name.startswith(("records", "idx_records")):
                    return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def close(self) -> None:
        self._db.close()

    # -- append ---------------------------------------------------------------

    def append(
        self,
        type: str,
        payload: dict[str, Any],
        *,
        producer: str,
        effective_at: datetime | None = None,
        recorded_at: datetime | None = None,
        subject: str | None = None,
        supersedes: str | None = None,
        links: Iterable[dict[str, str]] | None = None,
        schema_version: int = SCHEMA_VERSION,
        id: str | None = None,
    ) -> str:
        if type not in RECORD_TYPES:
            raise SchemaError(f"unknown record type {type!r}")
        if not producer:
            raise StoreError("producer required")
        rec_at = to_utc_iso(recorded_at or now_utc())
        eff_at = to_utc_iso(effective_at or recorded_at or now_utc())
        if type == "trade":
            # Transitions resolve by the trade record id (§12.3–12.4), so the
            # anchoring trade record's id IS its trade_id. A superseding
            # correction keeps its own record id and links back by supersedes.
            trade_id = payload.get("trade_id")
            if not trade_id:
                raise SchemaError("trade payload requires a non-empty trade_id")
            if supersedes is None:
                if id is not None and id != trade_id:
                    raise StoreError(f"trade record id {id!r} must equal payload "
                                     f"trade_id {trade_id!r}")
                rid = trade_id
            else:
                rid = id or uuid.uuid4().hex
            if subject is None:
                subject = trade_id
        else:
            rid = id or uuid.uuid4().hex
        links_list = list(links or [])
        for link in links_list:
            if "rel" not in link or "id" not in link:
                raise StoreError(f"link must have rel and id: {link!r}")

        if supersedes is not None:
            if type in ("decision_transition", "order_transition", "trade_transition"):
                raise StoreError("transition history is never rewritten: "
                                 "corrections append new transitions, not supersedes")
            target = self.get(supersedes)
            if target is None:
                raise StoreError(f"supersedes target does not exist: {supersedes}")
            if target.type != type:
                raise StoreError("supersede must keep the same record type")
            if subject is not None and target.subject is not None and subject != target.subject:
                raise StoreError("supersede must keep the same subject")
            if self._superseder(supersedes) is not None:
                raise StoreError(f"record {supersedes} is already superseded")
            subject = subject if subject is not None else target.subject

        if type == "decision_transition":
            subject = self._validate_decision_transition(payload, subject)
        elif type == "order_transition":
            self._validate_order_transition(payload, subject)
        elif type == "trade_transition":
            subject = self._validate_trade_transition(payload, subject)

        try:
            self._db.execute(
                "INSERT INTO records (id, type, recorded_at, effective_at, producer,"
                " schema_version, supersedes, subject, payload, links)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rid, type, rec_at, eff_at, producer, schema_version, supersedes,
                 subject, json.dumps(payload, sort_keys=True, default=str),
                 json.dumps(links_list, sort_keys=True)),
            )
            self._db.commit()
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"duplicate record id {rid}") from exc
        return rid

    def _superseder(self, rid: str) -> str | None:
        row = self._db.execute(
            "SELECT id FROM records WHERE supersedes = ?", (rid,)
        ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _validate_transition_fields(payload: dict[str, Any], kind: str) -> None:
        for field in ("from_state", "to_state", "actor", "reason"):
            if not payload.get(field):
                raise SchemaError(f"{kind} payload requires non-empty {field}")

    def _validate_decision_transition(self, payload: dict[str, Any],
                                      subject: str | None) -> str:
        did = payload.get("decision_id")
        if not did:
            raise SchemaError("decision_transition payload requires decision_id")
        if subject is None:
            subject = did
        if subject != did:
            raise StoreError("decision_transition subject must be its decision_id")
        decision = self.get(did)
        if decision is None or decision.type != "decision":
            raise StoreError(f"unknown decision {did}")
        self._validate_transition_fields(payload, "decision_transition")
        history = self.query(type="decision_transition", subject=did,
                             include_superseded=True, limit=10000)
        current = (history[0].payload["to_state"] if history
                   else decision.payload["initial_state"])
        if payload["from_state"] != current:
            raise SchemaError(f"decision_transition from_state {payload['from_state']!r} "
                              f"does not match current state {current!r}")
        validate_state_transition(current, payload["to_state"],
                                  DECISION_TRANSITIONS, "decision")
        for budget_state, msg in (("criticized", "one critic pass only (§7)"),
                                  ("revised", "one revision only (§7)")):
            if payload["to_state"] == budget_state and any(
                    t.payload["to_state"] == budget_state for t in history):
                raise SchemaError(msg)
        return subject

    def _validate_trade_transition(self, payload: dict[str, Any],
                                   subject: str | None) -> str:
        tid = payload.get("trade_id")
        if not tid:
            raise SchemaError("trade_transition payload requires trade_id")
        if subject is None:
            subject = tid
        if subject != tid:
            raise StoreError("trade_transition subject must be its trade_id")
        trade = self.get(tid)
        if trade is None or trade.type != "trade":
            raise StoreError(f"unknown trade {tid}")
        self._validate_transition_fields(payload, "trade_transition")
        history = self.query(type="trade_transition", subject=tid,
                             include_superseded=True, limit=10000)
        snapshot = self.latest("trade", tid) or trade
        current = (history[0].payload["to_state"] if history
                   else snapshot.payload.get("state", "opening"))
        if payload["from_state"] != current:
            raise SchemaError(f"trade_transition from_state {payload['from_state']!r} "
                              f"does not match current state {current!r}")
        validate_state_transition(current, payload["to_state"],
                                  TRADE_TRANSITIONS, "trade")
        return subject

    def _validate_order_transition(self, payload: dict[str, Any],
                                   subject: str | None) -> None:
        if not subject:
            raise StoreError("order_transition requires subject (the order id)")
        order = self.get(subject)
        if order is None or order.type != "order":
            raise StoreError(f"unknown order {subject}")
        self._validate_transition_fields(payload, "order_transition")
        history = self.query(type="order_transition", subject=subject,
                             include_superseded=True, limit=10000)
        current = (history[0].payload["to_state"] if history
                   else order.payload.get("initial_state", "created"))
        if payload["from_state"] != current:
            raise SchemaError(f"order_transition from_state {payload['from_state']!r} "
                              f"does not match current state {current!r}")
        validate_state_transition(current, payload["to_state"],
                                  ORDER_TRANSITIONS, "order")

    # -- reads ------------------------------------------------------------------

    def _row_to_record(self, row: sqlite3.Row) -> Record:
        return Record(
            id=row["id"], type=row["type"],
            recorded_at=parse_utc(row["recorded_at"]),
            effective_at=parse_utc(row["effective_at"]),
            producer=row["producer"], schema_version=row["schema_version"],
            supersedes=row["supersedes"], subject=row["subject"],
            payload=json.loads(row["payload"]), links=json.loads(row["links"]),
        )

    def get(self, rid: str) -> Record | None:
        row = self._db.execute("SELECT * FROM records WHERE id = ?", (rid,)).fetchone()
        return self._row_to_record(row) if row else None

    def is_superseded(self, rid: str, as_of: datetime | None = None) -> bool:
        if as_of is None:
            return self._superseder(rid) is not None
        cutoff = to_utc_iso(as_of)
        row = self._db.execute(
            "SELECT id FROM records WHERE supersedes = ? AND recorded_at <= ?",
            (rid, cutoff),
        ).fetchone()
        return row is not None

    def query(
        self,
        type: str | None = None,
        subject: str | None = None,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        as_of: datetime | None = None,
        include_superseded: bool = False,
        limit: int = 1000,
    ) -> list[Record]:
        """Filter by effective_at window (since/until). `as_of` reconstructs
        knowledge at a point in time: only records recorded by then, and
        supersedes recorded later are ignored."""
        sql = "SELECT * FROM records WHERE 1=1"
        params: list[Any] = []
        if type is not None:
            sql += " AND type = ?"
            params.append(type)
        if subject is not None:
            sql += " AND subject = ?"
            params.append(subject)
        if since is not None:
            sql += " AND effective_at >= ?"
            params.append(to_utc_iso(since))
        if until is not None:
            sql += " AND effective_at <= ?"
            params.append(to_utc_iso(until))
        if as_of is not None:
            sql += " AND recorded_at <= ?"
            params.append(to_utc_iso(as_of))
        if not include_superseded:
            if as_of is None:
                sql += " AND id NOT IN (SELECT supersedes FROM records WHERE supersedes IS NOT NULL)"
            else:
                sql += (" AND id NOT IN (SELECT supersedes FROM records"
                        " WHERE supersedes IS NOT NULL AND recorded_at <= ?)")
                params.append(to_utc_iso(as_of))
        sql += " ORDER BY recorded_at DESC, seq DESC LIMIT ?"
        params.append(limit)
        return [self._row_to_record(r) for r in self._db.execute(sql, params)]

    def latest(self, type: str, subject: str, as_of: datetime | None = None) -> Record | None:
        """Latest non-superseded record of a kind for a subject."""
        if subject is None:
            raise StoreError("latest() requires a subject; cross-subject reads are not allowed")
        rows = self.query(type=type, subject=subject, as_of=as_of, limit=1)
        return rows[0] if rows else None

    def history(self, type: str, subject: str) -> list[Record]:
        """Full supersede chain view, oldest first (history is never rewritten)."""
        rows = self.query(type=type, subject=subject, include_superseded=True, limit=10000)
        return list(reversed(rows))