"""Independent EZPL/Q pixel and payload check. Does not submit a print job.

Optional tester-only dependencies: zxing-cpp and Pillow. Neither is needed by
the Dotmark release. On Windows use its font engine, not Qt's offscreen plugin:
the latter can substitute identical boxes for every letter.
"""
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import ExitStack
from importlib.util import find_spec

APP = Path(__file__).resolve().parents[1]
PAYLOAD = '010460123456789321QA<:._!a123\x1d91ABCD\x1d927rQ/9+S'
SAMPLE = 'Ёжик, съешь ещё этих мягких французских булок! № 17, 48-й.'


def decode_pattern_job(raw, size):
    """Parse Q's explicit payload length (bytes can contain CR, E or Q)."""
    from PIL import Image, ImageOps
    pos = raw.index(b'^L') + 2
    assert b'^P2' in raw[:pos] and raw[pos:pos + 1] in (b'\r', b'\n')
    while raw[pos:pos + 1] in (b'\r', b'\n'):
        pos += 1
    page = Image.new('L', size, 255)
    rows = set()
    while raw[pos:pos + 1] == b'Q':
        header = re.match(rb'Q(\d+),(\d+),(\d+),(\d+)(?:\r\n|\r|\n)', raw[pos:])
        assert header, ('invalid GoDEX pattern', pos)
        x, y, width, height = map(int, header.groups())
        pos += header.end()
        data = raw[pos:pos + width * height]
        assert len(data) == width * height and 0 < height
        assert x + width * 8 <= size[0] + 7 and y + height <= size[1]
        pos += len(data)
        bitmap = ImageOps.invert(Image.frombytes('1', (width * 8, height), data).convert('L'))
        page.paste(bitmap, (x, y))
        assert y not in rows
        rows.add(y)
        assert raw[pos:pos + 1] in (b'\r', b'\n')
        while raw[pos:pos + 1] in (b'\r', b'\n'):
            pos += 1
    assert raw[pos:].strip() == b'E' and rows
    return page


def exercise():
    from PIL import Image, ImageChops
    import zxingcpp
    from PySide6.QtCore import QBuffer, QIODevice, Qt
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    sys.path.insert(0, str(APP))
    import printer
    from barcode import render_datamatrix_image
    app = QApplication([])

    def as_pil(qimage):
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        assert qimage.save(buffer, 'PNG')
        return Image.open(io.BytesIO(bytes(buffer.data()))).convert('L')

    def verify_payload(image):
        decoded = zxingcpp.read_barcode(image, formats=zxingcpp.BarcodeFormat.DataMatrix)
        assert decoded and decoded.bytes == PAYLOAD.encode('ascii')
        assert decoded.symbology_identifier == ']d2'

    with ExitStack() as guard:
        for method in ('_send_raw_bytes_to_printer', '_print_sections_via_windows_gdi'):
            guard.enter_context(patch.object(printer, method, side_effect=AssertionError('Never send to a device')))
        for dpi in (203, 300):
            def dots(mm):
                return round(mm * dpi / 25.4)
            for mm in (10, 20, 13.7):
                section = {
                    'w': 80, 'h': 50, 'dpi': dpi,
                    'fields': [
                        {'name': 'dataMatrix', 'size': mm, 'label': 'DM', 'x': dots(2), 'y': dots(2)},
                        {'name': 'static_text', 'static_text': True, 'label': SAMPLE, 'x': dots(2),
                         'y': dots(25), 'width': dots(75), 'height': dots(21), 'font_size': 10},
                    ],
                }
                src = printer.render_template_section_to_qimage(PAYLOAD, section, {})
                grayscale = as_pil(src)
                spot = (dots(2), dots(2), dots(2) + dots(mm), dots(2) + dots(mm))
                reference = as_pil(render_datamatrix_image(PAYLOAD, size=dots(mm)))
                assert not ImageChops.difference(grayscale.crop(spot), reference).getbbox()
                packed = printer.build_ezpl_from_template(PAYLOAD, section, {}, copies=2)
                assert SAMPLE.encode('utf-8') not in packed
                actual = decode_pattern_job(packed, grayscale.size)
                verify_payload(actual)
                monochrome = as_pil(src.convertToFormat(QImage.Format_Mono, Qt.ThresholdDither | Qt.AvoidDither))
                assert not ImageChops.difference(actual, monochrome).getbbox()
                section['fields'][1]['label'] = SAMPLE.replace('Ё', 'Б').replace('ё', 'б')
                changed = decode_pattern_job(printer.build_ezpl_from_template(PAYLOAD, section, {}, copies=2),
                                             grayscale.size)
                delta = ImageChops.difference(changed, actual)
                assert delta.getbbox() and not delta.crop(spot).getbbox(), 'different letters must render differently'
                for angle in (90, 180, 270):
                    section['fields'][0]['rotation'] = angle
                    rotated = decode_pattern_job(printer.build_ezpl_from_template(PAYLOAD, section, {}, copies=2),
                                                 grayscale.size)
                    verify_payload(rotated)
                    transform = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                                 270: Image.Transpose.ROTATE_90}[angle]
                    assert not ImageChops.difference(reference.transpose(transform), rotated.crop(spot)).getbbox()
    app.quit()


class GodexRaster(unittest.TestCase):
    @unittest.skipUnless(find_spec('PIL') and find_spec('zxingcpp'), 'optional QA-only Pillow/zxing-cpp not installed')
    def test_rendered_glyphs_and_exact_gs1_bytes(self):
        with tempfile.TemporaryDirectory(prefix='dotmark-ezpl-qa-') as temp:
            env = dict(os.environ, APPDATA=temp, LOCALAPPDATA=temp, QT_QPA_PLATFORM='windows' if os.name == 'nt' else 'offscreen',
                       PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
            proc = subprocess.run([sys.executable, '-B', __file__, '--render'], cwd=temp, env=env,
                                  capture_output=True, timeout=45, encoding='utf-8', errors='replace')
            self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr[-4500:])


if __name__ == '__main__':
    if sys.argv[1:] == ['--render']:
        exercise()
    else:
        unittest.main()
