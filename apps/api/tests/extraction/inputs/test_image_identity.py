"""An image is identified by its decoded content, not its encoded bytes (M1 PR 9b).

PNG/JPEG encoders differ by platform (zlib 1.3.2 on Windows vs 1.2.13 on Linux gave other
bytes for the same pixels in 39 of 41 eval images), so a replay fingerprint or a document
id over the encoded bytes recorded on Linux missed on Windows. Both now use
`ImagePart.content_key()`: media type, mode, size and the SHA-256 of the decoded pixels.
"""

import base64
import hashlib
import io
from dataclasses import replace

import pytest
import structlog
from PIL import Image

from app.extraction.extract import DocumentInput, document_id
from app.extraction.inputs import ParsedDocument, parse_document, run_parsers
from app.extraction.inputs.errors import InputError
from app.extraction.inputs.image import encode_for_model, image_part
from app.extraction.inputs.limits import MAX_IMAGE_SIDE
from app.extraction.inputs.wire import decode, encode
from app.llm.types import FINGERPRINT_VERSION, ImageMediaType, ImagePart, TextPart
from tests.extraction.test_extract import SALT
from tests.llm.helpers import make_request

# 4 x 3, every pixel different: a pixel-level change can't hide in a flat area.
_PIXELS = [(x * 60, y * 80, (x + y) * 25) for y in range(3) for x in range(4)]


def synthetic(mode: str = "RGB", size: tuple[int, int] = (4, 3)) -> Image.Image:
    image = Image.new("RGB", size)
    image.putdata([_PIXELS[i % len(_PIXELS)] for i in range(size[0] * size[1])])
    return image if mode == "RGB" else image.convert(mode)


def png(image: Image.Image, **options: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", **options)
    return buffer.getvalue()


def part(data: bytes, media_type: ImageMediaType = "image/png") -> ImagePart:
    return image_part(data, media_type)


def fingerprint(image: ImagePart) -> str:
    return make_request(content=(TextPart("page"), image)).fingerprint()


def doc_id(image: ImagePart) -> str:
    return document_id(DocumentInput(text="PO 1", images=(image,)), salt=SALT)


def both(image: ImagePart) -> tuple[str, str]:
    return fingerprint(image), doc_id(image)


# ----- same pixels, other bytes: same identity -----


def test_the_same_pixels_at_every_compression_level_have_one_identity() -> None:
    image = synthetic()
    encodings = [png(image, compress_level=level) for level in range(10)]
    encodings += [png(image, optimize=True), png(image, compress_level=1, compress_type=1)]
    parts = [part(data) for data in encodings]
    assert len({p.data for p in parts}) > 1  # the bytes really differ
    assert len({both(p) for p in parts}) == 1


def test_an_identical_pixel_reencode_has_the_same_identity() -> None:
    # PNG -> pixels -> PNG again, stored uncompressed: other bytes, the same pixels.
    first = png(synthetic())
    with Image.open(io.BytesIO(first)) as decoded:
        decoded.load()
        again = png(decoded, compress_level=0)
    assert first != again
    assert both(part(first)) == both(part(again))


def test_identity_is_of_the_decoded_bytes_not_the_encoder_input() -> None:
    # A JPEG's identity is what a decoder gets back from the bytes sent, so a different
    # JPEG encoder output is a different request (strict replay), even for the same input.
    image = synthetic(size=(16, 16))
    a, b = (io.BytesIO(), io.BytesIO())
    image.save(a, format="JPEG", quality=95)
    image.save(b, format="JPEG", quality=40)
    assert both(part(a.getvalue(), "image/jpeg")) != both(part(b.getvalue(), "image/jpeg"))


# ----- other content: other identity -----


def test_one_changed_pixel_changes_both() -> None:
    image = synthetic()
    changed = image.copy()
    r, g, b = changed.getpixel((2, 1))  # type: ignore[misc]
    changed.putpixel((2, 1), (r, g, b ^ 1))
    assert fingerprint(part(png(image))) != fingerprint(part(png(changed)))
    assert doc_id(part(png(image))) != doc_id(part(png(changed)))


def test_another_mode_changes_both() -> None:
    # A grey image stored as L and as RGB: the same visible picture, other decoded content.
    grey = synthetic(mode="L")
    as_l, as_rgb = part(png(grey)), part(png(grey.convert("RGB")))
    assert (as_l.mode, as_rgb.mode) == ("L", "RGB")
    assert fingerprint(as_l) != fingerprint(as_rgb)
    assert doc_id(as_l) != doc_id(as_rgb)


def test_another_size_with_the_same_pixel_bytes_changes_both() -> None:
    # 4 x 3 and 3 x 4 (and 12 x 1) hold the same 12 pixels in the same order.
    data = synthetic().tobytes()
    shapes = [(4, 3), (3, 4), (12, 1)]
    parts = [part(png(Image.frombytes("RGB", shape, data))) for shape in shapes]
    assert len({p.pixels_sha256 for p in parts}) == 1
    assert len({fingerprint(p) for p in parts}) == 3
    assert len({doc_id(p) for p in parts}) == 3


def test_another_media_type_changes_both() -> None:
    base = part(png(synthetic()))
    jpeg = replace(base, media_type="image/jpeg")
    assert fingerprint(base) != fingerprint(jpeg)
    assert doc_id(base) != doc_id(jpeg)


# ----- the bytes sent are unchanged -----


def test_the_bytes_sent_are_the_encoded_bytes() -> None:
    data = png(synthetic(), compress_level=9)
    assert part(data).data == data
    encoded = encode_for_model(synthetic())
    with Image.open(io.BytesIO(encoded.data)) as decoded:
        decoded.load()
        assert encoded.pixels_sha256 == hashlib.sha256(decoded.tobytes()).hexdigest()
        assert (encoded.mode, encoded.width, encoded.height) == ("RGB", *decoded.size)


def test_the_identity_survives_the_parse_child_wire() -> None:
    parsed = run_parsers(png(synthetic(size=(30, 20))))
    assert isinstance(parsed, ParsedDocument)
    assert decode(encode(parsed)) == parsed


# ----- pinned values: a Pillow or zlib bump that changes decoding is caught -----

# An 8 x 8 baseline JPEG (Pillow 13, quality 75) of a fixed gradient, committed as bytes: its
# decoded pixels depend only on the decoder (libjpeg-turbo in Pillow's wheels).
_PINNED_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4n"
    "ICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIy"
    "MjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEB"
    "AQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKB"
    "kaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1"
    "dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl"
    "5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcF"
    "BAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5"
    "OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0"
    "tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDI8O+Ad+z9"
    "z+lFFFeLh/3sFOe5vkuc4tYSPvH/2Q=="
)


def test_pinned_identity_of_a_png() -> None:
    image = part(png(synthetic()))
    assert (image.media_type, image.mode, image.width, image.height) == ("image/png", "RGB", 4, 3)
    assert image.pixels_sha256 == "5fbae670b1770df17306a9aa628ef7521e7fb0e25b32479f93d17211b60e6369"
    # PNG is lossless: the decoded pixels are the ones drawn.
    assert image.pixels_sha256 == hashlib.sha256(synthetic().tobytes()).hexdigest()


def test_pinned_identity_of_a_jpeg() -> None:
    image = part(_PINNED_JPEG, "image/jpeg")
    assert (image.mode, image.width, image.height) == ("RGB", 8, 8)
    assert image.pixels_sha256 == "50de02b5a9ee1504d318102f6b4a65e37de7ffd9a3eb690c2601c6a5e0414c59"


def test_pinned_fingerprint_and_document_id() -> None:
    # Changes only with FINGERPRINT_VERSION / document_id's "v" (3: HMAC keyed by the salt,
    # here the tests' SALT), the key layout, or decoding.
    image = part(png(synthetic()))
    assert FINGERPRINT_VERSION == 2
    assert fingerprint(image) == "ab20c5fe8c03fdb52dbd1cf2be11249ceccea21b65e25b081483f151398e5a06"
    assert doc_id(image) == "c366bc20da79128603033c2fc4e1ee8d"


# ----- bad parts -----


@pytest.mark.parametrize(
    ("data", "media_type"),
    [
        (b"\x89PNG\r\n\x1a\n not really", "image/png"),
        (b"GIF89a\x01\x00\x01\x00", "image/png"),  # not a decoder we allow
        (png(synthetic()), "image/jpeg"),  # the bytes are not what the label says
    ],
)
def test_an_undecodable_or_mislabelled_image_is_refused(
    data: bytes, media_type: ImageMediaType
) -> None:
    with pytest.raises((InputError, OSError)):
        image_part(data, media_type)


def test_an_image_larger_than_we_send_is_refused_before_decoding() -> None:
    big = png(Image.new("RGB", (MAX_IMAGE_SIDE + 1, 1)))
    with pytest.raises(InputError) as error:
        image_part(big, "image/png")
    assert error.value.code == "invalid_file"


def test_a_truncated_part_raises_pillows_error_with_no_content_in_it_or_the_logs() -> None:
    # `sec` L (PR 9b): `image_part` directly. In the child, `run_parsers` turns this
    # OSError into `invalid_file` (the test below); here it must carry no content.
    data = png(synthetic(size=(64, 64)))[:-40] + b"SECRET-CONTENT-9b2c"
    with structlog.testing.capture_logs() as logs, pytest.raises(OSError) as error:
        image_part(data, "image/png")
    assert type(error.value) is OSError
    assert "SECRET-CONTENT-9b2c" not in str(error.value)
    assert "SECRET-CONTENT-9b2c" not in repr(error.value.args)
    assert "SECRET-CONTENT-9b2c" not in repr(logs)


def test_a_truncated_upload_is_invalid_file_with_no_content_in_logs() -> None:
    data = png(synthetic(size=(64, 64)))[:-40] + b"SECRET-CONTENT-7f3a"
    with structlog.testing.capture_logs() as logs, pytest.raises(InputError) as error:
        parse_document(data)
    assert error.value.code == "invalid_file"
    assert "SECRET-CONTENT-7f3a" not in repr(logs)


@pytest.mark.parametrize(
    "change",
    [
        {"pixels_sha256": "0" * 63},
        {"pixels_sha256": "G" * 64},
        {"pixels_sha256": "A" * 64},  # upper case: one spelling per digest
        {"width": 0},
        {"height": -1},
        {"mode": ""},
        {"mode": "RGB\n"},
    ],
)
def test_an_image_part_with_a_malformed_identity_is_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="image part"):
        replace(part(png(synthetic())), **change)  # type: ignore[arg-type]
