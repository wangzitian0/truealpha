"""Postgres adapter for the ADR A1 evidence graph."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import Connection

from data_engine.contracts.evidence_graph import (
    BitemporalStamp,
    CurrentPointer,
    CurrentPointerKey,
    EvidenceEdge,
    EvidenceNode,
    EvidenceNodeKind,
    EvidenceNodeRef,
    EvidenceRelation,
    ProvenanceClosure,
)


def _stamp_from_row(row: tuple[Any, ...], start: int) -> BitemporalStamp:
    return BitemporalStamp(
        valid_from=row[start], valid_to=row[start + 1], transaction_time=row[start + 2], recorded_at=row[start + 3]
    )


def _stamp_params(stamp: BitemporalStamp) -> tuple[Any, Any, Any, Any]:
    return (stamp.valid_from, stamp.valid_to, stamp.transaction_time, stamp.recorded_at)


_KEY_WHERE = "where environment = %s and universe_id = %s and universe_version = %s and factor_id = %s"


class PostgresEvidenceGraphRepository:
    """Postgres adapter for evidence graph and pointer registry."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def append(self, nodes: Sequence[EvidenceNode], edges: Sequence[EvidenceEdge]) -> None:
        node_sql = (
            "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, valid_to, "
            "transaction_time, recorded_at, supersedes_node_id) values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict (node_id) do nothing"
        )
        edge_sql = (
            "insert into staging.evidence_edges (edge_id, content_sha256, from_kind, from_id, to_kind, to_id, "
            "relation, valid_from, valid_to, transaction_time, recorded_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (edge_id) do nothing"
        )
        with self._connection.transaction():
            for node in nodes:
                self._connection.execute(
                    node_sql,
                    (
                        node.ref.node_id,
                        node.ref.kind.value,
                        node.content_sha256,
                        *_stamp_params(node.stamp),
                        node.supersedes.node_id if node.supersedes is not None else None,
                    ),
                )
            for edge in edges:
                self._connection.execute(
                    edge_sql,
                    (
                        edge.edge_id,
                        edge.content_sha256,
                        edge.from_ref.kind.value,
                        edge.from_ref.node_id,
                        edge.to_ref.kind.value,
                        edge.to_ref.node_id,
                        edge.relation.value,
                        *_stamp_params(edge.stamp),
                    ),
                )

    def resolve_pointer(self, key: CurrentPointerKey) -> CurrentPointer | None:
        return self.head(key)

    def head(self, key: CurrentPointerKey) -> CurrentPointer | None:
        row = self._connection.execute(
            f"select target_run_id, sequence, previous_run_id, advanced_at from mart.current_pointer_head {_KEY_WHERE}",
            (key.environment.value, key.universe_id, key.universe_version, key.factor_id),
        ).fetchone()
        if row is None:
            return None
        return CurrentPointer(
            key=key,
            target_run=EvidenceNodeRef(kind=EvidenceNodeKind.CAPTURE_RUN, node_id=row[0]),
            sequence=row[1],
            previous_run=EvidenceNodeRef(kind=EvidenceNodeKind.CAPTURE_RUN, node_id=row[2])
            if row[2] is not None
            else None,
            advanced_at=row[3],
        )

    def closure(self, root: EvidenceNodeRef, *, reverse: bool = False, max_nodes: int = 1000) -> ProvenanceClosure:
        if max_nodes < 1:
            raise ValueError("max_nodes must be positive")
        join = "e.to_id = w.node_id" if reverse else "e.from_id = w.node_id"
        select_next = "e.from_id" if reverse else "e.to_id"
        rows = self._connection.execute(
            f"with recursive walk(node_id) as (select %s union select {select_next} from staging.evidence_edges e join walk w on {join}) "  # noqa: S608
            "select node_id from walk limit %s",
            (root.node_id, max_nodes + 1),
        ).fetchall()
        node_ids = [row[0] for row in rows]
        truncated = len(node_ids) > max_nodes
        node_ids = node_ids[:max_nodes]
        if root.node_id not in node_ids:
            node_ids = [root.node_id, *node_ids][:max_nodes]
        nodes = self._load_nodes(node_ids)
        edge_rows = self._connection.execute(
            "select edge_id, from_kind, from_id, to_kind, to_id, relation, valid_from, valid_to, transaction_time, recorded_at "
            "from staging.evidence_edges where from_id = any(%s) and to_id = any(%s)",
            (node_ids, node_ids),
        ).fetchall()
        edges = tuple(
            EvidenceEdge(
                from_ref=EvidenceNodeRef(kind=EvidenceNodeKind(row[1]), node_id=row[2]),
                to_ref=EvidenceNodeRef(kind=EvidenceNodeKind(row[3]), node_id=row[4]),
                relation=EvidenceRelation(row[5]),
                stamp=_stamp_from_row(row, 6),
            )
            for row in edge_rows
        )
        return ProvenanceClosure(root=root, reverse=reverse, nodes=nodes, edges=edges, truncated=truncated)

    def _load_nodes(self, node_ids: list[str]) -> tuple[EvidenceNode, ...]:
        if not node_ids:
            return ()
        rows = self._connection.execute(
            "select node_id, kind, content_sha256, valid_from, valid_to, transaction_time, recorded_at, supersedes_node_id "
            "from staging.evidence_nodes where node_id = any(%s)",
            (node_ids,),
        ).fetchall()
        by_id: dict[str, EvidenceNode] = {}
        for row in rows:
            kind = EvidenceNodeKind(row[1])
            by_id[str(row[0])] = EvidenceNode(
                ref=EvidenceNodeRef(kind=kind, node_id=row[0]),
                content_sha256=row[2],
                stamp=_stamp_from_row(row, 3),
                supersedes=EvidenceNodeRef(kind=kind, node_id=row[7]) if row[7] is not None else None,
            )
        missing = next((node_id for node_id in node_ids if node_id not in by_id), None)
        if missing is not None:
            raise LookupError(f"evidence node not found: {missing}")
        return tuple(by_id[node_id] for node_id in node_ids)

    def advance(self, pointer: CurrentPointer) -> CurrentPointer:
        key = pointer.key
        key_params = (key.environment.value, key.universe_id, key.universe_version, key.factor_id)
        with self._connection.transaction():
            head_row = self._connection.execute(
                f"select target_run_id, sequence from mart.current_pointer {_KEY_WHERE} order by sequence desc limit 1 for update",
                key_params,
            ).fetchone()
            if head_row is None:
                if pointer.sequence != 0 or pointer.previous_run is not None:
                    raise ValueError("the first advance must be sequence 0 with no previous run")
            else:
                head_run, head_sequence = head_row
                if pointer.sequence != head_sequence + 1:
                    raise ValueError("a pointer advance must increment the head sequence by one")
                if pointer.previous_run is None or pointer.previous_run.node_id != head_run:
                    raise ValueError("a pointer advance must name the current head as previous_run")
            self._connection.execute(
                "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
                "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    pointer.pointer_id,
                    pointer.content_sha256,
                    *key_params,
                    pointer.target_run.node_id,
                    pointer.sequence,
                    pointer.previous_run.node_id if pointer.previous_run is not None else None,
                    pointer.advanced_at,
                ),
            )
        return pointer
