from hashlib import sha256
from io import BytesIO
import warnings

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.config import settings
from app.config_polling import wait_for_change
from app.database import MAX_SESSION_PRICE_VND, get_db, lock_session_price, session_price_config, update_session_price
from app.deps import get_current_device, raise_api_error, require_admin_owner
from app.models import Admin, AuditLog, Device, DeviceDisplayAsset, DeviceDisplayConfig, utcnow
from app.routers.admin_routes import get_admin_from_request, redirect_to_admin_login, render_template
from app.security import ensure_utc, to_utc_iso

router = APIRouter(tags=["Device display configuration"])
MAX_ASSET_BYTES = 5 * 1024 * 1024
MAX_IMAGE_EDGE = 4096


class DisplaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    booth_name: str = Field(default="PHOTOBOOTH CLB", min_length=1, max_length=80)
    welcome_text: str = Field(default="Chọn gói để bắt đầu", max_length=240)
    payment_instruction: str = Field(default="Quét QR để thanh toán", max_length=240)
    download_instruction: str = Field(default="Quét QR để tải ảnh", max_length=240)
    footer_text: str = Field(default="PHOTOBOOTH", max_length=80)


class DisplayInput(DisplaySettings):
    logo: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    background: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Pricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price_per_session_vnd: int = Field(strict=True, gt=0, le=MAX_SESSION_PRICE_VND)


class ConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display: DisplayInput
    pricing: Pricing | None = None


class AssetInfo(BaseModel):
    asset_id: str
    url: str
    content_type: str
    bytes: int
    sha256: str


class DisplayOutput(DisplaySettings):
    logo: AssetInfo | None
    background: AssetInfo | None


class ConfigOutput(BaseModel):
    version: int
    updated_at: str | None
    refresh_interval_seconds: int = 30
    display: DisplayOutput
    pricing: Pricing


def get_device_or_404(db: Session, device_id: str) -> Device:
    device = db.get(Device, device_id)
    if device is None:
        raise_api_error(404, "not_found", "Máy không tồn tại")
    return device


def asset_info(asset: DeviceDisplayAsset) -> AssetInfo:
    return AssetInfo(
        asset_id=asset.id,
        url=f"{settings.BASE_URL.rstrip('/')}/media/device-assets/{asset.id}",
        content_type=asset.content_type,
        bytes=len(asset.content),
        sha256=asset.id,
    )


def config_output(db: Session, config: DeviceDisplayConfig | None) -> ConfigOutput:
    display = DisplayInput.model_validate(config.display) if config else DisplayInput()
    assets = {}
    for field in ("logo", "background"):
        asset_id = getattr(display, field)
        asset = db.get(DeviceDisplayAsset, asset_id) if asset_id else None
        assets[field] = asset_info(asset) if asset else None
    price, pricing_revision, pricing_updated_at = session_price_config(db)
    updated_at = max(filter(None, (
        ensure_utc(config.updated_at) if config else None,
        pricing_updated_at,
    )), default=None)
    return ConfigOutput(
        version=(config.version if config else 1) + pricing_revision,
        updated_at=to_utc_iso(updated_at),
        pricing=Pricing(price_per_session_vnd=price),
        display=DisplayOutput(**display.model_dump(exclude={"logo", "background"}), **assets),
    )


@router.get("/api/v1/device/config", response_model=ConfigOutput)
async def get_device_config(
    request: Request,
    response: Response,
    since_version: int | None = Query(None, ge=1),
    wait: int = Query(0, ge=0, le=25),
    device: Device = Depends(get_current_device),
    db: Session = Depends(get_db),
):
    device_id = device.id

    def read_version() -> int:
        version = db.query(DeviceDisplayConfig.version).filter_by(device_id=device_id).scalar() or 1
        return version + session_price_config(db)[1]

    await wait_for_change(request, db, since_version, wait, read_version)
    response.headers["Cache-Control"] = "no-store"
    return config_output(db, db.get(DeviceDisplayConfig, device_id))


@router.get("/admin/devices/{device_id}/display", response_class=HTMLResponse)
def edit_display_page(
    device_id: str, request: Request, db: Session = Depends(get_db)
):
    admin = get_admin_from_request(request, db)
    if not admin:
        return redirect_to_admin_login(expired=bool(request.cookies.get("admin_session")))
    if admin.role != "owner":
        raise_api_error(403, "forbidden", "Chỉ owner mới có quyền thực hiện thao tác này")
    device = get_device_or_404(db, device_id)
    config = config_output(db, db.get(DeviceDisplayConfig, device.id))
    return render_template(
        request, "admin_device_display.html", {"device": device, "config": config.model_dump(mode="json")}
    )


@router.get("/api/v1/admin/devices/{device_id}/config", response_model=ConfigOutput)
def get_admin_config(device_id: str, admin: Admin = Depends(require_admin_owner), db: Session = Depends(get_db)):
    get_device_or_404(db, device_id)
    return config_output(db, db.get(DeviceDisplayConfig, device_id))


@router.put("/api/v1/admin/devices/{device_id}/config", response_model=ConfigOutput)
def save_admin_config(
    device_id: str, body: ConfigInput, admin: Admin = Depends(require_admin_owner), db: Session = Depends(get_db)
):
    get_device_or_404(db, device_id)
    for asset_id in (body.display.logo, body.display.background):
        if asset_id and db.get(DeviceDisplayAsset, asset_id) is None:
            raise_api_error(422, "invalid_data", "Ảnh đã chọn không tồn tại")
    values = body.display.model_dump()
    price_row = lock_session_price(db)
    config = db.get(DeviceDisplayConfig, device_id)
    current_price, _, _ = session_price_config(db)
    requested_price = body.pricing.price_per_session_vnd if body.pricing else current_price
    display_changed = values != (config.display if config else DisplayInput().model_dump())
    if not display_changed and requested_price == current_price:
        return config_output(db, config)
    if display_changed:
        if config is None:
            config = DeviceDisplayConfig(device_id=device_id, display=values)
            db.add(config)
        else:
            config.display = values
            config.updated_at = utcnow()
    update_session_price(db, price_row, requested_price)
    db.add(AuditLog(
        actor=admin.username, action="update_device_display", target=device_id,
        detail={"price_per_session_vnd": requested_price},
    ))
    try:
        db.commit()
    except (IntegrityError, StaleDataError):
        db.rollback()
        raise_api_error(409, "conflict", "Cấu hình vừa được cập nhật. Hãy tải lại trang.")
    return config_output(db, config)


@router.post("/api/v1/admin/assets", status_code=201, response_model=AssetInfo)
def upload_asset(
    file: UploadFile = File(...), admin: Admin = Depends(require_admin_owner), db: Session = Depends(get_db)
):
    original = file.file.read(MAX_ASSET_BYTES + 1)
    if len(original) > MAX_ASSET_BYTES:
        raise_api_error(413, "too_large", "Ảnh tối đa 5 MB")
    output = BytesIO()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(original), formats=("PNG", "JPEG")) as image:
                if max(image.size) > MAX_IMAGE_EDGE or getattr(image, "is_animated", False):
                    raise_api_error(422, "invalid_data", "Ảnh tĩnh phải có mỗi cạnh tối đa 4096 pixel")
                image_format = image.format
                normalized = ImageOps.exif_transpose(image).convert("RGBA" if image_format == "PNG" else "RGB")
                normalized.info.clear()
                normalized.save(output, format=image_format)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise_api_error(422, "invalid_data", "Chỉ chấp nhận ảnh PNG hoặc JPEG hợp lệ")
    content = output.getvalue()
    if len(content) > MAX_ASSET_BYTES:
        raise_api_error(413, "too_large", "Ảnh sau xử lý vượt quá 5 MB")
    asset_id = sha256(content).hexdigest()
    asset = db.get(DeviceDisplayAsset, asset_id)
    if asset is None:
        asset = DeviceDisplayAsset(
            id=asset_id, content=content, content_type="image/png" if image_format == "PNG" else "image/jpeg"
        )
        db.add(asset)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            asset = db.get(DeviceDisplayAsset, asset_id)
            if asset is None:
                raise
    return asset_info(asset)


@router.get("/media/device-assets/{asset_id}")
def download_asset(asset_id: str, db: Session = Depends(get_db)):
    asset = db.get(DeviceDisplayAsset, asset_id)
    if asset is None:
        raise_api_error(404, "not_found", "Ảnh không tồn tại")
    return Response(asset.content, media_type=asset.content_type, headers={"Cache-Control": "public, max-age=86400"})
