"""
The binary frame a dashboard card is sent in: a JSON header, and the large binary values of the card after it as raw
bytes rather than as base64 inside the JSON.
"""
import base64
import json
import os
import struct
import unittest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "card_frames.py")):
        raise ImportError("The interface submodule is not checked out.")
    from interface.api_v1.card_frames import encode_card_frame

    api_available = True
except ImportError:
    api_available = False


def not_json(constant: str):
    """
    Python reads the `NaN` and `Infinity` it writes, a browser refuses the whole document.
    """
    raise ValueError(f"{constant} is not JSON.")


def decode(frame: bytes) -> tuple[dict, list[bytes]]:
    """
    Reads a frame the way the dashboard does.

    :returns: The header, and the bytes of each attachment.
    """
    (length,) = struct.unpack_from("<I", frame, 0)
    header = json.loads(frame[4:4 + length].decode("utf-8"), parse_constant=not_json)
    return header, [frame[offset:offset + size] for offset, size in header["attachments"]]


class Array:
    """
    An array as the encoder reads one: what a numpy array offers, without numpy, which the Core does not require.
    """

    def __init__(self, dtype: str, shape: tuple, data: bytes):
        self.dtype, self.shape, self._data = dtype, shape, data

    def tobytes(self) -> bytes:
        return self._data


@unittest.skipUnless(api_available, "The interface submodule is not available.")
class TestCardFrames(unittest.TestCase):

    def test_a_card_without_binary_values_is_all_json(self):
        header, attachments = decode(encode_card_frame({"id": "text", "type": "text", "data": {"value": 1}}, 3))

        self.assertEqual(header, {"version": 3, "attachments": [],
                                  "payload": {"id": "text", "type": "text", "data": {"value": 1}}})
        self.assertEqual(attachments, [])

    def test_the_image_of_an_image_card_is_sent_as_its_bytes(self):
        jpeg = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 40
        payload = {"id": "camera", "type": "image",
                   "data": {"time": "t", "fields": {"image": base64.b64encode(jpeg).decode()}, "tags": {}}}

        header, attachments = decode(encode_card_frame(payload, 1))

        self.assertEqual(header["payload"]["data"]["fields"]["image"], {"$bin": 0})
        self.assertEqual(attachments, [jpeg])

    def test_an_array_in_the_binary_form_of_the_modules_is_sent_as_its_bytes(self):
        voxels = bytes(range(250)) * 3
        payload = {"id": "lidar", "type": "point_cloud",
                   "data": {"fields": {"positions": {"dtype": "uint8", "data": base64.b64encode(voxels).decode()},
                                       "resolution": 0.05}}}

        header, attachments = decode(encode_card_frame(payload, 1))

        self.assertEqual(header["payload"]["data"]["fields"]["positions"], {"dtype": "uint8", "data": {"$bin": 0}})
        self.assertEqual(header["payload"]["data"]["fields"]["resolution"], 0.05)
        self.assertEqual(attachments, [voxels])

    def test_the_audio_of_an_audio_card_is_sent_as_its_bytes(self):
        first, second = b"\x01\x00" * 100, b"\x02\x00" * 100
        payload = {"id": "microphone", "type": "audio", "stream": "s",
                   "chunks": [{"sequence": 1, "audio": base64.b64encode(first).decode(), "sample_rate": 16000},
                              {"sequence": 2, "audio": base64.b64encode(second).decode(), "sample_rate": 16000}]}

        header, attachments = decode(encode_card_frame(payload, 1))

        self.assertEqual([chunk["audio"] for chunk in header["payload"]["chunks"]], [{"$bin": 0}, {"$bin": 1}])
        self.assertEqual(attachments, [first, second])

    def test_bytes_and_arrays_are_sent_as_their_bytes(self):
        values = struct.pack("<12f", *range(12))
        payload = {"id": "custom", "type": "custom", "raw": b"\x00\x01\x02", "array": Array("float32", (4, 3), values)}

        header, attachments = decode(encode_card_frame(payload, 1))

        self.assertEqual(header["payload"]["raw"], {"$bin": 0})
        self.assertEqual(header["payload"]["array"], {"$bin": 1, "dtype": "float32", "shape": [4, 3]})
        self.assertEqual(attachments, [b"\x00\x01\x02", values])

    def test_a_single_value_with_a_dtype_is_sent_as_its_text(self):
        # Such as a numpy scalar a model puts into a data object.
        value = Array("float32", (), struct.pack("<f", 0.5))

        header, attachments = decode(encode_card_frame({"id": "text", "type": "text", "value": value}, 1))

        self.assertEqual(header["payload"]["value"], str(value))
        self.assertEqual(attachments, [])

    def test_every_attachment_starts_aligned_to_8_bytes(self):
        payload = {"id": "custom", "type": "custom", "a": b"\x01" * 3, "b": b"\x02" * 5, "c": b"\x03" * 8}

        header, _ = decode(encode_card_frame(payload, 1))

        self.assertEqual([offset % 8 for offset, _ in header["attachments"]], [0, 0, 0])

    def test_a_value_that_is_not_base64_stays_as_it_is(self):
        payload = {"id": "camera", "type": "image", "data": {"fields": {"image": "not base64!"}}}

        header, attachments = decode(encode_card_frame(payload, 1))

        self.assertEqual(header["payload"]["data"]["fields"]["image"], "not base64!")
        self.assertEqual(attachments, [])

    def test_a_missing_reading_is_sent_as_null(self):
        """
        A module without a reading shows NaN. A frame the dashboard can not read is never acknowledged, and after two
        of them the card is sent nothing anymore.
        """
        nan, infinity = float("nan"), float("inf")
        series = [{"name": "t", "values": [1.5, nan, -infinity]}]
        header, _ = decode(encode_card_frame({"type": "chart", "series": series, "limits": (0, infinity),
                                              "names": {nan: "none", 1.5: "some"}}, 1))
        self.assertEqual(header["payload"], {"type": "chart", "series": [{"name": "t", "values": [1.5, None, None]}],
                                             "limits": [0, None], "names": {"NaN": "none", "1.5": "some"}})
        self.assertEqual(len(series[0]["values"]), 3)
        self.assertNotIn(None, series[0]["values"], "The content is the module's, and stays as it is.")

    def test_values_json_cannot_hold_are_sent_as_text_as_before(self):
        header, _ = decode(encode_card_frame({"id": "time", "type": "text", "when": object}, 1))

        self.assertEqual(header["payload"]["when"], str(object))


if __name__ == "__main__":
    unittest.main()
