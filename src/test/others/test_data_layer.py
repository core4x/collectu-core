"""
The registered modules (data_layer.ModuleRegistry): module names are not case sensitive, so a module is found however
the case of its name is written.
"""
import unittest

# Internal imports.
import data_layer


class TestModuleName(unittest.TestCase):

    def test_a_module_name_is_written_in_lower_case(self):
        self.assertEqual(data_layer.module_name("Inputs.OPCUA.Client_1.Variable"), "inputs.opcua.client_1.variable")

    def test_what_is_no_text_is_left_as_it_is(self):
        self.assertIsNone(data_layer.module_name(None))
        self.assertEqual(data_layer.module_name(7), 7)


class TestModuleRegistry(unittest.TestCase):

    def setUp(self):
        self.registry = data_layer.ModuleRegistry({"Outputs.Test.Collector_1": "collector"})

    def test_a_name_is_stored_in_lower_case(self):
        self.registry["Processors.Test.Multiplier_1"] = "multiplier"
        self.assertEqual(list(self.registry), ["outputs.test.collector_1", "processors.test.multiplier_1"])

    def test_a_module_is_found_however_its_name_is_written(self):
        for name in ("outputs.test.collector_1", "OUTPUTS.TEST.COLLECTOR_1", "Outputs.test.Collector_1"):
            with self.subTest(name=name):
                self.assertIn(name, self.registry)
                self.assertEqual(self.registry[name], "collector")
                self.assertEqual(self.registry.get(name), "collector")

    def test_a_module_registered_again_in_another_case_replaces_the_first(self):
        self.registry["outputs.test.COLLECTOR_1"] = "newer"
        self.assertEqual(dict(self.registry), {"outputs.test.collector_1": "newer"})

    def test_an_unknown_module_is_not_found(self):
        self.assertNotIn("outputs.test.missing_1", self.registry)
        self.assertIsNone(self.registry.get("outputs.test.missing_1"))
        self.assertEqual(self.registry.get("outputs.test.missing_1", "default"), "default")
        with self.assertRaises(KeyError):
            _ = self.registry["outputs.test.missing_1"]

    def test_a_module_is_removed_however_its_name_is_written(self):
        self.assertEqual(self.registry.pop("OUTPUTS.test.collector_1"), "collector")
        self.registry["outputs.test.other_1"] = "other"
        del self.registry["Outputs.Test.Other_1"]
        self.assertEqual(dict(self.registry), {})

    def test_a_copy_is_a_registry_as_well(self):
        copy = self.registry.copy()
        self.assertIsInstance(copy, data_layer.ModuleRegistry)
        self.assertEqual(copy.get("OUTPUTS.TEST.COLLECTOR_1"), "collector")

    def test_the_registry_of_the_app_is_one(self):
        self.assertIsInstance(data_layer.registered_modules, data_layer.ModuleRegistry)


if __name__ == '__main__':
    unittest.main()
