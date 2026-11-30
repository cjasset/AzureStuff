"""Generation hints must be labelled and must not replace disk verification."""
import unittest

import build_workbook as builder
from validate_queries import walk_items


class GenerationEvidenceTests(unittest.TestCase):
    def test_classifier_uses_explicit_image_markers_and_known_disk_values(self):
        query = builder.generation_query()
        for expression in ("toupper(DiskGen) in ('V1', 'V2')", "/images/([^/]+)",
                           "ImageHintsGen2 and not(ImageHintsGen1)",
                           "ImageHintsGen1 and not(ImageHintsGen2)", "V1", "V2",
                           "Conflicting configured image hints", " (image hint)"):
            self.assertIn(expression, query)
        self.assertNotIn("VmSize", query)
        self.assertNotIn("Tags", query)

    def test_inventory_and_paths_export_generation_provenance(self):
        workbook = builder.build(builder.load())
        items = {item["name"]: item for item in walk_items(workbook["items"])}
        grid = items["imp-grid"]["content"]
        self.assertIn('VmGenerationDisplay', grid["query"])
        self.assertIn({"columnId": "VmGenerationDisplay", "label": "Gen"},
                      grid["gridSettings"]["labelSettings"])
        for name in ("imp-grid", "path-v5-grid", "path-v6-grid", "path-v7-grid"):
            for column in ("VmGenerationDisplay", "VmGenerationEvidence", "GenerationVerified"):
                self.assertIn(column, items[name]["content"]["query"])
            self.assertTrue(items[name]["content"]["showExportToExcel"])
        self.assertIn("image hints labelled", items["ov-gen"]["content"]["title"])

    def test_image_hint_cannot_clear_a_gen2_only_target_check(self):
        workbook = builder.build(builder.load())
        items = {item["name"]: item for item in walk_items(workbook["items"])}
        for generation in (5, 6, 7):
            query = items[f"path-v{generation}-grid"]["content"]["query"]
            self.assertIn("WarnCodes has 'g' and not(GenerationVerified), 'Unknown'", query)
            self.assertIn("WarnCodes has 'g' and not(GenerationVerified) and NeedsGen2 == 0", query)


if __name__ == "__main__":
    unittest.main()
