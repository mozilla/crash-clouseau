"""The analysis's Bugzilla pair refines a General filing (bug 2102417)."""
import unittest
from unittest import mock

from crashclouseau import report_bug as rb
from crashclouseau.agent import schema, spike_agent, spike_escalation as se, triage

FFA = "Firefox for Android"
ACTIVE = {FFA: {"General", "Media", "Downloads"}, "GeckoView": {"Media"}}


class TestNamedComponent(unittest.TestCase):
    def test_spelling_follows_bugzilla_on_a_cold_read_and_cache_hit(self):
        response = mock.Mock()
        response.json.return_value = {"products": [
            {"name": FFA, "components": [{"name": "Media"}]}]}
        with mock.patch.dict(se._PRODUCT_COMPONENTS, clear=True), \
                mock.patch.object(se.net, "get", return_value=response) as get:
            self.assertEqual(se.named_component(FFA.lower(), "media"), (FFA, "Media"))
            self.assertEqual(se.named_component(FFA, "Media"), (FFA, "Media"))
        get.assert_called_once()

    def test_foreign_products_are_filtered_before_lookup(self):
        components = mock.Mock()
        self.assertIsNone(se.named_component("firefox", "Installer", foreign={"Firefox"},
                                             components_of=components))
        components.assert_not_called()


class TestRefineGeneral(unittest.TestCase):
    def _refine(self, analysis, active=ACTIVE, **hints):
        return rb.refine_general((FFA, "General"), "Fenix", analysis=analysis,
                                 components=active.get, **hints)

    def test_the_analysis_replaces_general(self):
        self.assertEqual(self._refine((FFA, "media")), (FFA, "Media"))

    def test_it_never_replaces_a_specific_component(self):
        pc = (FFA, "Downloads")
        self.assertEqual(rb.refine_general(pc, "Fenix", analysis=(FFA, "Media")), pc)

    def test_stronger_hints_never_read_the_analysis_product(self):
        components = mock.Mock(side_effect=ACTIVE.get)
        self.assertEqual(rb.refine_general(
            (FFA, "General"), "Fenix", significant_frame={"component": [FFA, "Downloads"]},
            analysis=("GeckoView", "Media"), components=components), (FFA, "Downloads"))
        components.assert_called_once_with(FFA)

    def test_general_unknown_and_unconfirmed_picks_change_nothing(self):
        for analysis, active in (((FFA, "General"), ACTIVE), ((FFA, "Wifi"), ACTIVE),
                                 ((FFA, "Media"), {}), (("GeckoView", "Media"), {}),
                                 ((None, None), ACTIVE)):
            with self.subTest(analysis=analysis, active=active):
                self.assertEqual(self._refine(analysis, active), (FFA, "General"))

    def test_another_product_needs_a_confirmed_component(self):
        self.assertEqual(self._refine(("GeckoView", "Media")), ("GeckoView", "Media"))

    def test_an_incomplete_fix_in_general_is_refined(self):
        fix = {"id": 1, "product": FFA, "component": "General", "assigned_to": ""}
        dossier = {"verdict": {"decision": "abstain", "product": FFA, "component": "Media"}}
        ui = {"uuid": "u", "signature": "S", "channel": "nightly", "product": "Fenix"}
        with mock.patch.object(rb, "_product_components", side_effect=ACTIVE.get), \
                mock.patch.object(rb, "fetch_crash_reason", return_value={}), \
                mock.patch.object(rb, "fetch_signature_stats", return_value=(True, {})), \
                mock.patch("crashclouseau.models.UUID.get_info", return_value={}), \
                mock.patch.object(rb.r8, "title_signature", side_effect=lambda s, **k: s):
            p = rb.build_bug_preview(ui, {"frames": []}, dossier, incomplete_fix=fix)
        self.assertEqual((p["product"], p["component"]), (FFA, "Media"))


class TestVerdictFields(unittest.TestCase):
    def test_the_pair_is_one_line_and_survives_a_rebuild(self):
        v = schema.Verdict(decision="abstain", abstain_reason="r", product=" Firefox for\nAndroid",
                           component="Media ", component_reason="autoplay")
        self.assertEqual((v.product, v.component), (FFA, "Media"))
        kept = schema.kept_analysis(v)
        self.assertEqual((kept["product"], kept["component"], kept["component_reason"]),
                         (FFA, "Media", "autoplay"))

    def test_older_dossiers_read_back_empty(self):
        v = schema.Verdict(decision="abstain", abstain_reason="r")
        self.assertEqual((v.product, v.component, v.component_reason), ("", "", ""))


class TestComponentChoices(unittest.TestCase):
    def _choices(self, component, details):
        with mock.patch.object(se.bugcomponents, "_load", return_value={"a.kt": [FFA, component]}), \
                mock.patch.object(se, "_product_details", return_value=details) as products:
            choices = se.component_choices({"frames": [{"filename": "a.kt"}]})
        return choices, products

    def test_a_general_stack_lists_the_products_components(self):
        choices, products = self._choices("General", (FFA, {"Media": "Media bugs", "General": ""}))
        self.assertEqual(choices, {"product": FFA,
                                   "components": [["General", ""], ["Media", "Media bugs"]]})
        products.assert_called_once_with(FFA)

    def test_specific_stacks_skip_bugzilla(self):
        choices, products = self._choices("Media", None)
        self.assertIsNone(choices)
        products.assert_not_called()

    def test_unavailable_or_long_component_lists_give_no_choices(self):
        self.assertIsNone(self._choices("General", None)[0])
        large_product = {str(i): "" for i in range(se._MAX_COMPONENT_CHOICES + 1)}
        self.assertIsNone(self._choices("General", (FFA, large_product))[0])

    def test_both_briefs_render_the_list(self):
        choices = {"product": FFA, "components": [["Media", "Media bugs"]]}
        brief = {"uuid": "u", "signature": "S", "component_choices": choices}
        self.assertIn("- Media: Media bugs", triage._user_prompt(brief))
        self.assertIn("- Media: Media bugs", spike_agent._user_prompt(brief))


if __name__ == "__main__":
    unittest.main()
