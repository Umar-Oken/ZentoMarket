import secrets
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.sessions.models import Session
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    Address,
    Cart,
    CartItem,
    Chat,
    ChatMessage,
    Category,
    Notification,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductVariant,
    Seller,
    SellerOrder,
    SellerOrderStatusHistory,
    Store,
    User,
)


class CartError(Exception):
    """A user-facing cart business rule violation."""


class CheckoutError(Exception):
    """A user-facing checkout business rule violation."""


class OrderActionError(Exception):
    """A user-facing order action business rule violation."""


@transaction.atomic
def delete_store_preserving_history(store):
    seller = Seller.objects.select_for_update().filter(pk=store.seller_id).first()
    is_primary_shop = bool(seller and seller.shop_store and seller.shop_store.pk == store.pk)

    Product.objects.filter(store=store).update(store=None)
    Category.objects.filter(store=store).update(store=None)
    store.delete()

    if is_primary_shop:
        Seller.objects.filter(pk=seller.pk).update(is_active=False)
        User.objects.filter(pk=seller.user_id).update(is_active=False)


class CartService:
    GUEST_CART_KEY = "guest_cart"

    @staticmethod
    def get_cart(user):
        cart, _ = Cart.objects.get_or_create(user=user)
        return cart

    @staticmethod
    def _available_stock(product, variant):
        if (
            not product.is_active
            or not product.seller.shop_is_active
            or (product.store_id and not product.store.is_active)
            or (variant and (not variant.is_active or variant.product_id != product.pk))
        ):
            raise CartError("Mahsulot yoki variant mavjud emas.")
        stock = product.stock
        if variant:
            stock = min(stock, variant.stock)
        if stock <= 0:
            raise CartError("Mahsulot qoldig‘i tugagan.")
        return stock

    @staticmethod
    def _product_quantity(cart, product_id, exclude_item_id=None):
        items = cart.items.filter(product_id=product_id)
        if exclude_item_id:
            items = items.exclude(pk=exclude_item_id)
        return sum(items.values_list("quantity", flat=True))

    @staticmethod
    def _quantity(quantity):
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            raise CartError("Miqdor butun son bo‘lishi kerak.")
        if quantity < 1:
            raise CartError("Miqdor kamida 1 bo‘lishi kerak.")
        return quantity

    @staticmethod
    def _product_and_variant(product_id, variant_id, *, lock=False):
        products = Product.objects.all()
        variants = ProductVariant.objects.all()
        if lock:
            products = products.select_for_update()
            variants = variants.select_for_update()
        try:
            product = products.get(pk=product_id)
        except (Product.DoesNotExist, TypeError, ValueError):
            raise CartError("Mahsulot topilmadi.")
        variant = None
        if variant_id:
            try:
                variant = variants.get(pk=variant_id, product=product)
            except (ProductVariant.DoesNotExist, TypeError, ValueError):
                raise CartError("Variant topilmadi.")
            variant.product = product
        return product, variant

    @classmethod
    def _locked_cart(cls, user):
        return Cart.objects.select_for_update().get(pk=cls.get_cart(user).pk)

    @classmethod
    @transaction.atomic
    def add(cls, user, product_id, variant_id=None, quantity=1):
        quantity = cls._quantity(quantity)
        cart = cls._locked_cart(user)
        product, variant = cls._product_and_variant(product_id, variant_id, lock=True)
        limit = cls._available_stock(product, variant)
        item = (
            CartItem.objects.select_for_update()
            .filter(cart=cart, product=product, variant=variant)
            .first()
        )
        new_quantity = (item.quantity if item else 0) + quantity
        if new_quantity > limit or cls._product_quantity(cart, product.pk, item.pk if item else None) + new_quantity > product.stock:
            raise CartError(f"Qoldiqdan oshib bo‘lmaydi. Maksimal miqdor: {limit} dona.")

        if item:
            item.quantity = new_quantity
            item.save(update_fields=["quantity", "updated_at"])
        else:
            item = CartItem.objects.create(
                cart=cart,
                product=product,
                variant=variant,
                quantity=quantity,
                price=variant.final_price if variant else product.price,
            )
        return item

    @classmethod
    @transaction.atomic
    def set_quantity(cls, user, item_id, quantity):
        quantity = cls._quantity(quantity)
        cart = cls._locked_cart(user)
        try:
            item = (
                CartItem.objects.select_for_update()
                .get(cart=cart, pk=item_id)
            )
        except (CartItem.DoesNotExist, TypeError, ValueError):
            raise CartError("Savat qatori topilmadi.")
        item.product, item.variant = cls._product_and_variant(item.product_id, item.variant_id, lock=True)
        limit = cls._available_stock(item.product, item.variant)
        if quantity > limit or cls._product_quantity(cart, item.product_id, item.pk) + quantity > item.product.stock:
            raise CartError(f"Qoldiqdan oshib bo‘lmaydi. Maksimal miqdor: {limit} dona.")
        item.quantity = quantity
        item.save(update_fields=["quantity", "updated_at"])
        return item

    @classmethod
    @transaction.atomic
    def remove(cls, user, item_id):
        cart = cls._locked_cart(user)
        deleted, _ = cart.items.filter(pk=item_id).delete()
        if not deleted:
            raise CartError("Savat qatori topilmadi.")

    @classmethod
    @transaction.atomic
    def clear(cls, user):
        cls._locked_cart(user).items.all().delete()

    @staticmethod
    def summary(cart):
        items = list(cart.items.select_related("product__seller", "variant").order_by("product__seller_id", "pk"))
        return CartService._totals(items)

    @staticmethod
    def _totals(items):
        return items, sum(item.quantity for item in items), sum(
            item.price * item.quantity for item in items
        )

    @classmethod
    def guest_count(cls, session):
        return sum(line["quantity"] for line in session.get(cls.GUEST_CART_KEY, {}).values())

    @classmethod
    def guest_summary(cls, session):
        lines = session.get(cls.GUEST_CART_KEY, {})
        products = Product.objects.select_related("seller").in_bulk(
            {line["product_id"] for line in lines.values()}
        )
        variants = ProductVariant.objects.select_related("product").in_bulk(
            {line["variant_id"] for line in lines.values() if line["variant_id"]}
        )
        items = []
        for item_id, line in lines.items():
            product = products.get(line["product_id"])
            variant = variants.get(line["variant_id"])
            price = Decimal(line["price"])
            items.append(SimpleNamespace(
                pk=int(item_id),
                product=product or SimpleNamespace(
                    name=line["name"], slug=line["slug"], price=price,
                    seller=SimpleNamespace(store_name=line["seller"]),
                ),
                variant=variant or (
                    SimpleNamespace(name=line["variant_name"], final_price=price)
                    if line["variant_id"] else None
                ),
                quantity=line["quantity"],
                price=price,
            ))
        items.sort(key=lambda item: item.product.seller.store_name)
        return cls._totals(items)

    @classmethod
    def guest_add(cls, session, product_id, variant_id, quantity):
        quantity = cls._quantity(quantity)
        product, variant = cls._product_and_variant(product_id, variant_id)
        variant_id = variant.pk if variant else None
        lines = session.get(cls.GUEST_CART_KEY, {})
        for item_id, line in lines.items():
            if (line["product_id"], line["variant_id"]) == (product.pk, variant_id):
                return cls._save_guest_line(session, item_id, product, variant, line["quantity"] + quantity)
        item_id = str(secrets.randbits(52) + 1)
        while item_id in lines:
            item_id = str(secrets.randbits(52) + 1)
        return cls._save_guest_line(session, item_id, product, variant, quantity)

    @classmethod
    def _save_guest_line(cls, session, item_id, product, variant, quantity):
        lines = session.get(cls.GUEST_CART_KEY, {}).copy()
        other_quantity = sum(
            line["quantity"] for key, line in lines.items()
            if key != item_id and line["product_id"] == product.pk
        )
        limit = min(cls._available_stock(product, variant), product.stock - other_quantity)
        if quantity > limit:
            raise CartError(f"Qoldiqdan oshib bo‘lmaydi. Maksimal miqdor: {max(0, limit)} dona.")
        lines[item_id] = {
            "product_id": product.pk,
            "variant_id": variant.pk if variant else None,
            "quantity": quantity,
            "price": str(variant.final_price if variant else product.price),
            "name": product.name,
            "slug": product.slug,
            "seller": product.seller.store_name,
            "variant_name": variant.name if variant else "",
        }
        session[cls.GUEST_CART_KEY] = lines
        return SimpleNamespace(pk=int(item_id), quantity=quantity)

    @classmethod
    def guest_set_quantity(cls, session, item_id, quantity):
        quantity = cls._quantity(quantity)
        line = session.get(cls.GUEST_CART_KEY, {}).get(str(item_id))
        if line is None:
            raise CartError("Savat qatori topilmadi.")
        product, variant = cls._product_and_variant(line["product_id"], line["variant_id"])
        return cls._save_guest_line(session, str(item_id), product, variant, quantity)

    @classmethod
    def guest_remove(cls, session, item_id):
        lines = session.get(cls.GUEST_CART_KEY, {}).copy()
        if lines.pop(str(item_id), None) is None:
            raise CartError("Savat qatori topilmadi.")
        session[cls.GUEST_CART_KEY] = lines

    @classmethod
    def guest_clear(cls, session):
        session.pop(cls.GUEST_CART_KEY, None)

    @staticmethod
    def _locked_session(session_key):
        return Session.objects.select_for_update().filter(
            session_key=session_key, expire_date__gt=timezone.now(),
        ).first()

    @classmethod
    @transaction.atomic
    def mutate_guest_cart(cls, session, action, *args):
        if not session.session_key:
            result = action(session, *args)
            return result, cls.guest_summary(session)

        stored_session = cls._locked_session(session.session_key)
        if not stored_session:
            raise CartError("Savat sessiyasi tugagan. Sahifani yangilang.")
        # Save under the same session lock that login takes before merging and rotating the key.
        data = stored_session.get_decoded()
        result = action(data, *args)
        stored_session.session_data = session.encode(data)
        stored_session.save(update_fields=["session_data"])
        return result, cls.guest_summary(data)

    @classmethod
    def merge_guest_cart(cls, user, session):
        """Run inside the transaction that signs in and rotates the database session."""
        if not session.session_key:
            return []
        stored_session = cls._locked_session(session.session_key)
        lines = stored_session.get_decoded().get(cls.GUEST_CART_KEY, {}) if stored_session else {}
        if not lines:
            return []

        cart = cls._locked_cart(user)
        changes = []
        product_ids = sorted({line["product_id"] for line in lines.values()})
        products = Product.objects.select_for_update().order_by("pk").in_bulk(product_ids)
        existing = list(cart.items.select_for_update().filter(product_id__in=product_ids).order_by("pk"))
        variant_ids = {item.variant_id for item in existing if item.variant_id}
        variant_ids.update(line["variant_id"] for line in lines.values() if line["variant_id"])
        variants = ProductVariant.objects.select_for_update().order_by("pk").in_bulk(variant_ids)
        product_quantities = {}
        items_by_variant = {}

        # Preserve account quantities first when several variants share limited product stock.
        entries = [
            (item.product_id, item.variant_id, item.quantity,
             " — ".join(filter(None, (
                 products[item.product_id].name,
                 variants[item.variant_id].name if item.variant_id in variants else "",
             ))), item)
            for item in existing
        ]
        entries.extend(
            (line["product_id"], line["variant_id"], line["quantity"],
             " — ".join(filter(None, (line["name"], line["variant_name"]))), None)
            for line in lines.values()
        )
        for product_id, variant_id, requested, name, existing_item in entries:
            product = products.get(product_id)
            variant = variants.get(variant_id)
            key = (product_id, variant_id)
            item = items_by_variant.get(key)
            previous = item.quantity if item else 0
            reserved = product_quantities.get(product_id, 0)
            quantity = 0
            reason = "Mahsulot yoki variant endi mavjud emas."
            if product and (not variant_id or variant):
                try:
                    limit = cls._available_stock(product, variant)
                except CartError as exc:
                    reason = str(exc)
                else:
                    quantity = max(0, min(requested, limit - previous, product.stock - reserved))
                    reason = "Mavjud qoldiq savatdagi miqdorni oshirishga yetmaydi."
            if quantity < requested:
                changes.append(
                    f"{name}: {requested} donadan {quantity} donaga kamaytirildi."
                    if quantity else f"{name}: {requested} dona olib tashlandi. {reason}"
                )
            if quantity:
                if variant:
                    variant.product = product
                target = item or existing_item or CartItem(cart=cart, product=product, variant=variant)
                target.quantity = previous + quantity
                target.price = variant.final_price if variant else product.price
                target.save()
                items_by_variant[key] = target
                product_quantities[product_id] = reserved + quantity
            if existing_item and existing_item != items_by_variant.get(key):
                existing_item.delete()
        return changes


class CheckoutService:
    PAYMENT_STATES = {
        Order.PaymentType.CARD: ("demo_card", "demo_authorized"),
        Order.PaymentType.CASH: ("cash_on_delivery", "cash_pending"),
        Order.PaymentType.INSTALLMENT: ("zento_pay_demo", "installment_pending"),
    }

    @staticmethod
    def _order_number():
        return f"ZT-{secrets.token_hex(6).upper()}"

    @classmethod
    @transaction.atomic
    def place_order(cls, user, cleaned):
        cart = Cart.objects.select_for_update().get(user=user)
        cart_items = list(
            CartItem.objects.select_for_update()
            .filter(cart=cart)
            .order_by("product_id", "variant_id", "pk")
        )
        if not cart_items:
            raise CheckoutError("Savat bo‘sh. Buyurtma berish uchun mahsulot qo‘shing.")

        product_ids = sorted({item.product_id for item in cart_items})
        products = {
            product.pk: product
            for product in Product.objects.select_for_update()
            .select_related("seller")
            .filter(pk__in=product_ids)
            .order_by("pk")
        }
        variant_ids = sorted({item.variant_id for item in cart_items if item.variant_id})
        variants = {
            variant.pk: variant
            for variant in ProductVariant.objects.select_for_update().filter(pk__in=variant_ids).order_by("pk")
        }

        quantities_by_product = {}
        quantities_by_variant = {}
        total = 0
        for item in cart_items:
            product = products.get(item.product_id)
            variant = variants.get(item.variant_id) if item.variant_id else None
            if not product or not product.is_active:
                raise CheckoutError(f"{item.product.name} endi mavjud emas.")
            if item.variant_id and (
                not variant or not variant.is_active or variant.product_id != product.pk
            ):
                raise CheckoutError(f"{item.product.name} varianti endi mavjud emas.")

            available = product.stock
            if variant:
                available = min(available, variant.stock)
            if item.quantity > available:
                raise CheckoutError(
                    f"{product.name} uchun qoldiq yetarli emas. Mavjud: {available} dona."
                )
            quantities_by_product[product.pk] = quantities_by_product.get(product.pk, 0) + item.quantity
            if variant:
                quantities_by_variant[variant.pk] = quantities_by_variant.get(variant.pk, 0) + item.quantity
            current_price = variant.final_price if variant else product.price
            total += current_price * item.quantity

        for product_id, quantity in quantities_by_product.items():
            product = products[product_id]
            if quantity > product.stock:
                raise CheckoutError(
                    f"{product.name} uchun qoldiq yetarli emas. Mavjud: {product.stock} dona."
                )
        for variant_id, quantity in quantities_by_variant.items():
            variant = variants[variant_id]
            if quantity > variant.stock:
                raise CheckoutError(
                    f"{variant.name} varianti uchun qoldiq yetarli emas. Mavjud: {variant.stock} dona."
                )

        address = cleaned.get("address")
        if cleaned["delivery_type"] == Order.DeliveryType.ADDRESS and not address:
            address = Address.objects.create(
                user=user,
                title="Checkout",
                city=cleaned["city"],
                street=cleaned["street"],
                house_number=cleaned["house_number"],
                phone=cleaned["phone"],
                is_default=False,
            )
        delivery_point = cleaned.get("delivery_point")
        if cleaned["delivery_type"] == Order.DeliveryType.PICKUP:
            if not delivery_point or not delivery_point.is_active:
                raise CheckoutError("Tanlangan topshirish punkti mavjud emas.")
            address = None
        else:
            delivery_point = None

        order_data = {
            "user": user,
            "address": address,
            "delivery_point": delivery_point,
            "total": total + cleaned["delivery_fee"],
            "delivery_fee": cleaned["delivery_fee"],
            "delivery_type": cleaned["delivery_type"],
            "payment_type": cleaned["payment_type"],
            "notes": cleaned["notes"],
        }
        for _ in range(5):
            order_number = cls._order_number()
            try:
                with transaction.atomic():
                    order = Order.objects.create(order_number=order_number, **order_data)
                break
            except IntegrityError:
                if Order.objects.filter(order_number=order_number).exists():
                    continue
                raise
        else:
            raise CheckoutError("Buyurtma raqamini yaratib bo‘lmadi. Qayta urinib ko‘ring.")

        order_items = []
        for item in cart_items:
            product = products[item.product_id]
            variant = variants.get(item.variant_id) if item.variant_id else None
            price = variant.final_price if variant else product.price
            order_items.append(OrderItem(
                order=order,
                product=product,
                variant=variant,
                seller=product.seller,
                product_name=product.name,
                price=price,
                quantity=item.quantity,
            ))
        OrderItem.objects.bulk_create(order_items)
        SellerOrder.objects.bulk_create([
            SellerOrder(order=order, seller_id=seller_id)
            for seller_id in sorted({item.seller_id for item in order_items})
        ])

        for product_id, quantity in quantities_by_product.items():
            product = products[product_id]
            product.stock -= quantity
            product.save(update_fields=["stock", "updated_at"])
        for variant_id, quantity in quantities_by_variant.items():
            variant = variants[variant_id]
            variant.stock -= quantity
            variant.save(update_fields=["stock", "updated_at"])

        provider, status = cls.PAYMENT_STATES[cleaned["payment_type"]]
        Payment.objects.create(
            order=order,
            provider=provider,
            transaction_id=f"DEMO-{order_number}",
            amount=order.total,
            status=status,
            paid_at=timezone.now() if cleaned["payment_type"] == Order.PaymentType.CARD else None,
        )
        cart.items.all().delete()
        return order


class NotificationService:
    @staticmethod
    def create(user, title, message, notification_type="general"):
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        return Notification.objects.create(
            user=user,
            title=title,
            message=message,
            notification_type=notification_type,
        )

    @staticmethod
    def unread_count(user):
        if user is None or not getattr(user, "is_authenticated", False):
            return 0
        return Notification.objects.filter(user=user, is_read=False).count()

    @staticmethod
    def mark_read(user, notification_id=None):
        if user is None or not getattr(user, "is_authenticated", False):
            return 0
        queryset = Notification.objects.filter(user=user)
        if notification_id is not None:
            queryset = queryset.filter(pk=notification_id)
        return queryset.update(is_read=True)

    @staticmethod
    def order_created(order):
        return NotificationService.create(
            order.user,
            "Buyurtma yaratildi",
            f"Buyurtma {order.order_number} muvaffaqiyatli yaratildi.",
            "order",
        )

    @staticmethod
    def order_status_changed(order, old_status):
        if old_status == order.status:
            return None
        return NotificationService.create(
            order.user,
            "Buyurtma holati o‘zgardi",
            f"Buyurtma {order.order_number} holati {order.get_status_display()} bo‘ldi.",
            "order",
        )

    @staticmethod
    def seller_application_submitted(application):
        return NotificationService.create(
            application.user,
            "Sotuvchi arizasi yuborildi",
            f"{application.store_name} do‘koni uchun arizangiz qabul qilindi.",
            "seller_application",
        )

    @staticmethod
    def seller_application_status_changed(application):
        return NotificationService.create(
            application.user,
            "Sotuvchi arizasi yangilandi",
            f"{application.store_name} do‘koni arizasi: {application.get_status_display()}.",
            "seller_application",
        )

    @staticmethod
    def review_created(review):
        title = "Sharh qoldirildi"
        message = f"{review.product.name} mahsuloti uchun sharhingiz saqlandi."
        return NotificationService.create(review.user, title, message, "review")

    @staticmethod
    def return_requested(return_request):
        return NotificationService.create(
            return_request.user,
            "Qaytarish so‘rovi yuborildi",
            f"Buyurtma {return_request.order.order_number} uchun qaytarish so‘rovi qabul qilindi.",
            "return",
        )


class ChatService:
    MAX_MESSAGE_LENGTH = 4000

    @staticmethod
    def get_user_chat(user, chat_id):
        return Chat.objects.filter(user=user, pk=chat_id).select_related("seller", "order", "product").first()

    @staticmethod
    def create_chat(user, subject="Zento yordam", seller=None, order=None, product=None):
        chat = Chat.objects.create(
            user=user,
            seller=seller,
            order=order,
            product=product,
            subject=subject or "Zento yordam",
        )
        return chat

    @staticmethod
    def send_message(chat, sender, text):
        text = text.strip()
        if not text:
            raise ValueError("Bo‘sh xabar yuborib bo‘lmaydi.")
        if len(text) > ChatService.MAX_MESSAGE_LENGTH:
            raise ValueError("Xabar 4000 belgidan oshmasligi kerak.")
        message = ChatMessage.objects.create(chat=chat, sender=sender, text=text)
        Chat.objects.filter(pk=chat.pk).update(updated_at=timezone.now())
        return message

    @staticmethod
    def mark_received_messages_read(chat, user):
        """Mark messages from the other participant as read for this chat owner."""
        return chat.messages.exclude(sender=user).filter(is_read=False).update(is_read=True)


class OrderService:
    CANCELLABLE_STATUSES = (Order.Status.NEW, Order.Status.CONFIRMED)

    @classmethod
    @transaction.atomic
    def cancel(cls, user, order_number):
        order = (
            Order.objects.select_for_update()
            .filter(user=user)
            .get(order_number=order_number)
        )
        if order.status not in cls.CANCELLABLE_STATUSES:
            raise OrderActionError("Bu statusdagi buyurtmani bekor qilib bo‘lmaydi.")
        if order.seller_orders.exclude(status__in=cls.CANCELLABLE_STATUSES).exclude(
            status=Order.Status.CANCELLED
        ).exists():
            raise OrderActionError("Kamida bitta do‘kon buyurtmasi allaqachon jo‘natilgan.")

        cancelled_seller_ids = order.seller_orders.filter(
            status=Order.Status.CANCELLED,
        ).values_list("seller_id", flat=True)
        items = list(
            order.items.exclude(seller_id__in=cancelled_seller_ids)
            .select_for_update()
            .order_by("product_id", "variant_id", "pk")
        )
        product_ids = sorted({item.product_id for item in items})
        products = {
            product.pk: product
            for product in Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk")
        }
        variant_ids = sorted({item.variant_id for item in items if item.variant_id})
        variants = {
            variant.pk: variant
            for variant in ProductVariant.objects.select_for_update().filter(pk__in=variant_ids).order_by("pk")
        }

        for item in items:
            product = products.get(item.product_id)
            if product:
                product.stock += item.quantity
                product.save(update_fields=["stock", "updated_at"])
            if item.variant_id and item.variant_id in variants:
                variant = variants[item.variant_id]
                variant.stock += item.quantity
                variant.save(update_fields=["stock", "updated_at"])

        order.status = Order.Status.CANCELLED
        order.save(update_fields=["status", "updated_at"])
        for seller_order in order.seller_orders.exclude(status=Order.Status.CANCELLED):
            old_status = seller_order.status
            seller_order.status = Order.Status.CANCELLED
            seller_order.save(update_fields=["status", "updated_at"])
            SellerOrderStatusHistory.objects.create(
                seller_order=seller_order,
                old_status=old_status,
                new_status=seller_order.status,
                changed_by=user,
            )
        return order

    @classmethod
    @transaction.atomic
    def reorder(cls, user, order_number):
        order = Order.objects.filter(user=user).get(order_number=order_number)
        items = list(order.items.select_related("product", "variant").order_by("product_id", "variant_id", "pk"))
        added = []
        skipped = []

        for item in items:
            product = Product.objects.get(pk=item.product_id)
            variant = None
            if item.variant_id:
                variant = (
                    ProductVariant.objects
                    .filter(pk=item.variant_id, product_id=product.pk)
                    .first()
                )
            available = product.stock
            if variant:
                available = min(available, variant.stock)
            if (
                not product.is_active
                or not product.seller.shop_is_active
                or (item.variant_id and (not variant or not variant.is_active))
            ):
                available = 0

            quantity = min(item.quantity, available)
            if quantity < 1:
                skipped.append(item.product_name)
                continue
            try:
                CartService.add(user, product.pk, variant.pk if variant else None, quantity)
            except CartError:
                skipped.append(item.product_name)
            else:
                added.append(item.product_name)

        return added, skipped


class SellerOrderService:
    """Manage a shop's fulfillment status without exposing other shops' lines."""

    ALLOWED_TRANSITIONS = {
        Order.Status.NEW: (
            Order.Status.CONFIRMED,
            Order.Status.CANCELLED,
        ),
        Order.Status.CONFIRMED: (
            Order.Status.PROCESSING,
            Order.Status.CANCELLED,
        ),
        Order.Status.PROCESSING: (
            Order.Status.SHIPPED,
            Order.Status.CANCELLED,
        ),
        Order.Status.SHIPPED: (
            Order.Status.READY_FOR_PICKUP,
            Order.Status.DELIVERED,
            Order.Status.RETURNED,
        ),
        Order.Status.READY_FOR_PICKUP: (
            Order.Status.DELIVERED,
            Order.Status.RETURNED,
        ),
        Order.Status.DELIVERED: (Order.Status.RETURNED,),
    }

    @classmethod
    @transaction.atomic
    def update_status(cls, seller, order_number, new_status, changed_by=None):
        seller_order = SellerOrder.objects.select_for_update().filter(
            seller=seller,
            order__order_number=order_number,
            order__items__seller=seller,
        ).select_related("order").first()
        if seller_order is None:
            order = Order.objects.filter(
                order_number=order_number,
                items__seller=seller,
            ).distinct().first()
            if order is None:
                raise OrderActionError("Buyurtma topilmadi.")
            seller_ids = order.items.values_list("seller_id", flat=True).distinct()
            SellerOrder.objects.bulk_create(
                [
                    SellerOrder(order=order, seller_id=seller_id, status=order.status)
                    for seller_id in seller_ids
                ],
                ignore_conflicts=True,
            )
            seller_order = SellerOrder.objects.select_for_update().get(
                order=order,
                seller=seller,
            )
        if (
            new_status == Order.Status.READY_FOR_PICKUP
            and seller_order.order.delivery_type != Order.DeliveryType.PICKUP
        ):
            raise OrderActionError("Topshirish punktiga yetib kelish statusi faqat punkt buyurtmasi uchun ishlatiladi.")
        expected_statuses = cls.ALLOWED_TRANSITIONS.get(seller_order.status, ())
        if new_status not in expected_statuses:
            raise OrderActionError("Bu statusga o‘tish uchun ruxsat yo‘q.")

        if new_status == Order.Status.CANCELLED:
            cls._restore_stock(seller_order)

        old_status = seller_order.status
        seller_order.status = new_status
        seller_order.save(update_fields=["status", "updated_at"])
        SellerOrderStatusHistory.objects.create(
            seller_order=seller_order,
            old_status=old_status,
            new_status=new_status,
            changed_by=changed_by,
        )
        cls._sync_order_status(seller_order.order)
        NotificationService.create(
            seller.user,
            "Buyurtma holati yangilandi",
            f"{order_number} buyurtmasi {seller_order.get_status_display()} holatiga o‘tkazildi.",
            "seller_order",
        )
        NotificationService.create(
            seller_order.order.user,
            "Buyurtma holati yangilandi",
            f"{seller_order.seller.store_name}: buyurtmangiz {seller_order.get_status_display().lower()}.",
            "order",
        )
        return seller_order

    @staticmethod
    def _restore_stock(seller_order):
        items = list(
            OrderItem.objects.select_for_update()
            .filter(order=seller_order.order, seller=seller_order.seller)
            .order_by("product_id", "variant_id", "pk")
        )
        product_ids = sorted({item.product_id for item in items})
        products = {
            product.pk: product
            for product in Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk")
        }
        variant_ids = sorted({item.variant_id for item in items if item.variant_id})
        variants = {
            variant.pk: variant
            for variant in ProductVariant.objects.select_for_update().filter(pk__in=variant_ids).order_by("pk")
        }
        for item in items:
            product = products.get(item.product_id)
            if product:
                product.stock += item.quantity
                product.save(update_fields=["stock", "updated_at"])
            variant = variants.get(item.variant_id)
            if variant:
                variant.stock += item.quantity
                variant.save(update_fields=["stock", "updated_at"])

    @staticmethod
    def _sync_order_status(order):
        statuses = list(order.seller_orders.values_list("status", flat=True))
        if not statuses:
            return

        active_statuses = [
            status for status in statuses
            if status not in (Order.Status.CANCELLED, Order.Status.RETURNED, Order.Status.DELIVERED)
        ]
        if active_statuses:
            status_order = (
                Order.Status.NEW,
                Order.Status.CONFIRMED,
                Order.Status.PROCESSING,
                Order.Status.SHIPPED,
                Order.Status.READY_FOR_PICKUP,
            )
            new_status = min(active_statuses, key=status_order.index)
        elif Order.Status.DELIVERED in statuses:
            new_status = Order.Status.DELIVERED
        elif Order.Status.RETURNED in statuses:
            new_status = Order.Status.RETURNED
        else:
            new_status = Order.Status.CANCELLED
        if order.status != new_status:
            order.status = new_status
            order.save(update_fields=["status", "updated_at"])


class AddressService:
    @staticmethod
    @transaction.atomic
    def save(user, address, cleaned_data):
        list(Address.objects.select_for_update().filter(user=user).values_list("pk", flat=True))
        address.user = user
        for field, value in cleaned_data.items():
            setattr(address, field, value)
        if address.is_default:
            Address.objects.filter(user=user).exclude(pk=address.pk).update(is_default=False)
        address.save()
        if not Address.objects.filter(user=user, is_default=True).exists():
            Address.objects.filter(user=user).exclude(pk=address.pk).update(is_default=False)
            Address.objects.filter(pk=address.pk).update(is_default=True)
        return address

    @staticmethod
    @transaction.atomic
    def delete(user, address_id):
        address = Address.objects.select_for_update().get(user=user, pk=address_id)
        was_default = address.is_default
        address.delete()
        if was_default:
            replacement = Address.objects.filter(user=user).order_by("-updated_at", "pk").first()
            if replacement:
                replacement.is_default = True
                replacement.save(update_fields=["is_default", "updated_at"])
