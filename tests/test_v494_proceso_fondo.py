# -*- coding: utf-8 -*-
"""v4.94: el proceso corre en segundo plano y se retoma por ?job= al recargar."""
import io
import os
import tempfile
import time
import unittest

from openpyxl import Workbook
from streamlit.testing.v1 import AppTest

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app.py')


class TestProcesoEnFondo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.csv = os.path.join(cls.tmp, 'map.csv')
        with open(cls.csv, 'w', encoding='utf-8') as f:
            f.write('medio,region\nel tiempo,Nacional\n')
        wb = Workbook()
        ws = wb.active
        ws.append(['ID', 'TITULAR', 'RESUMEN'])
        for i in range(3):
            ws.append([str(i), 'UNAL abre doctorado %d' % i, 'La Universidad Nacional abrió un doctorado %d.' % i])
        b = io.BytesIO()
        wb.save(b)
        cls.blob = b.getvalue()

    def _app(self):
        at = AppTest.from_file(APP, default_timeout=120)
        at.secrets['APP_PASSWORD'] = 'p'
        at.secrets['OPENAI_API_KEY'] = 'sk-dummy'
        at.secrets['REGIONES_CSV_URL'] = self.csv
        at.secrets['INTERNET_CSV_URL'] = self.csv
        at.session_state['password_correct'] = True
        return at

    def test_recargar_retoma_el_resultado(self):
        at = self._app().run()
        [f for f in at.file_uploader if f.key == 'f2_columnas'][0].upload('d.xlsx', self.blob).run()
        at.checkbox(key='enable_ai_custom').uncheck().run()
        [b for b in at.button if b.key == 'btn_custom'][0].click().run()
        job = at.query_params.get('job')
        self.assertTrue(job)
        # Página recargada: sesión nueva con el mismo ?job=.
        at2 = self._app()
        at2.query_params['job'] = job[0] if isinstance(job, list) else job
        for _ in range(60):
            time.sleep(0.5)
            at2.run()
            if 'processing_complete' in at2.session_state and at2.session_state['processing_complete']:
                break
        self.assertFalse(at2.exception)
        self.assertTrue(at2.session_state['processing_complete'])
        self.assertEqual(at2.session_state['total_rows'], 3)
        self.assertNotIn('job', dict(at2.query_params))


if __name__ == '__main__':
    unittest.main()
