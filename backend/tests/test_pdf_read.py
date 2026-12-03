"""PDF page order, pagination, and page images on text-mode model requests."""

from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from agent_runtime.framework.core.contracts import AuthScope, ExecutionContext
from agent_runtime.framework.core.model_step import tool_result_to_message
from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
from agent_runtime.framework.tools.registry import ToolRegistry
from agent_runtime.infra.documents import extract_pdf_text
from agent_runtime.infra.llm.provider import OpenAICompatibleProvider


def fixture_pdf():
    writer = PdfWriter()
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                             NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    for _ in range(3):
        page = writer.add_blank_page(320, 320)
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
        stream = DecodedStreamObject()
        # Paint the technical detail last, at its visual position under the project.
        stream.set_data(b'1 0 0 rg 20 25 32 32 re f 0 g\n'
                        b'BT /F1 14 Tf 20 280 Td (Project) Tj ET\n'
                        b'BT /F1 14 Tf 20 100 Td (Strengths) Tj ET\n'
                        b'BT /F1 14 Tf 20 80 Td (Teamwork) Tj ET\n'
                        b'BT /F1 14 Tf 20 250 Td (Kafka pipelines) Tj ET\n')
        page[NameObject('/Contents')] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class TestPdfRead(unittest.IsolatedAsyncioTestCase):
    def test_transparent_black_text_survives_vision_conversion(self):
        import base64
        from PIL import Image, ImageDraw
        from agent_runtime.infra.vision import image_data_url

        png = Image.new("RGBA", (96, 32), (0, 0, 0, 0))
        ImageDraw.Draw(png).text((5, 5), "Report", fill=(0, 0, 0, 255))
        raw = BytesIO()
        png.save(raw, format="PNG")
        encoded = image_data_url(raw.getvalue()).split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as actual:
            lo, hi = actual.convert("L").getextrema()
            self.assertLess(lo, 40)
            self.assertGreater(hi, 245)

    async def test_text_and_default_reads_send_matching_page_images(self):
        raw = fixture_pdf()
        plain = PdfReader(BytesIO(raw)).pages[0].extract_text()
        self.assertLess(plain.index('Strengths'), plain.index('Kafka'))
        text = extract_pdf_text(raw)
        self.assertLess(text.index('Kafka'), text.index('Strengths'))
        record = SimpleNamespace(content_type='application/pdf', version=1, sha256='version1')
        store = Mock()
        store.read_workspace_file.return_value = text, record, None
        store.read_workspace_bytes.return_value = raw, record, None
        ctx = ExecutionContext(thread_id='thread', request_id='request', trace_id='trace',
                               auth_scope=AuthScope('user'))
        registry = ToolRegistry()
        register_immutable_builtin_tools(registry, store)
        read = registry.get('read').handler
        provider = OpenAICompatibleProvider(None, None, store=store)
        path = 'uploads/layout.pdf'
        for args, pages in [({}, [1, 2]), ({'mode': 'text'}, [1, 2]),
                            ({'offset': text.index('[Page 3/3]')}, [3]),
                            ({'mode': 'text', 'page': 2}, [2])]:
            result = await read({'path': path, **args}, ctx)
            self.assertEqual([ref['page'] for ref in result.metadata['visuals']], pages)
            if pages == [1, 2]:
                self.assertIn(f"next_offset={text.index('[Page 3/3]')}", result.content)
            wire = await provider._wire_messages([tool_result_to_message(result)], ctx)
            self.assertEqual(wire[-1]['role'], 'user')
            images = [b for b in wire[-1]['content'] if b['type'] == 'image_url']
            self.assertEqual(len(images), len(pages))
            self.assertTrue(all(b['image_url']['url'].startswith('data:image/png;base64,') for b in images))
