"""Generate SYNTHETIC sample documents (no real PHI) for demos and tests.

  python scripts/make_samples.py            -> samples/*.pdf
Needs reportlab (dev dependency) for the born-digital PDFs; Pillow+pypdfium2 for the scanned variant.
"""
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parent.parent / "samples"

CLINICAL = [
    ("Riverside Family Clinic - Progress Note", 16),
    ("Patient Name: Maria L. Hernandez", 11),
    ("DOB: 03/14/1962        MRN: 00482913", 11),
    ("Date of Encounter: 09/18/2025", 11),
    ("Provider: Dr. Samuel Okafor, MD", 11),
    ("", 11),
    ("Chief Complaint: Persistent cough and shortness of breath for two weeks.", 11),
    ("Vitals: BP 148/92 mmHg, HR 88 bpm, Temp 99.1 F, SpO2 94%", 11),
    ("Allergies: Penicillin (rash), Sulfa drugs", 11),
    ("Assessment:", 12),
    ("1. Community acquired pneumonia (ICD-10 J18.9)", 11),
    ("2. Essential hypertension (ICD-10 I10)", 11),
    ("Medications:", 12),
    ("Azithromycin 250 mg oral once daily for 5 days", 11),
    ("Lisinopril 10 mg oral once daily", 11),
    ("Plan: Chest X-ray ordered. Follow up in 7 days. Return to ED if breathing worsens.", 11),
]

ACORD = [
    ("CERTIFICATE OF LIABILITY INSURANCE (ACORD 25)", 15),
    ("DATE (MM/DD/YYYY): 01/05/2025", 10),
    ("PRODUCER: Summit Risk Partners LLC, 410 Market Street, Austin TX 78701", 10),
    ("INSURED: Lone Star Mechanical Contractors Inc.", 10),
    ("INSURED ADDRESS: 88 Industrial Way, Round Rock TX 78664", 10),
    ("INSURER A: Hartwell Casualty Company", 10),
    ("COVERAGES", 12),
    ("Commercial General Liability   Policy Number: GL-7740291", 10),
    ("Policy Effective: 01/01/2025   Policy Expiration: 01/01/2026", 10),
    ("EACH OCCURRENCE $1,000,000", 10),
    ("GENERAL AGGREGATE $2,000,000", 10),
    ("CERTIFICATE HOLDER: Northgate Development Group", 10),
    ("DESCRIPTION OF OPERATIONS: HVAC installation at 200 Northgate Blvd.", 10),
]

RESUME = [
    ("Priya Raman", 18),
    ("priya.raman@example.com | +1 415 555 0142 | Seattle, WA", 10),
    ("Summary: Data engineer with 6 years of experience building ETL pipelines.", 10),
    ("Skills: Python, SQL, Airflow, dbt, PostgreSQL", 10),
    ("Experience", 13),
    ("Senior Data Engineer, Nimbus Analytics (Mar 2022 - Present)", 10),
    ("Built streaming ingestion on Kafka processing 2M events per day.", 10),
    ("Data Engineer, Brightpath Health (Jun 2019 - Feb 2022)", 10),
    ("Migrated reporting warehouse from MySQL to PostgreSQL.", 10),
    ("Education", 13),
    ("B.S. Computer Science, University of Washington, 2019", 10),
]


def write_pdf(name: str, rows: list[tuple[str, int]]) -> Path:
    OUT.mkdir(exist_ok=True)
    path = OUT / name
    c = canvas.Canvas(str(path), pagesize=letter)
    y = 740
    for text, size in rows:
        c.setFont("Helvetica-Bold" if size >= 12 else "Helvetica", size)
        c.drawString(56, y, text)
        y -= size + 11
    c.save()
    return path


def rasterize(src: Path, dst: Path) -> None:
    """Turn a born-digital PDF into an image-only PDF so the OCR path is exercised."""
    import pypdfium2 as pdfium
    img = pdfium.PdfDocument(str(src))[0].render(scale=3).to_pil().convert("L")
    img.save(dst, "PDF", resolution=216)


if __name__ == "__main__":
    p = write_pdf("clinical_note.pdf", CLINICAL)
    write_pdf("acord_25_certificate.pdf", ACORD)
    write_pdf("resume.pdf", RESUME)
    rasterize(p, OUT / "clinical_note_scanned.pdf")
    print("wrote", *sorted(x.name for x in OUT.glob("*.pdf")))
