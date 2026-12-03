"""Serializable, cycle-checked execution DAG for autonomous workflows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class EdgePredicate:
    """Declarative, JSON-serializable transition guard on a DAG edge."""

    kind: str = "on_status"  # always | on_status | output_contains | output_not_contains | result_truthy
    value: str | None = "completed"

    def evaluate(self, source_node: DAGNode) -> bool:
        if self.kind == "always":
            return source_node.status in {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.SKIPPED}
        if self.kind == "on_status":
            target_status = (self.value or NodeStatus.COMPLETED.value).lower()
            return source_node.status.value == target_status
        if self.kind == "output_contains":
            if source_node.status != NodeStatus.COMPLETED:
                return False
            needle = (self.value or "").lower()
            return needle in str(source_node.result or "").lower()
        if self.kind == "output_not_contains":
            if source_node.status != NodeStatus.COMPLETED:
                return False
            needle = (self.value or "").lower()
            return needle not in str(source_node.result or "").lower()
        if self.kind == "result_truthy":
            return source_node.status == NodeStatus.COMPLETED and bool(source_node.result)
        return source_node.status == NodeStatus.COMPLETED

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "value": self.value}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EdgePredicate:
        return cls(kind=str(data.get("kind") or "on_status"), value=data.get("value"))


@dataclass
class DAGNode:
    id: str
    name: str
    action: str
    payload: dict = field(default_factory=dict)
    status: NodeStatus = NodeStatus.PENDING
    result: Any = None
    error: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    max_retries: int = 0
    retries: int = 0
    timeout_s: float = 0.0
    depends_on_mode: str = "all"  # all | any


@dataclass
class DAGEdge:
    source_id: str
    target_id: str
    condition: Callable[[DAGNode], bool] | None = None
    predicate: EdgePredicate | None = None

    def satisfied(self, source_node: DAGNode) -> bool:
        if self.condition is not None:
            return bool(self.condition(source_node))
        if self.predicate is not None:
            return self.predicate.evaluate(source_node)
        return source_node.status == NodeStatus.COMPLETED


class ExecutionDAG:
    def __init__(self):
        self.nodes: dict[str, DAGNode] = {}
        self.edges: list[DAGEdge] = []
        self._adjacency_list: dict[str, list[str]] = {}
        self._in_degree: dict[str, int] = {}

    def add_node(self, node: DAGNode) -> None:
        self.nodes[node.id] = node
        if node.id not in self._adjacency_list:
            self._adjacency_list[node.id] = []
            self._in_degree[node.id] = 0

    def add_edge(
        self,
        source_id: str,
        target_id: str,
        condition: Callable[[DAGNode], bool] | None = None,
        predicate: EdgePredicate | None = None,
    ) -> None:
        if source_id not in self.nodes or target_id not in self.nodes:
            raise ValueError("Source or target node not in DAG")

        self.edges.append(DAGEdge(source_id=source_id, target_id=target_id, condition=condition, predicate=predicate))
        self._adjacency_list[source_id].append(target_id)
        self._in_degree[target_id] += 1

        if self._has_cycle():
            self.edges.pop()
            self._adjacency_list[source_id].remove(target_id)
            self._in_degree[target_id] -= 1
            raise ValueError("Adding this edge introduces a cycle")

    def _has_cycle(self) -> bool:
        visited: set[str] = set()
        rec_stack: set[str] = set()

        def dfs(node_id: str) -> bool:
            visited.add(node_id)
            rec_stack.add(node_id)

            for neighbor in self._adjacency_list.get(node_id, []):
                if neighbor not in visited:
                    if dfs(neighbor):
                        return True
                elif neighbor in rec_stack:
                    return True

            rec_stack.remove(node_id)
            return False

        for node_id in self.nodes:
            if node_id not in visited and dfs(node_id):
                return True
        return False

    def topological_sort(self) -> list[DAGNode]:
        in_degree = self._in_degree.copy()
        queue = [node_id for node_id, degree in in_degree.items() if degree == 0]
        sorted_nodes: list[DAGNode] = []

        while queue:
            current_id = queue.pop(0)
            sorted_nodes.append(self.nodes[current_id])

            for neighbor in self._adjacency_list.get(current_id, []):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        return sorted_nodes

    def incoming_edges(self, node_id: str) -> list[DAGEdge]:
        return [edge for edge in self.edges if edge.target_id == node_id]

    def get_ready_nodes(self) -> list[DAGNode]:
        ready: list[DAGNode] = []
        for node in self.nodes.values():
            if node.status != NodeStatus.PENDING:
                continue

            incoming = self.incoming_edges(node.id)
            if not incoming:
                ready.append(node)
                continue

            if node.depends_on_mode == "any":
                if any(edge.satisfied(self.nodes[edge.source_id]) for edge in incoming):
                    ready.append(node)
            elif all(edge.satisfied(self.nodes[edge.source_id]) for edge in incoming):
                ready.append(node)
        return ready

    def mark_unreachable_skipped(self) -> list[str]:
        """Marks pending nodes whose upstream branches reached terminal non-matching states as SKIPPED."""
        terminal = {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.SKIPPED}
        skipped: list[str] = []
        changed = True
        while changed:
            changed = False
            for node in self.nodes.values():
                if node.status != NodeStatus.PENDING:
                    continue
                incoming = self.incoming_edges(node.id)
                if not incoming:
                    continue
                if node.depends_on_mode == "any":
                    all_terminal = all(self.nodes[e.source_id].status in terminal for e in incoming)
                    any_satisfied = any(e.satisfied(self.nodes[e.source_id]) for e in incoming)
                    if all_terminal and not any_satisfied:
                        node.status = NodeStatus.SKIPPED
                        skipped.append(node.id)
                        changed = True
                else:
                    for edge in incoming:
                        src = self.nodes[edge.source_id]
                        if src.status in terminal and not edge.satisfied(src):
                            node.status = NodeStatus.SKIPPED
                            skipped.append(node.id)
                            changed = True
                            break
        return skipped

    def apply_patch(
        self,
        *,
        add_nodes: list[DAGNode] | None = None,
        add_edges: list[tuple[str, str, EdgePredicate | None]] | None = None,
        skip_node_ids: list[str] | None = None,
    ) -> None:
        """Applies an adaptive mid-run workflow mutation atomically while preserving cycle invariants."""
        candidate = ExecutionDAG.from_dict(self.to_dict())
        for node in add_nodes or ():
            if node.id not in candidate.nodes:
                candidate.add_node(DAGNode.from_dict(node.to_dict()) if hasattr(node, "to_dict") else node)
        for src, dst, predicate in add_edges or ():
            candidate.add_edge(src, dst, predicate=predicate)
        for node_id in skip_node_ids or ():
            node = candidate.nodes.get(node_id)
            if node is not None and node.status == NodeStatus.PENDING:
                node.status = NodeStatus.SKIPPED
        existing_conditions = {(e.source_id, e.target_id): e.condition for e in self.edges if e.condition is not None}
        for edge in candidate.edges:
            if edge.condition is None and (edge.source_id, edge.target_id) in existing_conditions:
                edge.condition = existing_conditions[(edge.source_id, edge.target_id)]
        self.nodes = candidate.nodes
        self.edges = candidate.edges
        self._adjacency_list = candidate._adjacency_list
        self._in_degree = candidate._in_degree

    def is_finished(self) -> bool:
        terminal = {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.SKIPPED}
        return all(node.status in terminal for node in self.nodes.values())

    def to_dict(self) -> dict:
        nodes_dict = {
            node_id: {
                "id": node.id,
                "name": node.name,
                "action": node.action,
                "payload": node.payload,
                "status": node.status.value,
                "result": node.result,
                "error": node.error,
                "started_at": node.started_at,
                "finished_at": node.finished_at,
                "max_retries": node.max_retries,
                "retries": node.retries,
                "timeout_s": node.timeout_s,
                "depends_on_mode": node.depends_on_mode,
            }
            for node_id, node in self.nodes.items()
        }
        edges_list = [
            {
                "source_id": edge.source_id,
                "target_id": edge.target_id,
                **({"predicate": edge.predicate.to_dict()} if edge.predicate is not None else {}),
            }
            for edge in self.edges
        ]
        return {"nodes": nodes_dict, "edges": edges_list}

    @classmethod
    def from_dict(cls, data: dict) -> ExecutionDAG:
        dag = cls()
        for node_data in data.get("nodes", {}).values():
            node = DAGNode(
                id=node_data["id"],
                name=node_data["name"],
                action=node_data["action"],
                payload=node_data.get("payload", {}),
                status=NodeStatus(node_data["status"]),
                result=node_data.get("result"),
                error=node_data.get("error"),
                started_at=node_data.get("started_at"),
                finished_at=node_data.get("finished_at"),
                max_retries=int(node_data.get("max_retries", 0) or 0),
                retries=int(node_data.get("retries", 0) or 0),
                timeout_s=float(node_data.get("timeout_s", 0.0) or 0.0),
                depends_on_mode=str(node_data.get("depends_on_mode") or "all"),
            )
            dag.add_node(node)

        for edge_data in data.get("edges", []):
            pred_data = edge_data.get("predicate")
            predicate = EdgePredicate.from_dict(pred_data) if isinstance(pred_data, dict) else None
            dag.add_edge(edge_data["source_id"], edge_data["target_id"], predicate=predicate)

        return dag
