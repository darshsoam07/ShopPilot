from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.core.rate_limit import reset_rate_limits
from app.db.base import Base
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.user import User
from app.services import after_sales, cart_service, order_service
from test_admin import promote_customer_to_admin
from test_orders import ADDRESS, create_product


def _register_and_login(client, *, email: str, full_name: str) -> dict[str, str]:
    reg = client.post(
        "/api/v1/auth/register",
        json={"full_name": full_name, "email": email, "password": "StrongPassword123!"},
    )
    assert reg.status_code == 201, reg.text
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "StrongPassword123!"},
    )
    assert tok.status_code == 200, tok.text
    return {"Authorization": f"Bearer {tok.json()['access_token']}"}


def test_concurrent_checkout_last_unit_allows_exactly_one_order(tmp_path):
    """Two concurrent buyers competing for the last unit produce 1 PAID order, 1 409, and 0 stock."""
    db_url = "sqlite:///" + (tmp_path / "concurrent_checkout.db").as_posix()
    race_engine = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15})

    @event.listens_for(race_engine, "connect")
    def _sqlite_pragma(conn, _record):
        cur = conn.cursor()
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(bind=race_engine)
    try:
        with Session(race_engine) as seed:
            u1 = User(full_name="Buyer One", email="b1@example.com", password_hash="x", role="customer")
            u2 = User(full_name="Buyer Two", email="b2@example.com", password_hash="x", role="customer")
            sku = Product(
                name="Nova Reference Last Unit",
                slug="nova-last-unit",
                description="Limited unit",
                sku="AUD-RACE-001",
                price=Decimal("4999.00"),
                stock_quantity=1,
                is_active=True,
            )
            seed.add_all([u1, u2, sku])
            seed.flush()
            cart_service.add_item(seed, u1.id, sku.id, 1, commit=False)
            cart_service.add_item(seed, u2.id, sku.id, 1, commit=False)
            seed.commit()
            user_ids = [u1.id, u2.id]
            sku_id = sku.id

        gate = Barrier(2)

        def attempt(uid: int) -> int:
            with Session(race_engine) as session:
                gate.wait(timeout=10)
                try:
                    order_service.checkout(session, uid, ADDRESS, key=f"race-{uid}")
                    return 201
                except HTTPException as exc:
                    return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(attempt, user_ids))

        assert statuses == [201, 409]
        with Session(race_engine) as verify:
            final_sku = verify.get(Product, sku_id)
            assert final_sku is not None and final_sku.stock_quantity == 0
            assert verify.scalar(select(func.count()).select_from(Order)) == 1
    finally:
        race_engine.dispose()


def test_concurrent_first_cart_creation_does_not_500(tmp_path):
    """Concurrent add_item calls for a brand-new user without a Cart never raise IntegrityError."""
    db_url = "sqlite:///" + (tmp_path / "concurrent_cart.db").as_posix()
    race_engine = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15})

    @event.listens_for(race_engine, "connect")
    def _sqlite_pragma(conn, _record):
        cur = conn.cursor()
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(bind=race_engine)
    try:
        with Session(race_engine) as seed:
            user = User(full_name="Cart Racer", email="cart@example.com", password_hash="x", role="customer")
            p1 = Product(name="Item A", slug="item-a", sku="SKU-A", price=Decimal("100.00"), stock_quantity=5)
            p2 = Product(name="Item B", slug="item-b", sku="SKU-B", price=Decimal("200.00"), stock_quantity=5)
            seed.add_all([user, p1, p2])
            seed.commit()
            uid, pids = user.id, [p1.id, p2.id]

        gate = Barrier(2)

        def add_one(pid: int) -> int:
            with Session(race_engine) as session:
                gate.wait(timeout=10)
                cart = cart_service.add_item(session, uid, pid, 1)
                return cart.id

        with ThreadPoolExecutor(max_workers=2) as pool:
            cart_ids = list(pool.map(add_one, pids))

        assert len(set(cart_ids)) == 1
        with Session(race_engine) as verify:
            cart = cart_service.get_or_create_cart(verify, uid)
            assert len(cart.items) == 2
    finally:
        race_engine.dispose()


def test_idor_isolation_across_carts_orders_and_assistant(client, db_session, customer_headers):
    product = create_product(db_session, stock=5)
    add_res = client.post("/api/v1/cart/items", headers=customer_headers, json={"product_id": product.id, "quantity": 1})
    assert add_res.status_code == 200
    item_id = add_res.json()["items"][0]["id"]

    outsider_headers = _register_and_login(client, email="outsider@example.com", full_name="Outsider")

    # Cross-user cart item mutation/deletion must fail with 404 and leave owner's cart untouched.
    assert client.patch(f"/api/v1/cart/items/{item_id}", headers=outsider_headers, json={"quantity": 3}).status_code == 404
    assert client.delete(f"/api/v1/cart/items/{item_id}", headers=outsider_headers).status_code == 404
    assert client.get("/api/v1/cart", headers=customer_headers).json()["item_count"] == 1

    # Place order for customer, verify outsider cannot view via /orders or /assistant/orders.
    order_res = client.post("/api/v1/orders/checkout", headers=customer_headers, json={"shipping_address": ADDRESS})
    assert order_res.status_code == 201
    order_id = order_res.json()["id"]

    assert client.get(f"/api/v1/orders/{order_id}", headers=outsider_headers).status_code == 404
    assert client.get(f"/api/v1/assistant/orders/{order_id}", headers=outsider_headers).status_code == 404
    assert client.get("/api/v1/orders", headers=outsider_headers).json() == {"items": [], "total": 0}


def test_response_payloads_exclude_sensitive_user_columns(client, db_session, customer_headers):
    me = client.get("/api/v1/auth/me", headers=customer_headers).json()
    assert set(me.keys()) == {"id", "full_name", "email", "role"}
    assert "password_hash" not in me
    assert "is_active" not in me

    product = create_product(db_session, stock=3)
    client.post("/api/v1/cart/items", headers=customer_headers, json={"product_id": product.id, "quantity": 1})
    order = client.post("/api/v1/orders/checkout", headers=customer_headers, json={"shipping_address": ADDRESS}).json()
    assert "password_hash" not in str(order)

    req = client.post(
        f"/api/v1/orders/{order['id']}/after-sales",
        headers=customer_headers,
        json={"kind": "cancellation", "reason": "No longer needed"},
    )
    assert req.status_code == 201
    promote_customer_to_admin(db_session)
    queue = client.get("/api/v1/admin/after-sales", headers=customer_headers)
    assert queue.status_code == 200
    assert len(queue.json()) == 1
    assert "password_hash" not in str(queue.json())


def test_after_sales_cancellation_refunds_even_when_sku_deleted(client, db_session, customer_headers):
    product = create_product(db_session, stock=3)
    client.post("/api/v1/cart/items", headers=customer_headers, json={"product_id": product.id, "quantity": 1})
    order = client.post("/api/v1/orders/checkout", headers=customer_headers, json={"shipping_address": ADDRESS}).json()
    order_id = order["id"]

    # Simulate SKU deletion leaving OrderItem.product_id = None (ondelete="SET NULL").
    db_item = db_session.scalar(select(OrderItem).where(OrderItem.order_id == order_id))
    db_item.product_id = None
    db_session.commit()

    req = client.post(
        f"/api/v1/orders/{order_id}/after-sales",
        headers=customer_headers,
        json={"kind": "cancellation", "reason": "SKU removed"},
    )
    assert req.status_code == 201
    promote_customer_to_admin(db_session)
    approved = client.patch(
        f"/api/v1/admin/after-sales/{req.json()['id']}",
        headers=customer_headers,
        json={"status": "APPROVED"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["refund"]["status"] == "COMPLETED"
    assert client.patch("/api/v1/admin/after-sales/999999", headers=customer_headers, json={"status": "APPROVED"}).status_code == 404


def test_login_rate_limiter_enforces_429_threshold(client):
    reset_rate_limits()
    for i in range(30):
        res = client.post("/api/v1/auth/login", json={"email": f"u{i}@example.com", "password": "wrong"})
        assert res.status_code == 401
    blocked = client.post("/api/v1/auth/login", json={"email": "u31@example.com", "password": "wrong"})
    assert blocked.status_code == 429


def test_like_wildcards_escaped_in_search_and_recommendations(client, db_session):
    create_product(db_session, stock=5)
    db_session.add(
        Product(
            name="100% Pure Studio Pad",
            slug="pure-studio-pad",
            description="Literal percent_underscore match",
            sku="PAD-100",
            price=Decimal("499.00"),
            stock_quantity=5,
            is_active=True,
        )
    )
    db_session.commit()

    # Bare "%" and "_" must NOT act as SQL LIKE wildcards matching unrelated products.
    wildcard = client.get("/api/v1/products?q=%25")
    assert wildcard.status_code == 200
    assert [item["sku"] for item in wildcard.json()["items"]] == ["PAD-100"]

    underscore = client.get("/api/v1/products?q=_")
    assert underscore.status_code == 200
    assert [item["sku"] for item in underscore.json()["items"]] == ["PAD-100"]

    rec = client.post("/api/v1/assistant/recommendations", json={"query": "zzznomatch"})
    assert rec.status_code == 200
    assert rec.json()["items"] == []


def test_reviews_bundle_respects_pagination_limit(client, db_session, customer_headers):
    from app.models.review import ProductReview

    product = create_product(db_session, stock=5)
    for idx in range(3):
        uid = client.post(
            "/api/v1/auth/register",
            json={"full_name": f"Reviewer {idx}", "email": f"rev{idx}@example.com", "password": "StrongPassword123!"},
        ).json()["id"]
        db_session.add(
            ProductReview(
                product_id=product.id,
                user_id=uid,
                rating=5,
                title=f"Solid review {idx}",
                comment="Consistent build quality and battery performance.",
                is_verified_purchase=True,
            )
        )
    db_session.commit()

    capped = client.get(f"/api/v1/products/{product.id}/reviews?limit=2&offset=0", headers=customer_headers)
    assert capped.status_code == 200
    assert len(capped.json()["reviews"]) == 2
    assert client.get(f"/api/v1/products/{product.id}/reviews?limit=101").status_code == 422

