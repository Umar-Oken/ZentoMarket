from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError
from django.test import Client, TestCase
from django.urls import reverse

from .models import Address, CartItem, Category, DeliveryPoint, Order, Payment, Product, ProductVariant, Seller, SellerOrder, User
from .services import CartService


class CheckoutFlowTests(TestCase):
    def test_checkout_accepts_registered_foreign_phone(self):
        self.user.phone = "+99371123456"
        self.user.save(update_fields=["phone"])
        self.add_to_cart()
        page = self.client.get(reverse("apps:checkout"))
        self.assertEqual(page.context["form"].initial["phone"], "+99371123456")
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali", "last_name": "Valiyev", "phone": self.user.phone,
            "email": self.user.email, "delivery_type": "pickup",
            "delivery_point": self.point.pk, "payment_type": "card",
        })
        self.assertRedirects(response, reverse("apps:success"))
        self.assertEqual(Order.objects.get(user=self.user).status, Order.Status.CONFIRMED)

    def test_buy_now_cart_add_preserves_prior_guest_item_after_login(self):
        other = Product.objects.create(
            seller=self.product.seller, category=self.product.category,
            name="Earlier item", slug="earlier-item", sku="EARLIER-ITEM",
            price=Decimal("25000"), stock=4,
        )
        variant = ProductVariant.objects.create(
            product=self.product, name="Selected", sku="SELECTED-CHECKOUT", stock=2,
        )
        add = reverse("apps:cart-add")
        self.assertEqual(self.client.post(add, {"product_id": other.pk}).status_code, 200)
        self.assertEqual(self.client.post(add, {"product_id": self.product.pk, "variant_id": variant.pk}).status_code, 200)
        self.assertEqual(self.client.get(reverse("apps:checkout")).status_code, 302)
        self.client.post(reverse("apps:login"), {
            "username": self.user.email, "password": "StrongPass2026!", "next": reverse("apps:checkout"),
        })
        page = self.client.get(reverse("apps:checkout"))
        self.assertContains(page, "Earlier item")
        self.assertContains(page, "Selected")
        self.assertEqual(page.context["cart_total"], Decimal("125000"))

    def setUp(self):
        self.user = User.objects.create_user(
            email="checkout@example.com",
            username="checkout",
            password="StrongPass2026!",
            first_name="Ali",
            last_name="Valiyev",
            phone="+998901234567",
        )
        seller_user = User.objects.create_user(
            email="checkout-seller@example.com",
            username="checkout-seller",
            password="StrongPass2026!",
            role=User.Role.SELLER,
        )
        seller = Seller.objects.create(user=seller_user, store_name="Checkout seller")
        category = Category.objects.create(name="Checkout", slug="checkout")
        self.product = Product.objects.create(
            seller=seller,
            category=category,
            name="Checkout product",
            slug="checkout-product",
            sku="CHECKOUT-PRODUCT",
            price=Decimal("100000"),
            stock=5,
        )
        self.point = DeliveryPoint.objects.create(
            name="Chilonzor punkti",
            address="Chilonzor 3-kvartal",
            working_hours="09:00–21:00",
        )

    def add_to_cart(self, quantity=1):
        CartService.add(self.user, self.product.pk, quantity=quantity)
        self.client.force_login(self.user)

    def test_guest_checkout_requires_login_for_get_and_post(self):
        self.client.post(reverse("apps:cart-add"), {"product_id": self.product.pk})
        checkout = reverse("apps:checkout")
        login_url = f"{reverse('apps:login')}?next={checkout}"
        cart = self.client.get(reverse("apps:cart"))
        self.assertContains(cart, f'href="{checkout}"')
        self.assertRedirects(self.client.get(checkout), login_url)
        self.assertRedirects(self.client.post(checkout, {
            "delivery_type": "pickup", "delivery_point": self.point.pk, "payment_type": "card",
        }), login_url)
        self.assertFalse(Order.objects.exists())

    def test_login_merges_variants_once_and_reports_stock_changes(self):
        black = ProductVariant.objects.create(
            product=self.product, name="Qora", sku="CHECKOUT-BLACK", stock=4,
        )
        white = ProductVariant.objects.create(
            product=self.product, name="Oq", sku="CHECKOUT-WHITE", stock=3,
        )
        unavailable = Product.objects.create(
            seller=self.product.seller, category=self.product.category, name="Eski mahsulot",
            sku="CHECKOUT-OLD", stock=1, price=10,
        )
        CartService.add(self.user, self.product.pk, black.pk, 2)
        add = reverse("apps:cart-add")
        for product, variant_id, quantity in ((self.product, black.pk, 2), (self.product, white.pk, 1),
                                              (unavailable, "", 1)):
            self.assertEqual(self.client.post(add, {
                "product_id": product.pk, "variant_id": variant_id, "quantity": quantity,
            }).status_code, 200)
        ProductVariant.objects.filter(pk=black.pk).update(stock=3, extra_price=150)
        Product.objects.filter(pk=self.product.pk).update(stock=4)
        Product.objects.filter(pk=unavailable.pk).update(is_active=False)

        login_url = reverse("apps:login")
        checkout = reverse("apps:checkout")
        credentials = {"username": self.user.email, "password": "StrongPass2026!", "next": checkout}
        response = self.client.post(login_url, {**credentials, "password": "incorrect"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(reverse("apps:cart")).context["cart_count"], 4)
        old_session = self.client.cookies[settings.SESSION_COOKIE_NAME].value

        response = self.client.post(login_url, credentials)
        self.assertRedirects(response, checkout, fetch_redirect_response=False)
        page = self.client.get(checkout)
        self.assertContains(page, "Qora: 2 donadan 1 donaga kamaytirildi.")
        self.assertContains(page, "Eski mahsulot:")
        cart_items = CartItem.objects.filter(cart__user=self.user)
        self.assertEqual(dict(cart_items.values_list("variant_id", "quantity")), {black.pk: 3, white.pk: 1})
        self.assertEqual(cart_items.get(variant=black).price, Decimal("100150"))
        self.assertFalse(Order.objects.exists())

        replay = Client()
        replay.cookies[settings.SESSION_COOKIE_NAME] = old_session
        self.assertRedirects(replay.post(login_url, credentials), checkout)
        self.assertEqual(dict(cart_items.values_list("variant_id", "quantity")), {black.pk: 3, white.pk: 1})

    def test_checkout_signup_merges_guest_cart(self):
        self.client.post(reverse("apps:cart-add"), {"product_id": self.product.pk, "quantity": 2})
        checkout = reverse("apps:checkout")
        login_url = f"{reverse('apps:login')}?next={checkout}"
        signup_url = reverse("apps:signup")
        self.assertContains(self.client.get(login_url), f'{signup_url}?next={checkout}')
        response = self.client.post(f"{signup_url}?next={checkout}", {
            "first_name": "Ali", "last_name": "Valiyev", "phone": "+998901234568",
            "email": "new-checkout@example.com",
            "password1": "StrongPass2026!", "password2": "StrongPass2026!", "next": checkout,
        })
        self.assertRedirects(response, checkout)
        self.assertEqual(CartItem.objects.get(cart__user__email="new-checkout@example.com").quantity, 2)
        self.assertNotIn(CartService.GUEST_CART_KEY, self.client.session)
        self.assertFalse(Order.objects.exists())

    def test_failed_merge_preserves_guest_cart_and_rolls_back_account_changes(self):
        variant = ProductVariant.objects.create(
            product=self.product, name="Qora", sku="CHECKOUT-ROLLBACK-VARIANT", stock=5,
        )
        add = reverse("apps:cart-add")
        self.client.post(add, {"product_id": self.product.pk})
        self.client.post(add, {"product_id": self.product.pk, "variant_id": variant.pk})
        save = CartItem.save

        def fail_second_save(item, *args, **kwargs):
            if item.variant_id:
                raise IntegrityError("simulated merge failure")
            return save(item, *args, **kwargs)

        login_url = reverse("apps:login")
        checkout = reverse("apps:checkout")
        credentials = {"username": self.user.email, "password": "StrongPass2026!", "next": checkout}
        with patch.object(CartItem, "save", fail_second_save), self.assertRaises(IntegrityError):
            self.client.post(login_url, credentials)
        self.assertFalse(CartItem.objects.exists())
        self.assertEqual(self.client.get(reverse("apps:cart")).context["cart_count"], 2)
        self.assertRedirects(self.client.post(login_url, credentials), checkout)
        self.assertEqual(CartItem.objects.filter(cart__user=self.user).count(), 2)

    def test_empty_cart_cannot_open_checkout(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("apps:checkout"))
        self.assertRedirects(response, reverse("apps:cart"))

    def test_checkout_displays_cart_subtotal_and_pickup_total(self):
        self.add_to_cart(quantity=1)
        response = self.client.get(reverse("apps:checkout"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-price="100000.00"')
        self.assertContains(response, 'data-quantity="1"')
        self.assertContains(response, 'data-subtotal="100000.00"')
        self.assertContains(response, "data-order-total")

    def test_checkout_requires_pickup_point(self):
        self.add_to_cart()
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "pickup",
            "payment_type": "card",
            "notes": "",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Topshirish punktini tanlang.")
        self.assertFalse(Order.objects.exists())

    def test_pickup_checkout_creates_order_and_clears_cart(self):
        self.add_to_cart(quantity=2)
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "pickup",
            "delivery_point": self.point.pk,
            "payment_type": "card",
            "notes": "Qo‘ng‘iroq qiling",
        })
        self.assertRedirects(response, reverse("apps:success"))
        order = Order.objects.get(user=self.user)
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.delivery_point, self.point)
        self.assertEqual(order.delivery_fee, Decimal("0"))
        self.assertEqual(order.total, Decimal("200000"))
        self.assertEqual(order.items.get().quantity, 2)
        self.assertEqual(SellerOrder.objects.get(order=order).seller, self.product.seller)
        self.assertEqual(SellerOrder.objects.get(order=order).status, Order.Status.CONFIRMED)
        self.assertEqual(order.payment.provider, "demo_card")
        self.assertEqual(order.payment.status, "demo_authorized")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.assertFalse(CartItem.objects.filter(cart__user=self.user).exists())

    def test_checkout_rejects_inactive_seller_after_cart_add(self):
        self.add_to_cart()
        Seller.objects.filter(pk=self.product.seller_id).update(is_active=False)
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali", "last_name": "Valiyev", "phone": "+998901234567",
            "email": self.user.email, "delivery_type": "pickup",
            "delivery_point": self.point.pk, "payment_type": "cash",
        })
        self.assertContains(response, "hozir sotuvda emas")
        self.assertFalse(Order.objects.filter(user=self.user).exists())

    def test_checkout_rejects_changed_stock_without_creating_order(self):
        self.add_to_cart(quantity=2)
        Product.objects.filter(pk=self.product.pk).update(stock=1)

        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "pickup",
            "delivery_point": self.point.pk,
            "payment_type": "cash",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "qoldiq yetarli emas")
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(CartItem.objects.get().quantity, 2)

    def test_cash_payment_has_separate_pending_status(self):
        self.add_to_cart()
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "pickup",
            "delivery_point": self.point.pk,
            "payment_type": "cash",
        })

        self.assertRedirects(response, reverse("apps:success"))
        self.assertEqual(Payment.objects.get().status, "cash_pending")

    def test_success_page_is_bound_to_created_order(self):
        self.add_to_cart()
        self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "pickup",
            "delivery_point": self.point.pk,
            "payment_type": "card",
        })
        order = Order.objects.get()

        response = self.client.get(reverse("apps:success"))

        self.assertContains(response, order.order_number)
        self.assertNotContains(response, "ZT-108248")

    def test_checkout_rejects_address_owned_by_another_user(self):
        other_user = User.objects.create_user(
            email="other@example.com",
            username="other",
            password="password123",
        )
        address = Address.objects.create(
            user=other_user,
            city="Toshkent",
            street="Begona ko‘cha",
            phone="+998901234567",
        )
        self.add_to_cart()

        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "address",
            "address": address.pk,
            "payment_type": "cash",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mavjud manzilni tanlang yoki yangi manzil kiriting.")
        self.assertFalse(Order.objects.exists())

    def test_address_checkout_requires_address_data_and_calculates_fee(self):
        self.add_to_cart()
        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "address",
            "payment_type": "cash",
            "notes": "",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mavjud manzilni tanlang yoki yangi manzil kiriting.")

        response = self.client.post(reverse("apps:checkout"), {
            "first_name": "Ali",
            "last_name": "Valiyev",
            "phone": "+998901234567",
            "email": self.user.email,
            "delivery_type": "address",
            "city": "Toshkent",
            "street": "Amir Temur",
            "house_number": "108",
            "payment_type": "cash",
            "notes": "",
        })
        self.assertRedirects(response, reverse("apps:success"))
        order = Order.objects.get(user=self.user)
        self.assertEqual(order.delivery_fee, Decimal("25000"))
        self.assertEqual(order.total, Decimal("125000"))
        self.assertEqual(order.address.city, "Toshkent")

    def test_pickup_page_lists_and_filters_active_points(self):
        DeliveryPoint.objects.create(
            name="Yunusobod punkti",
            address="Yunusobod",
            is_active=True,
        )
        response = self.client.get(reverse("apps:pickup"), {"q": "Chilonzor"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.point.name)
        self.assertNotContains(response, "Yunusobod punkti")
        self.assertContains(response, f"delivery_point={self.point.pk}")

    def test_delivery_point_model_choice_uses_point_name(self):
        from .forms import CheckoutForm

        form = CheckoutForm(self.user)
        self.assertIn(
            f">{self.point.name}<",
            str(form["delivery_point"]),
        )
        self.assertNotIn("DeliveryPoint object", str(form["delivery_point"]))

    def test_pickup_selection_posts_to_session_and_checkout(self):
        self.add_to_cart()
        response = self.client.post(reverse("apps:pickup-continue"), {
            "delivery_point": self.point.pk,
        })
        self.assertRedirects(
            response,
            f"{reverse('apps:checkout')}?delivery_type=pickup&delivery_point={self.point.pk}",
        )
        self.assertEqual(self.client.session["selected_delivery_point"], self.point.pk)

    def test_pickup_selection_rejects_inactive_or_unknown_point(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("apps:pickup-continue"), {"delivery_point": 99999})
        self.assertEqual(response.status_code, 404)

    def test_checkout_uses_selected_pickup_point_from_session(self):
        self.add_to_cart()
        session = self.client.session
        session["selected_delivery_point"] = self.point.pk
        session.save()

        response = self.client.get(reverse("apps:checkout"))

        self.assertEqual(response.context["form"].initial["delivery_point"], self.point.pk)
