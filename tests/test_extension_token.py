"""Small Chromium storage fixtures exercise the read-only token lookup."""

from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from agent_box import extension_token


KEY = b"_chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm\x00\x01auth-token"


def varint(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def checksum(data):
    crc = 0xffffffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82f63b78 if crc & 1 else 0)
    crc ^= 0xffffffff
    return (((crc >> 15) | (crc << 17)) + 0xa282ead8) & 0xffffffff


def batch(sequence, *entries):
    data = struct.pack("<QI", sequence, len(entries))
    for key, value in entries:
        data += bytes([value is not None]) + varint(len(key)) + key
        if value is not None:
            data += varint(len(value)) + value
    return data


def record(data, kind=1):
    return struct.pack("<IHB", checksum(bytes([kind]) + data), len(data), kind) + data


def token_log(profile, token, *, sequence=1):
    directory = profile / "Local Storage" / "leveldb"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "000001.log").write_bytes(record(batch(sequence, (KEY, b"\x01" + token.encode()))))


def block(*entries):
    result, previous = b"", b""
    for key, value in entries:
        shared = 0
        for left, right in zip(previous, key):
            if left != right:
                break
            shared += 1
        result += varint(shared) + varint(len(key) - shared) + varint(len(value)) + key[shared:] + value
        previous = key
    return result + struct.pack("<II", 0, 1)


def literal(data):
    if not data:
        return b""
    size = len(data) - 1
    return (bytes([size << 2]) if size < 60 else bytes([60 << 2, size])) + data


def snappy(data):
    start = data.index(b"A" * 43) + 1
    # Copy the previous 'A' 42 times using a two-byte offset of one.
    return varint(len(data)) + literal(data[:start]) + b"\xa6\x01\x00" + literal(data[start + 42:])


def table(sequence, value, *, compressed=False):
    other_key = b"_chrome-extension://another-extension\x00\x01auth-token" + struct.pack("<Q", 1)
    key = KEY + struct.pack("<Q", (sequence << 8) | 1)
    contents = bytearray()

    def append(data, kind=0):
        handle = varint(len(contents)) + varint(len(data))
        raw = data + bytes([kind])
        contents.extend(raw + struct.pack("<I", checksum(raw)))
        return handle

    # An unsupported block predating the target must never be decoded.
    other = append(block((other_key, b"\x01" + b"Z" * 43)), 255)
    data = block((key, value), (key[:-8] + b"-other" + struct.pack("<Q", 1), b"unused"))
    found = append(snappy(data) if compressed else data, int(compressed))
    meta = append(block())
    index = append(block((other_key, other), (key[:-8] + b"-other" + struct.pack("<Q", 1), found)))
    return bytes(contents) + (meta + index).ljust(40, b"\0") + struct.pack("<Q", 0xdb4775248b80fb57)


class ExtensionTokenTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name)
        self.store = self.profile / "Local Storage" / "leveldb"
        self.store.mkdir(parents=True)

    def test_newest_sequence_wins_through_snappy_log_tails_and_deletions(self):
        """Filename order and a truncated append must not hide the latest complete token or deletion."""
        table_file = self.store / "000010.ldb"
        table_data = table(20, b"\x01" + b"A" * 43, compressed=True)
        table_file.write_bytes(table_data)
        log_file = self.store / "000001.log"
        before = record(batch(9, (KEY, b"\x01" + b"B" * 43)))
        tail = record(batch(25, (KEY, b"\x01" + b"C" * 43)))
        log_file.write_bytes(before + tail[:-4])
        self.assertEqual(extension_token.read_token(self.profile), "A" * 43)
        self.assertEqual(table_file.read_bytes(), table_data)
        self.assertEqual(log_file.read_bytes(), before + tail[:-4])
        log_file.write_bytes(before + tail)
        self.assertEqual(extension_token.read_token(self.profile), "C" * 43)
        log_file.write_bytes(before + tail + record(batch(26, (KEY, None))))
        self.assertIsNone(extension_token.read_token(self.profile))

    def test_stored_block_validates_the_token_encoding_and_shape(self):
        """Only Chromium's supported string encodings and the extension's token alphabet are accepted."""
        token = "0123abcXYZ-_" * 3 + "Z" * 7
        for value, expected in ((b"\x00" + token.encode("utf-16-le"), token),
                                (b"\x02" + token.encode(), None), (b"\x01" + b"?" * 43, None)):
            with self.subTest(value=value):
                (self.store / "000001.ldb").write_bytes(table(3, value))
                self.assertEqual(extension_token.read_token(self.profile), expected)

    def test_a_log_batch_can_span_physical_blocks(self):
        """A token can follow a large, unrelated local storage entry in a single browser write."""
        data = batch(12, (b"other-site", b"B" * 32768), (KEY, b"\x01" + b"A" * 43))
        boundary = 32768 - 7
        (self.store / "000001.log").write_bytes(record(data[:boundary], 2) + record(data[boundary:], 4))
        self.assertEqual(extension_token.read_token(self.profile), "A" * 43)

    def test_unreadable_or_changing_files_invalidate_the_entire_lookup(self):
        """The opener must fall back instead of submitting a token from a partial scan."""
        token_log(self.profile, "A" * 43)
        broken = self.store / "000002.ldb"
        valid = table(3, b"\x01" + b"B" * 43)
        for corrupt in (valid[:-1], valid.replace(b"BBBB", b"BAAA", 1)):
            with self.subTest(truncated=len(corrupt) < len(valid)):
                broken.write_bytes(corrupt)
                self.assertIsNone(extension_token.read_token(self.profile))
        broken.unlink()
        log = self.store / "000001.log"
        read = extension_token._log

        def changing(source, size):
            yield from read(source, size)
            log.write_bytes(log.read_bytes() + b"\x00")

        with patch.object(extension_token, "_log", side_effect=changing):
            self.assertIsNone(extension_token.read_token(self.profile))
