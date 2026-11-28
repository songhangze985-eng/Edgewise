import unittest

from app.research.survey_engine import survey_condition_matches


class TestSurveyConditions(unittest.TestCase):
    def test_eligibility_uses_the_stored_field_names_and_aliases(self):
        cases = [
            (None, {}, True),
            ("entry_channel_in:agent,creator", {"B1": "creator"}, True),
            ("entry_channel_in:agent,creator", {"entry_channel": "web"}, False),
            ("entry_channel_eq:web", {"B1": "agent", "entry_channel": "web"}, False),
            ("entry_channel_eq:web", {"entry_channel": "web"}, True),
            ("institution_id_present", {"I5-auto": "org"}, True),
            ("institution_id_present", {}, False),
            ("unknown", {}, True),
        ]
        for condition, fields, matches in cases:
            with self.subTest(condition=condition, fields=fields):
                self.assertEqual(survey_condition_matches(condition, fields, {}), matches)
