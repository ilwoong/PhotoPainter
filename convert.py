import argparse
from collections import Counter
from fractions import Fraction
import os
from pathlib import Path
import sys
from uuid import uuid4

from PIL import Image, ImageEnhance, ImageOps

SRC_EXT = ['.jpg', '.jpeg', '.png']
DST_EXT = '.bmp'
SATURATION_FACTOR = 3
LANDSCAPE_SIZE = (800, 480)
PORTRAIT_SIZE = (480, 800)
ORIENTATIONS = ('auto', 'landscape')

BLACK = (0x00, 0x00, 0x00)
WHITE = (0xFF, 0xFF, 0xFF)
GREEN = (0x00, 0xFF, 0x00)
BLUE = (0x00, 0x00, 0xFF)
RED = (0xFF, 0x00, 0x00)
YELLOW = (0xFF, 0xFF, 0x00)
ORANGE = (0xFF, 0x80, 0x00)
PALETTE_7C = (BLACK, WHITE, GREEN, BLUE, RED, YELLOW, ORANGE)

palette7c = Image.new('P', (1, 1))
palette7c.putpalette(bytes(
    channel for color in PALETTE_7C + (BLACK,) * 249 for channel in color
))


def to_rgb(image: Image.Image) -> Image.Image:
    if image.has_transparency_data:
        foreground = image.convert('RGBA')
        background = Image.new('RGBA', foreground.size, WHITE)
        return Image.alpha_composite(background, foreground).convert('RGB')
    return image.convert('RGB')


def orient_image(
    image: Image.Image, orientation: str
) -> tuple[Image.Image, tuple[int, int]]:
    if orientation not in ORIENTATIONS:
        raise ValueError(f'unsupported orientation: {orientation!r}')
    if image.width >= image.height:
        return image, LANDSCAPE_SIZE
    if orientation == 'landscape':
        return image.transpose(Image.Transpose.ROTATE_270), LANDSCAPE_SIZE
    return image, PORTRAIT_SIZE


def scale_image(
    image: Image.Image,
    target_width: int = LANDSCAPE_SIZE[0],
    target_height: int = LANDSCAPE_SIZE[1],
) -> Image.Image:
    width, height = image.size
    target_size = (target_width, target_height)
    pad = width == height or width < target_width or height < target_height

    # Exact ratios keep a fitted edge from losing a pixel to rounding.
    width_scale = Fraction(target_width, width)
    height_scale = Fraction(target_height, height)
    scale = min(width_scale, height_scale, 1) if pad else max(width_scale, height_scale)
    new_width = max(1, int(width * scale))
    new_height = max(1, int(height * scale))
    resized_size = (new_width, new_height)
    if resized_size != image.size:
        image = image.resize(resized_size, Image.Resampling.LANCZOS)
    if resized_size == target_size:
        return image
    if pad:
        canvas = Image.new('RGB', target_size, WHITE)
        canvas.paste(image, ((target_width - new_width) // 2,
                             (target_height - new_height) // 2))
        return canvas

    left = (new_width - target_width) // 2
    top = (new_height - target_height) // 2
    return image.crop((left, top, left + target_width, top + target_height))


def quantize_image(image: Image.Image) -> Image.Image:
    return image.quantize(
        dither=Image.Dither.FLOYDSTEINBERG, palette=palette7c
    ).convert('RGB')


def save_bmp(image, dst_file):
    temp_path = Path(dst_file).parent / f'.{uuid4().hex}.tmp'
    # Exclusive creation lets the OS apply the umask to the file's permissions.
    temp_file = temp_path.open('xb')
    try:
        with temp_file:
            image.save(temp_file, format='BMP')
        os.replace(temp_path, dst_file)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def apply_floyd_steinberg(src_file, dst_file, orientation='auto'):
    print(f'{src_file} -> {dst_file}')
    with Image.open(src_file) as image:
        rgb = to_rgb(ImageOps.exif_transpose(image))

    oriented, target_size = orient_image(rgb, orientation)
    print('    {} x {} -> {} x {}'.format(*oriented.size, *target_size))
    scaled = scale_image(oriented, *target_size)
    saturated = ImageEnhance.Color(scaled).enhance(SATURATION_FACTOR)
    save_bmp(quantize_image(saturated), dst_file)


def collect_inputs(src_dir):
    with os.scandir(src_dir) as entries:
        inputs = [
            Path(entry.path)
            for entry in entries
            if not entry.name.startswith('.')
            and os.path.splitext(entry.name)[1].lower() in SRC_EXT
            and entry.is_file(follow_symlinks=False)
        ]
    return sorted(inputs, key=lambda path: path.name)


def run_batch(src_dir, dst_dir, orientation='auto'):
    try:
        inputs = collect_inputs(src_dir)
    except OSError as error:
        print(f'Cannot read source folder {src_dir}: {error}', file=sys.stderr)
        return 1
    if not inputs:
        print(f'No input images found in {src_dir}.')
        return 0

    outputs = [Path(dst_dir) / (path.stem + DST_EXT) for path in inputs]
    name_counts = Counter(path.name.casefold() for path in outputs)
    jobs = []
    failures = 0
    for src_file, dst_file in zip(inputs, outputs):
        if name_counts[dst_file.name.casefold()] > 1:
            print(f'{src_file.name}: conflicting output name {dst_file.name}',
                  file=sys.stderr)
            failures += 1
        else:
            jobs.append((src_file, dst_file))

    for src_file, dst_file in jobs:
        try:
            apply_floyd_steinberg(src_file, dst_file, orientation)
        except (OSError, ValueError, SyntaxError, EOFError,
                Image.DecompressionBombError) as error:
            print(f'{src_file.name}: {type(error).__name__}: {error}', file=sys.stderr)
            failures += 1

    print(f'Converted {len(inputs) - failures} of {len(inputs)} images, {failures} failed.')
    return int(failures > 0)


def parse_arguments(argv=None):
    def parse_path(value):
        if not value:
            raise argparse.ArgumentTypeError('path must not be empty')
        return Path(value)

    parser = argparse.ArgumentParser(description='Convert photos for PhotoPainter.')
    parser.add_argument('src_dir', metavar='src-dir', type=parse_path)
    parser.add_argument('dst_dir', metavar='dst-dir', type=parse_path, nargs='?',
                        help='Output folder (default: src-dir/output)')
    parser.add_argument('--orientation', choices=ORIENTATIONS, default='auto')
    args = parser.parse_args(argv)

    if not args.src_dir.is_dir():
        parser.error(f'source folder does not exist or is not a directory: {args.src_dir}')
    if args.dst_dir is None:
        args.dst_dir = args.src_dir / 'output'
    try:
        os.makedirs(args.dst_dir, exist_ok=True)
    except OSError as error:
        parser.error(f'cannot create output folder {args.dst_dir}: {error}')
    return args


def main(argv=None):
    args = parse_arguments(argv)
    return run_batch(args.src_dir, args.dst_dir, args.orientation)


if __name__ == '__main__':
    sys.exit(main())
