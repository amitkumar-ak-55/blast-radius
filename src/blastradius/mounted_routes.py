"""Mounted server endpoints shared by graph construction and contract verification."""

from collections.abc import Iterable, Mapping, Sequence

from blastradius.indexer import ContractEndpoint, FileFacts


def mounted_server_endpoints(
    facts: Iterable[FileFacts],
    routes: Mapping[tuple[str, int, str], Sequence[ContractEndpoint]],
) -> tuple[ContractEndpoint, ...]:
    """Include resolved-only collection routes and unoverridden raw server endpoints."""
    candidates = [ep for key in sorted(routes) for ep in routes[key]]
    for file in facts:
        for ep in file.contract_endpoints:
            if ep.role == "server" and (
                ep.protocol != "http" or (ep.file, ep.line, ep.symbol) not in routes
            ):
                candidates.append(ep)
    unique = {
        (ep.file, ep.line, ep.symbol, ep.protocol, ep.method, ep.path): ep for ep in candidates
    }
    return tuple(unique.values())
