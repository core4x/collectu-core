"""
The data of modules as JSON, and images as files.

Images pass through a pipeline as OpenCV has them: numpy arrays. JSON can not hold them, nor bytes, numpy numbers or
times: `json_default` makes them something useful, so an output writing JSON writes what a reader can use.

The core requires neither numpy nor OpenCV: an array is recognized by its `dtype` and `shape`, and OpenCV is imported
only to encode an image - every module which produces one requires OpenCV.
"""
import base64
import datetime
import json
from typing import Any

JPEG_QUALITY: int = 95
"""The quality of the JPEG an image is encoded as, if not given otherwise (1 = smallest, 100 = best)."""


def is_image(value: Any) -> bool:
    """
    :param value: A value of the data of a module.
    :returns: Whether it is an image OpenCV encodes: a numpy array of uint8, height x width, gray, or with 1, 3 (BGR)
        or 4 (BGRA) channels.
    """
    shape = getattr(value, "shape", None)
    if str(getattr(value, "dtype", "")) != "uint8" or not isinstance(shape, tuple):
        return False
    return len(shape) == 2 or (len(shape) == 3 and shape[2] in (1, 3, 4))


def _describe(image: Any) -> str:
    """
    :returns: The type and size of an array, e.g. `uint8 1080x1920x3`.
    """
    return "{0} {1}".format(image.dtype, "x".join(str(size) for size in image.shape))


def encode_image(image: Any, extension: str = ".jpg", quality: int = JPEG_QUALITY) -> bytes:
    """
    Encode an image as file.

    :param image: The image: a numpy array as OpenCV has it.
    :param extension: The type of the file, e.g. `.jpg` or `.png`.
    :param quality: The quality of a JPEG (1 = smallest, 100 = best).
    :returns: The content of the file.
    :raises TypeError: If OpenCV is not installed, or could not encode the image.
    """
    try:
        import cv2
    except ImportError:
        raise TypeError("An image ({0}) can not be encoded without OpenCV: put "
                        "processors.image_processing.encode_image_1 in front of the module.".format(_describe(image)))
    parameters = [cv2.IMWRITE_JPEG_QUALITY, int(quality)] if extension.lower() in (".jpg", ".jpeg") else []
    try:
        success, encoded = cv2.imencode(extension, image, parameters)
    except Exception as e:
        raise TypeError("Could not encode the image ({0}) as '{1}': {2}".format(_describe(image), extension, str(e)))
    if not success:
        raise TypeError("Could not encode the image ({0}) as '{1}'.".format(_describe(image), extension))
    return encoded.tobytes()


def _number(value: Any) -> Any:
    """
    :param value: A numpy number.
    :returns: It as python number. A float of less than 64 bits by its short text, since its exact value as float
        is not what it shows: np.float32(0.1) is 0.10000000149011612.
    """
    dtype = getattr(value, "dtype", None)
    if getattr(dtype, "kind", None) == "f" and getattr(dtype, "itemsize", 8) < 8:
        return float(str(value))
    return value.item()


def json_default(value: Any) -> Any:
    """
    The `default` of json.dumps for the data of modules - for the values JSON can not hold as they are:

    - An image (see `is_image`): a JPEG, base64 encoded.
    - Other numpy arrays: lists. Numpy numbers: numbers.
    - Bytes: base64.
    - Times and dates: ISO 8601.
    - Anything else: its text.

    :param value: A value json.dumps can not write.
    :returns: What it writes instead.
    :raises TypeError: If an image can not be encoded.
    """
    if hasattr(value, "dtype") and isinstance(getattr(value, "shape", None), tuple):
        if is_image(value):
            return base64.b64encode(encode_image(value)).decode("ascii")
        if len(value.shape) == 0:
            return _number(value)
        return value.tolist()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def to_json(value: Any, **kwargs) -> str:
    """
    json.dumps for the data of modules: write data as JSON with it, e.g. `models.to_json(data.fields)`.

    :param value: What to write.
    :param kwargs: The arguments of json.dumps, e.g. `indent`.
    :returns: The JSON.
    :raises TypeError: If an image can not be encoded.
    """
    return json.dumps(value, default=json_default, **kwargs)
