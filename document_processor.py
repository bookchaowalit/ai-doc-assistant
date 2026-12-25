"""
Document Processor — Extract text from PDFs and DOCX, chunk into segments
"""

import io
import re
import zipfile
import zlib

import pypdf
from docx import Document
from pypdf.errors import DependencyError, FileNotDecryptedError


class UnreadableDocument(ValueError):
    """The document cannot be used; the message is fixed text that is safe to show to the user"""


# A DOCX is a zip: a 108 KB file measured here unpacked to 31 MB of XML and took 640 MB to parse.
# Every entry counts, because a file name does not say whether python-docx will parse it as XML.
MAX_DOCX_UNPACKED_BYTES = 10 * 1024 * 1024


def _bounded_docx(file_path: str) -> io.BytesIO:
    """Copy the DOCX with only the bytes counted here. Sizes and checksums written in the file can lie,
    and python-docx unpacks an entry in one go, so it must never see the original."""
    total = 0
    copy = io.BytesIO()
    with zipfile.ZipFile(file_path) as archive, zipfile.ZipFile(copy, "w") as clean:
        for info in archive.infolist():
            # The only two methods a DOCX may use; zipfile cannot unpack the others in small pieces.
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError("Unsupported compression in DOCX")
            data = bytearray()
            with archive.open(info) as entry:
                while piece := entry.read(64 * 1024):
                    total += len(piece)
                    if total > MAX_DOCX_UNPACKED_BYTES:
                        raise ValueError("DOCX content exceeds the unpacked size limit")
                    data += piece
            clean.writestr(info.filename, bytes(data))
    copy.seek(0)
    return copy


class DocumentProcessor:
    """Process documents: extract text and chunk into segments"""

    def __init__(self, chunk_size: int = 500, chunk_overlap: int = 50):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def process(self, file_path: str, filename: str) -> dict:
        """Process a document file and return chunks"""
        # Extract text based on file type
        if filename.lower().endswith(".pdf"):
            text = self._extract_pdf(file_path)
        elif filename.lower().endswith(".docx"):
            text = self._extract_docx(file_path)
        elif filename.lower().endswith(".txt"):
            with open(file_path, encoding="utf-8") as f:
                text = f.read()
        else:
            raise ValueError(f"Unsupported file type: {filename}")

        # A scan or an empty file would otherwise look like a success that can answer nothing.
        if not text.strip():
            raise UnreadableDocument("No text was found in the document. Scanned pages are not supported.")

        # Chunk the text
        chunks = self._chunk_text(text, filename)

        return {
            "filename": filename,
            "text": text,
            "chunks": chunks,
            "total_chunks": len(chunks),
        }

    def _extract_pdf(self, file_path: str) -> str:
        """Extract text from PDF"""
        text = ""
        with open(file_path, "rb") as f:
            content = io.BytesIO(f.read())  # after this, an OSError comes from the PDF and not from the disk
        try:
            for page in pypdf.PdfReader(content).pages:
                text += page.extract_text() + "\n"
        except FileNotDecryptedError as exc:
            raise UnreadableDocument("The PDF is locked") from exc
        except (DependencyError, NotImplementedError) as exc:  # AES needs a library this service does not carry
            raise UnreadableDocument(
                "The PDF uses encryption or a format that is not supported. Save a copy without encryption and try again."
            ) from exc
        except MemoryError:
            raise
        except Exception as exc:  # pypdf raises many types (KeyError, TypeError, ...) for a broken structure
            raise UnreadableDocument("The PDF is damaged or is not a PDF") from exc
        return text

    def _extract_docx(self, file_path: str) -> str:
        """Extract text from DOCX"""
        try:
            bounded = _bounded_docx(file_path)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, UnicodeDecodeError) as exc:
            # RuntimeError: encrypted. UnicodeDecodeError: a broken entry name
            raise UnreadableDocument("The DOCX is damaged or is not a DOCX") from exc
        try:
            text = ""
            for paragraph in Document(bounded).paragraphs:  # read lazily: a missing body fails here
                text += paragraph.text + "\n"
            return text
        except MemoryError:
            raise
        except Exception as exc:  # python-docx raises many types for a readable zip that is not a DOCX
            raise UnreadableDocument("The DOCX is damaged or is not a DOCX") from exc

    def _chunk_text(self, text: str, filename: str) -> list[dict]:
        """Split text into overlapping chunks"""
        # Clean text
        text = re.sub(r"\s+", " ", text).strip()

        # Split into chunks
        chunks = []
        start = 0
        chunk_id = 0

        while start < len(text):
            end = start + self.chunk_size

            # Try to break at sentence boundary
            if end < len(text):
                # Look for sentence ending in the last 100 chars
                last_sentence = text[max(start, end - 100) : end]
                for punct in [". ", "? ", "! ", "\n"]:
                    pos = last_sentence.rfind(punct)
                    if pos > 0:
                        end = max(start, end - 100) + pos + 1
                        break

            chunk_text = text[start:end].strip()

            if chunk_text:
                chunks.append(
                    {
                        "id": f"{filename}_chunk_{chunk_id}",
                        "text": chunk_text,
                        "metadata": {
                            "source": filename,
                            "chunk_id": chunk_id,
                            "start_char": start,
                            "end_char": end,
                        },
                    }
                )
                chunk_id += 1

            # Move to next chunk with overlap
            start = end - self.chunk_overlap

        return chunks
