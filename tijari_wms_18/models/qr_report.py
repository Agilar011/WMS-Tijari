import base64
from io import BytesIO
from pathlib import Path

import qrcode
from PIL import Image, ImageChops


LOGO_PATH = Path(__file__).resolve().parents[1] / 'static/src/img/logo-company.png'


def make_branded_qr(text):
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H)
    qr.add_data(text)
    qr.make(fit=True)
    image = qr.make_image(fill_color='black', back_color='white').convert('RGB')
    image = image.resize((300, 300), Image.Resampling.NEAREST)

    with Image.open(LOGO_PATH) as source:
        logo = source.convert('RGB')
    white = Image.new('RGB', logo.size, 'white')
    bounds = ImageChops.difference(logo, white).getbbox()
    if bounds:
        logo = logo.crop(bounds)
        logo.thumbnail((64, 30), Image.Resampling.LANCZOS)
        padding = 4
        badge = Image.new('RGB', (logo.width + 2 * padding, logo.height + 2 * padding), 'white')
        badge.paste(logo, (padding, padding))
        image.paste(badge, ((image.width - badge.width) // 2, (image.height - badge.height) // 2))

    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode()
