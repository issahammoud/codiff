"""Deterministic Louvain community detection on a weighted undirected graph.

Pure Python, no dependencies. Determinism matters as much as quality here:
the same code must always produce the same components, so nodes are visited
in sorted order and ties are broken by community id.
"""

from collections import defaultdict

Graph = dict[str, dict[str, float]]


def louvain(graph: Graph, resolution: float = 1.0, max_levels: int = 10) -> dict[str, int]:
    """Return {node: community index}; communities numbered from 0 by first node."""
    nodes = sorted(graph)
    # Each level works on an aggregated graph whose nodes are ints.
    index = {n: i for i, n in enumerate(nodes)}
    adj: list[dict[int, float]] = [defaultdict(float) for _ in nodes]
    for a, a_nbrs in graph.items():
        for b, weight in a_nbrs.items():
            if a != b and weight > 0:
                adj[index[a]][index[b]] += weight
    self_loops = [0.0] * len(nodes)
    membership = list(range(len(nodes)))  # original node -> current super-node

    for _ in range(max_levels):
        comm, moved = _one_level(adj, self_loops, resolution)
        if not moved:
            break
        # Renumber communities densely, in order of first appearance.
        renum: dict[int, int] = {}
        for c in comm:
            renum.setdefault(c, len(renum))
        comm = [renum[c] for c in comm]
        membership = [comm[m] for m in membership]
        # Aggregate.
        k = len(renum)
        new_adj: list[dict[int, float]] = [defaultdict(float) for _ in range(k)]
        new_loops = [0.0] * k
        for i, nbrs in enumerate(adj):
            ci = comm[i]
            new_loops[ci] += self_loops[i]
            for j, w in nbrs.items():
                cj = comm[j]
                if ci == cj:
                    new_loops[ci] += w  # counted from both ends, like 2*w_ii
                else:
                    new_adj[ci][cj] += w
        adj, self_loops = new_adj, new_loops

    return {n: membership[index[n]] for n in nodes}


def _one_level(adj, self_loops, resolution) -> tuple[list[int], bool]:
    n = len(adj)
    degree = [sum(nbrs.values()) + self_loops[i] for i, nbrs in enumerate(adj)]
    m2 = sum(degree)  # = 2m
    comm = list(range(n))
    if m2 == 0:
        return comm, False
    comm_total = degree[:]  # sum of degrees per community
    moved_any = False
    improved = True
    while improved:
        improved = False
        for i in range(n):
            ci = comm[i]
            ki = degree[i]
            # Weights from i to each neighbouring community.
            links: dict[int, float] = defaultdict(float)
            for j, w in adj[i].items():
                links[comm[j]] += w
            comm_total[ci] -= ki
            best, best_gain = ci, links.get(ci, 0.0) - resolution * comm_total[ci] * ki / m2
            for c in sorted(links):
                gain = links[c] - resolution * comm_total[c] * ki / m2
                if gain > best_gain + 1e-12:
                    best, best_gain = c, gain
            comm_total[best] += ki
            if best != ci:
                comm[i] = best
                improved = True
                moved_any = True
    return comm, moved_any
