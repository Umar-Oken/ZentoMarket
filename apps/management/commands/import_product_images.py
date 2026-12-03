import json
from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import URLValidator
from django.utils.text import slugify
from PIL import Image, ImageOps

from apps.management.commands.download_category_images import download_image
from apps.models import Product


MANIFEST = Path(__file__).resolve().parents[2] / "catalog" / "product_image_sources.json"
MISSING_MANIFEST = Path(__file__).resolve().parents[2] / "catalog" / "missing_product_image_sources.json"
MAX_DIMENSION = 1440
MAX_PIXELS = 32_000_000
CREDIT_FIELDS = ("source_url", "author", "license", "license_url")
https_url = URLValidator(schemes=["https"])


def normalize_product_image(data):
    with Image.open(BytesIO(data)) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("Rasmning piksel soni chegaradan oshgan")
        image.verify()
    with Image.open(BytesIO(data)) as image:
        oriented = ImageOps.exif_transpose(image)
        oriented.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)
        output = BytesIO()
        oriented.save(output, format="WEBP", quality=88)
    return output.getvalue()


def valid_existing_image(image_field):
    if not image_field:
        return False
    try:
        with image_field.storage.open(image_field.name, "rb") as file:
            with Image.open(file) as image:
                image.verify()
    except (ValueError, OSError, Image.DecompressionBombError):
        return False
    return True


def read_manifest(path):
    try:
        records = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(records, dict):
            raise ValueError("SKU bo‘yicha JSON obyekt kerak")
        for sku, record in records.items():
            fields = (*CREDIT_FIELDS, "image_url", "name")
            if any(not isinstance(record.get(key), str) or not record[key].strip() for key in fields):
                raise ValueError(f"{sku}: nom, rasm manbasi va litsenziya to‘liq kiritilishi kerak")
            for key in ("source_url", "license_url", "image_url"):
                https_url(record[key])
        return records
    except (OSError, ValueError, AttributeError, ValidationError) as exc:
        raise CommandError(f"Rasm manbalari ro‘yxati: {exc}") from exc


class Command(BaseCommand):
    help = "Tasdiqlangan SKU mosliklari bo‘yicha mahsulot rasmlarini import qiladi."

    def add_arguments(self, parser):
        parser.add_argument("--manifest", default=MANIFEST, type=Path)

    def handle(self, *args, **options):
        records = read_manifest(options["manifest"])
        records.update(read_manifest(MISSING_MANIFEST))
        imported = 0
        preserved = 0
        missing = []
        products = Product.objects.select_related("brand").order_by("sku")
        for product in products.iterator():
            sku = product.sku
            if valid_existing_image(product.image):
                preserved += 1
                continue
            record = records.get(sku)
            if record is None:
                missing.append(sku)
                continue
            brand = product.brand.name if product.brand_id else ""
            if record["name"] != product.name or record.get("brand", "") != brand:
                self.stderr.write(f"{sku}: katalog nomi yoki brendi manba yozuviga mos kelmadi.")
                missing.append(sku)
                continue
            try:
                if self.import_image(product, record):
                    imported += 1
                    self.stdout.write(f"{sku}: {record['source_url']} · {record['license']}")
                else:
                    current = Product.objects.only("image").filter(pk=product.pk).first()
                    if current and valid_existing_image(current.image):
                        preserved += 1
                    elif current:
                        missing.append(sku)
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                self.stderr.write(f"{sku}: {exc}")
                missing.append(sku)

        self.stdout.write(f"Import: {imported}; avvaldan mavjud: {preserved}; vaqtincha rasm: {len(missing)}.")
        if missing:
            self.stdout.write("Rasm kerak bo‘lgan SKU’lar: " + ", ".join(missing))

    def import_image(self, product, record):
        data = normalize_product_image(download_image(record["image_url"]))
        credit = {key: record[key] for key in CREDIT_FIELDS}
        credit["changes"] = "Nisbati saqlangan holda WebP formatiga o‘tkazildi"
        old_name = product.image.name
        filename = f"{slugify(product.sku) or product.pk}.webp"
        product.image.save(filename, ContentFile(data), save=False)
        new_name = product.image.name
        try:
            updated = Product.objects.filter(pk=product.pk, image=old_name).update(
                image=new_name, image_credit=credit,
            )
        except Exception:
            product.image.storage.delete(new_name)
            raise
        if not updated:
            product.image.storage.delete(new_name)
        return updated
