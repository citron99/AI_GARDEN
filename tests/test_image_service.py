from io import BytesIO

from PIL import Image

from app.services.image_service import validate_and_sanitize_image


def _jpeg_with_orientation() -> bytes:
    image = Image.new("RGB", (40, 20), "green")
    exif = image.getexif()
    exif[0x0112] = 6  # Orientation: повернуть на 90° по часовой стрелке
    output = BytesIO()
    image.save(output, format="JPEG", exif=exif)
    image.close()
    return output.getvalue()


def test_exif_orientation_is_applied_before_metadata_is_stripped():
    sanitized = validate_and_sanitize_image(_jpeg_with_orientation(), "image/jpeg")

    assert (sanitized.width, sanitized.height) == (20, 40)
    with Image.open(BytesIO(sanitized.content)) as stored:
        assert stored.size == (20, 40)
        assert stored.getexif().get(0x0112) in (None, 1)
