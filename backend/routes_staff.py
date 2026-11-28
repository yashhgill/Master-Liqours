import logging
logger = logging.getLogger(__name__)
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_
from sqlalchemy.orm import selectinload
from pydantic import BaseModel
from typing import Optional

from database import get_db
from models import User, Order, Staff, Product, Stock, UserRole, OrderStatus, SupplierProduct
import uuid

def _new_id(): return str(uuid.uuid4())
from auth_utils import get_current_user
from email_utils import send_status_notification

router = APIRouter(prefix="/staff", tags=["Staff"])


async def _staff_record_for(user: User, db: AsyncSession) -> Staff:
    """Resolve the Staff row for a logged-in user. Admins can also access this."""
    allowed = (UserRole.STAFF, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    if user.role not in allowed:
        raise HTTPException(status_code=403, detail="Staff/Admin only")
    r = await db.execute(select(Staff).where(Staff.email == user.email))
    s = r.scalar_one_or_none()
    if not s:
        raise HTTPException(status_code=404, detail="No staff record found. Ask master admin to create a staff entry for your account first.")
    return s


def _clean(obj):
    return {k: v for k, v in obj.__dict__.items() if not k.startswith('_')}


@router.get("/my-customers")
async def get_my_customers(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Get customers assigned to this staff"""
    staff = await _staff_record_for(user, db)
    r = await db.execute(select(User).where(User.assigned_staff_id == staff.staff_id))
    return [_clean(u) for u in r.scalars().all()]


@router.get("/my-orders")
async def get_staff_orders(
    status: str = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get orders assigned to this staff"""
    if user.role in (UserRole.MASTER_ADMIN, UserRole.SUPER_ADMIN):
        query = select(Order).options(selectinload(Order.order_items))
    else:
        staff = await _staff_record_for(user, db)
        query = select(Order).options(selectinload(Order.order_items)).where(Order.staff_id == staff.staff_id)

    if status:
        query = query.where(Order.status == status)

    query = query.order_by(Order.created_at.desc())
    result = await db.execute(query)
    orders = result.scalars().all()

    all_product_ids = {i.product_id for o in orders for i in o.order_items if i.product_id}
    product_names = {}
    if all_product_ids:
        prod_result = await db.execute(select(Product).where(Product.product_id.in_(all_product_ids)))
        for p in prod_result.scalars().all():
            product_names[p.product_id] = p.name

    out = []
    for o in orders:
        items = []
        for i in o.order_items:
            item_dict = _clean(i)
            item_dict["product_name"] = product_names.get(i.product_id, "Unknown Product")
            items.append(item_dict)
        out.append({**_clean(o), "items": items})
    return out



@router.get("/shared-pool")
async def get_shared_pool(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Get shared warehouse stock available for this staff to take from."""
    staff = await _staff_record_for(user, db)
    # Get the warehouse this staff belongs to
    wh_id = staff.warehouse_id
    if not wh_id:
        return []  # staff not assigned to a warehouse
    r = await db.execute(
        select(Stock, Product)
        .join(Product, Stock.product_id == Product.product_id)
        .where(
            Stock.warehouse_id == wh_id,
            Stock.staff_id.is_(None),
            Stock.quantity > 0,
        )
        .order_by(Product.name)
    )
    return [{
        "stock_id": s.stock_id,
        "product_id": p.product_id,
        "product_name": p.name,
        "category": p.category,
        "available_qty": s.quantity,
        "price": p.price,
    } for s, p in r.all()]

@router.get("/my-stock")
async def get_my_stock(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Get staff's stock inventory"""
    staff = await _staff_record_for(user, db)
    r = await db.execute(
        select(Stock, Product)
        .join(Product, Stock.product_id == Product.product_id)
        .where(Stock.staff_id == staff.staff_id)
        .where((Stock.hidden == False) | (Stock.hidden.is_(None)) | (Stock.quantity > 0))  # noqa: E712
        .order_by(Product.name)
    )
    items = []
    for stock, product in r.all():
        items.append({
            "stock_id": stock.stock_id,
            "product_id": product.product_id,
            "product_name": product.name,
            "category": product.category,
            "quantity": stock.quantity,
        })
    return items


class StockAddPayload(BaseModel):
    product_id: str
    quantity: int


@router.post("/my-stock")
async def add_my_stock(
    payload: StockAddPayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Staff logs new stock received from boss.
    Automatically deducts from supplier pool (FIFO) â staff never see which supplier."""
    staff = await _staff_record_for(user, db)

    if payload.quantity < 0:
        raise HTTPException(status_code=400, detail="Quantity can't be negative lah")

    # Validate product exists
    p_result = await db.execute(select(Product).where(Product.product_id == payload.product_id))
    product = p_result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product tak jumpa")

    # Deduct from shared warehouse pool when staff takes stock
    if staff.warehouse_id:
        shared_row = (await db.execute(
            select(Stock).where(
                Stock.warehouse_id == staff.warehouse_id,
                Stock.product_id == payload.product_id,
                Stock.staff_id.is_(None),
            )
        )).scalar_one_or_none()
        if shared_row is None:
            raise HTTPException(status_code=409, detail="This product is not in the shared warehouse pool")
        if shared_row.quantity < payload.quantity:
            raise HTTPException(
                status_code=409,
                detail=f"Only {shared_row.quantity} available in shared pool"
            )
        shared_row.quantity -= payload.quantity

    # Update or create staff's own stock entry
    existing = await db.execute(
        select(Stock).where(
            Stock.staff_id == staff.staff_id,
            Stock.product_id == payload.product_id
        )
    )
    stock = existing.scalar_one_or_none()

    if stock:
        stock.quantity += payload.quantity
        stock.hidden = False
    else:
        stock = Stock(
            stock_id=str(uuid.uuid4()),
            staff_id=staff.staff_id,
            product_id=payload.product_id,
            quantity=payload.quantity,
        )
        db.add(stock)

    await db.commit()
    return {
        "message": "Stock added",
        "stock_id": stock.stock_id,
        "product_id": payload.product_id,
        "product_name": product.name,
        "quantity": stock.quantity,
    }


class StockUpdatePayload(BaseModel):
    quantity: int


@router.patch("/my-stock/{stock_id}")
async def update_my_stock(
    stock_id: str,
    payload: StockUpdatePayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Staff updates their own stock quantity for a product"""
    staff = await _staff_record_for(user, db)

    r = await db.execute(
        select(Stock).where(Stock.stock_id == stock_id, Stock.staff_id == staff.staff_id)
    )
    stock = r.scalar_one_or_none()
    if not stock:
        raise HTTPException(status_code=404, detail="Stock item tak jumpa or tak belong to you")

    if payload.quantity < 0:
        raise HTTPException(status_code=400, detail="Quantity can't be negative lah")

    stock.quantity = payload.quantity
    if payload.quantity > 0:
        stock.hidden = False
    await db.commit()
    return {"message": "Stock updated", "stock_id": stock_id, "quantity": payload.quantity}


@router.post("/my-stock/{stock_id}/remove")
async def remove_my_stock(
    stock_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Take a sold-out bottle off the staff member's My Stock list.
    Only allowed at 0 so no bottles disappear. It comes back automatically when
    stock is added again (Add Stock, a +, or a cancelled order returning bottles)."""
    staff = await _staff_record_for(user, db)
    stock = (await db.execute(
        select(Stock).where(Stock.stock_id == stock_id, Stock.staff_id == staff.staff_id)
    )).scalar_one_or_none()
    if not stock:
        raise HTTPException(status_code=404, detail="Stock item not found")
    if (stock.quantity or 0) > 0:
        raise HTTPException(status_code=400, detail="Only sold-out bottles can be removed. Set the quantity to 0 first.")
    stock.hidden = True
    await db.commit()
    return {"message": "Removed from My Stock", "stock_id": stock_id}


@router.post("/my-stock/remove-sold-out")
async def remove_all_sold_out(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Take every sold-out bottle off My Stock in one go."""
    staff = await _staff_record_for(user, db)
    rows = (await db.execute(
        select(Stock).where(Stock.staff_id == staff.staff_id, Stock.quantity <= 0)
    )).scalars().all()
    for r in rows:
        r.hidden = True
    await db.commit()
    return {"message": "Removed sold-out bottles", "count": len(rows)}


class TransferOrderPayload(BaseModel):
    target_staff_id: str
    reason: Optional[str] = None


@router.post("/orders/{order_id}/notify-customer")
async def notify_customer(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role == UserRole.CUSTOMER:
        raise HTTPException(status_code=403, detail="Access denied")

    order_result = await db.execute(select(Order).where(Order.order_id == order_id))
    order = order_result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order tak jumpa")

    if user.role == UserRole.STAFF:
        staff = await _staff_record_for(user, db)
        if order.staff_id and order.staff_id != staff.staff_id:
            raise HTTPException(status_code=403, detail="Order ni bukan yours")

    if not order.staff_id:
        raise HTTPException(status_code=400, detail="No staff assigned to this order yet")

    staff_result = await db.execute(select(Staff).where(Staff.staff_id == order.staff_id))
    staff = staff_result.scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Assigned staff record not found")

    customer_result = await db.execute(select(User).where(User.user_id == order.user_id))
    customer = customer_result.scalar_one_or_none()
    if not customer or not customer.email:
        raise HTTPException(status_code=400, detail="Customer has no email on file")

    result = send_status_notification(
        to_email=customer.email,
        customer_name=order.customer_name or customer.name,
        order_id=order.order_id,
        status=order.status.value if hasattr(order.status, "value") else order.status,
        staff_name=staff.name,
        staff_email=staff.email,
        staff_whatsapp=staff.whatsapp_number,
    )

    if not result["sent"]:
        raise HTTPException(status_code=502, detail=f"Email not sent â {result['reason']}")

    return {"message": f"Customer notified about {order.status} status", "sent": True}


@router.get("/info")
async def get_all_staff(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Staff directory for the order-transfer picker. Staff/admin only, and only
    the fields the picker needs (was public and returned emails + internal IDs)."""
    if user.role not in (UserRole.STAFF, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN):
        raise HTTPException(status_code=403, detail="Staff only")
    result = await db.execute(select(Staff))
    return [{"staff_id": s.staff_id, "name": s.name, "whatsapp_number": s.whatsapp_number}
            for s in result.scalars().all()]


@router.post("/orders/{order_id}/transfer")
async def transfer_order(
    order_id: str,
    payload: TransferOrderPayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Transfer an order to another staff member"""
    try:
        if user.role == UserRole.CUSTOMER:
            raise HTTPException(status_code=403, detail="Access denied")

        if not payload.target_staff_id:
            raise HTTPException(status_code=400, detail="Pick a staff to transfer to lah")

        r = await db.execute(
            select(Order).options(selectinload(Order.order_items)).where(Order.order_id == order_id)
        )
        order = r.scalar_one_or_none()
        if not order:
            raise HTTPException(status_code=404, detail="Order tak jumpa")

        if user.role == UserRole.STAFF:
            staff = await _staff_record_for(user, db)
            if order.staff_id and order.staff_id != staff.staff_id:
                raise HTTPException(status_code=403, detail="Order ni bukan yours to transfer")

        if payload.target_staff_id == order.staff_id:
            raise HTTPException(status_code=400, detail="Order already with this staff boss")

        tr = await db.execute(select(Staff).where(Staff.staff_id == payload.target_staff_id))
        target = tr.scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail="Target staff tak jumpa")

        if order.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
            raise HTTPException(status_code=400, detail="Can't transfer a completed/cancelled order")

        # ── Move the reserved stock from the CURRENT staff to the TARGET staff ──
        # When the order was placed, its items were deducted from the original
        # staff's stock. Transferring hands the fulfilment (and the stock burden)
        # to the new staff: credit each item back to the old staff, deduct it from
        # the new one. Skip if there was no prior owner (nothing to credit back).
        from_staff_id = order.staff_id
        stock_notes = []
        if from_staff_id and from_staff_id != payload.target_staff_id:
            from routes_orders import _give_back_stock, _take_stock
            for it in order.order_items:
                qty = it.quantity
                pid = it.product_id
                # Give the bottles back to wherever they were taken from (if
                # anything was taken), then take them from the new staff.
                await _give_back_stock(db, order, it)
                # Take them from the new (target) staff's own stock.
                new_res = await db.execute(
                    select(Stock).where(and_(Stock.staff_id == payload.target_staff_id, Stock.product_id == pid)).with_for_update()
                )
                new_row = new_res.scalars().first()
                if not new_row:
                    new_row = Stock(stock_id=str(uuid.uuid4()), staff_id=payload.target_staff_id, product_id=pid, quantity=0)
                    db.add(new_row)
                    await db.flush()
                if new_row.quantity < qty:
                    prod_res = await db.execute(select(Product).where(Product.product_id == pid))
                    prod = prod_res.scalar_one_or_none()
                    stock_notes.append(f"{(prod.name if prod else pid)}: {target.name} only had {new_row.quantity}, needed {qty} — recount please.")
                _take_stock(it, new_row, qty)

        order.staff_id = payload.target_staff_id
        await db.commit()

        return {
            "message": f"Order transferred to {target.name}",
            "order_id": order_id,
            "new_staff_id": payload.target_staff_id,
            "new_staff_name": target.name,
            "new_staff_whatsapp": target.whatsapp_number,
            "stock_warnings": stock_notes,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Transfer error: — Internal error")
