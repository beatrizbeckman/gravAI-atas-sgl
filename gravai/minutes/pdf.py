"""
PDF of a finished minutes: the job's own .docx converted by LibreOffice, so the
PDF looks exactly like the Word file (the client's own Word file included).

Converted on the first download and kept next to the .docx; later downloads
reuse it. LibreOffice is not a Python package: it has to be installed on the
server (the Docker image has it; on a laptop, install LibreOffice or point
SOFFICE_PATH to soffice).
"""

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from gravai.config import Settings

# Places LibreOffice installs itself when it is not on the PATH.
_KNOWN_PATHS = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
)
# One conversion at a time: each LibreOffice start takes a few hundred MB of memory.
_lock = threading.Lock()


class PdfUnavailable(RuntimeError):
    """LibreOffice is not installed on the server."""


class PdfFailed(RuntimeError):
    """LibreOffice ran but did not produce the PDF."""


def soffice_path() -> str | None:
    configured = Settings().SOFFICE_PATH.strip()
    if configured:
        return configured if os.path.isfile(configured) or shutil.which(configured) else None
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    return next((p for p in _KNOWN_PATHS if os.path.isfile(p)), None)


def pdf_path_for(docx_path: str) -> str:
    return os.path.splitext(docx_path)[0] + ".pdf"


def docx_to_pdf(docx_path: str, timeout: int = 120) -> str:
    """Returns the PDF next to docx_path, converting it if it is missing or older than the .docx."""
    pdf = pdf_path_for(docx_path)
    if os.path.isfile(pdf) and os.path.getmtime(pdf) >= os.path.getmtime(docx_path):
        return pdf
    exe = soffice_path()
    if not exe:
        raise PdfUnavailable(
            "PDF is not available on this server: LibreOffice is not installed (set SOFFICE_PATH to soffice)"
        )
    with _lock, tempfile.TemporaryDirectory(prefix="gravai-lo-") as profile:
        # A throwaway profile: LibreOffice refuses to start when another instance holds the default one.
        cmd = [
            exe,
            f"-env:UserInstallation={Path(profile).as_uri()}",
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            os.path.dirname(os.path.abspath(pdf)),
            docx_path,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise PdfFailed(f"LibreOffice did not finish the PDF in {timeout} s") from exc
    if not os.path.isfile(pdf):
        detail = (proc.stderr or proc.stdout or b"").decode(errors="replace").strip()[-500:]
        raise PdfFailed(f"LibreOffice did not produce the PDF (exit {proc.returncode}): {detail}")
    return pdf
