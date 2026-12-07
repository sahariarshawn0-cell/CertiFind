
import os
import secrets
import sqlite3
import re

from pathlib import Path
from PIL import Image

import pytesseract
import pymupdf as fitz

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from starlette.middleware.sessions import SessionMiddleware


# ==============================
# BASIC SETTINGS
# ==============================

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_PATH = BASE_DIR / "certifind.db"

pytesseract.pytesseract.tesseract_cmd = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe"
)

load_dotenv(BASE_DIR / ".env")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SECRET_KEY = os.getenv("SECRET_KEY", "")

if not ADMIN_USERNAME or not ADMIN_PASSWORD or not SECRET_KEY:
    raise RuntimeError("Admin credentials or SECRET_KEY missing from .env")


app = FastAPI(title="CertiFind")


# ==============================
# OCR FUNCTION
# ==============================

def extract_text_from_pdf(pdf_path):
    extracted_text = ""

    pdf_document = fitz.open(pdf_path)

    try:
        for page in pdf_document:
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))

            image = Image.frombytes(
                "RGB",
                [pix.width, pix.height],
                pix.samples
            )

            page_text = pytesseract.image_to_string(image)
            extracted_text += page_text + "\n"

    finally:
        pdf_document.close()

    return extracted_text


# ==============================
# SPLIT PDF INTO PAGES
# ==============================

def split_pdf_into_pages(pdf_path, output_folder):

    pdf_document = fitz.open(pdf_path)

    output_folder = Path(output_folder)
    output_folder.mkdir(parents=True, exist_ok=True)

    source_name = Path(pdf_path).stem
    saved_files = []

    try:
        for page_number in range(len(pdf_document)):

            single_page = fitz.open()

            single_page.insert_pdf(
                pdf_document,
                from_page=page_number,
                to_page=page_number
            )

            output_path = output_folder / (
                f"{source_name}_page_{page_number + 1}.pdf"
            )

            single_page.save(output_path)
            single_page.close()

            saved_files.append(str(output_path))

    finally:
        pdf_document.close()

    return saved_files


# ==============================
# EXTRACT CERTIFICATE NAME
# ==============================

def extract_certificate_name(text):

    match = re.search(
        r"This Certificate is awarded to\s*([\s\S]*?)(?:\n|$)",
        text,
        re.IGNORECASE
    )

    if match:
        name = match.group(1).strip()

        if name:
            return name

    return "Unknown"


# ==============================
# PROCESS CERTIFICATES
# ==============================

def process_certificates(pdf_path, output_folder):

    page_files = split_pdf_into_pages(
        pdf_path,
        output_folder
    )

    results = []

    for page_file in page_files:

        text = extract_text_from_pdf(page_file)
        name = extract_certificate_name(text)

        results.append({
            "name": name,
            "file": page_file
        })

    return results

def save_certificates_to_database(event_name, results):
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()

    for item in results:
        cursor.execute(
            """
            INSERT INTO certificates
            (event_name, file_name, certificate_name, page_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (
                event_name,
                item["file"],
                item["name"],
                Path(item["file"]).name
            )
        )

    conn.commit()
    conn.close()


# ==============================
# DATABASE
# ==============================

def init_database():

    connection = sqlite3.connect(DATABASE_PATH)
    cursor = connection.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS certificates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_name TEXT NOT NULL,
            file_name TEXT NOT NULL,
            certificate_name TEXT,
            page_file_name TEXT,
            uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Update an older database safely
    cursor.execute("PRAGMA table_info(certificates)")
    existing_columns = [
        column[1] for column in cursor.fetchall()
    ]

    if "certificate_name" not in existing_columns:
        cursor.execute(
            "ALTER TABLE certificates ADD COLUMN certificate_name TEXT"
        )

    if "page_file_name" not in existing_columns:
        cursor.execute(
            "ALTER TABLE certificates ADD COLUMN page_file_name TEXT"
        )

    connection.commit()
    connection.close()


init_database()


# ==============================
# ADMIN SESSION
# ==============================

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax",
    https_only=False
)


# ==============================
# HOME PAGE
# ==============================

@app.get("/", response_class=HTMLResponse)
def home():

    return (
        BASE_DIR / "templates" / "index.html"
    ).read_text(encoding="utf-8")


# ==============================
# ADMIN LOGIN PAGE
# ==============================

@app.get("/admin", response_class=HTMLResponse)
def admin_login():

    return (
        BASE_DIR / "templates" / "admin_login.html"
    ).read_text(encoding="utf-8")


# ==============================
# ADMIN LOGIN
# ==============================

@app.post("/admin/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...)
):

    username_ok = secrets.compare_digest(
        username,
        ADMIN_USERNAME
    )

    password_ok = secrets.compare_digest(
        password,
        ADMIN_PASSWORD
    )

    if username_ok and password_ok:

        request.session.clear()
        request.session["admin"] = True

        return RedirectResponse(
            "/admin/dashboard",
            status_code=303
        )

    return HTMLResponse(
        "<h2>Invalid Username or Password</h2>"
        '<a href="/admin">Try Again</a>',
        status_code=401
    )


# ==============================
# ADMIN DASHBOARD
# ==============================

@app.get("/admin/dashboard", response_class=HTMLResponse)
def admin_dashboard(request: Request):

    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)

    dashboard_file = (
        BASE_DIR / "templates" / "admin_dashboard.html"
    )

    return dashboard_file.read_text(encoding="utf-8")


# ==============================
# ADMIN LOGOUT
# ==============================

@app.get("/admin/logout")
def admin_logout(request: Request):

    request.session.clear()

    return RedirectResponse(
        "/admin",
        status_code=303
    )


# ==============================
# UPLOAD PDF
# ==============================


@app.post("/admin/upload", response_class=HTMLResponse)
async def upload_certificate(
    request: Request,
    event_name: str = Form(...),
    certificate_file: UploadFile = File(...)
):
    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)

    if not event_name.strip():
        raise HTTPException(status_code=400, detail="Event name is required")

    if not certificate_file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    file_content = await certificate_file.read()

    if not file_content.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Invalid PDF file")

    upload_dir = BASE_DIR / "uploads"
    upload_dir.mkdir(exist_ok=True)

    saved_filename = secrets.token_hex(8) + ".pdf"
    file_path = upload_dir / saved_filename
    file_path.write_bytes(file_content)

    # Split PDF pages and extract certificate names using OCR
    split_dir = upload_dir / "split_certificates"
    split_dir.mkdir(exist_ok=True)

    results = process_certificates(file_path, split_dir)

    # Save each certificate record in the database
    connection = sqlite3.connect(DATABASE_PATH)
    cursor = connection.cursor()

    for item in results:
        cursor.execute(
            """
            INSERT INTO certificates
            (event_name, file_name, certificate_name, page_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (
                event_name.strip(),
                saved_filename,
                item["name"],
                Path(item["file"]).name
            )
        )

    connection.commit()
    connection.close()

    return HTMLResponse(
        f"""
        <h2>Certificates Processed Successfully!</h2>
        <p>Event: {event_name}</p>
        <p>Total certificates processed: {len(results)}</p>
        <a href="/admin/dashboard">Back to Dashboard</a>
        """
    )

# ==============================
# CERTIFICATE LIST
# ==============================

@app.get("/admin/certificates")
def get_certificates(request: Request):

    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)

    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row

    cursor = connection.cursor()

    cursor.execute(
        "SELECT * FROM certificates ORDER BY id DESC"
    )

    certificates = [
        dict(row) for row in cursor.fetchall()
    ]

    connection.close()

    return certificates


# ==============================
# DOWNLOAD ORIGINAL PDF
# ==============================

@app.get("/admin/download/{file_name}")
def download_certificate(
    file_name: str,
    request: Request
):

    if not request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)

    connection = sqlite3.connect(DATABASE_PATH)
    cursor = connection.cursor()

    cursor.execute(
        "SELECT file_name FROM certificates WHERE file_name = ?",
        (file_name,)
    )

    result = cursor.fetchone()
    connection.close()

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Certificate not found"
        )

    file_path = BASE_DIR / "uploads" / file_name

    if not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="PDF file not found"
        )

    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=file_name
    )

# ==============================
# PUBLIC CERTIFICATE SEARCH
# ==============================

@app.get("/search")
def search_certificates(name: str = "", event: str = ""):

    if not name.strip() or not event.strip():
        return []

    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    cursor = connection.cursor()

    cursor.execute(
        """
        SELECT id, certificate_name, event_name, page_file_name
        FROM certificates
        WHERE certificate_name LIKE ?
        AND event_name LIKE ?
        AND page_file_name IS NOT NULL
        ORDER BY certificate_name ASC
        LIMIT 50
        """,
        (f"%{name.strip()}%", f"%{event.strip()}%")
    )

    results = [dict(row) for row in cursor.fetchall()]

    connection.close()

    return results

# ==============================
# PUBLIC CERTIFICATE DOWNLOAD
# ==============================

@app.get("/certificate/download/{certificate_id}")
def download_individual_certificate(certificate_id: int):

    connection = sqlite3.connect(DATABASE_PATH)
    cursor = connection.cursor()

    cursor.execute(
        """
        SELECT page_file_name, certificate_name
        FROM certificates
        WHERE id = ?
        """,
        (certificate_id,)
    )

    result = cursor.fetchone()
    connection.close()

    if result is None or not result[0]:
        raise HTTPException(
            status_code=404,
            detail="Certificate not found"
        )

    file_name = Path(result[0]).name
    certificate_name = result[1] or "Certificate"

    # Clean the name for a safe PDF filename
    safe_name = re.sub(
        r'[\\/:*?"<>|]',
        "",
        certificate_name
    ).strip()

    if not safe_name:
        safe_name = "Certificate"

    file_path = BASE_DIR / "uploads" / "split_certificates" / file_name

    if not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Certificate PDF not found"
        )

    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=f"{safe_name}.pdf"
    )

# ==============================
# DELETE UPLOADED PDF
# ==============================

@app.post("/admin/delete/{file_name}")
def delete_uploaded_pdf(file_name: str, request: Request):

    # Check admin login
    if not request.session.get("admin"):
        raise HTTPException(
            status_code=401,
            detail="Admin login required"
        )

    # Prevent unsafe file paths
    if Path(file_name).name != file_name or not file_name.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail="Invalid file name"
        )

    connection = sqlite3.connect(DATABASE_PATH)
    cursor = connection.cursor()

    # Find all individual certificate files
    cursor.execute(
        """
        SELECT DISTINCT page_file_name
        FROM certificates
        WHERE file_name = ?
        """,
        (file_name,)
    )

    results = cursor.fetchall()

    if not results:
        connection.close()
        raise HTTPException(
            status_code=404,
            detail="Upload not found"
        )

    # Delete database records
    cursor.execute(
        "DELETE FROM certificates WHERE file_name = ?",
        (file_name,)
    )

    connection.commit()
    connection.close()

    # Delete original uploaded PDF
    original_path = BASE_DIR / "uploads" / file_name

    if original_path.is_file():
        original_path.unlink()

    # Delete individual certificate PDFs
    split_dir = BASE_DIR / "uploads" / "split_certificates"

    for row in results:
        if row[0]:
            page_name = Path(row[0]).name
            page_path = split_dir / page_name

            if page_path.is_file():
                page_path.unlink()

    return {
        "message": "PDF and its certificates deleted successfully"
    }