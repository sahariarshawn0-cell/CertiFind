import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

import pymupdf as fitz
import pytesseract
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from PIL import Image
from starlette.middleware.sessions import SessionMiddleware
from supabase import create_client


# ============================================================
# SETTINGS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "certificates")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SECRET_KEY = os.getenv("SECRET_KEY", "")

if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY must be set in .env")

if not ADMIN_USERNAME or not ADMIN_PASSWORD or not SECRET_KEY:
    raise RuntimeError("ADMIN_USERNAME, ADMIN_PASSWORD and SECRET_KEY must be set in .env")

supabase_client = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)
storage_bucket = supabase_client.storage.from_(SUPABASE_BUCKET)

app = FastAPI(title="CertiFind")
app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static"
)

app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static"
)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax",
    https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true",
)

# Windows: set TESSERACT_CMD in .env if Tesseract is not on PATH.
# Render/Linux: install tesseract-ocr and ensure `tesseract` is on PATH.
tesseract_cmd = os.getenv("TESSERACT_CMD") or shutil.which("tesseract")
if not tesseract_cmd:
    windows_tesseract = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if windows_tesseract.is_file():
        tesseract_cmd = str(windows_tesseract)
if tesseract_cmd:
    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd


# ============================================================
# HELPERS
# ============================================================

def require_admin(request: Request) -> None:
    if not request.session.get("admin"):
        raise HTTPException(status_code=401, detail="Admin login required")


def safe_download_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]', "", name or "").strip()
    return cleaned or "Certificate"


def pdf_response(pdf_bytes: bytes, filename: str) -> Response:
    safe_name = safe_download_name(filename)
    encoded_name = quote(safe_name)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{safe_name}"; filename*=UTF-8\'\'{encoded_name}'
            )
        },
    )


def storage_download(path: str) -> bytes:
    try:
        return storage_bucket.download(path)
    except Exception as exc:
        raise HTTPException(
            status_code=404,
            detail="PDF file was not found in cloud storage",
        ) from exc


# ============================================================
# OCR AND PDF PROCESSING
# ============================================================


def extract_text_from_pdf(pdf_path: Path) -> str:
    if not tesseract_cmd:
        raise RuntimeError(
            "Tesseract OCR is not installed or not on PATH. "
            "Install Tesseract and set TESSERACT_CMD if needed."
        )

    extracted_text = ""
    pdf_document = fitz.open(pdf_path)

    try:
        for page in pdf_document:
            # Render at higher resolution for better OCR
            pix = page.get_pixmap(
                matrix=fitz.Matrix(3, 3),
                alpha=False
            )

            image = Image.frombytes(
                "RGB",
                [pix.width, pix.height],
                pix.samples
            )

            # Improve image contrast for OCR
            image = image.convert("L")
            image = image.point(
                lambda pixel: 255 if pixel > 160 else 0
            )

            # Read the certificate text
            text = pytesseract.image_to_string(
                image,
                config="--oem 3 --psm 11"
            )

            extracted_text += text + "\n"

    finally:
        pdf_document.close()

    return extracted_text


def extract_certificate_name(text: str) -> str:

    # Pattern 1: Previous certificate format
    match = re.search(
        r"This Certificate is awarded to\s*([\s\S]*?)(?:\n|$)",
        text,
        re.IGNORECASE,
    )

    if match:
        name = re.sub(r"\s+", " ", match.group(1)).strip()
        if name:
            return name

    # Pattern 2: Certificate of Appreciation format
    match = re.search(
        r"Certificate\s+Of\s+Appreciation\s*([\s\S]*?)"
        r"For\s+being\s+promoted\s+to",
        text,
        re.IGNORECASE,
    )

    if match:
        name = re.sub(r"\s+", " ", match.group(1)).strip()

        # Remove unwanted OCR text
        name = re.sub(
            r"^(?:[^\w]*\s*)",
            "",
            name
        )

        if name and len(name) <= 60:
            return name

    return "Unknown"



def process_certificates(pdf_path: Path, output_folder: Path) -> list[dict]:
    output_folder.mkdir(parents=True, exist_ok=True)
    results = []
    pdf_document = fitz.open(pdf_path)
    source_name = pdf_path.stem

    try:
        for page_number in range(len(pdf_document)):
            single_page = fitz.open()
            try:
                single_page.insert_pdf(
                    pdf_document,
                    from_page=page_number,
                    to_page=page_number,
                )
                page_name = f"{source_name}_page_{page_number + 1}.pdf"
                output_path = output_folder / page_name
                single_page.save(output_path)
            finally:
                single_page.close()

            text = extract_text_from_pdf(output_path)
            results.append(
                {
                    "name": extract_certificate_name(text),
                    "file": output_path,
                }
            )
    finally:
        pdf_document.close()
    return results


# ============================================================
# HOME PAGE
# ============================================================

@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8")


# ============================================================
# ADMIN LOGIN AND DASHBOARD
# ============================================================

@app.get("/admin", response_class=HTMLResponse)
def admin_login():
    return (BASE_DIR / "templates" / "admin_login.html").read_text(encoding="utf-8")


@app.post("/admin/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    username_ok = secrets.compare_digest(username, ADMIN_USERNAME)
    password_ok = secrets.compare_digest(password, ADMIN_PASSWORD)

    if username_ok and password_ok:
        request.session.clear()
        request.session["admin"] = True
        return RedirectResponse("/admin/dashboard", status_code=303)

    return HTMLResponse(
        "<h2>Invalid Username or Password</h2>"
        '<a href="/admin">Try Again</a>',
        status_code=401,
    )


@app.get("/admin/dashboard", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)
    dashboard_file = BASE_DIR / "templates" / "admin_dashboard.html"
    return dashboard_file.read_text(encoding="utf-8")


@app.get("/admin/logout")
def admin_logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin", status_code=303)


# ============================================================
# UPLOAD PDF TO SUPABASE STORAGE + DATABASE
# ============================================================

@app.post("/admin/upload", response_class=HTMLResponse)
async def upload_certificate(
    request: Request,
    event_name: str = Form(...),
    certificate_file: UploadFile = File(...),
):
    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)

    event_name = event_name.strip()
    if not event_name:
        raise HTTPException(status_code=400, detail="Event name is required")

    if not certificate_file.filename or not certificate_file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    file_content = await certificate_file.read()
    if not file_content.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Invalid PDF file")

    if len(file_content) > 40 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF must be smaller than 40 MB")

    saved_filename = f"{secrets.token_hex(12)}.pdf"
    uploaded_storage_paths = []

    try:
        with tempfile.TemporaryDirectory(prefix="certifind_") as temp_dir:
            temp_root = Path(temp_dir)
            original_path = temp_root / saved_filename
            split_dir = temp_root / "split_certificates"
            original_path.write_bytes(file_content)

            try:
                results = process_certificates(original_path, split_dir)
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not process this PDF: {exc}",
                ) from exc

            storage_bucket.upload(
                saved_filename,
                file_content,
                {"content-type": "application/pdf", "upsert": "false"},
            )
            uploaded_storage_paths.append(saved_filename)

            records = []
            for item in results:
                page_path = Path(item["file"])
                storage_path = f"split_certificates/{page_path.name}"

                storage_bucket.upload(
                    storage_path,
                    page_path.read_bytes(),
                    {"content-type": "application/pdf", "upsert": "false"},
                )
                uploaded_storage_paths.append(storage_path)

                records.append(
                    {
                        "event_name": event_name,
                        "file_name": saved_filename,
                        "certificate_name": item["name"],
                        "page_file_name": storage_path,
                    }
                )

            if not records:
                raise HTTPException(
                    status_code=400,
                    detail="No certificate pages were found in this PDF",
                )

            supabase_client.table("certificates").insert(records).execute()

    except HTTPException:
        if uploaded_storage_paths:
            try:
                storage_bucket.remove(uploaded_storage_paths)
            except Exception:
                pass
        raise
    except Exception as exc:
        if uploaded_storage_paths:
            try:
                storage_bucket.remove(uploaded_storage_paths)
            except Exception:
                pass
        raise HTTPException(
            status_code=500,
            detail=f"Upload failed. Please check Supabase settings: {exc}",
        ) from exc

    return HTMLResponse(
        f"""
        <h2>Certificates Processed Successfully!</h2>
        <p>Event: {event_name}</p>
        <p>Total certificates processed: {len(records)}</p>
        <a href="/admin/dashboard">Back to Dashboard</a>
        """
    )


# ============================================================
# ADMIN CERTIFICATE LIST
# ============================================================

@app.get("/admin/certificates")
def get_certificates(request: Request):
    require_admin(request)
    try:
        response = (
            supabase_client.table("certificates")
            .select("*")
            .order("id", desc=True)
            .execute()
        )
        return response.data or []
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not load certificates: {exc}",
        ) from exc


# ============================================================
# ADMIN DOWNLOAD ORIGINAL PDF
# ============================================================

@app.get("/admin/download/{file_name}")
def download_original_pdf(file_name: str, request: Request):
    require_admin(request)
    if Path(file_name).name != file_name or not file_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid file name")

    try:
        response = (
            supabase_client.table("certificates")
            .select("file_name")
            .eq("file_name", file_name)
            .limit(1)
            .execute()
        )
        if not response.data:
            raise HTTPException(status_code=404, detail="Certificate not found")
        return pdf_response(storage_download(file_name), file_name)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not download original PDF: {exc}",
        ) from exc


# ============================================================
# PUBLIC CERTIFICATE SEARCH
# ============================================================

@app.get("/search")
def search_certificates(name: str = "", event: str = ""):
    name = name.strip()
    event = event.strip()
    if not name or not event:
        return []

    try:
        response = (
            supabase_client.table("certificates")
            .select("id, certificate_name, event_name, page_file_name")
            .ilike("certificate_name", f"%{name}%")
            .ilike("event_name", f"%{event}%")
            .order("certificate_name")
            .limit(50)
            .execute()
        )
        return response.data or []
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Certificate search failed: {exc}",
        ) from exc


# ============================================================
# PUBLIC DOWNLOAD INDIVIDUAL CERTIFICATE
# ============================================================

@app.get("/certificate/download/{certificate_id}")
def download_individual_certificate(certificate_id: int):
    try:
        response = (
            supabase_client.table("certificates")
            .select("page_file_name, certificate_name")
            .eq("id", certificate_id)
            .limit(1)
            .execute()
        )
        if not response.data:
            raise HTTPException(status_code=404, detail="Certificate not found")

        record = response.data[0]
        storage_path = record.get("page_file_name")
        if not storage_path:
            raise HTTPException(status_code=404, detail="Certificate file not found")

        pdf_bytes = storage_download(storage_path)
        certificate_name = safe_download_name(record.get("certificate_name") or "Certificate")
        return pdf_response(pdf_bytes, f"{certificate_name}.pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not download certificate: {exc}",
        ) from exc


# ============================================================
# DELETE UPLOADED PDF + ITS CERTIFICATES
# ============================================================

@app.post("/admin/delete/{file_name}")
def delete_uploaded_pdf(file_name: str, request: Request):
    require_admin(request)
    if Path(file_name).name != file_name or not file_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid file name")

    try:
        response = (
            supabase_client.table("certificates")
            .select("page_file_name")
            .eq("file_name", file_name)
            .execute()
        )
        if not response.data:
            raise HTTPException(status_code=404, detail="Upload not found")

        storage_paths = {file_name}
        for row in response.data:
            page_path = row.get("page_file_name")
            if page_path:
                storage_paths.add(page_path)

        storage_bucket.remove(list(storage_paths))
        (
            supabase_client.table("certificates")
            .delete()
            .eq("file_name", file_name)
            .execute()
        )
        return {"message": "PDF and its certificates deleted successfully"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not delete PDF: {exc}",
        ) from exc
