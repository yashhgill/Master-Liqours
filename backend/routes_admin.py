from rate_limit import limiter
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, or_
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from pydantic import BaseModel, validator

from database import get_db
from cache import cache_clear as _cache_clear
from models import (
    User, Product, Order, Staff, FlashSale, DiscountCode,
    UserRole, HeroBanner, Stock, Warehouse
)
from schemas import ProductCreate, ProductResponse, AdminProductResponse
from auth_utils import get_current_user, require_role

router = APIRouter(prefix="/admin", tags=["Admin"])

# =============================================================================
# HERO BANNER MANAGEMENT (Super Admin)
# =============================================================================

class HeroBannerCreate(BaseModel):
    title: str
    subtitle: Optional[str] = None
    cta_text: Optional[str] = None
    cta_link: Optional[str] = None
    background_image: Optional[str] = None
    is_active: bool = True
    order_position: int = 0
    starts_at: Optional[datetime] = None   # send ISO with timezone; stored as UTC
    ends_at: Optional[datetime] = None
    countdown_to: Optional[datetime] = None

    @validator('starts_at', 'ends_at', 'countdown_to', pre=False)
    def _to_utc_naive(cls, v):
        if v is not None and v.tzinfo is not None:
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        return v

class HeroBannerResponse(BaseModel):
    banner_id: str
    title: str
    subtitle: Optional[str]
    cta_text: Optional[str]
    cta_link: Optional[str]
    background_image: Optional[str]
    is_active: bool
    order_position: int
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    countdown_to: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

@router.post("/hero-banners", response_model=HeroBannerResponse)
async def create_hero_banner(
    data: HeroBannerCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create hero banner (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    banner = HeroBanner(**data.dict())
    db.add(banner)
    await db.commit()
    await db.refresh(banner)
    return banner

@router.get("/hero-banners", response_model=List[HeroBannerResponse])
async def get_all_hero_banners(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get all hero banners for admin"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(
        select(HeroBanner).order_by(HeroBanner.order_position.asc())
    )
    return result.scalars().all()

@router.patch("/hero-banners/{banner_id}", response_model=HeroBannerResponse)
async def update_hero_banner(
    banner_id: str,
    data: HeroBannerCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update hero banner (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(HeroBanner).where(HeroBanner.banner_id == banner_id))
    banner = result.scalar_one_or_none()

    if not banner:
        raise HTTPException(status_code=404, detail="Banner tak jumpa")

    for key, value in data.dict(exclude_unset=True).items():
        setattr(banner, key, value)

    banner.updated_at = datetime.utcnow()
    await db.commit()
    await db.refresh(banner)
    return banner

@router.delete("/hero-banners/{banner_id}")
async def delete_hero_banner(
    banner_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete hero banner (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(HeroBanner).where(HeroBanner.banner_id == banner_id))
    banner = result.scalar_one_or_none()

    if not banner:
        raise HTTPException(status_code=404, detail="Banner tak jumpa")

    await db.delete(banner)
    await db.commit()
    return {"message": "Banner dipadam"}

# =============================================================================
# PRODUCT MANAGEMENT WITH IMAGE UPLOAD (Super Admin)
# =============================================================================

async def _sync_flash_sale_from_discount(product: Product, data: ProductCreate, db: AsyncSession):
    """Create/update/remove a flash sale based on discount_price + duration fields."""
    has_discount = data.discount_price is not None and data.discount_price > 0 and data.discount_price < product.price

    # Find existing active flash sale(s) for this product. There may be more
    # than one if duplicates were created previously — collapse them to a single
    # active sale and deactivate the rest so the storefront stops showing copies.
    existing_result = await db.execute(
        select(FlashSale).where(FlashSale.product_id == product.product_id, FlashSale.is_active == True)
    )
    existing_sales = existing_result.scalars().all()
    existing_sale = existing_sales[0] if existing_sales else None
    # Deactivate any extras beyond the first.
    for extra in existing_sales[1:]:
        extra.is_active = False

    if not has_discount:
        # No discount set — deactivate ALL active flash sales, restore original price
        for s in existing_sales:
            s.is_active = False
        if product.original_price:
            product.original_price = None
        return

    # Calculate discount percentage from prices. Keep FULL precision: rounding
    # the percentage (it used to be rounded to 2dp) makes the sale price drift
    # when it is recomputed — e.g. RM260 -> RM135 came back as RM134.99.
    discount_pct = (1 - (data.discount_price / product.price)) * 100
    if discount_pct <= 0 or discount_pct >= 100:
        return

    days = data.discount_days or 0
    hours = data.discount_hours or 0
    minutes = data.discount_minutes or 0
    total_seconds = days * 86400 + hours * 3600 + minutes * 60
    now = datetime.utcnow()
    if total_seconds <= 0 and existing_sale and existing_sale.end_time and existing_sale.end_time > now:
        # No new duration entered while editing (e.g. only the description or
        # price changed): keep the sale's current timer instead of silently
        # cutting it back to 24h.
        start_time = existing_sale.start_time or now
        end_time = existing_sale.end_time
    else:
        if total_seconds <= 0:
            total_seconds = 86400  # default 24h for a brand-new sale with no duration
        start_time = now
        end_time = start_time + timedelta(seconds=total_seconds)

    # Set original_price so the storefront can show a strikethrough. Only capture
    # it the first time a discount is applied — otherwise re-saving an already
    # discounted product would treat the discounted price as the "original",
    # compounding the discount each time.
    if not product.original_price or product.original_price <= product.price:
        product.original_price = product.price

    if existing_sale:
        existing_sale.discount_percentage = discount_pct
        existing_sale.start_time = start_time
        existing_sale.end_time = end_time
        existing_sale.is_active = True
    else:
        new_sale = FlashSale(
            product_id=product.product_id,
            discount_percentage=discount_pct,
            start_time=start_time,
            end_time=end_time,
            is_active=True,
        )
        db.add(new_sale)


@router.post("/products", response_model=AdminProductResponse)
async def create_product(
    data: ProductCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create product dengan image URL (Super Admin only). If discount_price is set,
    a flash sale is automatically created with the given discount % and duration."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    try:
        # Guard against accidental duplicates: if an active product with the same
        # (case-insensitive) name already exists, update THAT one instead of
        # creating a second copy. This is what was producing multiple identical
        # cards when an image edit was saved from the "Add" form by mistake.
        dupe_result = await db.execute(
            select(Product).where(
                func.lower(Product.name) == data.name.strip().lower(),
                Product.is_active == True,
            )
        )
        existing = dupe_result.scalars().first()
        if existing:
            base_fields = data.dict(exclude_unset=True, exclude={"discount_price", "discount_days", "discount_hours", "discount_minutes"})
            for key, value in base_fields.items():
                setattr(existing, key, value)
            await _sync_flash_sale_from_discount(existing, data, db)
            await db.commit()
            await db.refresh(existing)
            return existing

        base_fields = data.dict(exclude={"discount_price", "discount_days", "discount_hours", "discount_minutes"})
        product = Product(**base_fields)
        db.add(product)
        await db.flush()  # get product_id before creating flash sale

        await _sync_flash_sale_from_discount(product, data, db)

        await db.commit()
        await db.refresh(product)
        return product
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Create product failed: — Internal error")

@router.get("/products/hidden")
async def list_hidden_products(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Products that are switched off (deleted, merged, or unticked Active), so
    they can be found and turned back on."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    rows = (await db.execute(
        select(Product).where(Product.is_active == False).order_by(Product.name)
    )).scalars().all()
    return [{"product_id": p.product_id, "name": p.name, "price": p.price,
             "category": p.category, "image_url": p.image_url} for p in rows]


@router.patch("/products/{product_id}", response_model=AdminProductResponse)
async def update_product(
    product_id: str,
    data: ProductCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update product termasuk image (Super Admin only). If discount_price is set,
    a flash sale is automatically created/updated. If left blank, any active
    flash sale for this product is deactivated and original_price cleared."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    try:
        result = await db.execute(select(Product).where(Product.product_id == product_id))
        product = result.scalar_one_or_none()

        if not product:
            raise HTTPException(status_code=404, detail="Produk tak jumpa")

        base_fields = data.dict(exclude_unset=True, exclude={"discount_price", "discount_days", "discount_hours", "discount_minutes"})
        for key, value in base_fields.items():
            setattr(product, key, value)

        # Only touch the flash sale when the request actually says something
        # about the discount (the product form always does). Partial saves like
        # the Image Tool's photo/description updates must not end a running sale.
        if "discount_price" in data.model_fields_set:
            await _sync_flash_sale_from_discount(product, data, db)

        await db.commit()
        await db.refresh(product)
        return product
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail="Update product failed: — Internal error")

@router.delete("/products/{product_id}")
async def delete_product(
    product_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete/deactivate product (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(Product).where(Product.product_id == product_id))
    product = result.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Produk tak jumpa")

    product.is_active = False
    await db.commit()
    return {"message": "Produk dipadamkan"}

# =============================================================================
# FLASH SALES WITH AUTO-EXPIRY (Super Admin)
# =============================================================================

class FlashSaleCreate(BaseModel):
    product_id: str
    discount_percentage: float
    start_time: datetime
    end_time: datetime

class FlashSaleUpdate(BaseModel):
    discount_percentage: Optional[float] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    is_active: Optional[bool] = None

class FlashSaleResponse(BaseModel):
    sale_id: str
    product_id: str
    discount_percentage: float
    start_time: datetime
    end_time: datetime
    is_active: bool
    created_at: datetime

@router.post("/flash-sales", response_model=FlashSaleResponse)
async def create_flash_sale(
    data: FlashSaleCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create flash sale dengan auto-timeout (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    # Validate dates (normalize to naive UTC for DB comparison)
    start_naive = data.start_time.replace(tzinfo=None) if data.start_time.tzinfo else data.start_time
    end_naive = data.end_time.replace(tzinfo=None) if data.end_time.tzinfo else data.end_time
    if end_naive <= start_naive:
        raise HTTPException(status_code=400, detail="End time mesti after start time")

    if end_naive <= datetime.utcnow():
        raise HTTPException(status_code=400, detail="End time mesti di masa depan")

    flash_sale = FlashSale(
        product_id=data.product_id,
        discount_percentage=data.discount_percentage,
        start_time=start_naive,
        end_time=end_naive,
        is_active=True
    )
    db.add(flash_sale)
    await db.commit()
    await db.refresh(flash_sale)
    return flash_sale

@router.get("/flash-sales", response_model=List[FlashSaleResponse])
async def get_all_flash_sales(
    include_expired: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get all flash sales (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    query = select(FlashSale)

    if not include_expired:
        query = query.where(FlashSale.end_time > datetime.utcnow())

    query = query.order_by(FlashSale.start_time.desc())
    result = await db.execute(query)
    return result.scalars().all()

@router.patch("/flash-sales/{sale_id}/toggle")
async def toggle_flash_sale(
    sale_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Activate/deactivate flash sale manually (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(FlashSale).where(FlashSale.sale_id == sale_id))
    sale = result.scalar_one_or_none()

    if not sale:
        raise HTTPException(status_code=404, detail="Flash sale tak jumpa")

    sale.is_active = not sale.is_active
    await db.commit()
    return {"message": f"Flash sale {'activated' if sale.is_active else 'deactivated'}"}

@router.patch("/flash-sales/{sale_id}")
async def update_flash_sale(
    sale_id: str,
    data: FlashSaleUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Edit flash sale details (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(FlashSale).where(FlashSale.sale_id == sale_id))
    sale = result.scalar_one_or_none()
    if not sale:
        raise HTTPException(status_code=404, detail="Flash sale tak jumpa")

    if data.discount_percentage is not None:
        sale.discount_percentage = data.discount_percentage
    if data.start_time is not None:
        sale.start_time = data.start_time.replace(tzinfo=None) if data.start_time.tzinfo else data.start_time
    if data.end_time is not None:
        sale.end_time = data.end_time.replace(tzinfo=None) if data.end_time.tzinfo else data.end_time
    if data.is_active is not None:
        sale.is_active = data.is_active

    await db.commit()
    await db.refresh(sale)
    return sale

@router.delete("/flash-sales/{sale_id}")
async def delete_flash_sale(
    sale_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete flash sale (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(FlashSale).where(FlashSale.sale_id == sale_id))
    sale = result.scalar_one_or_none()

    if not sale:
        raise HTTPException(status_code=404, detail="Flash sale tak jumpa")

    await db.delete(sale)
    await db.commit()
    return {"message": "Flash sale dipadam"}


# =============================================================================
# MYSTERY DROPS — Full CRUD (Super Admin)
# =============================================================================

import json as _json, os as _os, uuid as _uuid

_DROPS_PATH = _os.path.join(_os.path.dirname(__file__), "mystery_drops.json")

def _load_drops():
    if _os.path.exists(_DROPS_PATH):
        try:
            with open(_DROPS_PATH) as f: return _json.load(f)
        except: pass
    return []

def _save_drops(drops):
    with open(_DROPS_PATH, "w") as f: _json.dump(drops, f, indent=2)

class MysteryDropPayload(BaseModel):
    product_id: str
    discount_pct: int = 20
    label: Optional[str] = "Mystery Drop"
    is_active: bool = True

@router.get("/mystery-drops")
async def list_mystery_drops(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List all mystery drops"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    drops = _load_drops()
    # Enrich with product info
    enriched = []
    for d in drops:
        product_result = await db.execute(select(Product).where(Product.product_id == d["product_id"]))
        product = product_result.scalar_one_or_none()
        enriched.append({**d, "product_name": product.name if product else "Unknown", "product_price": product.price if product else 0})
    return enriched

@router.post("/mystery-drops")
async def create_mystery_drop(data: MysteryDropPayload, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Create a new mystery drop"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    if not (1 <= data.discount_pct <= 90):
        raise HTTPException(status_code=400, detail="discount_pct must be 1-90")
    product_result = await db.execute(select(Product).where(Product.product_id == data.product_id))
    if not product_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Product not found")
    drops = _load_drops()
    new_drop = {"drop_id": str(_uuid.uuid4()), "product_id": data.product_id, "discount_pct": data.discount_pct, "label": data.label, "is_active": data.is_active}
    drops.append(new_drop)
    _save_drops(drops)
    return new_drop

@router.patch("/mystery-drops/{drop_id}")
async def update_mystery_drop(drop_id: str, data: MysteryDropPayload, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Update a mystery drop"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    drops = _load_drops()
    for i, d in enumerate(drops):
        if d["drop_id"] == drop_id:
            drops[i] = {**d, "product_id": data.product_id, "discount_pct": data.discount_pct, "label": data.label, "is_active": data.is_active}
            _save_drops(drops)
            return drops[i]
    raise HTTPException(status_code=404, detail="Drop not found")

@router.patch("/mystery-drops/{drop_id}/toggle")
async def toggle_mystery_drop(drop_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Toggle a mystery drop on/off"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    drops = _load_drops()
    for i, d in enumerate(drops):
        if d["drop_id"] == drop_id:
            drops[i]["is_active"] = not d.get("is_active", True)
            _save_drops(drops)
            return drops[i]
    raise HTTPException(status_code=404, detail="Drop not found")

@router.delete("/mystery-drops/{drop_id}")
async def delete_mystery_drop(drop_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Delete a mystery drop"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    drops = _load_drops()
    new_drops = [d for d in drops if d["drop_id"] != drop_id]
    if len(new_drops) == len(drops):
        raise HTTPException(status_code=404, detail="Drop not found")
    _save_drops(new_drops)
    return {"message": "Deleted"}

# =============================================================================
# DISCOUNT CODES — Full CRUD (Super Admin)
# =============================================================================

class DiscountCodeCreate(BaseModel):
    code: str
    discount_type: str          # "percentage" or "fixed"
    discount_value: float
    min_purchase: float = 0
    max_uses: Optional[int] = None          # None = unlimited total uses
    expires_at: Optional[datetime] = None
    active: bool = True
    is_first_order_only: bool = False       # True = only valid on a user's first order

class DiscountCodeUpdate(BaseModel):
    discount_type: Optional[str] = None
    discount_value: Optional[float] = None
    min_purchase: Optional[float] = None
    max_uses: Optional[int] = None
    expires_at: Optional[datetime] = None
    active: Optional[bool] = None
    is_first_order_only: Optional[bool] = None

class DiscountCodeResponse(BaseModel):
    code_id: str
    code: str
    discount_type: str
    discount_value: float
    min_purchase: float
    max_uses: Optional[int]
    used_count: int
    active: bool
    is_first_order_only: bool
    expires_at: Optional[datetime]
    created_at: datetime

    model_config = {"from_attributes": True}

@router.get("/discount-codes", response_model=List[DiscountCodeResponse])
async def list_discount_codes(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all discount codes (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    result = await db.execute(select(DiscountCode).order_by(DiscountCode.created_at.desc()))
    return result.scalars().all()

@router.post("/discount-codes", response_model=DiscountCodeResponse)
async def create_discount_code(
    data: DiscountCodeCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a discount code (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    code_upper = data.code.strip().upper()
    if not code_upper:
        raise HTTPException(status_code=400, detail="Code cannot be empty")
    if data.discount_type not in ("percentage", "fixed"):
        raise HTTPException(status_code=400, detail="discount_type must be 'percentage' or 'fixed'")
    if data.discount_type == "percentage" and not (1 <= data.discount_value <= 100):
        raise HTTPException(status_code=400, detail="Percentage discount must be 1-100")
    if data.discount_value <= 0:
        raise HTTPException(status_code=400, detail="discount_value must be > 0")

    # Check duplicate
    existing = await db.execute(select(DiscountCode).where(DiscountCode.code == code_upper))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"Code '{code_upper}' already exists")

    dc = DiscountCode(
        code=code_upper,
        discount_type=data.discount_type,
        discount_value=data.discount_value,
        min_purchase=data.min_purchase,
        max_uses=data.max_uses,
        expires_at=data.expires_at,
        active=data.active,
        is_first_order_only=data.is_first_order_only,
        used_count=0,
    )
    db.add(dc)
    await db.commit()
    await db.refresh(dc)
    return dc

@router.patch("/discount-codes/{code_id}", response_model=DiscountCodeResponse)
async def update_discount_code(
    code_id: str,
    data: DiscountCodeUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update a discount code (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(DiscountCode).where(DiscountCode.code_id == code_id))
    dc = result.scalar_one_or_none()
    if not dc:
        raise HTTPException(status_code=404, detail="Discount code not found")

    for field, value in data.dict(exclude_unset=True).items():
        setattr(dc, field, value)

    await db.commit()
    await db.refresh(dc)
    return dc

@router.patch("/discount-codes/{code_id}/toggle")
async def toggle_discount_code(
    code_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Enable/disable a discount code"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(DiscountCode).where(DiscountCode.code_id == code_id))
    dc = result.scalar_one_or_none()
    if not dc:
        raise HTTPException(status_code=404, detail="Discount code not found")

    dc.active = not dc.active
    await db.commit()
    return {"code": dc.code, "active": dc.active}

@router.delete("/discount-codes/{code_id}")
async def delete_discount_code(
    code_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a discount code (Super Admin only)"""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)

    result = await db.execute(select(DiscountCode).where(DiscountCode.code_id == code_id))
    dc = result.scalar_one_or_none()
    if not dc:
        raise HTTPException(status_code=404, detail="Discount code not found")

    await db.delete(dc)
    await db.commit()
    return {"message": f"Code '{dc.code}' deleted"}

# Public endpoint — validate a code at checkout (no auth required)
@router.post("/discount-codes/validate")
@limiter.limit("20/minute")
async def validate_discount_code(request: Request, 
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """
    Validate a discount code without applying it yet.
    Body: { "code": "SAVE20", "order_total": 150.0 }
    Returns: { valid, discount_type, discount_value, savings, message }
    """
    code = (payload.get("code") or "").strip().upper()
    order_total = float(payload.get("order_total") or 0)

    if not code:
        raise HTTPException(status_code=400, detail="No code provided")

    result = await db.execute(select(DiscountCode).where(DiscountCode.code == code))
    dc = result.scalar_one_or_none()

    if not dc or not dc.active:
        return {"valid": False, "message": "Code not valid or has been deactivated"}

    if dc.expires_at and dc.expires_at < datetime.utcnow():
        return {"valid": False, "message": "Code has expired"}

    if dc.max_uses is not None and dc.used_count >= dc.max_uses:
        return {"valid": False, "message": "Code has reached its usage limit"}

    if order_total < dc.min_purchase:
        return {"valid": False, "message": f"Minimum order RM{dc.min_purchase:.2f} required for this code"}

    if dc.discount_type == "percentage":
        savings = round(order_total * dc.discount_value / 100, 2)
    else:
        savings = min(dc.discount_value, order_total)

    return {
        "valid": True,
        "discount_type": dc.discount_type,
        "discount_value": dc.discount_value,
        "savings": savings,
        "is_first_order_only": dc.is_first_order_only,
        "message": f"Code applied! You save RM{savings:.2f}",
    }


# =============================================================================
# ANALYTICS (Master Admin)
# =============================================================================

@router.get("/analytics")
async def get_analytics(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get sales analytics (Admin only)"""
    await require_role(user, UserRole.MASTER_ADMIN, UserRole.SUPER_ADMIN)

    # Total sales
    result = await db.execute(select(func.sum(Order.total), func.count(Order.order_id)))
    total_sales, total_orders = result.first()

    # Sales by staff
    result = await db.execute(
        select(Staff.name, func.sum(Order.total), func.count(Order.order_id))
        .join(Order, Order.staff_id == Staff.staff_id)
        .group_by(Staff.staff_id, Staff.name)
    )
    staff_sales = [{"name": row[0], "sales": row[1], "orders": row[2]} for row in result.all()]

    # Pending orders
    result = await db.execute(
        select(func.count(Order.order_id))
        .where(Order.status == "pending")
    )
    pending_orders = result.scalar()

    # Active flash sales
    result = await db.execute(
        select(func.count(FlashSale.sale_id))
        .where(and_(
            FlashSale.is_active == True,
            FlashSale.start_time <= datetime.utcnow(),
            FlashSale.end_time > datetime.utcnow()
        ))
    )
    active_sales = result.scalar()

    # Malaysia-time day figures for the Overview cards and the 7-day chart.
    # Revenue never counts cancelled orders.
    from models import OrderItem as _OI
    myt = timedelta(hours=8)
    now = datetime.utcnow()
    today_start = (now + myt).replace(hour=0, minute=0, second=0, microsecond=0) - myt
    week_start = today_start - timedelta(days=6)
    recent = (await db.execute(
        select(Order.created_at, Order.total, Order.status).where(Order.created_at >= today_start - timedelta(days=7))
    )).all()
    def _ok(st):
        return str(getattr(st, "value", st)).lower() != "cancelled"
    daily = []
    for i in range(7):
        d0 = week_start + timedelta(days=i)
        d1 = d0 + timedelta(days=1)
        rev = sum((t or 0) for c, t, st in recent if d0 <= c < d1 and _ok(st))
        daily.append({"date": (d0 + myt).strftime("%d %b"), "revenue": round(rev, 2)})
    y0 = today_start - timedelta(days=1)
    today_sales = sum((t or 0) for c, t, st in recent if c >= today_start and _ok(st))
    yesterday_sales = sum((t or 0) for c, t, st in recent if y0 <= c < today_start and _ok(st))
    today_orders = sum(1 for c, t, st in recent if c >= today_start and _ok(st))
    valid_total = (await db.execute(select(func.sum(Order.total)).where(Order.status != "cancelled"))).scalar() or 0

    from models import Product as _P
    top = (await db.execute(
        select(_P.name, func.sum(_OI.quantity), func.max(_OI.price))
        .join(Order, Order.order_id == _OI.order_id)
        .join(_P, _P.product_id == _OI.product_id)
        .where(Order.status != "cancelled", Order.created_at >= today_start - timedelta(days=30))
        .group_by(_P.name).order_by(func.sum(_OI.quantity).desc()).limit(5)
    )).all()

    return {
        "total_sales": valid_total,
        "total_orders": total_orders or 0,
        "pending_orders": pending_orders or 0,
        "active_flash_sales": active_sales or 0,
        "staff_sales": staff_sales,
        "today_sales": round(today_sales, 2),
        "yesterday_sales": round(yesterday_sales, 2),
        "today_orders": today_orders,
        "daily_revenue": daily,
        "top_products": [{"name": n, "sold": int(q or 0), "price": round(float(p or 0), 2)} for n, q, p in top],
    }

@router.get("/all-orders")
async def get_all_orders(
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get all orders (Admin only)"""
    await require_role(user, UserRole.MASTER_ADMIN, UserRole.SUPER_ADMIN)

    query = select(Order).order_by(Order.created_at.desc())

    if status:
        query = query.where(Order.status == status)

    result = await db.execute(query)
    return result.scalars().all()


# =============================================================================
# STAFF PERFORMANCE TRACKING (Admin)
# =============================================================================

@router.get("/staff-performance")
async def staff_performance(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Per-staff performance: orders count, status breakdown, revenue, customers, last activity."""
    await require_role(user, UserRole.MASTER_ADMIN, UserRole.SUPER_ADMIN)

    # All staff
    sr = await db.execute(select(Staff).order_by(Staff.created_at.desc()))
    staff_list = sr.scalars().all()

    # Aggregate per-staff order metrics
    om = await db.execute(
        select(
            Order.staff_id,
            Order.status,
            func.count(Order.order_id),
            func.sum(Order.total),
            func.max(Order.created_at),
        ).group_by(Order.staff_id, Order.status)
    )

    # Build a dict: {staff_id: {status: {count, revenue}, last_at}}
    bucket = {}
    for staff_id, status, cnt, total, last in om.all():
        if staff_id is None:
            continue
        s = bucket.setdefault(staff_id, {"by_status": {}, "last_at": None, "total_orders": 0, "total_revenue": 0.0})
        s["by_status"][str(status.value) if hasattr(status, "value") else str(status)] = {
            "count": int(cnt or 0),
            "revenue": float(total or 0),
        }
        s["total_orders"] += int(cnt or 0)
        s["total_revenue"] += float(total or 0)
        if last and (s["last_at"] is None or last > s["last_at"]):
            s["last_at"] = last

    # Customer counts per staff
    cm = await db.execute(
        select(User.assigned_staff_id, func.count(User.user_id))
        .where(User.assigned_staff_id.isnot(None))
        .group_by(User.assigned_staff_id)
    )
    customer_counts = {row[0]: int(row[1] or 0) for row in cm.all()}

    rows = []
    for s in staff_list:
        b = bucket.get(s.staff_id, {"by_status": {}, "last_at": None, "total_orders": 0, "total_revenue": 0.0})
        delivered = b["by_status"].get("delivered", {}).get("count", 0)
        conversion = round((delivered / b["total_orders"]) * 100, 1) if b["total_orders"] else 0.0
        rows.append({
            "staff_id": s.staff_id,
            "name": s.name,
            "email": s.email,
            "referral_code": s.referral_code,
            "whatsapp_number": s.whatsapp_number,
            "total_orders": b["total_orders"],
            "total_revenue": round(b["total_revenue"], 2),
            "customers_count": customer_counts.get(s.staff_id, 0),
            "by_status": b["by_status"],
            "last_order_at": b["last_at"].isoformat() if b["last_at"] else None,
            "conversion_rate": conversion,
        })

    # Sort by revenue desc
    rows.sort(key=lambda r: r["total_revenue"], reverse=True)

    # Unassigned-orders summary
    unassigned = await db.execute(
        select(func.count(Order.order_id), func.sum(Order.total)).where(Order.staff_id.is_(None))
    )
    u_cnt, u_rev = unassigned.first()

    return {
        "staff": rows,
        "unassigned": {
            "total_orders": int(u_cnt or 0),
            "total_revenue": float(u_rev or 0),
        },
    }


# ─── WAREHOUSES ───────────────────────────────────────────────────────────────

@router.get("/warehouses")
async def list_warehouses(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """List all warehouses."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN, UserRole.STAFF)
    result = await db.execute(select(Warehouse).order_by(Warehouse.name))
    warehouses = result.scalars().all()
    return [{"warehouse_id": w.warehouse_id, "name": w.name, "location": getattr(w, "location", "")} for w in warehouses]


@router.post("/warehouses", status_code=201)
async def create_warehouse(
    name: str,
    location: str = "",
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create a new warehouse."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    import uuid as _uuid
    existing = (await db.execute(select(Warehouse).where(Warehouse.name == name))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Warehouse with that name already exists")
    wh = Warehouse(warehouse_id=str(_uuid.uuid4()), name=name)
    if hasattr(wh, "location"):
        wh.location = location
    db.add(wh)
    await db.commit()
    return {"warehouse_id": wh.warehouse_id, "name": wh.name, "location": location}


# ─── SHARED WAREHOUSE STOCK ───────────────────────────────────────────────────

@router.post("/warehouse-stock")
async def add_warehouse_stock(
    warehouse_id: str,
    product_id: str,
    quantity: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Add stock to warehouse shared pool (all staff in that warehouse sell from it)."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    if quantity < 1 or quantity > 10000:
        raise HTTPException(status_code=400, detail="Add between 1 and 10000 bottles (use the pencil to reduce or correct)")
    import uuid as _uuid
    from models import Warehouse
    wh = (await db.execute(select(Warehouse).where(Warehouse.warehouse_id == warehouse_id))).scalar_one_or_none()
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    stock = (await db.execute(
        select(Stock).where(Stock.warehouse_id == warehouse_id, Stock.product_id == product_id, Stock.staff_id.is_(None))
    )).scalar_one_or_none()
    if stock:
        stock.quantity += quantity
    else:
        stock = Stock(stock_id=str(_uuid.uuid4()), warehouse_id=warehouse_id, staff_id=None, product_id=product_id, quantity=quantity)
        db.add(stock)
    await db.commit()
    return {"message": f"Added {quantity} to warehouse pool", "warehouse": wh.name, "total_quantity": stock.quantity}


class WarehouseStockSet(BaseModel):
    quantity: int


@router.patch("/warehouse-stock/{stock_id}")
async def set_warehouse_stock(
    stock_id: str,
    payload: WarehouseStockSet,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """SET (not add) the quantity of a shared-pool stock row. For corrections:
    damaged bottles, recounts, removing stock. 0 = out of stock."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN)
    if payload.quantity < 0 or payload.quantity > 100000:
        raise HTTPException(status_code=400, detail="Quantity must be between 0 and 100000")
    row = (await db.execute(
        select(Stock).where(Stock.stock_id == stock_id, Stock.staff_id.is_(None)).with_for_update()
    )).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Stock row not found")
    old = row.quantity
    row.quantity = payload.quantity
    await db.commit()
    try:
        _cache_clear()
    except Exception:
        pass
    return {"stock_id": stock_id, "old_quantity": old, "quantity": row.quantity}


@router.get("/warehouse-stock/{warehouse_id}")
async def get_warehouse_stock(
    warehouse_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get shared stock levels for a warehouse."""
    await require_role(user, UserRole.SUPER_ADMIN, UserRole.MASTER_ADMIN, UserRole.STAFF)
    rows = (await db.execute(
        select(Stock, Product)
        .join(Product, Stock.product_id == Product.product_id)
        .where(Stock.warehouse_id == warehouse_id, Stock.staff_id.is_(None))
        .order_by(Product.name)
    )).all()
    return [{"product_id": s.product_id, "product_name": p.name, "quantity": s.quantity, "stock_id": s.stock_id} for s, p in rows]
