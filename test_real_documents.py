"""Uploads of real files, from the request to the answer, without a provider key."""

import io
import unittest
import uuid
import zipfile

import pypdf
from docx import Document
from fastapi.testclient import TestClient
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import main


def make_pdf(text: str | None = None, locked: bool = False) -> bytes:
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(300, 300)
    if text:
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    if locked:
        writer.encrypt(uuid.uuid4().hex)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def make_aes_pdf() -> bytes:
    """A PDF encrypted with AES-256. Written by hand: pypdf needs an extra library to make one."""

    def zeros(length: int) -> str:
        return f"<{'00' * length}>"

    return (
        "%PDF-2.0\n"
        "1 0 obj <</Type/Catalog/Pages 2 0 R>> endobj\n"
        "2 0 obj <</Type/Pages/Kids[3 0 R]/Count 1>> endobj\n"
        "3 0 obj <</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]>> endobj\n"
        f"4 0 obj <</Filter/Standard/V 5/R 6/Length 256/P -4/O {zeros(48)}/U {zeros(48)}"
        f"/OE {zeros(32)}/UE {zeros(32)}/Perms {zeros(16)}"
        "/CF<</StdCF<</CFM/AESV3/Length 32/AuthEvent/DocOpen>>>>/StmF/StdCF/StrF/StdCF>> endobj\n"
        f"trailer <</Root 1 0 R/Encrypt 4 0 R/Size 5/ID[{zeros(16)}{zeros(16)}]>>\nstartxref\n0\n%%EOF\n"
    ).encode()


def make_docx(text: str) -> bytes:
    document = Document()
    document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def make_bad_name_zip() -> bytes:
    """A zip that says its entry name is UTF-8 when it is not."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("\u00e9\u00e9.xml", "x")
    return out.getvalue().replace("\u00e9\u00e9".encode(), b"\xff\xff\xff\xff")


class RealDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(main.app, base_url="https://testserver")

    def upload(self, name: str, content: bytes):
        return self.client.post("/upload", files={"file": (name, content, "application/octet-stream")})

    def test_a_pdf_and_a_docx_are_read(self) -> None:
        for name, content in (
            ("warranty.pdf", make_pdf("The warranty lasts 24 months.")),
            ("warranty.docx", make_docx("The warranty lasts 24 months.")),
        ):
            with self.subTest(name):
                response = self.upload(name, content)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["chunks_created"], 1)

    def test_a_file_that_cannot_be_used_says_why(self) -> None:
        for name, content, reason in (
            ("broken.pdf", b"%PDF-1.7 nonsense", "damaged"),
            ("empty.pdf", b"", "damaged"),
            ("locked.pdf", make_pdf("private", locked=True), "locked"),
            ("aes.pdf", make_aes_pdf(), "encryption"),
            ("certificate.pdf", make_aes_pdf().replace(b"/Standard", b"/Adobe.PubSec"), "encryption"),
            ("bad-offset.pdf", make_pdf("x").replace(b"trailer\n<<", b"trailer\n<<\n/Prev -1"), "damaged"),
            ("broken.docx", b"not a zip", "damaged"),
            ("bad-name.docx", make_bad_name_zip(), "damaged"),
            ("scan.pdf", make_pdf(), "No text"),
            ("blank.txt", b"  \n", "No text"),
        ):
            with self.subTest(name):
                response = self.upload(name, content)
                self.assertEqual(response.status_code, 422)
                self.assertIn(reason, response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
