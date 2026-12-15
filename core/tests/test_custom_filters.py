import json
import unittest

from core.custom_filters import (
    CustomFilterWizardInterface,
    CustomFilterRegistryPoint,
    CustomFilterWizardStorage,
)
from core.models.openimis_graphql_test_case import (
    BaseTestContext,
    openIMISGraphQLTestCase,
)
from core.test_helpers import create_test_interactive_user


class DummyCustomFilterA(CustomFilterWizardInterface):
    pass


class DummyCustomFilterB(CustomFilterWizardInterface):
    pass


class TestCustomFilterRegistryPoint(unittest.TestCase):

    def setUp(self):
        # Clear registry before each test
        CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS.clear()

    def test_register_single_filter(self):
        CustomFilterRegistryPoint.register_custom_filters(
            "test_module", [DummyCustomFilterA]
        )

        registered = CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS
        self.assertIn("test_module", registered)
        self.assertEqual(len(registered["test_module"]), 1)
        self.assertEqual(
            registered["test_module"][0]["class_reference"], DummyCustomFilterA
        )

    def test_register_multiple_filters(self):
        CustomFilterRegistryPoint.register_custom_filters(
            "test_module", [DummyCustomFilterA, DummyCustomFilterB]
        )

        registered = CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS[
            "test_module"
        ]
        self.assertEqual(len(registered), 2)
        self.assertCountEqual(
            [entry["class_reference"] for entry in registered],
            [DummyCustomFilterA, DummyCustomFilterB],
        )

    def test_register_overwrites_duplicate_class(self):
        # First registration
        CustomFilterRegistryPoint.register_custom_filters(
            "test_module", [DummyCustomFilterA]
        )
        # Simulate re-registering DummyCustomFilterA (e.g., on reload)
        CustomFilterRegistryPoint.register_custom_filters(
            "test_module", [DummyCustomFilterA]
        )

        registered = CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS[
            "test_module"
        ]
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0]["class_reference"], DummyCustomFilterA)

    def test_register_same_class_in_different_modules(self):
        CustomFilterRegistryPoint.register_custom_filters(
            "module_a", [DummyCustomFilterA]
        )
        CustomFilterRegistryPoint.register_custom_filters(
            "module_b", [DummyCustomFilterA]
        )

        registered = CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS
        self.assertIn("module_a", registered)
        self.assertIn("module_b", registered)
        self.assertEqual(len(registered["module_a"]), 1)
        self.assertEqual(len(registered["module_b"]), 1)
        self.assertEqual(registered["module_a"][0]["module"], "module_a")
        self.assertEqual(registered["module_b"][0]["module"], "module_b")


class OptionsCustomFilterWizard(CustomFilterWizardInterface):
    """Wizard offering one plain field and one field with a list of options."""

    def get_type_of_object(self):
        return "OptionsObject"

    def load_definition(self, tuple_type, **kwargs):
        return [
            tuple_type(field="notes", filter=["icontains"], type="string"),
            tuple_type(
                field="residence",
                filter=["iexact"],
                type="string",
                options=[
                    {"value": "1", "label": "Rural"},
                    {"value": "2", "label": "Urban"},
                ],
            ),
        ]


class LegacyCustomFilterWizard(CustomFilterWizardInterface):
    """Wizard written before options existed: positional tuple, three values."""

    def get_type_of_object(self):
        return "LegacyObject"

    def load_definition(self, tuple_type, **kwargs):
        return [tuple_type("income", ["lt", "gte"], "integer")]


class TestCustomFilterOptionsDefinition(unittest.TestCase):

    def setUp(self):
        CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS.clear()
        CustomFilterRegistryPoint.register_custom_filters(
            "options_module", [OptionsCustomFilterWizard, LegacyCustomFilterWizard]
        )

    def tearDown(self):
        CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS.clear()

    def test_definition_carries_options_when_the_wizard_sets_them(self):
        definition = CustomFilterWizardStorage.build_custom_filters_definition(
            "options_module", "OptionsObject"
        )

        by_field = {item.field: item for item in definition}
        self.assertEqual(
            by_field["residence"].options,
            [{"value": "1", "label": "Rural"}, {"value": "2", "label": "Urban"}],
        )
        self.assertIsNone(by_field["notes"].options)

    def test_wizard_not_setting_options_is_unchanged(self):
        definition = CustomFilterWizardStorage.build_custom_filters_definition(
            "options_module", "LegacyObject"
        )

        self.assertEqual(len(definition), 1)
        self.assertEqual(definition[0].field, "income")
        self.assertEqual(definition[0].filter, ["lt", "gte"])
        self.assertEqual(definition[0].type, "integer")
        self.assertIsNone(definition[0].options)


class TestCustomFilterOptionsGraphQL(openIMISGraphQLTestCase):

    QUERY = """
    query ($module: String!, $object: String!) {
      customFilters(moduleName: $module, objectTypeName: $object) {
        possibleFilters { field filter type options { value label } }
      }
    }
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = create_test_interactive_user(username="cf_options_user")
        cls.headers = {
            "HTTP_AUTHORIZATION": f"Bearer {BaseTestContext(user=cls.user).get_jwt()}"
        }

    def setUp(self):
        super().setUp()
        CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS.clear()
        CustomFilterRegistryPoint.register_custom_filters(
            "options_module", [OptionsCustomFilterWizard, LegacyCustomFilterWizard]
        )
        self.addCleanup(
            CustomFilterRegistryPoint.REGISTERED_CUSTOM_FILTER_WIZARDS.clear
        )

    def _possible_filters(self, object_type):
        response = self.query(
            self.QUERY,
            variables={"module": "options_module", "object": object_type},
            headers=self.headers,
        )
        self.assertResponseNoErrors(response)
        return json.loads(response.content)["data"]["customFilters"]["possibleFilters"]

    def test_options_are_served_as_value_and_label(self):
        by_field = {f["field"]: f for f in self._possible_filters("OptionsObject")}

        self.assertEqual(
            by_field["residence"]["options"],
            [
                {"value": "1", "label": "Rural"},
                {"value": "2", "label": "Urban"},
            ],
        )
        self.assertEqual(by_field["residence"]["filter"], ["iexact"])
        self.assertEqual(by_field["residence"]["type"], "string")
        self.assertIsNone(by_field["notes"]["options"])

    def test_wizard_without_options_serves_null_options(self):
        filters = self._possible_filters("LegacyObject")

        self.assertEqual(
            filters,
            [
                {
                    "field": "income",
                    "filter": ["lt", "gte"],
                    "type": "integer",
                    "options": None,
                }
            ],
        )
