"""Check the pixels Telegram receives without relying on an image library."""
import struct
import unittest
import zlib

from agent_box import screen_image


class ScreenImageTests(unittest.TestCase):
    def decode(self, raw, cols, rows):
        png = screen_image.render(raw, cols, rows)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        offset = 8
        chunks = []
        while offset < len(png):
            size, kind = struct.unpack_from(">I4s", png, offset)
            offset += 8
            data = png[offset:offset + size]
            crc, = struct.unpack_from(">I", png, offset + size)
            self.assertEqual(crc, zlib.crc32(kind + data))
            chunks.append((kind, data))
            offset += size + 4
        self.assertEqual(offset, len(png))
        self.assertEqual([kind for kind, _ in chunks], [b"IHDR", b"IDAT", b"IEND"])
        self.assertEqual(struct.unpack(">IIBBBBB", chunks[0][1]), (cols * 9, rows * 15, 8, 2, 0, 0, 0))
        self.assertEqual(chunks[-1][1], b"")
        data = zlib.decompress(chunks[1][1])
        stride = 1 + cols * 9 * 3
        self.assertEqual(len(data), stride * 15 * rows)
        self.assertEqual(data[::stride], bytes(15 * rows))
        return [data[i + 1:i + stride] for i in range(0, len(data), stride)]

    def cells(self, text, cols):
        lines = self.decode(text.encode(), cols, 1)
        return [b"".join(line[i:i + 27] for line in lines) for i in range(0, cols * 27, 27)]

    def test_png_keeps_the_entire_large_grid(self):
        """A long pane must remain zoomable down to the last terminal cell."""
        lines = self.decode((b" " * 249 + b"A\n") * 80, 250, 80)
        self.assertEqual(lines[:15], lines[-15:])
        self.assertNotEqual([line[:27] for line in lines], [line[-27:] for line in lines])

    def test_reverse_bright_and_default_colors_are_independent(self):
        """Reverse swaps the effective colors without overwriting the selected palette."""
        cells = self.cells(" \x1b[31;44m \x1b[7m \x1b[27;104m \x1b[91;7m \x1b[39m "
                           "\x1b[27;49m \x1b[31;44;7m\x1b[m ", 8)
        self.assertEqual(len(set(cells[:6])), 6)
        self.assertEqual(cells[6:], [cells[0], cells[0]])
        self.assertEqual(cells[1:5], self.cells(
            "\x1b[48;5;4m \x1b[48;5;1m \x1b[48;5;12m \x1b[48;5;9m ", 4))

    def test_extended_colors_consume_all_components(self):
        """Low RGB components resemble SGR commands and must stay inside their color."""
        cells = self.cells("\x1b[48;5;67m \x1b[38;5;240;7m \x1b[48;2;1;2;4;27m "
                           "\x1b[38;2;7;0;22;7m \x1b[38:2::9:10:11m ", 5)
        for cell, rgb in zip(cells, [(95, 135, 175), (88, 88, 88), (1, 2, 4), (7, 0, 22), (9, 10, 11)]):
            self.assertEqual(cell, bytes(rgb) * (9 * 15))

    def test_invalid_color_does_not_discard_the_rest_of_the_pane(self):
        """Incomplete or mixed color parameters cannot turn one bad style into a failed image."""
        self.assertEqual(self.cells("\x1b[31mA\x1b[38;5;1:2mB\x1b[48;2;256;0;0mC\x1b[38;2;1mD", 4),
                         self.cells("\x1b[31mABCD", 4))

    def test_bold_dim_and_underline_stop_at_their_resets(self):
        """Prompt emphasis must not bleed into the following editor or a neighboring cell."""
        plain, bold, dim, normal, line, blank = self.cells("A\x1b[1mA\x1b[22;2mA\x1b[22mA\x1b[4m \x1b[24m ", 6)
        background = blank[:3]
        self.assertEqual(plain, normal)
        self.assertLess(bold.count(background), plain.count(background))
        self.assertEqual(dim.count(background), plain.count(background))
        self.assertNotEqual(dim, plain)
        self.assertEqual(line.count(background), 9 * 14)

    def test_font_and_missing_glyphs_are_distinguishable(self):
        """Latin, Cyrillic and terminal borders must not collapse into fallback boxes or blanks."""
        samples = " AéЖя┌─┤█▄"
        cells = self.cells(samples + "אअ", len(samples) + 2)
        self.assertEqual(len(set(cells[:-1])), len(samples) + 1)
        self.assertEqual(cells[-2], cells[-1])
        self.assertNotEqual(cells[-1], cells[0])

    def test_agent_prompt_and_status_symbols_use_near_shapes_instead_of_boxes(self):
        """Claude Code's prompt, reply bullet and mode markers are outside the font; boxes would hide them."""
        cells = self.cells("\u276f\u203a\u23fa\u25cf\u05d0", 5)
        self.assertEqual(cells[0], cells[1])
        self.assertEqual(cells[2], cells[3])
        self.assertNotEqual(cells[0], cells[4])

    def test_concealed_text_keeps_its_cells_but_never_its_characters(self):
        """SGR 8 hides secrets on the terminal; the image and the text fallback must hide them too."""
        raw = "a\x1b[8msecret\x1b[28mb"
        self.assertEqual(self.cells(raw, 8), self.cells("a      b", 8))
        self.assertEqual(screen_image.visible_text(raw.encode()), "a      b")

    def test_background_reaches_the_right_edge_through_trailing_blanks(self):
        """A colored status bar ends in blanks; capture keeps them, so the image must paint them."""
        bar = self.cells("\x1b[44mab  \x1b[0m", 4)
        self.assertEqual(bar[2], bar[3])
        self.assertNotEqual(bar[3], self.cells("ab  ", 4)[3])
        self.assertEqual(screen_image.visible_text(b"\x1b[44mab  \x1b[0m"), "ab")

    def test_wide_and_combining_characters_keep_following_columns_aligned(self):
        """A missing double-width glyph still needs its second cell, a combining accent needs none."""
        self.assertEqual(self.cells("e\u0301界ZＷ!overflow", 7), self.cells("éא Zא !", 7))

    def test_decomposed_letters_render_as_their_precomposed_glyphs(self):
        """macOS-style file names spell é and й with combining marks; dropping the mark changes the word."""
        self.assertEqual(self.cells("e\u0301\u0438\u0306x", 3), self.cells("\u00e9\u0439x", 3))
        self.assertNotEqual(self.cells("e\u0301", 1), self.cells("e", 1))

    def test_trimmed_rows_keep_positions_and_styles(self):
        """tmux can omit blanks while retaining a color across a physical line break."""
        self.assertEqual(self.decode(b"\x1b[32mA\nB\x1b[m\n", 3, 3),
                         self.decode(b"\x1b[32mA\x1b[m  \n\x1b[32mB\x1b[m  \n   ", 3, 3))

    def test_nonprinting_sequences_never_expose_link_targets_or_cursor_controls(self):
        """The text fallback must describe the same visible characters without hidden terminal metadata."""
        text = "\x1b[?25l\x1b]8;;private\x1b\\link\x1b]8;;\x07\x1b(B\x1bPsecret\nprivate\x1b\\\x1b[2K!"
        self.assertEqual(screen_image.visible_text(text.encode()), "link!")
        self.assertEqual(self.cells(text, 8), self.cells("link!", 8))
