"""Decode workspace images and render individual PDF pages for vision requests."""

import base64
import io
import math
from threading import RLock

from agent_runtime.infra.documents import DocumentValidationError


# PDFium shares process-wide state, including across different PDF documents.
_pdf_lock = RLock()


def pdf_page_count(raw: bytes) -> int:
    import pypdfium2 as pdfium

    with _pdf_lock, pdfium.PdfDocument(raw) as document:
        return len(document)


def image_data_url(raw: bytes, *, page: int | None = None) -> str:
    from PIL import Image, ImageOps

    if page is None:
        with Image.open(io.BytesIO(raw)) as source:
            if source.width * source.height > 40_000_000:
                raise DocumentValidationError("image_too_large", "图片像素超过上限")
            source.thumbnail((1536, 1536))
            oriented = ImageOps.exif_transpose(source)
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = oriented.convert("RGB")
    else:
        import pypdfium2 as pdfium

        with _pdf_lock, pdfium.PdfDocument(raw) as document:
            if not 1 <= page <= len(document):
                raise DocumentValidationError("invalid_page", "PDF 页码超出范围")
            pdf_page = document[page - 1]
            try:
                largest = max(pdf_page.get_size())
                if not math.isfinite(largest) or largest <= 0:
                    raise DocumentValidationError("invalid_page", "PDF 页面尺寸无效")
                bitmap = pdf_page.render(scale=min(2, 1536 / largest))
                try:
                    image = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            finally:
                pdf_page.close()
    output = io.BytesIO()
    mime, format_name = ("image/jpeg", "JPEG") if page is None else ("image/png", "PNG")
    image.save(output, format=format_name)
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:{mime};base64,{encoded}"
