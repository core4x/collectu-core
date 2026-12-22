import collections
import copy
import datetime
import unittest
from unittest import mock

# Internal imports.
import models


class _Changeable:
    """
    Something a module may put into a field, which the copy of a data object must not share.
    """

    def __init__(self):
        self.values = [1]


class TestCopyOfData(unittest.TestCase):
    """
    Every link hands its module a copy of its own (copy.deepcopy), which that module may change as it likes.
    """

    @staticmethod
    def _data() -> models.Data:
        return models.Data(measurement="press",
                           fields={"number": 1.5, "count": 3, "text": "ok", "flag": True, "nothing": None,
                                   "raw": b"\x00", "list": [1, [2]], "nested": {"inner": [3]},
                                   "ordered": collections.OrderedDict(a=[4]), "changeable": _Changeable()},
                           time=datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc),
                           tags={"line": "3", "parts": ["a"]})

    def test_the_copy_equals_the_original(self):
        data = self._data()
        del data.fields["changeable"]

        copied = copy.deepcopy(data)

        self.assertIs(type(copied), models.Data)
        self.assertEqual(copied, data)
        self.assertEqual(list(copied.fields), list(data.fields), "In the same order.")
        self.assertEqual({name: type(value) for name, value in copied.fields.items()},
                         {name: type(value) for name, value in data.fields.items()})

    def test_a_change_of_the_copy_does_not_reach_the_original(self):
        data = self._data()

        copied = copy.deepcopy(data)
        copied.measurement = "changed"
        copied.fields["number"] = 0
        copied.fields["new"] = 1
        copied.fields["list"][1].append("changed")
        copied.fields["nested"]["inner"].append("changed")
        copied.fields["ordered"]["a"].append("changed")
        copied.fields["changeable"].values.append("changed")
        copied.tags["line"] = "changed"
        copied.tags["parts"].append("changed")

        self.assertEqual(data.fields.pop("changeable").values, [1])
        expected = self._data()
        del expected.fields["changeable"]
        self.assertEqual(data, expected)

    def test_what_a_module_set_on_the_object_is_copied_as_well(self):
        data = self._data()
        data.note = ["mine"]

        copied = copy.deepcopy(data)
        copied.note.append("changed")

        self.assertEqual(data.note, ["mine"])
        self.assertEqual(copied.note, ["mine", "changed"])

    def test_what_is_shared_within_the_object_is_shared_within_the_copy(self):
        shared = [1]
        data = models.Data(measurement="press", fields={"a": shared, "b": shared}, tags={"c": shared})
        data.same_fields = data.fields

        copied = copy.deepcopy(data)

        self.assertIsNot(copied.fields["a"], shared)
        self.assertIs(copied.fields["a"], copied.fields["b"])
        self.assertIs(copied.fields["a"], copied.tags["c"])
        self.assertIs(copied.same_fields, copied.fields)

    def test_an_object_which_contains_itself_can_be_copied(self):
        data = models.Data(measurement="press")
        data.fields["self"] = data
        data.fields["fields"] = data.fields

        copied = copy.deepcopy(data)

        self.assertIsNot(copied, data)
        self.assertIs(copied.fields["self"], copied)
        self.assertIs(copied.fields["fields"], copied.fields)

    def test_an_object_within_a_container_can_be_copied(self):
        data = self._data()

        first, second = copy.deepcopy([data, data])

        self.assertIsNot(first, data)
        self.assertIs(first, second)

    def test_only_what_can_change_is_copied(self):
        """
        An object passes several links, and most of its values are numbers and strings.
        """
        data = models.Data(measurement="press", fields={"number": 1.5, "count": 3, "text": "ok", "flag": True,
                                                        "nothing": None, "list": [1]}, tags={"line": "3"})
        values = data.fields["list"]
        deepcopy = copy.deepcopy
        with mock.patch.object(copy, "deepcopy", side_effect=deepcopy) as copied:
            deepcopy(data)

        self.assertEqual([call.args[0] for call in copied.call_args_list], [values])


if __name__ == '__main__':
    unittest.main()
