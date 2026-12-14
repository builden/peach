"""用本机 VideoToolbox 导出影片，按原资产 ID 确认替换。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock

from . import media_probe, task_control
from .fsutil import atomic_write_text
from .jobs import BackgroundJob, DiskGuard, JobCancelled
from .media import MediaNotFound, MediaUnavailable
from .user_messages import UserValueError, failure_fields


LOGGER = logging.getLogger(__name__)
QUALITY = 60
PRESETS = {'1080': (1920, 1080), '2160': (3840, 2160)}
HEVC = frozenset({'hevc', 'h265', 'h.265'})
BACKUP_SUFFIX = '.peach-original'
DURATION_TOLERANCE = 0.5


def output_size(width: int, height: int, choice: str) -> tuple[str, int, int]:
    if choice == 'auto':
        choice = '1080' if max(width, height) <= 1920 and min(width, height) <= 1080 else '2160'
    limit_width, limit_height = PRESETS[choice]
    if height > width:
        limit_width, limit_height = limit_height, limit_width
    scale = min(1, limit_width / width, limit_height / height)
    return choice, max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def _signature(value: os.stat_result) -> list[int]:
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns]


def _probe(ffprobe: Path, path: Path) -> dict:
    result = task_control.run([
        str(ffprobe), '-v', 'error', '-show_entries',
        'format=duration:stream=codec_type,codec_name,width,height,channels,sample_aspect_ratio,'
        'display_aspect_ratio:stream_disposition=attached_pic:stream_side_data=rotation',
        '-of', 'json', str(path),
    ], capture_output=True, timeout=20, check=True)
    report = json.loads(result.stdout)
    streams = report.get('streams') or []
    video = next((stream for stream in streams if stream.get('codec_type') == 'video'
                  and not stream.get('disposition', {}).get('attached_pic')), {})
    width, height = media_probe.display_dimensions(video)
    if any(int(side.get('rotation') or 0) % 180 for side in video.get('side_data_list', ())):
        width, height = height, width
    duration = float(report.get('format', {}).get('duration') or 0)
    if not video.get('codec_name') or min(width, height) <= 0 or not 0 < duration < float('inf'):
        raise UserValueError('errors.videoExport.invalidVideo')
    return {
        'codec': video['codec_name'], 'width': width, 'height': height, 'duration': duration,
        'audio': [int(stream.get('channels') or 0) for stream in streams if stream.get('codec_type') == 'audio'],
        'subtitles': sum(stream.get('codec_type') == 'subtitle' for stream in streams),
    }


class ProgressReader:
    """HandBrakeCLI --json 的 stdout 含有前缀和跨块的 JSON。"""

    def __init__(self, advance):
        self.advance = advance
        self.buffer = b'\n'

    def feed(self, chunk: bytes) -> None:
        self.buffer += chunk
        marker = b'\nProgress: '
        while (start := self.buffer.find(marker)) >= 0:
            self.buffer = self.buffer[start:]
            try:
                data, end = json.JSONDecoder().raw_decode(self.buffer[len(marker):].decode('ascii', 'replace'))
            except ValueError:
                if len(self.buffer) > 65536:
                    raise UserValueError('errors.videoExport.encodeFailed') from None
                return
            self.buffer = self.buffer[len(marker) + end:]
            if data['State'] == 'WORKING':
                working = data['Working']
                eta = working.get('ETASeconds', -1)
                self.advance(phase='encoding', progress=working['Progress'] * 100,
                             fps=working.get('RateAvg') or None, eta=eta if eta >= 0 else None)
            elif data['State'] == 'MUXING':
                self.advance(phase='muxing', progress=None, eta=None)
        self.buffer = self.buffer[-(len(marker) - 1):]


def _publish(staged: Path, downloads: Path, stem: str) -> Path:
    for number in range(1, 1000):
        suffix = f'-{number}' if number > 1 else ''
        output = downloads / f'{stem}{suffix}.mp4'
        try:
            os.link(staged, output)
        except FileExistsError:
            continue
        return output
    raise UserValueError('errors.videoExport.nameBusy')


class VideoExports:
    def __init__(self, contract, engine, resolver, *, can_write, downloads: Path | None = None):
        self.contract, self.engine, self.resolver = contract, engine, resolver
        self.can_write = can_write
        self.downloads = downloads if downloads is not None else Path.home() / 'Downloads'
        self.state_root = contract.follow_state_root / 'video-exports'
        self.job = BackgroundJob('video-export')
        self.lock = Lock()
        self.cancelled = Event()

    def binary(self) -> str | None:
        if sys.platform != 'darwin':
            return None
        found = shutil.which('HandBrakeCLI')
        if found:
            return found
        return next((str(path) for path in map(Path, ('/opt/homebrew/bin/HandBrakeCLI',
                     '/usr/local/bin/HandBrakeCLI')) if os.access(path, os.X_OK)), None)

    def _asset(self, asset_id: int):
        with self.contract.read_connection() as connection:
            row = connection.execute('SELECT path,medium,disposal,vcodec FROM asset WHERE id=?',
                                     (asset_id,)).fetchone()
        if row is None or row['medium'] != 'video' or row['disposal']:
            raise UserValueError('errors.videoExport.sourceUnavailable')
        try:
            path, info = self.engine.filesystem.located(self.engine.asset(asset_id))
        except (MediaNotFound, MediaUnavailable, OSError) as error:
            raise UserValueError('errors.videoExport.sourceUnavailable') from error
        if not isinstance(path, Path) or path.suffix.casefold() in {'.strm', '.iso'}:
            raise UserValueError('errors.videoExport.sourceUnavailable')
        info = info or path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise UserValueError('errors.videoExport.sourceUnavailable')
        return row, path, info

    def _tool(self) -> Path:
        probe = self.resolver.ffprobe()
        if probe is None:
            raise UserValueError('errors.videoExport.probeMissing')
        return probe.path

    def _source(self, asset_id: int) -> tuple[Path, dict]:
        row, path, info = self._asset(asset_id)
        if (row['vcodec'] or '').casefold() in HEVC:
            raise UserValueError('errors.videoExport.alreadyHevc')
        try:
            source = _probe(self._tool(), path)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            if isinstance(error, UserValueError):
                raise
            raise UserValueError('errors.videoExport.invalidVideo') from error
        if source['codec'].casefold() in HEVC:
            raise UserValueError('errors.videoExport.alreadyHevc')
        return path, {**source, 'name': path.name, 'size': info.st_size, 'identity': _signature(info),
                      'ledger_path': row['path']}

    def _save(self, data: dict) -> None:
        self.state_root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.state_root / f"{data['asset_id']}.json", json.dumps(data, ensure_ascii=False))

    def _load(self, asset_id: int) -> dict | None:
        try:
            return json.loads((self.state_root / f'{asset_id}.json').read_bytes())
        except FileNotFoundError:
            return None

    def _output(self, result: dict) -> Path:
        name = result['output']['name']
        path = self.downloads / name
        if Path(name).name != name or path.is_symlink():
            raise UserValueError('errors.videoExport.outputChanged')
        try:
            matches = _signature(path.stat()) == result['output']['identity']
        except OSError:
            matches = False
        if not matches:
            raise UserValueError('errors.videoExport.outputChanged')
        return path

    def _replace_reason(self, source: dict, output: dict) -> str | None:
        if not self.can_write():
            return 'writer'
        if Path(source['name']).suffix.casefold() != '.mp4':
            return 'container'
        if (source['subtitles'] != output['subtitles']
                or len(source['audio']) != len(output['audio'])
                or any(after < before for before, after in zip(source['audio'], output['audio']))):
            return 'tracks'
        if output['size'] >= source['size']:
            return 'size'
        return None

    def status(self, asset_id: int, *, inspect: bool = False) -> dict:
        available = bool(self.binary())
        current = self.job.snapshot()
        if current and current['asset_id'] == asset_id:
            result = current.get('replacement', current)
        else:
            result = self._load(asset_id)
        if result:
            result = {**result}
            if result.get('output'):
                result['replace_reason'] = self._replace_reason(result['source'], result['output'])
            result.pop('replacement_identity', None)
            for key in ('source', 'output'):
                if key in result:
                    result[key] = {name: value for name, value in result[key].items()
                                   if name not in {'ledger_path', 'identity'}}
        response = {'available': available, 'can_write': self.can_write(), 'task': result}
        if inspect and available:
            _, source = self._source(asset_id)
            response['source'] = {key: value for key, value in source.items()
                                  if key not in {'identity', 'ledger_path'}}
            response['plans'] = {choice: output_size(source['width'], source['height'], choice)
                                 for choice in ('auto', *PRESETS)}
        return response

    def start(self, asset_id: int, choice: str) -> dict:
        binary = self.binary()
        if not binary:
            raise UserValueError('errors.videoExport.encoderMissing')
        if choice != 'auto' and choice not in PRESETS:
            raise UserValueError('errors.videoExport.invalidPreset')
        with self.lock:
            current = self.job.snapshot() or {}
            if current.get('status') == 'running':
                if current['asset_id'] == asset_id and current.get('phase') != 'replacing':
                    return self.status(asset_id)
                raise UserValueError('errors.videoExport.busy')
            self.cancelled.clear()
            self.job.start(lambda job_id: self._encode(job_id, asset_id, binary, choice),
                           initial={'asset_id': asset_id, 'phase': 'probing'}, restart=True)
        return self.status(asset_id)

    def _encode(self, job_id: str, asset_id: int, binary: str, choice: str) -> None:
        path, source = self._source(asset_id)
        if self.cancelled.is_set():
            raise JobCancelled('errors.videoExport.cancelled')
        choice, _, _ = output_size(source['width'], source['height'], choice)
        max_width, max_height = PRESETS[choice]
        if source['height'] > source['width']:
            max_width, max_height = max_height, max_width
        preset = f'H.265 Apple VideoToolbox {choice}p' + (' 4K' if choice == '2160' else '')
        guard = DiskGuard(self.downloads, 1)
        guard.check()

        def advance(**fields):
            if not self.job.update(job_id, **fields):
                raise JobCancelled('errors.videoExport.cancelled')

        parser = ProgressReader(advance)

        def observe(chunk):
            if self.cancelled.is_set():
                raise JobCancelled('errors.videoExport.cancelled')
            guard.check()
            parser.feed(chunk)

        with TemporaryDirectory(prefix='.peach-export-', dir=self.downloads) as directory:
            staged = Path(directory) / 'video.mp4'
            result = task_control.run([
                binary, '--json', '--preset', preset, '--quality', str(QUALITY),
                '--enable-hw-decoding', 'videotoolbox', '--crop-mode', 'none', '--non-anamorphic',
                '--maxWidth', str(max_width), '--maxHeight', str(max_height), '--all-audio',
                '--input', str(path), '--output', str(staged),
            ], capture_output=True, timeout=12 * 3600, idle_timeout=120, on_stdout=observe)
            if self.cancelled.is_set():
                raise JobCancelled('errors.videoExport.cancelled')
            if result.returncode or not re.search(rb'com\.apple\.videotoolbox\.videoencoder\.ave\.hevc', result.stderr):
                raise UserValueError('errors.videoExport.encodeFailed')
            output = _probe(self._tool(), staged)
            if (output['codec'] not in HEVC or output['width'] > max_width or output['height'] > max_height
                    or abs(output['duration'] - source['duration']) > DURATION_TOLERANCE):
                raise UserValueError('errors.videoExport.outputInvalid')
            self._check_source(asset_id, source)
            if self.cancelled.is_set():
                raise JobCancelled('errors.videoExport.cancelled')
            destination = _publish(staged, self.downloads, f'{path.stem}-hevc-cq{QUALITY}')
            info = destination.stat()
            output.update(name=destination.name, size=info.st_size, identity=_signature(info))
            data = {'asset_id': asset_id, 'job_id': job_id, 'status': 'complete', 'source': source, 'output': output,
                    'replace_reason': self._replace_reason(source, output)}
            self._save(data)
            self.job.update(job_id, **{key: value for key, value in data.items() if key != 'job_id'})

    def _check_source(self, asset_id: int, source: dict) -> Path:
        row, path, info = self._asset(asset_id)
        if row['path'] != source['ledger_path'] or _signature(info) != source['identity']:
            raise UserValueError('errors.videoExport.sourceChanged')
        return path

    def cancel(self, asset_id: int, job_id: str) -> dict:
        with self.lock:
            current = self.job.snapshot() or {}
            if (current.get('asset_id') == asset_id and current.get('job_id') == job_id
                    and current.get('status') == 'running' and current.get('phase') != 'replacing'):
                self.cancelled.set()
        return self.status(asset_id)

    def replacement(self, asset_id: int, job_id: str, *, retry: bool = False) -> dict:
        with self.lock:
            data = self._load(asset_id)
            if not data or data['job_id'] != job_id or data['status'] != ('refresh_pending' if retry else 'complete'):
                raise UserValueError('errors.videoExport.outputChanged')
            if (self.job.snapshot() or {}).get('status') == 'running':
                raise UserValueError('errors.videoExport.busy')
            if not self.can_write():
                raise UserValueError('errors.videoExport.writerRequired')
            if not retry and self._replace_reason(data['source'], data['output']):
                raise UserValueError('errors.videoExport.cannotReplace')
            self.job.start(lambda run: self._replace(run, data, retry),
                           initial={'asset_id': asset_id, 'phase': 'replacing'}, restart=True)
        return self.status(asset_id)

    def _replace(self, run: str, data: dict, retry: bool) -> None:
        asset_id, source = data['asset_id'], data['source']
        try:
            if not retry:
                path = self._check_source(asset_id, source)
                backup = path.with_name(f'.{path.name}{BACKUP_SUFFIX}')
                output = self._output(data)
                DiskGuard(path.parent, 1 + data['output']['size'] / 1024**3).check()
                with TemporaryDirectory(prefix='.peach-replace-', dir=path.parent) as directory:
                    staged = Path(directory) / 'replacement.tmp'
                    shutil.copyfile(output, staged)
                    shutil.copymode(path, staged)
                    self._output(data)
                    if staged.stat().st_size != data['output']['size']:
                        raise UserValueError('errors.videoExport.outputChanged')
                    self._check_source(asset_id, source)
                    if self.cancelled.is_set() or not self.can_write():
                        raise UserValueError('errors.videoExport.writerRequired')
                    identity = _signature(staged.stat())
                    try:
                        os.link(path, backup)
                    except FileExistsError as error:
                        raise UserValueError('errors.mp4recover.backupExists', {'name': backup.name}) from error
                    try:
                        pending = {**data, 'status': 'refresh_pending', 'backup': str(backup),
                                   'replacement_identity': identity}
                        self._save(pending)
                        os.replace(staged, path)
                    except BaseException:
                        self._save(data)
                        backup.unlink()
                        raise
                    data = pending
            row, path, info = self._asset(asset_id)
            if row['path'] != source['ledger_path'] or _signature(info) != data['replacement_identity']:
                raise UserValueError('errors.videoExport.sourceChanged')
            if not self.can_write():
                raise UserValueError('errors.videoExport.writerRequired')
            media_probe.record_replacement(self.contract, asset_id, path, self._tool(), expected_path=row['path'])
        except Exception as error:
            LOGGER.warning("Video export replacement failed for asset %s", asset_id, exc_info=True)
            data = {**data, **failure_fields(error)}
        else:
            data = {**data, 'status': 'replaced', 'error': '', 'error_code': None}
        self._save(data)
        self.job.update(run, status=data['status'], replacement=data)

    def open_output(self, asset_id: int, job_id: str) -> dict:
        data = self._load(asset_id)
        if not data or data['job_id'] != job_id:
            raise UserValueError('errors.videoExport.outputChanged')
        path = self._output(data)
        subprocess.run(['/usr/bin/open', '-R', str(path)], check=True, timeout=10)
        return {'ok': True}

    def stop(self) -> None:
        self.cancelled.set()
        self.job.stop()


def q_video_export(contract, args):
    return contract.video_exports.status(int(args.get('id', 0)), inspect=args.get('inspect') == '1')


def w_video_export(contract, body):
    asset_id, action = body.get('id'), body.get('action')
    if type(asset_id) is not int or asset_id <= 0:
        raise UserValueError('errors.videoExport.sourceUnavailable')
    exports = contract.video_exports
    if action == 'start':
        return exports.start(asset_id, str(body.get('preset', 'auto')))
    job_id = str(body.get('job_id', ''))
    if action == 'cancel':
        return exports.cancel(asset_id, job_id)
    if action == 'open' and sys.platform == 'darwin':
        return exports.open_output(asset_id, job_id)
    raise UserValueError('errors.videoExport.invalidAction')


def w_video_export_replace(contract, body):
    asset_id, action = body.get('id'), body.get('action')
    if type(asset_id) is not int or asset_id <= 0 or action not in ('replace', 'refresh'):
        raise UserValueError('errors.videoExport.invalidAction')
    return contract.video_exports.replacement(asset_id, str(body.get('job_id', '')), retry=action == 'refresh')
