from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from .models import CartItem, Category, Product, ProductVariant, Seller, User
from .services import CartError, CartRecommendationService, CartService


class CartServiceTests(TestCase):
    def test_all_variants_unavailable_rejects_unqualified_add(self):
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        response = self.client.post(reverse("apps:cart-add"), {"product_id": self.product.pk})
        self.assertEqual(response.status_code, 400)
        self.assertIn("variantlari qoldig‘i tugagan", response.json()["error"])
        card = self.client.get(reverse("apps:search"), {"q": "Phone"})
        self.assertContains(card, f'data-product-id="{self.product.pk}"')
        self.assertContains(card, 'aria-label="Savatga qo‘shish" disabled')
        self.variant.delete()
        self.assertEqual(self.client.post(reverse("apps:cart-add"), {"product_id": self.product.pk}).status_code, 200)

    def test_deleted_guest_product_does_not_break_cart_or_recommendations(self):
        second = Product.objects.create(
            seller=self.product.seller, category=self.product.category,
            name="Second item", slug="second-cart-item", sku="SECOND-CART-ITEM",
            price=Decimal("40.00"), stock=3,
        )
        for product in (self.product, second):
            self.assertEqual(self.client.post(reverse("apps:cart-add"), {"product_id": product.pk}).status_code, 200)
        self.product.delete()
        page = self.client.get(reverse("apps:cart"))
        self.assertContains(page, "Second item")
        self.assertEqual(page.context["cart_total"], Decimal("40.00"))
        self.assertEqual(page.context["cart_count"], 1)
        self.assertEqual(self.client.get(reverse("apps:cart-recommendations")).status_code, 200)

    def test_search_suggestion_respects_default_stock_filter(self):
        Product.objects.filter(pk=self.product.pk).update(stock=0)
        suggestions = self.client.get(reverse("apps:search-suggestions"), {"q": "Phone"})
        self.assertEqual(suggestions.json()["suggestions"], [])
        results = self.client.get(reverse("apps:search"), {"q": "Phone", "availability": "out_of_stock"})
        self.assertContains(results, self.product.name)

    def test_invalid_price_filters_return_normal_pages(self):
        for value in ("NaN", "Infinity", "-1", "abc", "9" * 60):
            self.assertEqual(self.client.get(reverse("apps:search"), {"q": "Phone", "min_price": value}).status_code, 200)
            self.assertEqual(self.client.get(reverse("apps:category", args=[self.product.category.slug]), {"max_price": value}).status_code, 200)

    def setUp(self):
        self.user = User.objects.create_user(
            email="customer-cart@example.com",
            username="customer-cart",
            password="StrongPass2026!",
        )
        seller_user = User.objects.create_user(
            email="seller-cart@example.com",
            username="seller-cart",
            password="StrongPass2026!",
            role=User.Role.SELLER,
        )
        seller = Seller.objects.create(user=seller_user, store_name="Cart seller")
        category = Category.objects.create(name="Cart", slug="cart")
        self.product = Product.objects.create(
            seller=seller,
            category=category,
            name="Phone",
            slug="phone-cart",
            sku="PHONE-CART",
            price=Decimal("100.00"),
            stock=5,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            name="Black",
            sku="PHONE-CART-BLACK",
            extra_price=Decimal("10.00"),
            stock=2,
        )

    def test_add_merges_same_product_and_snapshots_price(self):
        first = CartService.add(self.user, self.product.pk, self.variant.pk, 1)
        CartService.add(self.user, self.product.pk, self.variant.pk, 1)

        first.refresh_from_db()
        self.assertEqual(first.pk, CartItem.objects.get(pk=first.pk).pk)
        self.assertEqual(first.quantity, 2)
        self.assertEqual(first.price, Decimal("110.00"))

    def test_variant_stock_and_product_stock_are_enforced(self):
        CartService.add(self.user, self.product.pk, self.variant.pk, 2)
        with self.assertRaises(CartError):
            CartService.add(self.user, self.product.pk, self.variant.pk, 1)

    def test_update_remove_and_clear(self):
        item = CartService.add(self.user, self.product.pk, quantity=2)
        CartService.set_quantity(self.user, item.pk, 3)
        self.assertEqual(CartItem.objects.get(pk=item.pk).quantity, 3)
        CartService.remove(self.user, item.pk)
        self.assertFalse(CartItem.objects.filter(pk=item.pk).exists())
        CartService.add(self.user, self.product.pk)
        CartService.clear(self.user)
        self.assertFalse(CartItem.objects.filter(cart__user=self.user).exists())

    def test_summary_uses_current_backend_price_for_line_totals(self):
        item = CartService.add(self.user, self.product.pk, quantity=2)
        self.product.price = Decimal("85.00")
        self.product.save(update_fields=["price", "updated_at"])

        items, count, total = CartService.summary(item.cart)

        self.assertEqual(count, 2)
        self.assertEqual(items[0].unit_price, Decimal("85.00"))
        self.assertEqual(items[0].subtotal, Decimal("170.00"))
        self.assertEqual(total, Decimal("170.00"))

    def test_recommendations_prefer_complementary_catalogue_product(self):
        accessories = Category.objects.create(name="Telefon aksessuarlari", slug="phone-accessories")
        case = Product.objects.create(
            seller=self.product.seller, category=accessories,
            name="Smartfon uchun himoya chexoli", slug="phone-case-cart",
            sku="PHONE-CASE-CART", price=Decimal("25.00"), stock=5,
        )
        unrelated = Product.objects.create(
            seller=self.product.seller, category=accessories,
            name="Avtomobil gilamchasi", slug="car-mat-cart",
            sku="CAR-MAT-CART", price=Decimal("25.00"), stock=5,
        )
        self.product.name = "Smartfon"
        self.product.save(update_fields=["name", "updated_at"])
        item = CartService.add(self.user, self.product.pk)
        items, _, _ = CartService.summary(item.cart)

        recommendation_ids = CartRecommendationService.recommend_ids(items)

        self.assertIn(case.pk, recommendation_ids)
        self.assertNotIn(self.product.pk, recommendation_ids)
        self.assertNotIn(unrelated.pk, recommendation_ids)

    def test_guest_api_keeps_cart_in_its_own_session(self):
        response = self.client.post(reverse("apps:cart-add"), {
            "product_id": self.product.pk, "variant_id": self.variant.pk,
        })
        self.assertEqual(response.status_code, 200)
        item_id = response.json()["item_id"]
        self.assertEqual(response.json(), {
            "success": True, "cart_count": 1, "cart_total": "110.00",
            "item_id": item_id, "quantity": 1,
            "item_price": "110.00", "item_subtotal": "110.00",
        })
        cart = reverse("apps:cart")
        self.assertContains(self.client.get(cart), "Black")
        self.assertContains(self.client.get(reverse("apps:index")), 'data-cart-count>1<')
        self.assertEqual(self.client.get(cart).context["cart_items"][0].pk, item_id)
        self.assertFalse(CartItem.objects.exists())

        update = reverse("apps:cart-update", args=[item_id])
        remove = reverse("apps:cart-remove", args=[item_id])
        other = Client()
        self.assertEqual(other.post(update, {"quantity": 2}).status_code, 400)
        self.assertEqual(other.post(remove).status_code, 400)
        self.assertEqual(other.get(cart).context["cart_count"], 0)

        response = self.client.post(update, {"quantity": 2})
        self.assertEqual(response.json(), {
            "success": True, "cart_count": 2, "cart_total": "220.00",
            "item_id": item_id, "quantity": 2,
            "item_price": "110.00", "item_subtotal": "220.00",
        })
        self.assertEqual(self.client.post(update, {"quantity": 3}).status_code, 400)
        self.assertEqual(self.client.get(cart).context["cart_count"], 2)
        self.assertEqual(self.client.post(remove).json()["cart_count"], 0)

        self.client.post(reverse("apps:cart-add"), {"product_id": self.product.pk})
        self.assertEqual(self.client.post(reverse("apps:cart-clear")).json()["cart_count"], 0)
        self.assertContains(self.client.get(cart), "Savatingiz bo‘sh")

    def test_guest_cart_requires_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        page = browser.get(reverse("apps:product", args=[self.product.slug]))
        self.assertContains(page, "data-site-csrf")
        url = reverse("apps:cart-add")
        data = {"product_id": self.product.pk}
        self.assertEqual(browser.post(url, data).status_code, 403)
        token = browser.cookies["csrftoken"].value
        self.assertEqual(browser.post(url, data, headers={"X-CSRFToken": token}).status_code, 200)
