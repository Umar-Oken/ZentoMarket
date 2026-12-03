from decimal import Decimal
from importlib import import_module
from tempfile import TemporaryDirectory

from django.core.files.base import ContentFile
from django.db import connection
from django.apps import apps as django_apps
from types import SimpleNamespace
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import (
    CartItem,
    Category,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductVariant,
    Review,
    ReturnRequest,
    Seller,
    SellerOrder,
    SellerOrderStatusHistory,
    User,
)


class OrderWorkflowTests(TestCase):
    def test_legacy_status_migration_updates_orders_shops_and_history(self):
        migrate_legacy_statuses = import_module(
            "apps.migrations.0025_alter_order_status_alter_sellerorder_status_and_more"
        ).migrate_legacy_statuses

        shop_order = SellerOrder.objects.get(order=self.order, seller=self.product.seller)
        history = SellerOrderStatusHistory.objects.create(
            seller_order=shop_order, old_status="new", new_status="processing",
        )
        Order.objects.filter(pk=self.order.pk).update(status="delivered")
        SellerOrder.objects.filter(pk=shop_order.pk).update(status="processing")
        migrate_legacy_statuses(django_apps, SimpleNamespace(connection=connection))
        self.order.refresh_from_db()
        shop_order.refresh_from_db()
        history.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(shop_order.status, Order.Status.CONFIRMED)
        self.assertEqual((history.old_status, history.new_status), (Order.Status.CONFIRMED, Order.Status.CONFIRMED))

    def test_orders_cards_show_all_snapshot_items_and_fallback_image(self):
        variant = ProductVariant.objects.create(
            product=self.product, name="Qora", sku="ORDER-BLACK", stock=1,
        )
        self.item.variant = variant
        self.item.product_name = "Buyurtma paytidagi nom"
        self.item.quantity = 2
        self.item.save(update_fields=["variant", "product_name", "quantity"])
        second = Product.objects.create(
            seller=self.product.seller, category=self.product.category,
            name="Second product", slug="second-order-product", sku="SECOND-ORDER-PRODUCT",
            price=Decimal("20000"), stock=1,
        )
        OrderItem.objects.create(order=self.order, product=second, seller=second.seller,
                                 product_name="Ikkinchi mahsulot", price=second.price, quantity=3)
        self.product.name = "Yangi katalog nomi"
        self.product.save(update_fields=["name"])

        page = self.client.get(reverse("apps:orders"))

        self.assertContains(page, "Buyurtma paytidagi nom")
        self.assertNotContains(page, "Yangi katalog nomi")
        self.assertContains(page, "Ikkinchi mahsulot")
        self.assertContains(page, "Variant: Qora")
        self.assertContains(page, "Miqdor: 2 dona")
        self.assertContains(page, "Miqdor: 3 dona")
        self.assertContains(page, "product-placeholder.svg", count=2)
        self.assertNotContains(page, self.other_order.order_number)

    def test_orders_card_uses_current_image_when_file_exists(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            self.product.image.save("order.png", ContentFile(b"image bytes"), save=True)
            page = self.client.get(reverse("apps:orders"))
            self.assertContains(page, self.product.image.url)

    def test_orders_card_handles_missing_catalog_product(self):
        original_id = self.item.product_id
        missing_id = original_id + 100000
        with connection.constraint_checks_disabled():
            OrderItem.objects.filter(pk=self.item.pk).update(product_id=missing_id)
            try:
                page = self.client.get(reverse("apps:orders"))
                self.assertContains(page, self.item.product_name)
                self.assertContains(page, "product-placeholder.svg")
            finally:
                OrderItem.objects.filter(pk=self.item.pk).update(product_id=original_id)

    def setUp(self):
        self.user = User.objects.create_user(
            email="orders@example.com",
            username="orders",
            password="StrongPass2026!",
        )
        other_user = User.objects.create_user(
            email="other-orders@example.com",
            username="other-orders",
            password="StrongPass2026!",
        )
        seller_user = User.objects.create_user(
            email="orders-seller@example.com",
            username="orders-seller",
            password="StrongPass2026!",
            role=User.Role.SELLER,
        )
        seller = Seller.objects.create(user=seller_user, store_name="Order seller")
        category = Category.objects.create(name="Order category", slug="order-category")
        self.product = Product.objects.create(
            seller=seller,
            category=category,
            name="Order product",
            slug="order-product",
            sku="ORDER-PRODUCT",
            price=Decimal("100000"),
            stock=2,
        )
        self.order = Order.objects.create(
            user=self.user,
            order_number="ZT-ORDER-1",
            status=Order.Status.COMPLETED,
            total=Decimal("100000"),
        )
        self.item = OrderItem.objects.create(
            order=self.order,
            product=self.product,
            seller=seller,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
        )
        Payment.objects.create(
            order=self.order,
            provider="demo_card",
            transaction_id="ORDER-PAYMENT-1",
            amount=self.order.total,
            status="demo_authorized",
        )
        self.other_order = Order.objects.create(
            user=other_user,
            order_number="ZT-ORDER-2",
            status=Order.Status.COMPLETED,
        )
        self.client.force_login(self.user)

    def test_orders_page_filters_and_paginates_owned_orders(self):
        for index in range(11):
            Order.objects.create(
                user=self.user,
                order_number=f"ZT-PAGE-{index}",
                status=Order.Status.CONFIRMED,
            )

        response = self.client.get(reverse("apps:orders"), {"status": Order.Status.CONFIRMED})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 11)
        self.assertEqual(len(response.context["orders"]), 10)
        self.assertNotContains(response, self.other_order.order_number)

    def test_order_detail_is_owned_and_dynamic(self):
        response = self.client.get(
            reverse("apps:order-detail", kwargs={"order_number": self.order.order_number})
        )

        self.assertContains(response, self.order.order_number)
        self.assertContains(response, self.product.name)
        self.assertContains(response, Order.Status.COMPLETED.label)

        response = self.client.get(
            reverse("apps:order-detail", kwargs={"order_number": self.other_order.order_number})
        )
        self.assertEqual(response.status_code, 404)

    def test_cancel_allowed_status_restores_stock(self):
        self.order.status = Order.Status.CONFIRMED
        self.order.save(update_fields=["status"])
        self.order.seller_orders.update(status=Order.Status.CONFIRMED)
        self.product.stock = 0
        self.product.save(update_fields=["stock"])

        response = self.client.post(
            reverse("apps:order-cancel", kwargs={"order_number": self.order.order_number})
        )

        self.assertRedirects(
            response,
            reverse("apps:order-detail", kwargs={"order_number": self.order.order_number}),
        )
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.product.stock, 1)

    def test_cancel_is_rejected_for_delivered_order(self):
        response = self.client.post(
            reverse("apps:order-cancel", kwargs={"order_number": self.order.order_number})
        )

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(response.status_code, 302)

    def test_reorder_adds_only_available_products(self):
        self.product.stock = 1
        self.product.save(update_fields=["stock"])

        response = self.client.post(
            reverse("apps:order-reorder", kwargs={"order_number": self.order.order_number})
        )

        self.assertRedirects(response, reverse("apps:cart"))
        self.assertEqual(CartItem.objects.get().quantity, 1)

    def test_review_requires_delivery_and_prevents_duplicate(self):
        response = self.client.post(
            reverse(
                "apps:order-review",
                kwargs={"order_number": self.order.order_number, "item_id": self.item.pk},
            ),
            {"rating": 5, "text": "Juda yaxshi mahsulot."},
        )

        self.assertRedirects(
            response,
            reverse("apps:order-detail", kwargs={"order_number": self.order.order_number}),
        )
        review = Review.objects.get()
        self.assertTrue(review.is_verified_purchase)

        self.client.post(
            reverse(
                "apps:order-review",
                kwargs={"order_number": self.order.order_number, "item_id": self.item.pk},
            ),
            {"rating": 4, "text": "Yana bir sharh."},
        )
        self.assertEqual(Review.objects.count(), 1)

    def test_review_is_rejected_for_non_delivered_order(self):
        self.order.status = Order.Status.CONFIRMED
        self.order.save(update_fields=["status"])

        self.client.post(
            reverse(
                "apps:order-review",
                kwargs={"order_number": self.order.order_number, "item_id": self.item.pk},
            ),
            {"rating": 5, "text": "Juda yaxshi mahsulot."},
        )

        self.assertFalse(Review.objects.exists())

    def test_return_request_is_owned_once_and_only_for_delivered_order(self):
        response = self.client.post(
            reverse("apps:order-return", kwargs={"order_number": self.order.order_number}),
            {"reason": "Mahsulot kutganimdek bo‘lmadi."},
        )

        self.assertRedirects(
            response,
            reverse("apps:order-detail", kwargs={"order_number": self.order.order_number}),
        )
        self.assertEqual(ReturnRequest.objects.count(), 1)

        self.client.post(
            reverse("apps:order-return", kwargs={"order_number": self.order.order_number}),
            {"reason": "Yana qaytarish so‘rovi."},
        )
        self.assertEqual(ReturnRequest.objects.count(), 1)

    def test_order_actions_require_order_ownership(self):
        urls = (
            reverse("apps:order-cancel", kwargs={"order_number": self.other_order.order_number}),
            reverse("apps:order-reorder", kwargs={"order_number": self.other_order.order_number}),
            reverse("apps:order-return", kwargs={"order_number": self.other_order.order_number}),
            reverse(
                "apps:order-review",
                kwargs={"order_number": self.other_order.order_number, "item_id": self.item.pk},
            ),
        )

        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 404)
