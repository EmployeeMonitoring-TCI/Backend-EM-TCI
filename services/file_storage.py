import base64
import binascii
import io
import os
import re
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError


MAX_FILE_BYTES = 10 * 1024 * 1024
_FILE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_DATA_URI_PATTERN = re.compile(
    r"^data:([A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+);base64,([A-Za-z0-9+/=\r\n]+)$"
)


def storage_root() -> Path:
    configured = os.getenv("APP_FILE_STORAGE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[1] / "uploads"


def file_path(file_id: str) -> Path:
    if not _FILE_ID_PATTERN.fullmatch(file_id):
        raise HTTPException(status_code=400, detail="ID file tidak valid.")
    return storage_root() / file_id


def write_file(file_id: str, content: bytes) -> Path:
    if not content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 10 MB.")

    destination = file_path(file_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, destination)
    except OSError:
        if temporary.exists():
            temporary.unlink()
        raise
    return destination


def delete_file(file_id: str) -> None:
    path = file_path(file_id)
    try:
        path.unlink()
    except FileNotFoundError:
        return


async def read_upload(file: UploadFile) -> bytes:
    content = await file.read(MAX_FILE_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 10 MB.")
    return content


def decode_data_uri(value: str) -> tuple[str, bytes]:
    match = _DATA_URI_PATTERN.fullmatch(value.strip())
    if not match:
        raise HTTPException(status_code=400, detail="Format data file tidak valid.")
    mime_type, encoded = match.groups()
    try:
        content = base64.b64decode("".join(encoded.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Isi data file tidak valid.") from error
    if not content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 10 MB.")
    return mime_type.lower(), content


def decode_base64_payload(value: str, default_mime_type: str = "application/octet-stream") -> tuple[str, bytes]:
    clean_value = value.strip()
    if clean_value.startswith("data:"):
        return decode_data_uri(clean_value)
    try:
        content = base64.b64decode("".join(clean_value.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Isi data file tidak valid.") from error
    if not content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 10 MB.")
    return default_mime_type, content


def encode_jpeg(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=85, optimize=True)
    content = output.getvalue()
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran foto maksimal 10 MB.")
    return content


def decode_image(value: str) -> bytes:
    _, content = decode_base64_payload(value, "image/jpeg")
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.width * image.height > 25_000_000:
                raise HTTPException(status_code=413, detail="Resolusi foto terlalu besar.")
            normalized = ImageOps.exif_transpose(image).convert("RGB")
            return encode_jpeg(normalized)
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise HTTPException(status_code=400, detail="Format foto tidak valid.") from error
