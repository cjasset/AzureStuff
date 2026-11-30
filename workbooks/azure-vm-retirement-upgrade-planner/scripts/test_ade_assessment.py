"""ADE retirement scope, evidence and customer guidance regressions."""
import unittest

import build_workbook as builder
from validate_queries import walk_items
from workload_evidence import ade_assessment_query


class AdeAssessmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workbook = builder.build(builder.load())
        cls.items = {item["name"]: item for item in walk_items(cls.workbook["items"])}

    def test_panel_is_in_assess_and_independent_of_lifecycle_and_workload_filters(self):
        group = self.items["grp-ade"]
        self.assertEqual(group["conditionalVisibility"]["parameterName"], "AssessView")
        self.assertEqual(group["conditionalVisibility"]["value"], "ade")
        query = self.items["ade-grid"]["content"]["query"]
        self.assertIn("AdeDiskRows > 0 or AdeExtensionRows > 0", query)
        self.assertNotIn("{LifecycleFilter}", query)
        self.assertNotIn("{DiscoveryWorkload}", query)
        self.assertNotIn("| where isnotempty(CatalogueRecord)", query)
        self.assertTrue(self.items["ade-grid"]["content"]["showExportToExcel"])
        self.assertIn("not proof", self.items["ade-grid"]["content"]["noDataMessage"])

    def test_ade_signals_are_separate_from_host_encryption_and_cmk(self):
        query = ade_assessment_query()
        self.assertIn("properties.encryptionSettingsCollection.enabled", query)
        self.assertIn("AdeExtensionRows", query)
        self.assertIn("properties.typePropertiesType", query)
        self.assertIn("Profile.securityProfile.encryptionAtHost", query)
        tail = ade_assessment_query("FIXTURE")
        self.assertNotIn("EncryptionAtHost == true", tail)
        self.assertIn("guest state unverified", tail)
        self.assertIn("datetime(2028-09-15)", tail)

    def test_target_restrictions_and_guidance_do_not_claim_blanket_equivalence(self):
        query = ade_assessment_query("FIXTURE")
        for phrase in ("Windows ADE unsupported on V7 and newer", "V6 temporary-disk family",
                       "ADE for Linux is unsupported with NVMe", "no captured V6 target",
                       "no captured V7 target", "Linux: ADE OS disks require a new OS disk/VM"):
            self.assertIn(phrase, query)
        guide = self.items["ade-migration-guide"]["content"]["json"]
        for phrase in ("no in-place ADE-to-HBE conversion", "history flag", "VHD Upload",
                       "without ADE's in-guest", "does not consume guest VM CPU",
                       "temporary disks and ephemeral OS", "platform-managed keys",
                       "not guest-controlled encryption", "backup/restore", "rollback"):
            self.assertIn(phrase, guide)


if __name__ == "__main__":
    unittest.main()
