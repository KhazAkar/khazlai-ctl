import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile, svc

from khazlai_ctl import generation, store_layout


def bundle(setup=None, store="/srv/example/store"):
    return generation.generate_stack(setup or setup_profile(), store)


class LayoutTests(unittest.TestCase):
    def test_template_mapping(self):
        b = bundle()
        index = store_layout.stored_index(b)
        definitions = store_layout.definition_paths(b)
        for service in b["services"]:
            self.assertIn(service["definition"], definitions)
        self.assertIn(store_layout.target_path(b), definitions)
        image = svc(b, "image-service")
        self.assertIn(image["definition"], definitions)
        by_path = {e["path"]: e["stored_path"] for e in index}
        for path, stored in by_path.items():
            if path in definitions:
                self.assertEqual(stored, path + ".template")
            else:
                self.assertEqual(stored, path)
        ini = next(p for p in by_path if p.endswith("models.ini"))
        self.assertEqual(by_path[ini], ini)
        for stored in by_path.values():
            self.assertFalse(stored.endswith((".service", ".container", ".target")))

    def test_sd_definition_is_stored_template(self):
        b = bundle()
        image = svc(b, "image-service")
        index = {e["path"]: e for e in store_layout.stored_index(b)}
        entry = index[image["definition"]]
        self.assertTrue(entry["stored_path"].endswith(".template"))

    def test_catalog_shape_and_stability(self):
        b = bundle()
        catalog = json.loads(store_layout.catalog_bytes(b))
        self.assertEqual(catalog["kind"], "published_ai_configuration")
        self.assertEqual(catalog["layout_version"], 1)
        self.assertNotIn("resolved_setup", catalog)
        self.assertNotIn("resolved_profile", catalog)
        self.assertNotIn("dependencies", catalog)
        self.assertEqual(
            sorted(s["id"] for s in catalog["services"]),
            ["gateway", "image-service", "worker"],
        )
        permuted = setup_profile()
        permuted["services"] = list(reversed(permuted["services"]))
        permuted["routes"] = list(reversed(permuted["routes"]))
        permuted["models"] = list(reversed(permuted["models"]))
        other = bundle(permuted)
        self.assertEqual(
            store_layout.catalog_bytes(b),
            store_layout.catalog_bytes(other),
        )

    def test_redundant_dependency_same_catalog(self):
        b = bundle()
        setup = setup_profile()
        svc(setup, "gateway")["depends_on"] = ["worker", "image-service"]
        other = bundle(setup)
        self.assertEqual(b["generation_id"], other["generation_id"])
        self.assertEqual(
            store_layout.catalog_bytes(b),
            store_layout.catalog_bytes(other),
        )

    def test_marker_exact_bytes(self):
        expected = (
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": "khazlai_configuration_store",
                    "layout_version": 1,
                },
                sort_keys=True,
                indent=2,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        self.assertEqual(store_layout.MARKER_BYTES, expected)

    def test_input_not_mutated(self):
        setup = setup_profile()
        snapshot = deepcopy(setup)
        b = bundle(setup)
        store_layout.stored_index(b)
        store_layout.catalog_bytes(b)
        store_layout.revision_files(b)
        self.assertEqual(setup, snapshot)


if __name__ == "__main__":
    unittest.main()
