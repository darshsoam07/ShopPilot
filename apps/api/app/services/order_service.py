from uuid import uuid4
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, delete, select, update
from sqlalchemy.orm import Session, selectinload

from app.models.cart import Cart, CartItem
from app.models.order import Coupon, Order, OrderItem, PaymentAttempt
from app.services import address_service
from app.schemas.order import CouponValidateResponse
from app.models.product import Product


def validate_coupon(db: Session, code: str, subtotal: Decimal) -> CouponValidateResponse:
    code = code.strip().upper()
    coupon = db.scalar(select(Coupon).where(Coupon.code == code, Coupon.is_active.is_(True)))
    if coupon is None or subtotal < coupon.min_order_amount:
        message = "Invalid promo code." if coupon is None else f"Minimum subtotal is ₹{coupon.min_order_amount}."
        return CouponValidateResponse(valid=False, code=code, final_total=subtotal, message=message)
    discount = (subtotal * coupon.discount_percent / 100).quantize(Decimal("0.01"))
    if coupon.max_discount_amount is not None:
        discount = min(discount, coupon.max_discount_amount)
    discount = min(subtotal, discount)
    return CouponValidateResponse(valid=True, code=code, discount_percent=coupon.discount_percent,
                                  discount_amount=discount, final_total=subtotal-discount, message=f"Saved ₹{discount}.")


def checkout(db: Session, user_id: int, shipping_address: dict, payment_method="card", coupon_code=None, carrier=None, *, address_id=None, key=None, decline=False) -> Order:
    """Create an order and deduct inventory atomically.

    The conditional UPDATE is the final oversell guard; it works even on databases
    where SELECT FOR UPDATE is ignored (for example SQLite tests).
    """
    try:
        address_service.lock_customer(db, user_id)
        key = key or uuid4().hex
        prior = db.scalar(select(PaymentAttempt).where(PaymentAttempt.user_id == user_id, PaymentAttempt.idempotency_key == key))
        if prior:
            if prior.status == "failed":
                raise HTTPException(402, prior.failure_reason)
            return get_order(db, user_id, prior.order_id)
        if address_id is not None:
            shipping_address = {**address_service.get(db, user_id, address_id).details, **shipping_address}
            if carrier:
                shipping_address["carrier"] = carrier
        cart = db.scalar(
            select(Cart)
            .options(selectinload(Cart.items))
            .where(Cart.user_id == user_id)
            .with_for_update()
        )
        if cart is None or not cart.items:
            raise HTTPException(status_code=400, detail="Your cart is empty")

        fees = {"DHL": Decimal("15.99"), "FedEx": Decimal("9.99"), "GLS": Decimal("7.99")}
        if carrier is not None and carrier not in fees:
            raise HTTPException(status_code=422, detail="Unsupported shipping carrier")

        failed = decline and payment_method != "cod"
        purchase = db.begin_nested() if failed else None

        total = Decimal("0.00")
        locked_lines: list[tuple[Product, int, Decimal, Decimal]] = []
        for cart_item in sorted(cart.items, key=lambda item: item.product_id):
            product = db.scalar(select(Product).where(Product.id == cart_item.product_id).with_for_update()
                                .execution_options(populate_existing=True))
            if product is None or not product.is_active:
                raise HTTPException(status_code=409, detail="A product in your cart is no longer available")
            quantity = cart_item.quantity
            if product.stock_quantity < quantity:
                raise HTTPException(status_code=409, detail=f"Insufficient stock for {product.name}")
            unit_price = product.price
            line_total = unit_price * quantity
            locked_lines.append((product, quantity, unit_price, line_total))
            total += line_total

        discount_amount = Decimal("0.00")
        applied_code: str | None = None
        final_subtotal = total
        if coupon_code:
            quote = validate_coupon(db, coupon_code, total)
            if not quote.valid:
                raise HTTPException(status_code=400, detail=quote.message)
            applied_code = quote.code
            discount_amount = quote.discount_amount
            final_subtotal = quote.final_total

        shipping_cost = fees[carrier] if carrier else Decimal("0.00")
        order_total = final_subtotal + shipping_cost

        order = Order(
            user_id=user_id,
            status="PROCESSING" if payment_method == "cod" else "PAID",
            payment_method=payment_method,
            receipt_number=f"SP-{uuid4().hex.upper()}",
            subtotal_amount=total,
            discount_amount=discount_amount,
            coupon_code=applied_code,
            shipping_cost=shipping_cost,
            total_amount=order_total,
            currency="INR",
            shipping_address=shipping_address,
        )
        db.add(order)
        db.flush()

        for product, quantity, unit_price, line_total in locked_lines:
            inventory_update = db.execute(
                update(Product)
                .where(
                    Product.id == product.id,
                    Product.is_active.is_(True),
                    Product.stock_quantity >= quantity,
                )
                .values(stock_quantity=Product.stock_quantity - quantity)
            )
            if inventory_update.rowcount != 1:
                raise HTTPException(status_code=409, detail=f"Insufficient stock for {product.name}")

            db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=product.id,
                    product_name=product.name,
                    sku=product.sku,
                    unit_price=unit_price,
                    quantity=quantity,
                    line_total=line_total,
                )
            )
        attempt = PaymentAttempt(user_id=user_id, payment_method=payment_method, currency=order.currency,
                                 amount=order.total_amount, idempotency_key=key, reference=f"PAY-{uuid4().hex}",
                                 status="failed" if failed else ("pending" if payment_method == "cod" else "succeeded"))
        if purchase is not None:
            purchase.rollback()
            attempt.failure_reason = "Demo payment declined. Your cart is ready to retry."
            db.add(attempt)
            db.commit()
            raise HTTPException(402, attempt.failure_reason)
        attempt.order_id = order.id
        db.add(attempt)
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
        db.flush()
        db.commit()
        db.refresh(order)
        return order
    except Exception:
        db.rollback()
        raise


def list_orders(db: Session, user_id: int, *, limit: int = 50, offset: int = 0) -> tuple[list[Order], int]:
    total = db.scalar(select(func.count()).select_from(Order).where(Order.user_id == user_id)) or 0
    items = list(
        db.scalars(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.payment))
            .where(Order.user_id == user_id)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    )
    return items, total


def get_order(db: Session, user_id: int, order_id: int) -> Order:
    order = db.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.id == order_id, Order.user_id == user_id)
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


NEXT_STATUS = {"placed": "PROCESSING", "PAID": "PROCESSING", "PROCESSING": "SHIPPED", "SHIPPED": "DELIVERED"}


def list_admin_orders(db: Session, status: str | None, limit: int, offset: int):
    filters = [Order.status == status] if status is not None else []
    total = db.scalar(select(func.count()).select_from(Order).where(*filters))
    query = (select(Order).where(*filters).options(selectinload(Order.items))
             .order_by(Order.created_at.desc(), Order.id.desc()).limit(limit).offset(offset))
    return {"items": db.scalars(query).all(), "total": total}


def update_status(db: Session, order_id: int, requested: str) -> Order:
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update()
                      .execution_options(populate_existing=True))
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    from app.models.after_sales import ServiceRequest
    if db.scalar(select(ServiceRequest.id).where(ServiceRequest.order_id == order_id,
                 ServiceRequest.kind == "cancellation", ServiceRequest.status == "REQUESTED")):
        raise HTTPException(409, "A cancellation request is pending")
    previous = order.status
    if NEXT_STATUS.get(previous) != requested:
        raise HTTPException(status_code=409, detail=f"Cannot change {previous} to {requested}")
    result = db.execute(update(Order).where(Order.id == order_id, Order.status == previous)
                        .values(status=requested, **({"delivered_at": func.now()} if requested == "DELIVERED" else {})))
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Order status changed. Refresh and try again.")
    db.commit()
    return order
