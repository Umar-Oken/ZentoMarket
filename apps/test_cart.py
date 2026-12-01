from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from .models import CartItem, Category, Product, ProductVariant, Seller, User
from .services import CartError, CartService


class CartServiceTests(TestCase):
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

    def test_guest_api_keeps_cart_in_its_own_session(self):
        response = self.client.post(reverse("apps:cart-add"), {
            "product_id": self.product.pk, "variant_id": self.variant.pk,
        })
        self.assertEqual(response.status_code, 200)
        item_id = response.json()["item_id"]
        self.assertEqual(response.json(), {
            "success": True, "cart_count": 1, "cart_total": "110.00",
            "item_id": item_id, "quantity": 1,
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
