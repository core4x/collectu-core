import base64
import datetime
import importlib.util
import json
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

# Internal imports.
import models

HAS_OPENCV: bool = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None
"""Whether the image of a real numpy array can be encoded here: the core does not require numpy and OpenCV."""


class _Array:
    """
    Stands in for a numpy array or number, which the core does not require.
    """

    def __init__(self, shape: tuple, dtype: str = "uint8", value=None, text: str = None):
        self.shape = shape
        self.dtype = dtype
        self.value = value
        self.text = text

    def tolist(self):
        return self.value

    def item(self):
        return self.value

    def __str__(self):
        return self.text if self.text is not None else str(self.value)


def _opencv(encoded: bytes = b"\xff\xd8\xff jpeg", success: bool = True):
    """
    :returns: A stand-in for OpenCV which records how it encodes.
    """
    calls = []

    def imencode(extension, image, parameters):
        calls.append((extension, image, parameters))
        return success, SimpleNamespace(tobytes=lambda: encoded)

    return SimpleNamespace(imencode=imencode, IMWRITE_JPEG_QUALITY=1, calls=calls)


class TestToJson(unittest.TestCase):
    """
    models.to_json: JSON of the data of modules, with what JSON can not hold as it is made useful.
    """

    def test_an_image_becomes_a_base64_jpeg(self):
        for shape in ((1080, 1920, 3), (1080, 1920), (20, 40, 1), (20, 40, 4)):
            with self.subTest(shape=shape):
                opencv = _opencv()
                with mock.patch.dict(sys.modules, {"cv2": opencv}):
                    text = models.to_json({"image": _Array(shape), "count": 3})
                self.assertEqual(json.loads(text), {"image": base64.b64encode(b"\xff\xd8\xff jpeg").decode(),
                                                    "count": 3})
                self.assertEqual([(extension, parameters) for extension, _, parameters in opencv.calls],
                                 [(".jpg", [opencv.IMWRITE_JPEG_QUALITY, 95])])

    def test_an_image_without_opencv_names_the_module_which_encodes_it(self):
        with mock.patch.dict(sys.modules, {"cv2": None}):
            with self.assertRaisesRegex(TypeError, r"uint8 1080x1920x3.*processors\.image_processing\.encode_image_1"):
                models.to_json({"image": _Array((1080, 1920, 3))})

    def test_an_image_opencv_can_not_encode_raises(self):
        with mock.patch.dict(sys.modules, {"cv2": _opencv(success=False)}):
            with self.assertRaisesRegex(TypeError, "Could not encode"):
                models.to_json([_Array((2, 2, 3))])

    def test_an_error_of_opencv_is_a_type_error(self):
        def imencode(extension, image, parameters):
            raise RuntimeError("(-215:Assertion failed) !image.empty() in function 'imencode'")

        with mock.patch.dict(sys.modules, {"cv2": SimpleNamespace(imencode=imencode, IMWRITE_JPEG_QUALITY=1)}):
            with self.assertRaisesRegex(TypeError, "Could not encode the image .*Assertion failed"):
                models.to_json([_Array((2, 2, 3))])

    def test_other_arrays_become_lists(self):
        # Numbers of another type, or of more channels, are no image: JPEG would ruin them.
        for array in (_Array((2, 2), "float32", [[0.5, 1.0], [1.5, 2.0]]), _Array((3,), "uint8", [1, 2, 3]),
                      _Array((1, 1, 5), "uint8", [[[1, 2, 3, 4, 5]]]), _Array((1, 1, 1, 1), "uint8", [[[[7]]]])):
            with self.subTest(shape=array.shape, dtype=array.dtype):
                with mock.patch.dict(sys.modules, {"cv2": None}):
                    self.assertEqual(json.loads(models.to_json({"value": array})), {"value": array.value})

    def test_numpy_numbers_become_numbers(self):
        self.assertEqual(models.to_json(_Array((), "int64", 7)), "7")
        self.assertEqual(models.to_json(_Array((), "bool", True)), "true")
        self.assertEqual(models.to_json(_Array((), "float64", 0.1)), "0.1")
        # A float32 is converted by its short text: its value as float64 is 0.10000000149011612.
        float32 = _Array((), "float32", 0.10000000149011612, text="0.1")
        float32.dtype = SimpleNamespace(kind="f", itemsize=4, __str__=lambda self: "float32")
        self.assertEqual(models.to_json(float32), "0.1")

    def test_bytes_become_base64(self):
        for value in (b"\x89PNG\x00\xff", bytearray(b"\x89PNG\x00\xff"), memoryview(b"\x89PNG\x00\xff")):
            with self.subTest(type=type(value).__name__):
                self.assertEqual(models.to_json({"raw": value}), '{"raw": "iVBORwD/"}')

    def test_times_become_iso_8601(self):
        time = datetime.datetime(2026, 12, 13, 8, 30, 0, 125000, tzinfo=datetime.timezone.utc)
        self.assertEqual(json.loads(models.to_json({"time": time, "date": time.date(), "clock": time.time()})),
                         {"time": "2026-12-13T08:30:00.125000+00:00", "date": "2026-12-13",
                          "clock": "08:30:00.125000"})

    def test_anything_else_becomes_its_text(self):
        identifier = uuid.UUID("12345678-1234-5678-1234-567812345678")
        self.assertEqual(models.to_json({"id": identifier, "set": {1}}),
                         '{"id": "12345678-1234-5678-1234-567812345678", "set": "{1}"}')

    def test_passes_the_arguments_of_json_dumps_on(self):
        self.assertEqual(models.to_json({"b": "ä", "a": 1}, sort_keys=True, ensure_ascii=False), '{"a": 1, "b": "ä"}')

    def test_json_default_is_the_default_of_json_dumps(self):
        self.assertEqual(json.dumps({"raw": b"\x00"}, default=models.json_default), '{"raw": "AA=="}')

    @unittest.skipUnless(HAS_OPENCV, "numpy and OpenCV are not installed")
    def test_a_real_image_and_numbers(self):
        import cv2
        import numpy as np
        image = np.zeros((20, 40, 3), dtype=np.uint8)
        image[:, :20] = (0, 0, 255)
        fields = json.loads(models.to_json({"image": image, "mask": np.zeros((2, 2), np.float32),
                                            "score": np.float32(0.1), "count": np.int64(3)}))
        decoded = cv2.imdecode(np.frombuffer(base64.b64decode(fields["image"]), np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape, (20, 40, 3))
        self.assertGreater(decoded[10, 5, 2], 200)
        self.assertEqual((fields["mask"], fields["score"], fields["count"]), ([[0.0, 0.0], [0.0, 0.0]], 0.1, 3))


class TestDataToJson(unittest.TestCase):
    """
    models.Data.to_json: the data object as JSON, as models.to_json writes it.
    """

    def test_writes_the_data_object_with_its_keys_in_order(self):
        time = datetime.datetime(2026, 12, 13, 8, 30, tzinfo=datetime.timezone.utc)
        data = models.Data(measurement="camera", fields={"count": 3, "raw": b"\x00\xff"}, tags={"line": "1"},
                           time=time)
        self.assertEqual(data.to_json(), '{"measurement": "camera", "fields": {"count": 3, "raw": "AP8="}, '
                                         '"time": "2026-12-13T08:30:00+00:00", "tags": {"line": "1"}}')

    def test_writes_an_image_as_base64_jpeg(self):
        data = models.Data(measurement="camera", fields={"image": _Array((2, 2, 3))})
        with mock.patch.dict(sys.modules, {"cv2": _opencv()}):
            self.assertEqual(json.loads(data.to_json())["fields"],
                             {"image": base64.b64encode(b"\xff\xd8\xff jpeg").decode()})

    def test_leaves_out_what_a_module_set_on_the_object(self):
        data = models.Data(measurement="m")
        data.note = "set by a module"
        self.assertEqual(sorted(json.loads(data.to_json())), ["fields", "measurement", "tags", "time"])

    def test_passes_the_arguments_of_json_dumps_on(self):
        data = models.Data(measurement="ä", time=datetime.datetime(2026, 12, 13))
        self.assertEqual(data.to_json(ensure_ascii=False, sort_keys=True),
                         '{"fields": {}, "measurement": "ä", "tags": {}, "time": "2026-12-13T00:00:00"}')


class TestEncodeImage(unittest.TestCase):
    """
    models.encode_image: an image as file, for the outputs which store or send it as such.
    """

    def test_encodes_as_jpeg_or_as_the_given_type(self):
        opencv = _opencv(encoded=b"file")
        with mock.patch.dict(sys.modules, {"cv2": opencv}):
            self.assertEqual(models.encode_image(_Array((2, 2, 3))), b"file")
            self.assertEqual(models.encode_image(_Array((2, 2, 3)), extension=".png"), b"file")
        self.assertEqual([(extension, parameters) for extension, _, parameters in opencv.calls],
                         [(".jpg", [opencv.IMWRITE_JPEG_QUALITY, 95]), (".png", [])])

    def test_is_image_knows_the_images_opencv_encodes(self):
        self.assertTrue(models.is_image(_Array((2, 2, 3))))
        self.assertFalse(models.is_image(_Array((2, 2, 3), "float32")))
        self.assertFalse(models.is_image(_Array((2, 2, 2))))
        self.assertFalse(models.is_image("image"))
        self.assertFalse(models.is_image(b"\xff\xd8\xff"))


if __name__ == '__main__':
    unittest.main()
