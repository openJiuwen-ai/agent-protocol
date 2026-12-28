"""Check that the standalone OPA-relay package matches the repository contract."""

from pathlib import Path
import unittest


class ContractTest(unittest.TestCase):
    def test_standalone_contracts_match_design(self):
        component = Path(__file__).resolve().parents[1]
        design = component / "docs"
        for name in ("openapi.yaml", "frame.schema.json"):
            with self.subTest(file=name):
                self.assertEqual((component / name).read_text(encoding="utf-8"),
                                 (design / name).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
