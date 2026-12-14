import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from peach import video_exports
from peach.ffmpeg import FFmpegResolver
from peach.user_messages import UserValueError
from peach.web_state import WebContract
from support.ledger import fresh_ledger


class VideoExportsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.source = root / 'original.mp4'
        self.source.write_bytes(b'original-movie')
        self.downloads = root / 'Downloads'
        self.downloads.mkdir()
        self.contract = WebContract(fresh_ledger(root), follow_state_root=root / 'state')
        with self.contract.write_transaction() as connection:
            connection.execute(
                "INSERT INTO asset(id,location,path,name,medium,vcodec,hash,hash_kind) "
                "VALUES(1,'local',?,'original.mp4','video','h264','old','sha1')",
                (r'R:\Movies\original.mp4',))
        engine = SimpleNamespace(asset=lambda asset_id: asset_id, filesystem=SimpleNamespace(
            located=lambda _asset: (self.source, self.source.stat())))
        resolver = SimpleNamespace(ffprobe=lambda: SimpleNamespace(path=Path('ffprobe')))
        self.service = video_exports.VideoExports(self.contract, engine, resolver,
                                                  can_write=lambda: True, downloads=self.downloads)

    def test_resolution_limits_preserve_portrait_and_small_sources(self):
        self.assertEqual(video_exports.output_size(1080, 1920, 'auto'), ('1080', 1080, 1920))
        self.assertEqual(video_exports.output_size(2560, 1440, 'auto'), ('2160', 2560, 1440))
        self.assertEqual(video_exports.output_size(3840, 2160, '1080'), ('1080', 1920, 1080))
        self.assertEqual(video_exports.output_size(1280, 720, '2160'), ('2160', 1280, 720))

    def test_progress_reads_split_records_and_muxing(self):
        advance = mock.Mock()
        reader = video_exports.ProgressReader(advance)
        reader.feed(b'Version: {}\nProgr')
        reader.feed(b'ess: {"State":"WORKING","Working":{"Progress":0.25,')
        reader.feed(b'"RateAvg":310,"ETASeconds":12}}\nProgress: {"State":"MUXING"}\n')
        self.assertEqual(advance.call_args_list, [
            mock.call(phase='encoding', progress=25, fps=310, eta=12),
            mock.call(phase='muxing', progress=None, eta=None),
        ])

    def export(self):
        def run(command, **options):
            Path(command[-1]).write_bytes(b'new')
            options['on_stdout'](b'Progress: {"State":"WORKING","Working":{"Progress":0.5}}')
            return subprocess.CompletedProcess(command, 0, b'', b'com.apple.videotoolbox.videoencoder.ave.hevc')

        source = {'codec': 'h264', 'width': 1920, 'height': 1080, 'duration': 120, 'audio': [], 'subtitles': 0}
        with (mock.patch.object(self.service, 'binary', return_value='HandBrakeCLI'),
              mock.patch.object(video_exports, '_probe', side_effect=[source, {**source, 'codec': 'hevc'}]),
              mock.patch.object(video_exports.task_control, 'run', side_effect=run)):
            self.service.start(1, 'auto')
            self.service.job.thread.join(5)
            self.assertFalse(self.service.job.thread.is_alive())
        task = self.service.status(1)['task']
        self.assertEqual(task['status'], 'complete', task)
        return task['job_id']

    def test_export_keeps_original_and_replace_refreshes_same_row(self):
        existing = self.downloads / 'original-hevc-cq60.mp4'
        existing.write_bytes(b'existing')
        job_id = self.export()
        task = self.service.status(1)['task']
        self.assertEqual(task['output']['name'], 'original-hevc-cq60-2.mp4')
        self.assertEqual(existing.read_bytes(), b'existing')
        self.assertEqual(self.source.read_bytes(), b'original-movie')
        with mock.patch.object(video_exports.media_probe, 'measure', return_value=(
                120, 1920, 1080, 'hevc', 30, None, None, None, None, 1)):
            self.service.replacement(1, job_id)
            self.service.job.thread.join(5)
            self.assertFalse(self.service.job.thread.is_alive())
        self.assertEqual(self.service.status(1)['task']['status'], 'replaced')
        self.assertEqual(self.source.read_bytes(), b'new')
        self.assertEqual(self.source.with_name('.original.mp4.peach-original').read_bytes(), b'original-movie')
        with self.contract.read_connection() as connection:
            row = connection.execute('SELECT path,size,vcodec,hash,hash_kind FROM asset WHERE id=1').fetchone()
        self.assertEqual(tuple(row), (r'R:\Movies\original.mp4', 3, 'hevc', None, None))

    def test_changed_source_is_never_swapped(self):
        job_id = self.export()
        self.source.write_bytes(b'changed after export')
        self.service.replacement(1, job_id)
        self.service.job.thread.join(5)
        self.assertEqual(self.source.read_bytes(), b'changed after export')
        self.assertFalse(self.source.with_name('.original.mp4.peach-original').exists())
        self.assertEqual(self.service.status(1)['task']['error_code'], 'errors.videoExport.sourceChanged')

    def test_actual_h265_is_rejected_when_stored_codec_is_old(self):
        with mock.patch.object(video_exports, '_probe', return_value={'codec': 'hevc'}):
            with self.assertRaises(UserValueError) as error:
                self.service._source(1)
        self.assertEqual(error.exception.code, 'errors.videoExport.alreadyHevc')

    def test_native_toolbox_export_and_replace_on_mac(self):
        self.service.resolver = FFmpegResolver(self.source.parent)
        ffmpeg = self.service.resolver.ffmpeg()
        if not self.service.binary() or not ffmpeg or not self.service.resolver.ffprobe():
            self.skipTest('Requires HandBrakeCLI with VideoToolbox and FFmpeg on macOS')
        subprocess.run([
            str(ffmpeg.path), '-v', 'error', '-y', '-f', 'lavfi',
            '-i', 'testsrc2=size=320x240:rate=30:duration=4', '-an',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-qp', '0', str(self.source),
        ], check=True, timeout=30, capture_output=True)
        original = self.source.read_bytes()
        self.service.start(1, 'auto')
        self.service.job.thread.join(30)
        self.assertFalse(self.service.job.thread.is_alive())
        task = self.service.status(1)['task']
        self.assertEqual(task['status'], 'complete', task)
        self.assertEqual(task['output']['codec'], 'hevc')
        self.assertLess(task['output']['size'], len(original))
        self.service.replacement(1, task['job_id'])
        self.service.job.thread.join(15)
        self.assertFalse(self.service.job.thread.is_alive())
        task = self.service.status(1)['task']
        self.assertEqual(task['status'], 'replaced', task)
        self.assertEqual(Path(task['backup']).read_bytes(), original)
        with self.contract.read_connection() as connection:
            fields = connection.execute('SELECT vcodec,width,height FROM asset WHERE id=1').fetchone()
        self.assertEqual(tuple(fields), ('hevc', 320, 240))
