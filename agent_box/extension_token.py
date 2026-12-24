"""Read the Playwright extension's token from Chromium's local storage."""

import os
from pathlib import Path
import re
import stat
import struct


EXTENSION = "mmlmfjhmonkocbjadbfplnigmagldckm"
_KEY = b"_chrome-extension://" + EXTENSION.encode() + b"\x00\x01auth-token"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_TABLE_MAGIC = struct.pack("<Q", 0xdb4775248b80fb57)
_LOG_BLOCK = 32768


def _varint(data, position, bits=32):
    value = 0
    for shift in range(0, bits, 7):
        if position >= len(data):
            break
        byte = data[position]
        position += 1
        value |= (byte & 127) << shift
        if byte < 128 and value < 1 << bits:
            return value, position
    raise ValueError("invalid varint")


def _crc_entry(value):
    for _ in range(8):
        value = (value >> 1) ^ (0x82f63b78 if value & 1 else 0)
    return value


_CRC32C = tuple(map(_crc_entry, range(256)))


def _check_crc(data, expected):
    # LevelDB stores a masked CRC32C, which differs from zlib's CRC32.
    crc = 0xffffffff
    for byte in data:
        crc = _CRC32C[(crc ^ byte) & 255] ^ (crc >> 8)
    crc ^= 0xffffffff
    masked = (((crc >> 15) | (crc << 17)) + 0xa282ead8) & 0xffffffff
    if masked != expected:
        raise ValueError("invalid checksum")


def _snappy(data):
    size, position = _varint(data, 0)
    output = bytearray()
    while position < len(data):
        tag = data[position]
        position += 1
        kind, count = tag & 3, tag >> 2
        if kind == 0:
            if count >= 60:
                end = position + count - 59
                if end > len(data):
                    raise ValueError("truncated Snappy length")
                count = int.from_bytes(data[position:end], "little")
                position = end
            count += 1
            end = position + count
            if end > len(data) or len(output) + count > size:
                raise ValueError("invalid Snappy literal")
            output.extend(data[position:end])
            position = end
            continue
        width = (1, 2, 4)[kind - 1]
        end = position + width
        if end > len(data):
            raise ValueError("truncated Snappy offset")
        offset = int.from_bytes(data[position:end], "little")
        position = end
        if kind == 1:
            offset |= (tag >> 5) << 8
            count = (count & 7) + 4
        else:
            count += 1
        if not 0 < offset <= len(output) or len(output) + count > size:
            raise ValueError("invalid Snappy copy")
        # A copy may read bytes just produced by the same copy.
        for _ in range(count):
            output.append(output[-offset])
    if len(output) != size:
        raise ValueError("invalid Snappy block size")
    return bytes(output)


def _handle(data, position):
    offset, position = _varint(data, position, 64)
    length, position = _varint(data, position, 64)
    return (offset, length), position


def _block_end(handle, limit):
    offset, length = handle
    end = offset + length + 5
    if not length or end > limit:
        raise ValueError("invalid table block handle")
    return end


def _block(source, handle):
    offset, length = handle
    source.seek(offset)
    data = source.read(length + 5)
    if len(data) != length + 5:
        raise ValueError("truncated table block")
    _check_crc(memoryview(data)[:-4], struct.unpack_from("<I", data, length + 1)[0])
    kind = data[length]
    if kind == 0:
        return data[:length]
    if kind == 1:
        return _snappy(memoryview(data)[:length])
    raise ValueError("unsupported table compression")


def _entries(block):
    # Keys share prefixes between restart offsets. Values are needed only at a matching key.
    if len(block) < 8:
        raise ValueError("truncated table block")
    count = struct.unpack_from("<I", block, len(block) - 4)[0]
    end = len(block) - (count + 1) * 4
    if not count or end < 0 or struct.unpack_from("<I", block, end)[0] != 0:
        raise ValueError("invalid table block restarts")
    view = memoryview(block)[:end]
    restarts = (offset for (offset,) in struct.iter_unpack("<I", memoryview(block)[end:-4]))
    restart = next(restarts) if end else None
    position, key = 0, b""
    while position < end:
        entry_start = position
        shared, position = _varint(view, position)
        key_size, position = _varint(view, position)
        value_size, position = _varint(view, position)
        key_end = position + key_size
        entry_end = key_end + value_size
        if shared > len(key) or entry_end > end:
            raise ValueError("invalid table block entry")
        if restart == entry_start and not shared:
            restart = next(restarts, None)
        if restart is not None and restart < entry_end:
            raise ValueError("invalid table block restart offset")
        key = key[:shared] + block[position:key_end]
        yield key, view[key_end:entry_end]
        position = entry_end
    if restart is not None or not end and count != 1:
        raise ValueError("unused table block restart offset")


def _internal_key(key):
    # Internal keys sort by user key, then by descending sequence and type.
    if len(key) < 8 or key[-8] not in (0, 1):
        raise ValueError("invalid table key")
    return key[:-8], -int.from_bytes(key[-8:], "little")


def _table(source, size):
    if size < 48:
        raise ValueError("truncated table footer")
    footer_start = size - 48
    source.seek(footer_start)
    footer = source.read(48)
    if len(footer) != 48 or footer[-8:] != _TABLE_MAGIC:
        raise ValueError("unsupported table footer")
    meta, position = _handle(footer[:40], 0)
    index, position = _handle(footer[:40], position)
    if any(footer[position:40]):
        raise ValueError("invalid table footer")
    _block_end(meta, index[0])
    _block_end(index, footer_start)
    previous, previous_end, selected = None, 0, None
    for key, value in _entries(_block(source, index)):
        order = _internal_key(key)
        handle, length = _handle(value, 0)
        if length != len(value) or handle[0] < previous_end or previous is not None and order <= previous:
            raise ValueError("invalid table index")
        previous, previous_end = order, _block_end(handle, meta[0])
        if selected is None and order[0] >= _KEY:
            selected = handle
    if selected is None:
        return
    previous = None
    for key, value in _entries(_block(source, selected)):
        order = _internal_key(key)
        if previous is not None and order <= previous:
            raise ValueError("unordered table keys")
        previous = order
        user_key, reverse_tag = order
        if user_key == _KEY:
            yield -reverse_tag >> 8, bytes(value) if -reverse_tag & 1 else None


def _batch(data):
    sequence, count = struct.unpack_from("<QI", data)
    if sequence + count > 1 << 56:
        raise ValueError("invalid log sequence")
    position = 12
    for number in range(count):
        if position >= len(data) or (kind := data[position]) not in (0, 1):
            raise ValueError("invalid log entry")
        key_size, position = _varint(data, position + 1)
        key_end = position + key_size
        matches = key_size == len(_KEY) and data.startswith(_KEY, position)
        value_size, value_start = _varint(data, key_end) if kind else (0, key_end)
        position = value_start + value_size
        if position > len(data):
            raise ValueError("truncated log entry")
        if matches:
            yield sequence + number, bytes(data[value_start:position]) if kind else None
    if position != len(data):
        raise ValueError("invalid log batch size")


def _log(source, size):
    # Only a physical record cut off at EOF may be incomplete while the browser appends.
    pending = None
    for offset in range(0, size, _LOG_BLOCK):
        length = min(_LOG_BLOCK, size - offset)
        data = source.read(length)
        if len(data) != length:
            raise ValueError("changing log")
        position = 0
        while position + 7 <= len(data):
            checksum, length, kind = struct.unpack_from("<IHB", data, position)
            end = position + 7 + length
            if end > _LOG_BLOCK or kind not in (1, 2, 3, 4):
                raise ValueError("invalid log fragment")
            if end > len(data):
                return
            _check_crc(memoryview(data)[position + 6:end], checksum)
            fragment = data[position + 7:end]
            position = end
            if (pending is None) != (kind in (1, 2)):
                raise ValueError("misplaced log fragment")
            if kind == 1:
                yield from _batch(fragment)
            elif kind == 2:
                pending = bytearray(fragment)
            else:
                pending.extend(fragment)
                if kind == 4:
                    yield from _batch(pending)
                    pending = None
        if len(data) == _LOG_BLOCK and any(data[position:]):
            raise ValueError("invalid log block padding")


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_token(profile):
    """A complete read or None, so a failed scan cannot return an older token."""
    directory = Path(profile) / "Local Storage" / "leveldb"
    newest, value = -1, None
    try:
        initial = _identity(directory.stat())
        files = {}
        for path in directory.iterdir():
            if path.suffix == ".sst":
                return None
            if path.suffix not in {".log", ".ldb"}:
                continue
            # A live file may be replaced or compacted, and a special file could block reads.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return None
                files[path] = _identity(info)
                scan = _log if path.suffix == ".log" else _table
                with os.fdopen(fd, "rb", closefd=False) as source:
                    for sequence, candidate in scan(source, info.st_size):
                        if sequence > newest:
                            newest, value = sequence, candidate
                        elif sequence == newest and candidate != value:
                            return None
            finally:
                os.close(fd)
        if any(_identity(path.lstat()) != before for path, before in files.items()):
            return None
        if _identity(directory.stat()) != initial or not value or value[0] not in (0, 1):
            return None
        token = value[1:].decode("latin-1" if value[0] == 1 else "utf-16-le")
        return token if _TOKEN.fullmatch(token) else None
    except (OSError, ValueError, struct.error):
        return None
