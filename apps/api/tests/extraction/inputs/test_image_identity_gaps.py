"""QA gaps in the image identity (M1 PR 9b), found by a hand-mutation pass.

Each test kills a mutant the PR's own tests let through: the height bound, a check
before decoding, Pillow's errors mapped to `invalid_file`, the JPEG branch of
`encode_for_model`, the `ImagePart` checks (bool sizes, over-long digests, no values in
the messages) and the wire's width bound.
"""

import hashlib
import io
import random
import struct
import warnings
import zlib
from dataclasses import replace
from typing import Any

import pytest
from PIL import Image, ImageFile

from app.extraction.extract import DocumentInput, document_id
from app.extraction.inputs.errors import InputError
from app.extraction.inputs.image import encode_for_model, image_part
from app.extraction.inputs.limits import MAX_IMAGE_SIDE, MAX_PNG_BYTES, MAX_SOURCE_PIXELS
from app.extraction.inputs.wire import WireError, decode
from app.llm.types import ImagePart
from tests.extraction.inputs.test_wire import frame, image_spec, ok_header
from tests.extraction.test_extract import SALT
from tests.llm.helpers import make_request


def png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def png_header_only(width: int, height: int) -> bytes:
    """A PNG that claims `width` x `height` (valid IHDR, empty IDAT): no pixels to decode."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload)
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b""))
        + chunk(b"IEND", b"")
    )


def a_part() -> ImagePart:
    return image_part(png(Image.new("RGB", (2, 2), (10, 20, 30))), "image/png")


# ----- image_part: refused before decoding -----


@pytest.mark.parametrize(
    "size", [(1, MAX_IMAGE_SIDE + 1), (MAX_IMAGE_SIDE + 1, 1)], ids=["tall", "wide"]
)
def test_either_side_over_the_limit_is_refused(size: tuple[int, int]) -> None:
    with pytest.raises(InputError) as error:
        image_part(png(Image.new("RGB", size)), "image/png")
    assert error.value.code == "invalid_file"


def test_an_oversized_image_is_refused_without_decoding_its_pixels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The size comes from the header; the pixel data of a too-large image is never decoded.
    data = png(Image.new("RGB", (MAX_IMAGE_SIDE + 1, 1)))

    def no_decoding(self: ImageFile.ImageFile) -> None:
        raise AssertionError("decoded before the size check")

    monkeypatch.setattr(ImageFile.ImageFile, "load", no_decoding)
    with pytest.raises(InputError) as error:
        image_part(data, "image/png")
    assert error.value.code == "invalid_file"


@pytest.mark.parametrize(
    "pixels",
    [MAX_SOURCE_PIXELS + 1, 2 * MAX_SOURCE_PIXELS + 1],
    ids=["bomb-warning", "bomb-error"],
)
def test_a_decompression_bomb_header_is_invalid_file(pixels: int) -> None:
    # Pillow warns above MAX_IMAGE_PIXELS and raises above twice it, both at open time;
    # the warning is an error inside `image_part` and never reaches the caller.
    width = 100_000
    data = png_header_only(width, -(-pixels // width))
    with warnings.catch_warnings(record=True) as seen, pytest.raises(InputError) as error:
        warnings.simplefilter("always")
        image_part(data, "image/png")
    assert error.value.code == "invalid_file"
    assert not [w for w in seen if issubclass(w.category, Image.DecompressionBombWarning)]


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "WEBP"])
def test_a_format_we_never_decode_is_invalid_file_not_a_pillow_error(fmt: str) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buffer, format=fmt)
    for media_type in ("image/png", "image/jpeg"):
        with pytest.raises(InputError) as error:
            image_part(buffer.getvalue(), media_type)
        assert error.value.code == "invalid_file"


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "WEBP", "TIFF"])
def test_no_decoder_but_png_and_jpeg_is_tried(fmt: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only Pillow's PNG and JPEG plugins ever see the bytes, whatever they hold.
    Image.init()
    tried: list[str] = []
    for name, (factory, accept) in list(Image.OPEN.items()):
        if name in ("PNG", "JPEG"):
            continue

        def spy(prefix: bytes, name: str = name, accept: Any = accept) -> Any:
            tried.append(name)
            return accept(prefix) if accept else True

        monkeypatch.setitem(Image.OPEN, name, (factory, spy))
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buffer, format=fmt)
    with pytest.raises(InputError):
        image_part(buffer.getvalue(), "image/png")
    assert tried == []


# ----- the mode on its own changes the identity -----


def test_the_same_pixel_bytes_and_size_in_another_mode_change_both() -> None:
    # A grey image as L and as P with a grey palette: same size, same decoded bytes (gray
    # levels vs palette indexes), same picture; only the mode tells them apart.
    data = bytes(range(0, 240, 20))
    grey = Image.frombytes("L", (4, 3), data)
    indexed = Image.frombytes("P", (4, 3), data)
    indexed.putpalette([level for level in range(256) for _ in range(3)])
    as_l, as_p = (image_part(png(image), "image/png") for image in (grey, indexed))
    assert (as_l.mode, as_p.mode) == ("L", "P")
    assert as_l.pixels_sha256 == as_p.pixels_sha256
    assert (as_l.width, as_l.height) == (as_p.width, as_p.height)
    assert (
        make_request(content=(as_l,)).fingerprint() != make_request(content=(as_p,)).fingerprint()
    )
    assert document_id(DocumentInput(text="PO 1", images=(as_l,)), salt=SALT) != document_id(
        DocumentInput(text="PO 1", images=(as_p,)), salt=SALT
    )


# ----- encode_for_model: the JPEG branch is identified by what was sent -----


def test_a_jpeg_sent_is_identified_by_its_decoded_pixels_not_the_encoder_input() -> None:
    # Noise doesn't compress: the PNG is over MAX_PNG_BYTES, so the page goes as JPEG,
    # which is lossy; the identity must be of the JPEG's pixels, not the image encoded.
    side = 700
    noise = random.Random(9).randbytes(side * side * 3)  # noqa: S311
    source = Image.frombytes("RGB", (side, side), noise)
    assert len(png(source)) > MAX_PNG_BYTES
    sent = encode_for_model(source)
    assert sent.media_type == "image/jpeg"
    with Image.open(io.BytesIO(sent.data)) as decoded:
        decoded.load()
        assert decoded.format == "JPEG"
        expected = hashlib.sha256(decoded.tobytes()).hexdigest()
    assert sent.pixels_sha256 == expected
    assert sent.pixels_sha256 != hashlib.sha256(noise).hexdigest()


# ----- ImagePart's own checks -----


@pytest.mark.parametrize(
    "change",
    [
        {"width": True},  # bool is an int subclass; JSON true must not be a size
        {"height": False},
        {"width": 2.0},
        {"pixels_sha256": "0" * 65},
        {"pixels_sha256": "0" * 64 + "g"},
        {"pixels_sha256": " " + "0" * 64},
        {"pixels_sha256": b"0" * 64},
        {"mode": "R" * 17},
        {"mode": b"RGB"},
    ],
)
def test_an_image_part_with_a_wrong_typed_or_overlong_identity_is_refused(
    change: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="image part"):
        replace(a_part(), **change)


@pytest.mark.parametrize(
    ("change", "secret"),
    [
        ({"mode": "SECRET-MODE!"}, "SECRET-MODE"),
        ({"width": -987654}, "987654"),
        ({"height": 0.123456}, "123456"),
        ({"pixels_sha256": "SECRET" + "0" * 58}, "SECRET"),
    ],
)
def test_an_image_part_error_names_the_field_never_the_value(
    change: dict[str, Any], secret: str
) -> None:
    with pytest.raises(ValueError, match="image part") as error:
        replace(a_part(), **change)
    assert secret not in str(error.value)


# ----- the wire: the width bound, like the height's -----


def test_a_wire_image_wider_than_we_send_is_refused() -> None:
    with pytest.raises(WireError):
        decode(frame(ok_header(images=[image_spec(width=MAX_IMAGE_SIDE + 1)]), b"abc"))


def test_a_wire_image_at_the_size_limit_is_accepted() -> None:
    spec = image_spec(width=MAX_IMAGE_SIDE, height=MAX_IMAGE_SIDE)
    document = decode(frame(ok_header(images=[spec]), b"abc"))
    [image] = document.images  # type: ignore[union-attr]
    assert (image.width, image.height) == (MAX_IMAGE_SIDE, MAX_IMAGE_SIDE)
