"""Pure node-selection rules shared by the cluster controller tests."""
import ipaddress


def available_nodes(candidates, active_counts):
    return [
        node for node in candidates
        if active_counts.get(node["id"], 0) < node["capacity"]
    ]


def select_node(candidates, active_counts, client_ip=None):
    if not candidates:
        return None

    affinity = []
    if client_ip:
        try:
            address = ipaddress.ip_address(client_ip)
            affinity = [
                node for node in candidates
                if any(address in ipaddress.ip_network(cidr) for cidr in node.get("client_cidrs", []))
            ]
        except ValueError:
            affinity = []

    eligible = affinity or candidates
    return min(
        eligible,
        key=lambda node: active_counts.get(node["id"], 0) / max(node["capacity"], 1),
    )
