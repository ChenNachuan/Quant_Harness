"""Every seat the templates define must be a seat the closed enums accept."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gates._lib import BOUNCE_TARGETS, TRACK_OF_ROLE  # noqa: E402
from gates.g20_dispatch_mention import DISPATCH_TARGETS  # noqa: E402
from gates.g23_assignment_dispatched import ROSTER_ROLES  # noqa: E402
from tools.trace_writer import ALLOWED_ACTORS  # noqa: E402


def _name(path: Path) -> str | None:
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^name:\s*(\S+)\s*$", line)
        if m:
            return m.group(1)
    return None


class RosterSync(unittest.TestCase):
    def test_every_agent_is_in_every_closed_enum(self):
        agents = sorted(p.parent.name for p in (ROOT / "agents").glob("*/agent.yaml"))
        self.assertEqual(len(agents), 13)  # a new agent must edit this
        for name in agents:
            with self.subTest(agent=name):
                self.assertEqual(_name(ROOT / "agents" / name / "agent.yaml"), name)
                self.assertIn(name, ALLOWED_ACTORS)
                self.assertIn(name, DISPATCH_TARGETS)
                self.assertIn(name, ROSTER_ROLES)
                self.assertIn(name, BOUNCE_TARGETS)
                self.assertIn(name, TRACK_OF_ROLE)

    def test_squad_members_are_known_seats(self):
        for path in sorted((ROOT / "squads").glob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            leader = re.search(r"^leader:\s*(\S+)", text, re.M)
            self.assertIsNotNone(leader, path.name)
            self.assertIn(leader.group(1), ALLOWED_ACTORS, path.name)
            block = text.split("members:", 1)[1]
            for m in re.finditer(r"^\s+-\s*(\S+)\s*$", block, re.M):
                self.assertIn(m.group(1), ALLOWED_ACTORS, path.name)


if __name__ == "__main__":
    unittest.main()
