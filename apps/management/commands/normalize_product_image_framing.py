"""Tightly frame catalog product imagery without cropping the product itself."""
from io import BytesIO
from pathlib import Path
import shutil

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from PIL import Image, ImageChops, ImageOps

from apps.models import Product


class Command(BaseCommand):
    help = "Removes uniform outer canvas from product images; keeps a lossless original backup."

    @staticmethod
    def crop_to_subject(image):
        image = ImageOps.exif_transpose(image).convert("RGB")
        # Marketplace packshots overwhelmingly have a uniform edge/background.  Sampling
        # all four corners avoids treating an off-white background as product content.
        corners = [image.getpixel(point) for point in ((0, 0), (image.width - 1, 0), (0, image.height - 1), (image.width - 1, image.height - 1))]
        background = tuple(sum(pixel[index] for pixel in corners) // len(corners) for index in range(3))
        solid = Image.new("RGB", image.size, background)
        # A small tolerance preserves light product edges, shadows and anti-aliasing.
        difference = ImageChops.difference(image, solid).convert("L").point(lambda value: 255 if value > 18 else 0)
        bbox = difference.getbbox()
        if not bbox:
            return image
        left, top, right, bottom = bbox
        width, height = right - left, bottom - top
        if width < image.width * .12 or height < image.height * .12:
            return image
        # Keep a narrow, proportional breathing room but remove the large blank canvas.
        pad = max(2, round(max(width, height) * .018))
        cropped = image.crop((max(0, left - pad), max(0, top - pad), min(image.width, right + pad), min(image.height, bottom + pad)))
        return cropped

    def handle(self, *args, **options):
        updated = skipped = 0
        for product in Product.objects.exclude(image="").iterator():
            path = Path(product.image.path)
            if not path.is_file():
                skipped += 1
                continue
            backup = Path(settings.MEDIA_ROOT) / "products" / "originals" / path.name
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.exists():
                shutil.copy2(path, backup)
            with Image.open(backup) as original:
                framed = self.crop_to_subject(original)
                payload = BytesIO()
                framed.save(payload, format="WEBP", quality=90, method=6)
            product.image.save(path.name, ContentFile(payload.getvalue()), save=False)
            credit = dict(product.image_credit or {})
            change = "Original proportion saqlangan holda WebP formatiga o‘tkazildi"
            credit["changes"] = f"{change}; bir xil fonli tashqi bo‘sh maydon mahsulot kesilmasdan qisqartirildi"
            Product.objects.filter(pk=product.pk).update(image=product.image.name, image_credit=credit)
            updated += 1
        self.stdout.write(self.style.SUCCESS(f"Kadr standartlashtirildi: {updated}; o‘tkazib yuborildi: {skipped}."))
