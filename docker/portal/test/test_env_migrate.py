"""docker/portal/env-migrate.sh: an older .env keeps its ingest service token under the new name."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "env-migrate.sh"


def migrate(text: str | None) -> tuple[str | None, str]:
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / ".env"
        if text is not None:
            f.write_text(text)
        out = subprocess.run(
            ["bash", str(SCRIPT), str(f)], check=True, capture_output=True, text=True
        ).stdout
        return (f.read_text() if f.exists() else None), out


class EnvMigrate(unittest.TestCase):
    def test_old_token_is_taken_over_with_its_value(self):
        text, out = migrate("A=1\nCRYPTOFEED_TOKEN=abc.def\nB=2\n")
        self.assertEqual(text, "A=1\nINGEST_TOKEN=abc.def\nB=2\n")
        self.assertIn("taken over", out)

    def test_existing_new_token_wins_and_old_line_is_dropped(self):
        text, _ = migrate("INGEST_TOKEN=new\nCRYPTOFEED_TOKEN=old\n")
        self.assertEqual(text, "INGEST_TOKEN=new\n")

    def test_second_run_changes_nothing(self):
        once, _ = migrate("CRYPTOFEED_TOKEN=x\n")
        text, out = migrate(once)
        self.assertEqual(text, once)
        self.assertEqual(out, "")

    def test_without_the_old_key_and_without_a_file(self):
        self.assertEqual(migrate("A=1\n")[0], "A=1\n")
        self.assertIsNone(migrate(None)[0])

    def test_a_longer_key_with_the_same_prefix_is_left_alone(self):
        text, _ = migrate("CRYPTOFEED_TOKEN_X=1\n")
        self.assertEqual(text, "CRYPTOFEED_TOKEN_X=1\n")


if __name__ == "__main__":
    unittest.main()
