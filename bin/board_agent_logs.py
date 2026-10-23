"""Full CLI evidence, accessed only through authenticated board routes.

Directory descriptors and O_NOFOLLOW prevent symlink swaps during traversal.
The queue itself is trusted board configuration; descendants are not.
"""

import base64
from contextlib import contextmanager
import os
import re
import stat


FILES = ('prompt.txt', 'events.jsonl', 'stderr.log', 'supervisor.log',
         'result.json', 'job.json', 'schema.json', 'state.json',
         'worker.json', 'receipt.json')
CHUNK_SIZE = 64 * 1024


@contextmanager
def open_log(queue, job, filename):
    if not isinstance(job, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', job):
        raise ValueError('Invalid job ID')
    if filename not in FILES:
        raise ValueError('Invalid log filename')
    descriptors = []
    try:
        directory = os.open(queue, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(directory)
        for part in ('evidence', 'cli-jobs', job):
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            descriptors.append(directory)
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        descriptors.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError('Not a regular log file')
        yield fd, info
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def chunk(queue, job, filename, offset=0, limit=CHUNK_SIZE):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= CHUNK_SIZE:
        raise ValueError('Invalid byte range')
    with open_log(queue, job, filename) as (fd, info):
        # Readers may restart after truncation; no implicit tailing or skipped bytes.
        offset = min(offset, info.st_size)
        data = os.pread(fd, min(limit, info.st_size - offset), offset)
    return {'offset': offset, 'next_offset': offset + len(data), 'size': info.st_size,
            'identity': f'{info.st_dev}:{info.st_ino}',
            'data_base64': base64.b64encode(data).decode('ascii'),
            'has_more': offset + len(data) < info.st_size}


def serve(handler, query):
    """Serve a chunk or stream an exact-size download without loading it in RAM."""
    job = query.get('job', [''])[0]
    filename = query.get('file', ['events.jsonl'])[0]
    try:
        if query.get('download', ['0'])[0] != '1':
            result = chunk(handler.board.directory, job, filename,
                           int(query.get('offset', ['0'])[0]),
                           int(query.get('limit', [str(CHUNK_SIZE)])[0]))
            return handler.send(200, result)
        with open_log(handler.board.directory, job, filename) as (fd, info):
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/octet-stream')
            handler.send_header('Content-Disposition', f'attachment; filename="{job}-{filename}"')
            handler.send_header('Content-Length', str(info.st_size))
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('X-Content-Type-Options', 'nosniff')
            handler.end_headers()
            remaining = info.st_size
            while remaining:
                data = os.read(fd, min(CHUNK_SIZE, remaining))
                if not data:
                    handler.close_connection = True
                    return
                handler.wfile.write(data)
                remaining -= len(data)
    except ValueError:
        return handler.send(400, {'error': 'Неверное имя задания, файла или диапазон байтов'})
    except OSError:
        # A disconnected download must not start a second HTTP response.
        if query.get('download', ['0'])[0] == '1' and 'remaining' in locals():
            handler.close_connection = True
            return
        return handler.send(404, {'error': 'Лог недоступен: файл не сохранён или небезопасен для чтения'})
