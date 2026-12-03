from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import ExifTags, Image, ImageChops, ImageEnhance, ImageOps

import convert


SCRIPT = Path(convert.__file__).resolve()
OUTPUT_SIZE = (800, 480)
PORTRAIT_SIZE = (480, 800)
CORNER_COLORS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 0, 0))
EXPECTED_COLORS = {
    (0, 0, 0), (255, 255, 255), (0, 255, 0), (0, 0, 255),
    (255, 0, 0), (255, 255, 0), (255, 128, 0),
}


def save_image(image, path, *, orientation=None):
    options = {}
    if orientation is not None:
        exif = image.getexif()
        exif[ExifTags.Base.Orientation] = orientation
        options['exif'] = exif
    image.save(path, **options)
    return path


def make_image(path, size=OUTPUT_SIZE, mode='RGB', color=0):
    return save_image(Image.new(mode, size, color), path)


def asymmetric_image(size):
    width, height = size
    mid_x, mid_y = width // 2, height // 2
    image = Image.new('RGB', size, CORNER_COLORS[0])
    image.paste(CORNER_COLORS[1], (mid_x, 0, width, mid_y))
    image.paste(CORNER_COLORS[2], (0, mid_y, mid_x, height))
    image.paste(CORNER_COLORS[3], (mid_x, mid_y, width, height))
    return image


def read_bmp_header(path):
    data = path.read_bytes()
    pixel_offset = struct.unpack_from('<I', data, 10)[0]
    width, height, _, bits, compression = struct.unpack_from('<iiHHI', data, 18)
    return data[:2], width, height, bits, compression, len(data) - pixel_offset


class ConvertTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.src = self.root / 'input'
        self.src.mkdir()
        self.dst = self.src / 'output'

    def run_cli(self, *args, umask=-1):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            cwd=self.root, umask=umask, capture_output=True, text=True, check=False,
        )

    def run_main(self):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = convert.main([str(self.src)])
        return status, stdout.getvalue(), stderr.getvalue()

    def convert_one(self, source, orientation='auto'):
        destination = self.root / (source.stem + '.bmp')
        with redirect_stdout(StringIO()):
            convert.apply_floyd_steinberg(source, destination, orientation)
        return destination

    def assert_bmp_header(self, path, size=OUTPUT_SIZE):
        self.assertEqual(read_bmp_header(path), (b'BM', *size, 24, 0, 1152000))

    def assert_same_pixels(self, image, expected):
        self.assertEqual(image.size, expected.size)
        self.assertEqual(image.mode, expected.mode)
        self.assertIsNone(ImageChops.difference(image, expected).getbbox())

    def assert_bmp_corners(self, path, size, corner_order):
        self.assert_bmp_header(path, size)
        width, height = size
        corners = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
        with Image.open(path) as image:
            self.assertEqual([image.getpixel(point) for point in corners],
                             [CORNER_COLORS[index] for index in corner_order])

    def test_exif_transpose_before_rgb_and_scaling(self):
        source = save_image(asymmetric_image((803, 480)), self.src / 'exif.jpg',
                            orientation=6)
        stages = [
            (ImageOps, 'exif_transpose'), (convert, 'to_rgb'), (convert, 'orient_image'),
            (convert, 'scale_image'), (ImageEnhance, 'Color'), (convert, 'quantize_image'),
            (convert, 'save_bmp'),
        ]
        pipeline = Mock()
        with ExitStack() as stack:
            for owner, name in stages:
                wrapped = stack.enter_context(patch.object(owner, name, wraps=getattr(owner, name)))
                pipeline.attach_mock(wrapped, name)
            output = self.convert_one(source)
        self.assertEqual([call[0] for call in pipeline.method_calls],
                         [name for _, name in stages])
        self.assertEqual(pipeline.to_rgb.call_args.args[0].size, (480, 803))
        with Image.open(source) as image:
            expected = image.transpose(Image.Transpose.ROTATE_270).crop((0, 1, 480, 801))
        self.assert_same_pixels(pipeline.Color.call_args.args[0], expected)
        self.assert_bmp_corners(output, PORTRAIT_SIZE, (2, 0, 3, 1))

    def test_orientation_modes_preserve_or_rotate_bmp_corners(self):
        cases = [
            ('auto', OUTPUT_SIZE, OUTPUT_SIZE, (0, 1, 2, 3)),
            ('auto', PORTRAIT_SIZE, PORTRAIT_SIZE, (0, 1, 2, 3)),
            ('landscape', OUTPUT_SIZE, OUTPUT_SIZE, (0, 1, 2, 3)),
            ('landscape', PORTRAIT_SIZE, OUTPUT_SIZE, (2, 0, 3, 1)),
        ]
        for mode, input_size, output_size, corner_order in cases:
            with self.subTest(mode=mode, input_size=input_size):
                source = save_image(asymmetric_image(input_size), self.src / 'corners.png')
                self.assert_bmp_corners(self.convert_one(source, mode), output_size, corner_order)

    def test_orient_image_rejects_unknown_orientation(self):
        for size in (OUTPUT_SIZE, PORTRAIT_SIZE):
            with self.subTest(size=size):
                with self.assertRaisesRegex(ValueError, "unsupported orientation: 'portrait'"):
                    convert.orient_image(Image.new('RGB', size), 'portrait')

    def test_cli_landscape_applies_size_rules_after_rotation(self):
        padded_cases = [
            ('fit-height', (600, 700), (560, 480), (120, 0)),
            ('fit-width', (300, 2000), (800, 120), (0, 180)),
        ]
        expected_outputs = {}
        for name, input_size, content_size, offset in padded_cases:
            original = asymmetric_image(input_size)
            save_image(original, self.src / f'{name}.png')
            clockwise = original.transpose(Image.Transpose.ROTATE_270)
            canvas = Image.new('RGB', OUTPUT_SIZE, 'white')
            canvas.paste(clockwise.resize(content_size, Image.Resampling.LANCZOS), offset)
            expected_outputs[f'{name}.bmp'] = canvas

        original = asymmetric_image((480, 801))
        # The original top row becomes the rightmost column after rotation.
        original.paste('yellow', (0, 0, 480, 1))
        save_image(original, self.src / 'crop-right.png')
        clockwise = original.transpose(Image.Transpose.ROTATE_270)
        expected_outputs['crop-right.bmp'] = clockwise.crop((0, 0, 800, 480))

        result = self.run_cli(self.src, '--orientation', 'landscape')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name for path in self.dst.iterdir()}, set(expected_outputs))
        for name, geometry in expected_outputs.items():
            with self.subTest(name=name):
                output = self.dst / name
                self.assert_bmp_header(output)
                saturated = ImageEnhance.Color(geometry).enhance(convert.SATURATION_FACTOR)
                with Image.open(output) as actual:
                    self.assert_same_pixels(actual, convert.quantize_image(saturated))

    def test_square_images_keep_landscape_canvas_in_both_modes(self):
        image = asymmetric_image((480, 480))
        source = save_image(image, self.src / 'square.png')
        expected = Image.new('RGB', OUTPUT_SIZE, 'white')
        expected.paste(image, (160, 0))
        for mode in ('auto', 'landscape'):
            with self.subTest(mode=mode):
                output = self.convert_one(source, mode)
                self.assert_bmp_header(output)
                with Image.open(output) as actual:
                    self.assert_same_pixels(actual, expected)

    def test_scale_image_centers_intact_content_on_white(self):
        cases = [
            ((1000, 1000), OUTPUT_SIZE, (480, 480), (160, 0)),
            ((480, 480), OUTPUT_SIZE, (480, 480), (160, 0)),
            ((201, 201), OUTPUT_SIZE, (201, 201), (299, 139)),
            ((301, 199), OUTPUT_SIZE, (301, 199), (249, 140)),
            ((700, 600), OUTPUT_SIZE, (560, 480), (120, 0)),
            ((701, 600), OUTPUT_SIZE, (560, 480), (120, 0)),
            ((600, 701), PORTRAIT_SIZE, (480, 560), (0, 120)),
            ((2000, 300), OUTPUT_SIZE, (800, 120), (0, 180)),
            ((2000, 1), OUTPUT_SIZE, (800, 1), (0, 239)),
            ((800, 479), OUTPUT_SIZE, (800, 479), (0, 0)),
            ((479, 800), PORTRAIT_SIZE, (479, 800), (0, 0)),
        ]
        for input_size, output_size, content_size, offset in cases:
            with self.subTest(input_size=input_size):
                original = asymmetric_image(input_size)
                content = original
                if content_size != input_size:
                    content = original.resize(content_size, Image.Resampling.LANCZOS)
                expected = Image.new('RGB', output_size, 'white')
                expected.paste(content, offset)
                self.assert_same_pixels(convert.scale_image(original, *output_size), expected)

    def test_scale_image_crops_extra_pixel_on_right_or_bottom(self):
        cases = [
            ((801, 480), OUTPUT_SIZE, (0, 0, 800, 480)),
            ((480, 801), PORTRAIT_SIZE, (0, 0, 480, 800)),
        ]
        for input_size, output_size, box in cases:
            with self.subTest(input_size=input_size):
                width, height = input_size
                original = asymmetric_image(input_size)
                original.paste('yellow', (width - 1, 0, width, height))
                original.paste('yellow', (0, height - 1, width, height))
                self.assert_same_pixels(convert.scale_image(original, *output_size),
                                        original.crop(box))

    def test_scale_image_resizes_to_fill_before_centered_crop(self):
        cases = [
            ((1001, 600), OUTPUT_SIZE, (800, 480), (0, 0, 800, 480)),
            ((600, 1001), PORTRAIT_SIZE, (480, 800), (0, 0, 480, 800)),
            ((1004, 600), OUTPUT_SIZE, (803, 480), (1, 0, 801, 480)),
            ((600, 1004), PORTRAIT_SIZE, (480, 803), (0, 1, 480, 801)),
        ]
        for input_size, output_size, resized_size, box in cases:
            with self.subTest(input_size=input_size):
                original = asymmetric_image(input_size)
                expected = original.resize(resized_size, Image.Resampling.LANCZOS).crop(box)
                self.assert_same_pixels(convert.scale_image(original, *output_size), expected)

    def test_alpha_png_composites_on_white(self):
        cases = [
            ('RGBA', [(240, 20, 60, 0), (20, 100, 200, 128)],
             (137, 177, 227)),
            ('LA', [(20, 0), (40, 128)], (147, 147, 147)),
        ]
        for mode, pixels, blended in cases:
            with self.subTest(mode=mode):
                source = self.src / f'{mode}.png'
                image = Image.new(mode, (2, 1))
                image.putdata(pixels)
                image.save(source)
                with Image.open(source) as opened:
                    converted = convert.to_rgb(opened)
                self.assertEqual(converted.mode, 'RGB')
                self.assertEqual(converted.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(converted.getpixel((1, 0)), blended)
                self.assert_bmp_header(self.convert_one(source))

    def test_palette_alpha_channel_composites_on_white(self):
        palette = Image.new('P', (2, 1))
        palette.putpalette([240, 20, 60, 20, 100, 200])
        palette.putdata([0, 1])
        alpha = Image.new('L', (2, 1))
        alpha.putdata([0, 128])
        converted = convert.to_rgb(Image.merge('PA', (palette, alpha)))
        self.assertEqual(converted.mode, 'RGB')
        self.assertEqual(converted.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(converted.getpixel((1, 0)), (137, 177, 227))

    def test_png_trns_composites_on_white(self):
        cases = [
            ('P', [0, 1, 2], bytes([0, 128, 255]), (137, 177, 227), (3, 7, 11)),
            ('L', [17, 40, 50], 17, (40, 40, 40), (50, 50, 50)),
            ('RGB', [(7, 8, 9), (20, 100, 200), (3, 7, 11)], (7, 8, 9),
             (20, 100, 200), (3, 7, 11)),
        ]
        for mode, pixels, transparency, second, third in cases:
            with self.subTest(mode=mode):
                source = self.src / f'trns-{mode}.png'
                image = Image.new(mode, (3, 1))
                if mode == 'P':
                    image.putpalette([240, 20, 60, 20, 100, 200, 3, 7, 11])
                image.putdata(pixels)
                image.save(source, transparency=transparency)
                with Image.open(source) as opened:
                    self.assertEqual(opened.mode, mode)
                    self.assertTrue(opened.has_transparency_data)
                    converted = convert.to_rgb(opened)
                self.assertEqual(converted.mode, 'RGB')
                pixels = [converted.getpixel((x, 0)) for x in range(3)]
                self.assertEqual(pixels, [(255, 255, 255), second, third])
                self.assert_bmp_header(self.convert_one(source))

    def test_opaque_palette_png_and_cmyk_jpeg_convert_to_rgb(self):
        palette_source = self.src / 'opaque.png'
        image = Image.new('P', (2, 1))
        image.putpalette([0, 255, 0, 255, 128, 0])
        image.putdata([0, 1])
        image.save(palette_source)
        cmyk_source = make_image(self.src / 'cmyk.jpg', mode='CMYK',
                                 color=(0, 255, 255, 0))
        cases = [(palette_source, 'P', (0, 255, 0)),
                 (cmyk_source, 'CMYK', (255, 0, 0))]
        for source, mode, expected in cases:
            with self.subTest(source=source.name):
                with Image.open(source) as opened:
                    self.assertEqual(opened.mode, mode)
                    self.assertFalse(opened.has_transparency_data)
                    converted = convert.to_rgb(opened)
                self.assertEqual(converted.mode, 'RGB')
                self.assertEqual(converted.getpixel((0, 0)), expected)
                self.assert_bmp_header(self.convert_one(source))

    def test_saturation_before_quantization(self):
        source = make_image(self.src / 'color.png', color=(100, 50, 30))
        with patch.object(convert, 'quantize_image', wraps=convert.quantize_image) as quantize:
            self.convert_one(source)
        self.assertEqual(convert.SATURATION_FACTOR, 3)
        self.assertEqual(quantize.call_args.args[0].getpixel((0, 0)), (174, 24, 0))

    def test_gradient_bmp_header_palette_and_levels(self):
        source = self.src / 'gradient.png'
        row = Image.frombytes('L', (800, 1), bytes(
            max(0, min(255, (x - 80) * 255 // 640)) for x in range(800)
        ))
        row.resize(OUTPUT_SIZE, Image.Resampling.NEAREST).save(source)
        destination = self.convert_one(source)
        self.assert_bmp_header(destination)
        with Image.open(destination) as image:
            self.assertEqual(image.mode, 'RGB')
            colors = {color for _, color in image.getcolors(maxcolors=800 * 480)}
            self.assertTrue(colors <= EXPECTED_COLORS)
            self.assertEqual(image.crop((0, 0, 10, 480)).getcolors(), [(4800, (0, 0, 0))])
            self.assertEqual(image.crop((790, 0, 800, 480)).getcolors(),
                             [(4800, (255, 255, 255))])
            self.assertGreater(len(image.crop((320, 0, 480, 480)).getcolors()), 1)

    def test_uniform_middle_gray_dithers(self):
        source = make_image(self.src / 'gray.png', mode='L', color=128)
        destination = self.convert_one(source)
        self.assert_bmp_header(destination)
        with Image.open(destination) as image:
            colors = {color for _, color in image.getcolors(maxcolors=800 * 480)}
        self.assertGreater(len(colors), 1)
        self.assertTrue(colors <= EXPECTED_COLORS)

    def test_cli_rejects_empty_directory_arguments(self):
        for argument, args in [('src-dir', ('',)), ('dst-dir', (self.src, ''))]:
            with self.subTest(argument=argument):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f'argument {argument}:', result.stderr)

    def test_cli_rejects_invalid_argument_count_and_orientation(self):
        cases = [
            ((), 'src-dir'),
            ((self.src, self.dst, 'extra'), 'unrecognized arguments'),
            ((self.src, '--orientation', 'portrait'), 'invalid choice'),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)

    def test_cli_rejects_invalid_input_and_output_paths(self):
        file = self.root / 'existing-file'
        file.touch()
        cases = [
            ((self.root / 'missing',), 'source folder'),
            ((file,), 'source folder'),
            ((self.src, file), 'output folder'),
            ((self.src, file / 'nested'), 'output folder'),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)

    def test_cli_converts_to_default_and_nested_output_paths(self):
        save_image(asymmetric_image(PORTRAIT_SIZE), self.src / 'Photo.JPG')
        result = self.run_cli(self.src)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.name for path in self.dst.iterdir()], ['Photo.bmp'])
        self.assert_bmp_corners(self.dst / 'Photo.bmp', PORTRAIT_SIZE, (0, 1, 2, 3))

        nested = self.root / 'a' / 'b' / 'c'
        result = self.run_cli(self.src, nested, '--orientation', 'landscape')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.name for path in nested.iterdir()], ['Photo.bmp'])
        self.assert_bmp_corners(nested / 'Photo.bmp', OUTPUT_SIZE, (2, 0, 3, 1))

    def test_cli_filters_and_sorts_inputs(self):
        make_image(self.src / 'z.png')
        make_image(self.src / 'A.JPEG')
        make_image(self.src / 'b.jpg')
        make_image(self.src / '.hidden.png')
        make_image(self.src / 'other.gif')
        folder = self.src / 'folder.png'
        folder.mkdir()
        make_image(folder / 'nested.png')
        (self.src / 'link.jpg').symlink_to(self.src / 'b.jpg')
        (self.src / 'broken.png').symlink_to(self.src / 'missing')

        result = self.run_cli(self.src)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name for path in self.dst.iterdir()}, {'A.bmp', 'b.bmp', 'z.bmp'})
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(str(self.src))],
                         [f'{self.src / name} -> {self.dst / output}' for name, output in
                          [('A.JPEG', 'A.bmp'), ('b.jpg', 'b.bmp'), ('z.png', 'z.bmp')]])

    def test_cli_converts_only_the_first_apng_frame(self):
        source = self.src / 'animated.png'
        first = Image.new('RGB', OUTPUT_SIZE, 'blue')
        second = Image.new('RGB', OUTPUT_SIZE, 'red')
        first.save(source, save_all=True, append_images=[second])
        with Image.open(source) as opened:
            self.assertEqual(opened.n_frames, 2)

        result = self.run_cli(self.src)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.name for path in self.dst.iterdir()], ['animated.bmp'])
        output = self.dst / 'animated.bmp'
        self.assert_bmp_header(output)
        with Image.open(output) as image:
            self.assert_same_pixels(image, first)

    def test_cli_reports_empty_input_and_succeeds(self):
        result = self.run_cli(self.src)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('No input images', result.stdout)
        self.assertEqual(list(self.dst.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'Requires POSIX file permissions')
    def test_new_bmp_permissions_follow_umask(self):
        make_image(self.src / 'photo.png')
        for mask, mode in [(0o022, 0o644), (0o077, 0o600)]:
            with self.subTest(umask=oct(mask)):
                destination = self.root / f'umask-{mask:03o}'
                result = self.run_cli(self.src, destination, umask=mask)
                self.assertEqual(result.returncode, 0, result.stderr)
                bmp = destination / 'photo.bmp'
                self.assertEqual(stat.S_IMODE(bmp.stat().st_mode), mode)
                self.assert_bmp_header(bmp)

    def test_corrupt_input_reports_failure_and_continues(self):
        (self.src / 'a-damaged.jpg').write_bytes(b'not an image')
        make_image(self.src / 'z-valid.png')
        result = self.run_cli(self.src)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('a-damaged.jpg', result.stderr)
        self.assertIn('cannot identify image file', result.stderr)
        self.assertEqual({path.name for path in self.dst.iterdir()}, {'z-valid.bmp'})
        self.assert_bmp_header(self.dst / 'z-valid.bmp')

    def test_decompression_bomb_reports_failure_and_continues(self):
        make_image(self.src / 'a-large.png', size=(1000, 1000))
        make_image(self.src / 'z-valid.png')
        with patch.object(Image, 'MAX_IMAGE_PIXELS', 400_000):
            status, _, stderr = self.run_main()
        self.assertNotEqual(status, 0)
        self.assertIn('a-large.png', stderr)
        self.assertIn('DecompressionBombError', stderr)
        self.assertEqual({path.name for path in self.dst.iterdir()}, {'z-valid.bmp'})
        self.assert_bmp_header(self.dst / 'z-valid.bmp')

    def test_name_conflicts_are_reported_before_any_conversion(self):
        for name in ['photo.jpg', 'Photo.png', 'same.jpeg', 'same.png', 'a-valid.png']:
            make_image(self.src / name)
        self.dst.mkdir()
        existing = make_image(self.dst / 'photo.bmp', color='white')
        original = existing.read_bytes()
        messages = StringIO()

        def check_conflicts(src_file, dst_file, orientation):
            for name in ['photo.jpg', 'Photo.png', 'same.jpeg', 'same.png']:
                self.assertIn(f'{name}: conflicting output name', messages.getvalue())
            apply(src_file, dst_file, orientation)

        apply = convert.apply_floyd_steinberg
        with patch.object(convert, 'apply_floyd_steinberg', side_effect=check_conflicts) as run, \
                redirect_stdout(StringIO()), redirect_stderr(messages):
            status = convert.main([str(self.src)])
        self.assertNotEqual(status, 0)
        run.assert_called_once_with(self.src / 'a-valid.png', self.dst / 'a-valid.bmp', 'auto')
        self.assertEqual(existing.read_bytes(), original)
        self.assertEqual({path.name for path in self.dst.iterdir()}, {'photo.bmp', 'a-valid.bmp'})

    def test_partial_save_failure_preserves_existing_output_and_cleans_temp(self):
        make_image(self.src / 'a-fails.png')
        make_image(self.src / 'z-valid.png')
        self.dst.mkdir()
        existing = make_image(self.dst / 'a-fails.bmp', color='white')
        original = existing.read_bytes()
        save = Image.Image.save
        attempts = []

        def fail_first_save(image, file, *, format):
            attempts.append(file)
            if len(attempts) == 1:
                self.assertEqual(format, 'BMP')
                self.assert_temp_path(Path(file.name))
                file.write(b'partial BMP')
                raise OSError('simulated save failure')
            return save(image, file, format=format)

        with patch.object(Image.Image, 'save', autospec=True, side_effect=fail_first_save):
            status, _, stderr = self.run_main()
        self.assertTrue(all(file.closed for file in attempts))
        self.assert_failed_write(status, stderr, existing, original, 'simulated save failure')

    def test_replace_failure_preserves_existing_output_and_cleans_temp(self):
        make_image(self.src / 'a-fails.png')
        make_image(self.src / 'z-valid.png')
        self.dst.mkdir()
        existing = make_image(self.dst / 'a-fails.bmp', color='white')
        original = existing.read_bytes()
        replace = convert.os.replace

        def fail_first_replace(temp, destination):
            self.assert_temp_path(temp)
            self.assert_bmp_header(temp)
            if destination == existing:
                raise OSError('simulated replace failure')
            return replace(temp, destination)

        with patch.object(convert.os, 'replace', side_effect=fail_first_replace):
            status, _, stderr = self.run_main()
        self.assert_failed_write(status, stderr, existing, original, 'simulated replace failure')

    def assert_temp_path(self, path):
        self.assertEqual(path.parent, self.dst)
        self.assertTrue(path.name.startswith('.'))
        self.assertTrue(path.name.endswith('.tmp'))

    def assert_failed_write(self, status, stderr, existing, original, reason):
        self.assertNotEqual(status, 0)
        self.assertIn('a-fails.png', stderr)
        self.assertIn(reason, stderr)
        self.assertEqual(existing.read_bytes(), original)
        self.assertEqual({path.name for path in self.dst.iterdir()}, {existing.name, 'z-valid.bmp'})
        self.assert_bmp_header(self.dst / 'z-valid.bmp')
