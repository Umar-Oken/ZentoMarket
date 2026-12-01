import json
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from PIL import Image, UnidentifiedImageError

from apps.models import Category


MAX_IMAGE_BYTES = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT = 20
COMMONS_API_URL = "https://commons.wikimedia.org/w/api.php"
BING_IMAGE_URL = "https://tse1.mm.bing.net/th"


CATEGORY_SEARCH_TERMS = {
    "avtomobil-mahsulotlari": "modern automobile car vehicle",
    "avtotovarlar": "car accessories automotive products",
    "bolalar-dunyosi": "children toys products",
    "bolalar-mahsulotlari": "children clothing toys products",
    "elektronika": "consumer electronics television devices",
    "foto-va-video-texnika": "professional camera video camera",
    "gozallik-va-kosmetika": "cosmetics lipstick perfume cream products",
    "gozallik-va-parvarish": "skin care hair care products",
    "hayvonlar-uchun-tovarlar-petshop": "pet supplies dog cat products",
    "kitoblar-va-kanselyariya": "books notebooks pens stationery",
    "kiyim-kechak": "clothing t shirt dress trousers jacket",
    "kiyim-kechak-ayollar": "women clothing dress fashion",
    "kiyim-kechak-erkaklar": "men clothing shirt trousers jacket",
    "maishiy-texnika": "home appliances refrigerator washing machine vacuum",
    "mebel": "furniture sofa table chair cabinet",
    "musiqa-asboblari": "musical instruments guitar piano drums",
    "noutbuk-va-kompyuterlar": "laptop desktop computer setup",
    "ofis-va-biznes-uchun-tovarlar": "office printer scanner supplies",
    "oziq-ovqat": "food bread fruit vegetables groceries",
    "oziq-ovqat-mahsulotlari": "supermarket packaged food products",
    "oyoq-kiyim": "shoes sneakers boots sandals footwear",
    "poyabzallar": "shoes footwear sneakers leather shoes",
    "qurilish-va-tamirlash-mollari": "construction tools hammer drill paint",
    "sayohat-va-sumkalar": "travel luggage suitcase backpack bags",
    "smartfonlar-va-gadjetlar": "smartphones tablets smartwatch gadgets",
    "sport-va-dam-olish": "sports football basketball outdoor equipment",
    "sport-va-fitness": "fitness dumbbells yoga mat equipment",
    "telefon-aksessuarlari": "phone case charger cable powerbank",
    "uy-hayvonlari-uchun-mahsulotlar": "dog cat pet food products",
    "uy-va-bog-anjomlari": "garden tools shovel hose plants",
    "uy-va-oshxona": "kitchen cookware kettle pan household",
    "yuvish-va-tozalash-vositalari": "cleaning products detergent dishwashing",
    "zargarlik-buyumlari-va-soatlar": "jewelry watches rings bracelets",
}

FORCE_BING_SLUGS = {
    "avtotovarlar",
    "bolalar-mahsulotlari",
    "elektronika",
    "oziq-ovqat",
    "mebel",
    "yuvish-va-tozalash-vositalari",
}


def search_term(category):
    return CATEGORY_SEARCH_TERMS.get(category.slug, f"{category.name} products")


def api_request(params):
    query = urlencode({"format": "json", "origin": "*", **params})
    request = Request(
        f"{COMMONS_API_URL}?{query}",
        headers={"User-Agent": "ZentoMarketCategoryImageDownloader/1.0"},
    )
    with urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
        return json.loads(response.read())


def bing_image_url(category):
    query = urlencode({
        "q": f"{search_term(category)} product photo ecommerce",
        "w": 1200,
        "h": 900,
        "c": 7,
        "rs": 1,
        "pid": "1.7",
        "mkt": "en-US",
    })
    return f"{BING_IMAGE_URL}?{query}"


def find_image_url(category, used_urls):
    if category.slug in FORCE_BING_SLUGS:
        url = bing_image_url(category)
        return url, "Bing image search"
    try:
        result = api_request({
            "action": "query",
            "generator": "search",
            "gsrsearch": search_term(category),
            "gsrnamespace": 6,
            "gsrlimit": 20,
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": 1200,
        })
        pages = result.get("query", {}).get("pages", {})
        candidates = sorted(pages.values(), key=lambda page: page.get("pageid", 0))
        excluded_words = (
            "logo", "icon", "flag", "map", "diagram", "poster", "symbol",
            "screenshot", "catalogue", "manual", "book", "pdf", "djvu",
        )
        for page in candidates:
            image_info = (page.get("imageinfo") or [{}])[0]
            url = image_info.get("thumburl") or image_info.get("url")
            mime = image_info.get("mime", "")
            size = image_info.get("size") or 0
            title = page.get("title", "").casefold()
            if (
                url
                and mime.startswith("image/")
                and mime != "image/svg+xml"
                and size <= MAX_IMAGE_BYTES
                and url not in used_urls
                and not any(word in title for word in excluded_words)
            ):
                return url, "Wikimedia Commons"
    except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
        pass

    url = bing_image_url(category)
    if url not in used_urls:
        return url, "Bing image search"
    raise ValueError("mos, takrorlanmagan internet rasmi topilmadi")


def download_image(url):
    request = Request(url, headers={"User-Agent": "ZentoMarketCategoryImageDownloader/1.0"})
    with urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
        content_type = response.headers.get_content_type()
        if not content_type.startswith("image/"):
            raise ValueError("server rasm qaytarmadi")
        declared_size = response.headers.get("Content-Length")
        if declared_size and int(declared_size) > MAX_IMAGE_BYTES:
            raise ValueError("rasm 8 MB dan katta")
        chunks = []
        total = 0
        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                raise ValueError("rasm 8 MB dan katta")
            chunks.append(chunk)
    data = b"".join(chunks)
    if len(data) < 1024:
        raise ValueError("rasm bo‘sh yoki juda kichik")
    return data


def normalize_image(data):
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
        with Image.open(BytesIO(data)) as image:
            rgb_image = image.convert("RGB")
            output = BytesIO()
            rgb_image.save(output, format="JPEG", quality=88, optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("yuklangan fayl haqiqiy rasm emas") from exc


class Command(BaseCommand):
    help = "Wikimedia Commons’dan mavjud kategoriyalarga mos, tayyor rasmlarni yuklaydi."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=0, help="Tekshiriladigan kategoriyalar soni")
        parser.add_argument("--dry-run", action="store_true", help="Fayl saqlamasdan natijani ko‘rsatish")
        parser.add_argument(
            "--slugs",
            default="",
            help="Faqat vergul bilan berilgan category sluglar uchun rasm yangilash",
        )
        parser.add_argument(
            "--replace-all",
            action="store_true",
            help="Mavjud category rasmlarini ham aniqroq yangi rasmlar bilan almashtirish",
        )

    def handle(self, *args, **options):
        queryset = Category.objects.filter(is_active=True).order_by("pk")
        requested_slugs = {slug.strip() for slug in options["slugs"].split(",") if slug.strip()}
        if requested_slugs:
            queryset = queryset.filter(slug__in=requested_slugs)
        if options["limit"] > 0:
            queryset = queryset[:options["limit"]]

        used_urls = set()
        uploaded = []
        skipped = []
        unavailable = []
        for category in queryset:
            if category.image and not options["replace_all"]:
                skipped.append(category.name)
                continue
            try:
                source_url, source_name = find_image_url(category, used_urls)
                image_data = normalize_image(download_image(source_url))
                used_urls.add(source_url)
                if not options["dry_run"]:
                    if category.image:
                        category.image.delete(save=False)
                    category.image.save(
                        f"{category.slug}.jpg",
                        ContentFile(image_data),
                        save=True,
                    )
                uploaded.append((category.name, source_url, source_name))
            except (HTTPError, URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError) as exc:
                unavailable.append((category.name, str(exc)))

        self.stdout.write(self.style.SUCCESS(
            f"Yuklandi: {len(uploaded)}; mavjud rasm sabab tashlandi: {len(skipped)}; "
            f"topilmadi/yuklanmadi: {len(unavailable)}."
        ))
        if uploaded:
            self.stdout.write("Kategoriya rasmlari:")
            for name, source_url, source_name in uploaded:
                self.stdout.write(f"  + {name} <- {source_name}: {source_url}")
        if skipped:
            self.stdout.write("Avvaldan rasmi bor kategoriyalar:")
            for name in skipped:
                self.stdout.write(f"  = {name}")
        if unavailable:
            self.stdout.write(self.style.WARNING("Rasm topilmagan kategoriyalar:"))
            for name, error in unavailable:
                self.stdout.write(f"  - {name}: {error}")
