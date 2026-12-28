from rate_limit import limiter
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from typing import List, Optional
from pydantic import BaseModel, Field

from database import get_db
from models import User, Product, Order, OrderItem, Stock, Reward, Staff, UserTier, OrderStatus, UserRole, DiscountCode
from sqlalchemy import and_
from schemas import CheckoutRequest, OrderResponse, CartItem
from auth_utils import get_current_user
from sms_utils import send_sms, status_message
from bg import fire_and_forget
from email_utils import send_low_stock_alert, LOW_STOCK_THRESHOLD
from routes_push import notify_staff_or_admins
from datetime import datetime

router = APIRouter(prefix="/orders", tags=["Orders"])


def _take_stock(order_item, stock_row, needed):
    """Deduct `needed` from stock_row (never below 0) and remember on the order
    line exactly which row and how many bottles were taken."""
    taken = min(needed, max(0, stock_row.quantity or 0))
    stock_row.quantity = max(0, (stock_row.quantity or 0) - needed)
    order_item.stock_id = stock_row.stock_id
    order_item.stock_deducted = taken
    return taken


async def _give_back_stock(db, order, item):
    """Return an order line's bottles to the exact stock row they came from.
    Lines that never took stock (pre-orders) have no stock_id, so nothing is
    added back — that would create bottles that don't exist."""
    if not item.stock_id or not item.stock_deducted:
        return 0
    row = (await db.execute(select(Stock).where(Stock.stock_id == item.stock_id).with_for_update())).scalar_one_or_none()
    if row is None:
        return 0
    given = int(item.stock_deducted or 0)
    row.quantity += given
    if given > 0:
        row.hidden = False  # back in stock, so it shows on My Stock again
    item.stock_deducted = 0
    item.stock_id = None
    return given

def calculate_tier_discount(user: User, subtotal: float):
    """Platinum gets 3% product discount. No shipping calc — staff handles that."""
    if user.tier == UserTier.PLATINUM:
        return subtotal * 0.03
    return 0.0

def _clean_dict(obj):
    return {k: v for k, v in obj.__dict__.items() if not k.startswith('_')}

async def _enrich_with_staff(order, db):
    item_dicts = [_clean_dict(item) for item in order.order_items]
    product_ids = [i["product_id"] for i in item_dicts if i.get("product_id")]
    product_names = {}
    if product_ids:
        prod_result = await db.execute(select(Product).where(Product.product_id.in_(product_ids)))
        for p in prod_result.scalars().all():
            product_names[p.product_id] = p.name
    for i in item_dicts:
        i["product_name"] = product_names.get(i.get("product_id"), "Unknown Product")

    payload = {
        **_clean_dict(order),
        "items": item_dicts,
        "staff_whatsapp": None,
        "staff_name": None,
    }
    if order.staff_id:
        staff_result = await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))
        staff = staff_result.scalar_one_or_none()
        if staff:
            payload["staff_whatsapp"] = staff.whatsapp_number
            payload["staff_name"] = staff.name
    return payload

async def _apply_promo_code(code_str: Optional[str], subtotal: float, user: User, db: AsyncSession):
    code_str = (code_str or "").upper().strip()
    if not code_str:
        return 0.0, None

    result = await db.execute(
        select(DiscountCode)
        .where(DiscountCode.code == code_str, DiscountCode.active == True)
        .with_for_update()
    )
    code = result.scalar_one_or_none()
    if not code:
        raise HTTPException(status_code=400, detail="Invalid promo code lah")
    if code.expires_at and code.expires_at < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Promo code dah expired boss")
    if code.max_uses and code.used_count >= code.max_uses:
        raise HTTPException(status_code=400, detail="Promo code dah habis quota")
    if code.min_purchase and subtotal < code.min_purchase:
        raise HTTPException(status_code=400, detail=f"Minimum spend RM{code.min_purchase:.2f} for this code")

    # NEWBRO / first-order-only enforcement
    if code.is_first_order_only:
        prior_result = await db.execute(
            select(func.count(Order.order_id)).where(
                Order.user_id == user.user_id,
                Order.is_personal_order == False,
            )
        )
        if (prior_result.scalar() or 0) > 0:
            raise HTTPException(status_code=400, detail="This code is for new customers only lah")

    if code.discount_type == "percentage":
        discount = subtotal * (code.discount_value / 100)
    else:
        discount = code.discount_value
    discount = max(0.0, min(discount, subtotal))

    code.used_count = (code.used_count or 0) + 1
    return discount, code

# ─── CUSTOMER CHECKOUT ──────────────────────────────────────────────

@router.post("/checkout", response_model=OrderResponse)
@limiter.limit("10/minute")
async def checkout(
    request: Request,
    data: CheckoutRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Customer checkout. Shipping cost discussed with staff after order."""
    if not data.items:
        raise HTTPException(status_code=400, detail="Keranjang kosong")

    from models import FlashSale
    from datetime import datetime as _dt
    _now = _dt.utcnow()

    subtotal = 0
    order_items_data = []

    # Validate all quantities are positive
    for item in data.items:
        if item.quantity < 1:
            raise HTTPException(status_code=422, detail="Quantity must be at least 1")

    for item in data.items:
        result = await db.execute(select(Product).where(Product.product_id == item.product_id))
        product = result.scalar_one_or_none()
        if not product:
            raise HTTPException(status_code=404, detail=f"Produk {item.product_id} tak jumpa")

        # Honor an active flash sale for this product. The discount lives on the
        # FlashSale record (as a percentage), and product.price stays at the
        # original — so we must compute the sale price here, otherwise the
        # customer would be charged full price for a flash-sale item.
        unit_price = product.price
        fs_result = await db.execute(
            select(FlashSale).where(
                FlashSale.product_id == product.product_id,
                FlashSale.is_active == True,
                FlashSale.start_time <= _now,
                FlashSale.end_time >= _now,
            )
        )
        active_sale = fs_result.scalars().first()
        if active_sale and 0 < active_sale.discount_percentage < 100:
            unit_price = round(product.price * (1 - active_sale.discount_percentage / 100), 2)

        item_total = unit_price * item.quantity
        subtotal += item_total
        order_items_data.append({
            "product_id": product.product_id,
            "quantity": item.quantity,
            "price": unit_price,
            "subtotal": item_total
        })

        # FIX: Increment sales_count so "Best Sellers" sort works correctly
        product.sales_count = (product.sales_count or 0) + item.quantity

    product_discount = calculate_tier_discount(user, subtotal)

    promo_discount, promo_code_row = await _apply_promo_code(data.discount_code, subtotal, user, db)
    total_discount = product_discount + promo_discount
    total = max(0.0, subtotal - total_discount)

    order = Order(
        user_id=user.user_id,
        staff_id=user.assigned_staff_id,
        total=total,
        customer_name=data.customer_name.strip(),
        customer_whatsapp=data.customer_whatsapp.strip(),
        shipping_address=data.shipping_address.strip(),
        discount_applied=total_discount,
        shipping_discount=0,
        points_earned=int(total / 10),
        status=OrderStatus.PENDING,
        is_personal_order=False,
        discount_code_used=promo_code_row.code if promo_code_row else None,
    )
    db.add(order)
    await db.flush()

    order_item_objs = []
    for item_data in order_items_data:
        order_item = OrderItem(order_id=order.order_id, **item_data)
        db.add(order_item)
        order_item_objs.append(order_item)

    for idx, item_data in enumerate(order_items_data):
        needed_qty = item_data["quantity"]
        product_id = item_data["product_id"]
        stock_row = None

        # Deduct from the order's ASSIGNED staff (or their warehouse) only.
        # We must NOT fall back to "whoever has the most stock" — that deducts
        # from the wrong person and used to even reassign the order to them.
        if order.staff_id:
            assigned_staff_result = await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))
            assigned_staff = assigned_staff_result.scalar_one_or_none()
            # The assigned staff's OWN stock first (the bottles they hold and
            # will deliver), then the shared pool of their warehouse. Same
            # order as staff-logged personal sales.
            own = (await db.execute(
                select(Stock).where(and_(Stock.staff_id == order.staff_id, Stock.product_id == product_id))
                .with_for_update()
            )).scalars().first()
            pool = None
            if assigned_staff and assigned_staff.warehouse_id:
                pool = (await db.execute(
                    select(Stock).where(
                        Stock.warehouse_id == assigned_staff.warehouse_id,
                        Stock.product_id == product_id,
                        Stock.staff_id.is_(None),
                    ).with_for_update()
                )).scalars().first()
            if own is not None and own.quantity >= needed_qty:
                stock_row = own
            elif pool is not None and pool.quantity >= needed_qty:
                stock_row = pool
            elif own is not None and own.quantity > 0:
                stock_row = own
            elif pool is not None and pool.quantity > 0:
                stock_row = pool

        # If there's no assigned staff at all (shouldn't happen for a customer
        # order, but be safe), only then pick any available row — and do NOT
        # reassign the order based on it.
        if stock_row is None and not order.staff_id:
            fallback = await db.execute(
                select(Stock)
                .where(Stock.product_id == product_id, Stock.quantity >= needed_qty)
                .order_by(Stock.quantity.desc())
                .with_for_update()
            )
            stock_row = fallback.scalars().first()

        if stock_row is None:
            # Nothing to take: either a pre-order (no stock anywhere) or the
            # bottle is only held by a different staff member. Let the order
            # through without deducting; the assigned staff confirms it or
            # transfers the order to whoever holds the bottle (the transfer
            # then takes the stock from them).
            continue

        # Deduct from the assigned staff's row (floor at 0). Never reassign the
        # order to a different staff based on whose stock was used.
        _take_stock(order_item_objs[idx], stock_row, needed_qty)

        if stock_row.quantity <= LOW_STOCK_THRESHOLD:
            if stock_row.warehouse_id:
                staff_alert_result = await db.execute(select(Staff).where(Staff.warehouse_id == stock_row.warehouse_id))
            else:
                staff_alert_result = await db.execute(select(Staff).where(Staff.staff_id == stock_row.staff_id))
            staff_rows_for_alert = staff_alert_result.scalars().all()
            product_for_alert = await db.execute(select(Product).where(Product.product_id == product_id))
            product_row = product_for_alert.scalar_one_or_none()
            if product_row:
                for staff_row in staff_rows_for_alert:
                    fire_and_forget(send_low_stock_alert, staff_row.email, staff_row.name, product_row.name, stock_row.quantity)
                await notify_staff_or_admins(
                    db,
                    title="Low stock warning ⚠️",
                    body=f"{product_row.name} — only {stock_row.quantity} left"
                         + (" (shared warehouse stock)" if stock_row.warehouse_id else f" for {staff_row.name}."),
                    staff_user_email=staff_row.email,
                    url="/staff",
                )

    reward = Reward(
        user_id=user.user_id,
        points=order.points_earned,
        type="earned",
        description=f"Order #{order.order_id[:8]}"
    )
    db.add(reward)

    user.points += order.points_earned
    if user.points >= 10000:
        user.tier = UserTier.PLATINUM
    elif user.points >= 5000:
        user.tier = UserTier.GOLD

    await db.commit()
    await db.refresh(order)

    result = await db.execute(
        select(Order).options(selectinload(Order.order_items)).where(Order.order_id == order.order_id)
    )
    order = result.scalar_one()

    staff_whatsapp = None
    staff_name = None
    staff_email_for_push = None
    if order.staff_id:
        staff_result = await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))
        staff = staff_result.scalar_one_or_none()
        if staff:
            staff_whatsapp = staff.whatsapp_number
            staff_name = staff.name
            staff_email_for_push = staff.email

    await notify_staff_or_admins(
        db,
        title="New order received! 🍾",
        body=f"RM{order.total:.2f} — {order.customer_name or 'A customer'} just checked out.",
        staff_user_email=staff_email_for_push,
        url=f"/staff",
    )

    return {
        **_clean_dict(order),
        "items": [_clean_dict(item) for item in order.order_items],
        "staff_whatsapp": staff_whatsapp,
        "staff_name": staff_name
    }

# ─── STAFF: LOG A PERSONAL / WALK-IN ORDER ────────────────────────────────────────────

class PersonalOrderItem(BaseModel):
    product_id: str
    quantity: int = Field(gt=0, le=1000)
    price: Optional[float] = Field(default=None, ge=0)

class PersonalOrderRequest(BaseModel):
    customer_name: str
    customer_whatsapp: str
    items: List[PersonalOrderItem]
    notes: Optional[str] = None

@router.post("/personal", response_model=OrderResponse)
async def log_personal_order(
    data: PersonalOrderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Staff logs a personal / walk-in order they received outside the app."""
    if user.role == UserRole.CUSTOMER:
        raise HTTPException(status_code=403, detail="Staff only boss")

    staff_result = await db.execute(select(Staff).where(Staff.email == user.email))
    staff = staff_result.scalar_one_or_none()
    if not staff and user.role == UserRole.STAFF:
        raise HTTPException(status_code=404, detail="Staff record not found")

    subtotal = 0
    order_items_data = []

    for item in data.items:
        result = await db.execute(select(Product).where(Product.product_id == item.product_id))
        product = result.scalar_one_or_none()
        if not product:
            raise HTTPException(status_code=404, detail=f"Produk {item.product_id} tak jumpa")

        if item.price is not None:
            if item.price <= 0 or item.price > product.price:
                raise HTTPException(
                    status_code=400,
                    detail=f"Price for {product.name} must be between RM0.01 and RM{product.price:.2f} (listed price)."
                )
            unit_price = item.price
        else:
            unit_price = product.price
        item_total = unit_price * item.quantity
        subtotal += item_total
        order_items_data.append({
            "product_id": product.product_id,
            "quantity": item.quantity,
            "price": unit_price,
            "subtotal": item_total
        })

        # FIX: Increment sales_count for personal/walk-in orders too
        product.sales_count = (product.sales_count or 0) + item.quantity

    staff_user_result = await db.execute(select(User).where(User.email == user.email))
    staff_user = staff_user_result.scalar_one_or_none()
    if not staff_user:
        raise HTTPException(status_code=404, detail="Staff user record not found")

    order = Order(
        user_id=staff_user.user_id,
        staff_id=staff.staff_id if staff else None,
        total=subtotal,
        customer_name=data.customer_name.strip(),
        customer_whatsapp=data.customer_whatsapp.strip(),
        shipping_address=data.notes.strip() if data.notes else "Personal order — no address",
        discount_applied=0,
        shipping_discount=0,
        points_earned=0,
        status=OrderStatus.CONFIRMED,
        is_personal_order=True
    )
    db.add(order)
    await db.flush()

    order_item_objs = []
    for item_data in order_items_data:
        order_item = OrderItem(order_id=order.order_id, **item_data)
        db.add(order_item)
        order_item_objs.append(order_item)

    stock_warnings = []
    if staff:
        for idx, item_data in enumerate(order_items_data):
            need = item_data["quantity"]
            pid = item_data["product_id"]
            # The staff's OWN stock first (bottles they hold), then the shared
            # pool of their warehouse.
            own = (await db.execute(
                select(Stock).where(Stock.staff_id == staff.staff_id, Stock.product_id == pid).with_for_update()
            )).scalars().first()
            pool = None
            if staff.warehouse_id:
                pool = (await db.execute(
                    select(Stock).where(Stock.warehouse_id == staff.warehouse_id, Stock.staff_id.is_(None),
                                        Stock.product_id == pid).with_for_update()
                )).scalars().first()
            if own is not None and own.quantity >= need:
                stock_row = own
            elif pool is not None and pool.quantity >= need:
                stock_row = pool
            else:
                stock_row = own or pool
            if stock_row is None:
                stock_row = Stock(staff_id=staff.staff_id, warehouse_id=None, product_id=pid, quantity=0)
                db.add(stock_row)
                await db.flush()
            if stock_row.quantity < need:
                prod_res = await db.execute(select(Product).where(Product.product_id == pid))
                prod = prod_res.scalar_one_or_none()
                stock_warnings.append(
                    f"{(prod.name if prod else pid)}: recorded stock was only "
                    f"{stock_row.quantity}, logged sale of {need} anyway — please recount this item."
                )
            _take_stock(order_item_objs[idx], stock_row, need)

    await db.commit()
    await db.refresh(order)

    result = await db.execute(
        select(Order).options(selectinload(Order.order_items)).where(Order.order_id == order.order_id)
    )
    order = result.scalar_one()

    return {
        **_clean_dict(order),
        "items": [_clean_dict(item) for item in order.order_items],
        "staff_whatsapp": staff.whatsapp_number if staff else None,
        "staff_name": staff.name if staff else None,
        "stock_warnings": stock_warnings,
    }

# ─── PREORDER (potential order from out-of-stock product) ──────────────────────────────────────

class PreorderRequest(BaseModel):
    product_id: str
    quantity: Optional[int] = Field(default=1, gt=0, le=1000)
    note: Optional[str] = Field(default=None, max_length=500)


@router.post("/preorder")
async def create_preorder(
    data: PreorderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    A customer requests an out-of-stock/unavailable product.
    Logged as a PENDING potential order attached to the customer's
    assigned staff, so the staff can follow up and convert it.
    """
    # Fetch the product
    pr = await db.execute(select(Product).where(Product.product_id == data.product_id))
    product = pr.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    qty = min(100, max(1, int(data.quantity or 1)))
    unit_price = float(product.price or 0)
    subtotal = unit_price * qty

    # Resolve assigned staff (may be None → falls back to unassigned)
    staff_id = user.assigned_staff_id
    staff_name = None
    if staff_id:
        sres = await db.execute(select(Staff).where(Staff.staff_id == staff_id))
        st = sres.scalar_one_or_none()
        staff_name = st.name if st else None

    note = (data.note or "").strip()
    address = f"PREORDER — customer requested out-of-stock item{(' · ' + note) if note else ''}"

    order = Order(
        user_id=user.user_id,
        staff_id=staff_id,
        total=subtotal,
        customer_name=user.name,
        customer_whatsapp=user.phone or "",
        shipping_address=address,
        discount_applied=0,
        shipping_discount=0,
        points_earned=0,
        status=OrderStatus.PENDING,      # potential order — not yet confirmed
        is_personal_order=False,
    )
    db.add(order)
    await db.flush()

    db.add(OrderItem(
        order_id=order.order_id,
        product_id=product.product_id,
        quantity=qty,
        price=unit_price,
        subtotal=subtotal,
    ))
    await db.commit()

    return {
        "message": "Preorder logged",
        "order_id": order.order_id,
        "product_name": product.name,
        "staff_name": staff_name,
        "referral_code": user.referral_code,
    }


# ─── GET ORDERS ───────────────────────────────────────────────────────────────────────────────

class PromoValidateRequest(BaseModel):
    code: str
    order_total: Optional[float] = 0


@router.post("/validate-promo")
async def validate_promo(
    data: PromoValidateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Validate a discount code and return calculated savings. Checks first-order-only rules."""
    subtotal = data.order_total or 0
    code_upper = data.code.upper().strip()
    result = await db.execute(
        select(DiscountCode).where(
            DiscountCode.code == code_upper,
            DiscountCode.active == True
        )
    )
    code = result.scalar_one_or_none()
    if not code:
        raise HTTPException(status_code=400, detail="Invalid promo code lah")
    if code.expires_at and code.expires_at < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Promo code dah expired boss")
    if code.max_uses and code.used_count >= code.max_uses:
        raise HTTPException(status_code=400, detail="Promo code dah habis quota")
    if code.min_purchase and subtotal < code.min_purchase:
        raise HTTPException(status_code=400, detail=f"Minimum spend RM{code.min_purchase:.2f} for this code")
    if code.is_first_order_only:
        prior_result = await db.execute(
            select(func.count(Order.order_id)).where(
                Order.user_id == user.user_id,
                Order.is_personal_order == False,
            )
        )
        if (prior_result.scalar() or 0) > 0:
            raise HTTPException(status_code=400, detail="This code is for new customers only lah")

    if code.discount_type == "percentage":
        savings = round(subtotal * code.discount_value / 100, 2)
    else:
        savings = min(code.discount_value, subtotal)

    return {
        "code": code.code,
        "discount_type": code.discount_type,
        "discount_value": code.discount_value,
        "savings": savings,
        "is_first_order_only": code.is_first_order_only,
        "message": f"Code valid — you save RM{savings:.2f}!",
    }

@router.get("/my-orders", response_model=List[OrderResponse])
async def get_my_orders(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.order_items))
        .where(Order.user_id == user.user_id)
        .order_by(Order.created_at.desc())
    )
    orders = result.scalars().all()
    return [await _enrich_with_staff(order, db) for order in orders]

@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.order_items))
        .where(Order.order_id == order_id)
    )
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(status_code=404, detail="Order tak jumpa")

    if order.user_id != user.user_id and user.role.value not in ['staff', 'super_admin', 'master_admin']:
        raise HTTPException(status_code=403, detail="Tak ada akses")

    return await _enrich_with_staff(order, db)

async def _undo_order_effects(db, order):
    """Side effects of cancelling an order: return stock, reverse loyalty
    points and the best-seller count. Used by staff and customer cancels."""
    items = (await db.execute(
        select(OrderItem).where(OrderItem.order_id == order.order_id)
    )).scalars().all()
    for item in items:
        await _give_back_stock(db, order, item)
    # Take back the loyalty points this order earned (and undo the
    # best-seller count), so cancelled orders don't count.
    cust = (await db.execute(select(User).where(User.user_id == order.user_id))).scalar_one_or_none()
    if cust is not None and order.points_earned:
        cust.points = max(0, (cust.points or 0) - int(order.points_earned))
        if cust.points < 10000 and cust.tier == UserTier.PLATINUM:
            cust.tier = UserTier.GOLD if cust.points >= 5000 else UserTier.REGULAR
        elif cust.points < 5000 and cust.tier == UserTier.GOLD:
            cust.tier = UserTier.REGULAR
        db.add(Reward(user_id=cust.user_id, points=-int(order.points_earned), type="reversed",
                      description=f"Order #{order.order_id[:8]} cancelled"))
    for item in items:
        prod = (await db.execute(select(Product).where(Product.product_id == item.product_id))).scalar_one_or_none()
        if prod is not None:
            prod.sales_count = max(0, (prod.sales_count or 0) - int(item.quantity or 0))


_ALLOWED_TRANSITIONS = {
    OrderStatus.PENDING: {OrderStatus.CONFIRMED, OrderStatus.CANCELLED},
    OrderStatus.CONFIRMED: {OrderStatus.PREPARING, OrderStatus.CANCELLED},
    OrderStatus.PREPARING: {OrderStatus.OUT_FOR_DELIVERY, OrderStatus.CANCELLED},
    OrderStatus.OUT_FOR_DELIVERY: {OrderStatus.DELIVERED, OrderStatus.CANCELLED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

@router.patch("/{order_id}/status")
async def update_order_status(
    order_id: str,
    payload: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if user.role == UserRole.CUSTOMER:
        raise HTTPException(status_code=403, detail="Tak ada akses")

    new_status = payload.get("status")
    if not new_status:
        raise HTTPException(status_code=400, detail="status required")
    try:
        new_status_enum = OrderStatus(new_status)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid status: {new_status}")

    result = await db.execute(select(Order).where(Order.order_id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order tak jumpa")

    if user.role == UserRole.STAFF:
        staff_row = await db.execute(select(Staff).where(Staff.email == user.email))
        staff_record = staff_row.scalar_one_or_none()
        if not staff_record or order.staff_id != staff_record.staff_id:
            raise HTTPException(status_code=403, detail="Order ni tak assigned to you boss")

    if new_status_enum == order.status:
        return {"message": "Status unchanged", "status": new_status, "order_id": order_id}

    allowed_next = _ALLOWED_TRANSITIONS.get(order.status, set())
    if new_status_enum not in allowed_next:
        raise HTTPException(
            status_code=400,
            detail=f"Can't move an order from '{order.status.value}' to '{new_status_enum.value}'.",
        )

    # Restore shared warehouse stock when an order is cancelled.
    # Load items explicitly (async sessions can't lazy-load relationships).
    # Restore to the product's shared row even if it is currently at 0 —
    # otherwise cancelling the order for the last bottle would lose it.
    # Products with no shared row were pre-orders (nothing was deducted).
    if new_status_enum.value == 'cancelled' and order.status.value not in ('cancelled', 'delivered'):
        await _undo_order_effects(db, order)

    order.status = new_status_enum
    await db.commit()

    customer_result = await db.execute(select(User).where(User.user_id == order.user_id))
    customer = customer_result.scalar_one_or_none()
    staff_name = "Our staff"
    if order.staff_id:
        s = await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))
        staff_obj = s.scalar_one_or_none()
        if staff_obj:
            staff_name = staff_obj.name
    if customer and customer.phone:
        fire_and_forget(send_sms, customer.phone, status_message(new_status, order.order_id, staff_name))

    return {"message": "Status updated", "status": new_status, "order_id": order_id}


@router.post("/{order_id}/cancel")
async def cancel_my_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """A customer cancels their own order. Only while it is still pending:
    once staff confirm it, the customer has to contact them instead."""
    # Lock the row so a customer cancel and a staff confirm can't both win.
    order = (await db.execute(select(Order).where(Order.order_id == order_id).with_for_update())).scalar_one_or_none()
    if not order or order.user_id != user.user_id:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == OrderStatus.CANCELLED:
        return {"message": "Order already cancelled", "status": "cancelled", "order_id": order_id}
    if order.status != OrderStatus.PENDING:
        raise HTTPException(
            status_code=400,
            detail="This order has already been confirmed, so it can't be cancelled here. Please message your staff on WhatsApp.",
        )

    await _undo_order_effects(db, order)
    order.status = OrderStatus.CANCELLED
    await db.commit()

    staff_email = None
    if order.staff_id:
        st = (await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))).scalar_one_or_none()
        if st:
            staff_email = st.email
    try:
        await notify_staff_or_admins(
            db,
            title="Order cancelled by customer",
            body=f"#{order.order_id[:8].upper()} (RM{order.total:.2f}) was cancelled by {order.customer_name or 'the customer'}.",
            staff_user_email=staff_email,
            url="/staff",
        )
    except Exception:
        pass

    return {"message": "Order cancelled", "status": "cancelled", "order_id": order_id}
