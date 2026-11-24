import gc
import unittest
import weakref
from unittest.mock import Mock, patch

import worker
import worker_memory


class WorkerMemoryTests(unittest.TestCase):
    def test_collect_before_trim_and_keep_live_objects(self):
        events = []
        live_data = bytearray(b'import data still used by another thread')
        library = Mock()
        library.malloc_trim.side_effect = lambda pad: events.append(('trim', pad))
        with patch.object(worker_memory.gc, 'collect', side_effect=lambda: events.append('collect')), \
             patch.object(worker_memory.sys, 'platform', 'linux'), \
             patch.object(worker_memory.ctypes, 'CDLL', return_value=library):
            worker_memory.release_unused_memory()
        self.assertEqual(events, ['collect', ('trim', 0)])
        self.assertEqual(live_data, b'import data still used by another thread')
        self.assertEqual(library.malloc_trim.argtypes, [worker_memory.ctypes.c_size_t])
        self.assertEqual(library.malloc_trim.restype, worker_memory.ctypes.c_int)

    def test_unsupported_platform_still_collects(self):
        with patch.object(worker_memory.gc, 'collect') as collect, \
             patch.object(worker_memory.sys, 'platform', 'darwin'), \
             patch.object(worker_memory.ctypes, 'CDLL') as library:
            worker_memory.release_unused_memory()
        collect.assert_called_once_with()
        library.assert_not_called()

    def test_missing_allocator_support_is_harmless(self):
        for error in (AttributeError('malloc_trim'), OSError('unavailable')):
            with self.subTest(error=error), \
                 patch.object(worker_memory.sys, 'platform', 'linux'), \
                 patch.object(worker_memory.ctypes, 'CDLL', side_effect=error):
                worker_memory.release_unused_memory()

    def test_cleanup_failure_does_not_escape(self):
        with patch.object(worker_memory.gc, 'collect', side_effect=RuntimeError('cleanup')), \
             self.assertLogs(worker_memory.log, level='WARNING'):
            worker_memory.release_unused_memory()

    def test_import_payload_released_before_cleanup_success_and_failure(self):
        class Payload:
            pass

        for failed in (False, True):
            refs = []
            events = []

            def process(job_id):
                self.assertEqual(job_id, 'job-123')
                payload = Payload()
                refs.append(weakref.ref(payload))
                events.append('import')
                if failed:
                    raise ValueError('import failed')

            def cleanup():
                gc.collect()
                self.assertIsNone(refs[0]())
                events.append('cleanup')

            with self.subTest(failed=failed), \
                 patch.object(worker, 'process_import', side_effect=process) as process_mock, \
                 patch.object(worker, 'release_unused_memory', side_effect=cleanup), \
                 patch('builtins.print'):
                worker.run_import_job('job-123')
            process_mock.assert_called_once_with('job-123')
            self.assertEqual(events, ['import', 'cleanup'])


if __name__ == '__main__':
    unittest.main()
