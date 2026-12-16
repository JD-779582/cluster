import unittest
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scheduling import available_nodes, select_node


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.nodes = [
            {"id": "east", "capacity": 10, "client_cidrs": ["203.0.113.0/24"]},
            {"id": "west", "capacity": 10, "client_cidrs": ["198.51.100.0/24"]},
            {"id": "general", "capacity": 20, "client_cidrs": []},
        ]

    def test_matches_client_network_before_global_load(self):
        selected = select_node(self.nodes, {"east": 8, "west": 0, "general": 0}, "203.0.113.8")
        self.assertEqual(selected["id"], "east")

    def test_unmatched_client_falls_back_to_lowest_capacity_ratio(self):
        selected = select_node(self.nodes, {"east": 8, "west": 4, "general": 2}, "192.0.2.4")
        self.assertEqual(selected["id"], "general")

    def test_invalid_client_address_falls_back_to_load(self):
        selected = select_node(self.nodes, {"east": 8, "west": 1, "general": 2}, "invalid")
        self.assertEqual(selected["id"], "west")

    def test_empty_candidate_list(self):
        self.assertIsNone(select_node([], {}, "203.0.113.8"))

    def test_full_node_is_removed_before_selection(self):
        candidates = available_nodes(self.nodes, {"east": 10, "west": 3, "general": 1})
        self.assertEqual([node["id"] for node in candidates], ["west", "general"])
        self.assertEqual(select_node(candidates, {"west": 3, "general": 1})["id"], "general")

    def test_dockerfile_sources_are_not_excluded_from_build_context(self):
        project = Path(__file__).resolve().parents[1]
        ignored = (project / ".dockerignore").read_text(encoding="utf-8").splitlines()
        dockerfile = (project / "controller.Dockerfile").read_text(encoding="utf-8")
        copied = re.findall(r"^COPY\s+(.+?)\s+\S+\s*$", dockerfile, re.MULTILINE)
        files = [source for group in copied for source in group.split() if source != "./*"]
        for source in files:
            self.assertTrue((project / source).exists(), source)
            self.assertNotIn(source, ignored, source)


if __name__ == "__main__":
    unittest.main()
