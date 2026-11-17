import hmac
import io
import math
import secrets
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont

CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ"
CAPTCHA_LENGTH = 5
CAPTCHA_WIDTH = 360
CAPTCHA_HEIGHT = 120

_random = secrets.SystemRandom()


@dataclass(frozen=True, slots=True)
class Captcha:
    answer: str
    image: bytes

    def check(self, answer: str) -> bool:
        return hmac.compare_digest(
            self.answer,
            answer.strip().upper(),
        )


def generate_captcha(
    *,
    length: int = CAPTCHA_LENGTH,
    width: int = CAPTCHA_WIDTH,
    height: int = CAPTCHA_HEIGHT,
) -> Captcha:
    if length < 3:
        raise ValueError("Captcha length must be at least 3.")
    if width < length * 48 or height < 80:
        raise ValueError("Captcha dimensions are too small for its length.")

    answer = "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(length))
    image = Image.new("RGB", (width, height), (247, 248, 250))
    font = captcha_font(min(64, height // 2))
    spacing = width / (length + 1)
    centers: list[tuple[int, int]] = []

    for index, character in enumerate(answer, start=1):
        center_x = round(spacing * index + _random.randint(-7, 7))
        center_y = round(height / 2 + _random.randint(-8, 8))
        centers.append((center_x, center_y))
        draw_character(
            image,
            character,
            font=font,
            center=(center_x, center_y),
            angle=_random.randint(-12, 12),
        )

    line_points = [
        (8, centers[0][1] + _random.randint(-9, 9)),
        *((x, y + _random.randint(-10, 10)) for x, y in centers),
        (width - 8, centers[-1][1] + _random.randint(-9, 9)),
    ]
    draw = ImageDraw.Draw(image)
    draw.line(
        line_points,
        fill=(49, 58, 76),
        width=max(2, height // 40),
        joint="curve",
    )
    draw.rounded_rectangle(
        (1, 1, width - 2, height - 2),
        radius=12,
        outline=(193, 198, 210),
        width=2,
    )

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return Captcha(answer=answer, image=output.getvalue())


def captcha_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "Arial.ttf", "LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def draw_character(
    image: Image.Image,
    character: str,
    *,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    center: tuple[int, int],
    angle: int,
) -> None:
    bounds = font.getbbox(character)
    width = math.ceil(bounds[2] - bounds[0])
    height = math.ceil(bounds[3] - bounds[1])
    padding = 12
    layer = Image.new(
        "RGBA",
        (width + padding * 2, height + padding * 2),
        (0, 0, 0, 0),
    )
    layer_draw = ImageDraw.Draw(layer)
    layer_draw.text(
        (padding - bounds[0], padding - bounds[1]),
        character,
        font=font,
        fill=(25, 30, 42, 255),
    )
    layer = layer.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    image.paste(
        layer,
        (
            center[0] - layer.width // 2,
            center[1] - layer.height // 2,
        ),
        layer,
    )
