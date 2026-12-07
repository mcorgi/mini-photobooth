"""PiTFT photobooth with real USB thermal printing."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from enum import Enum, auto
import os
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pygame
from PIL import Image, ImageEnhance, ImageFilter, ImageOps


# ============================================================
# CONFIGURATION
# ============================================================

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
GRAY = (170, 170, 170)

FLASH_PIN = 4  # BCM GPIO4 on the Pi Cobbler drives the ring's MOSFET.
SHUTTER_PIN = 16  # Green arcade button
FILTER_PIN = 17
RETAKE_PIN = 26  # Red arcade button. GPIO22 is reserved for frame selection.
MODE_PIN = 23
QUIT_PIN = 27

BUTTON_PINS = [
    SHUTTER_PIN,
    FILTER_PIN,
    RETAKE_PIN,
    MODE_PIN,
    QUIT_PIN,
]

FILTER_NAMES = ("Pixel Avatar", "Outline", "Funny")
FILTER_STEPS = len(FILTER_NAMES) + 1

DEBOUNCE_SECONDS = 0.05
FPS = 30
CAMERA_TIMEOUT_SECONDS = 10.0

PREVIEW_SIZE = (256, 192)
PREVIEW_POS = (32, 24)
FILTER_TOUCH = (160, 0, 160, 24)

DEFAULT_CAMERA_SIZE = "1280x960"
DEFAULT_LIVE_SIZE = "480x360"

# Outline produces binary black lines.
OUTLINE_DITHER = False
OUTLINE_THRESHOLD = 128

# Fixed-center Funny settings.
FUNNY_STRENGTH = 0.65
_funny_maps = {}

PRINTER_WIDTH = 384
PRINTER_BAND_HEIGHT = 48


# ============================================================
# PHOTO MODES
# ============================================================

class PhotoMode(Enum):
    SINGLE_PHOTO = "Single Photo"
    PHOTO_STRIP = "Photo Strip (4)"
    PHOTO_GRID = "Photo Grid (4)"

    @property
    def count(self):
        return 1 if self == PhotoMode.SINGLE_PHOTO else 4


class State(Enum):
    IDLE = auto()
    COUNTDOWN = auto()
    CAPTURING = auto()
    PROCESSING = auto()
    REVIEW = auto()
    PRINTING = auto()


# ============================================================
# BUTTON DEBOUNCING
# ============================================================

class DebouncedButton:
    def __init__(self, pressed, now):
        self.raw = self.stable = pressed
        self.changed = now
        self.armed = not pressed
        self.pending = False
        self.allowed = False

    def update(self, pressed, now, falling_edge, eligible=True):
        if pressed != self.raw:
            self.raw = pressed
            self.changed = now

        if falling_edge and self.armed and not self.pending:
            self.pending = True
            self.allowed = eligible

        if now - self.changed < DEBOUNCE_SECONDS:
            return False

        if not self.raw:
            self.stable = False
            self.armed = True
            self.pending = False

        elif not self.stable:
            self.stable = True
            self.armed = False
            accepted = self.pending and self.allowed and eligible
            self.pending = False
            return accepted

        return False


# ============================================================
# IMAGE FILTERS
# ============================================================

def parse_size(text):
    w, h = text.lower().split("x")
    size = (int(w), int(h))

    if min(size) <= 0:
        raise ValueError("Image dimensions must be positive")

    return size


def current_filter_name(filter_index):
    if filter_index < len(FILTER_NAMES):
        return FILTER_NAMES[filter_index]
    return None


def filter_label(filter_index):
    if filter_index < len(FILTER_NAMES):
        return FILTER_NAMES[filter_index]
    return "Off"


def outline_sketch(gray):
    """Create dark, bold black lines on a white background."""
    import cv2

    gray = ImageOps.autocontrast(
        gray.convert("L"),
        cutoff=1
    )

    original_size = gray.size
    width, height = original_size

    # Bound processing cost and keep stroke sizes manageable.
    scale = min(
        1.0,
        480.0 / float(max(width, height))
    )

    work_size = (
        max(1, round(width * scale)),
        max(1, round(height * scale))
    )

    work = gray.resize(
        work_size,
        Image.Resampling.LANCZOS
    )

    pixels = np.array(work, dtype=np.uint8)

    # Reduce small noise before extracting lines.
    pixels = cv2.medianBlur(pixels, 5)

    lines = cv2.adaptiveThreshold(
        pixels,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        21,
        3
    )

    # Expand black areas to make lines thicker.
    lines = cv2.erode(
        lines,
        np.ones((2, 2), dtype=np.uint8),
        iterations=1
    )

    result = Image.fromarray(lines)

    if result.size != original_size:
        result = result.resize(
            original_size,
            Image.Resampling.NEAREST
        )

    return result


def pixel_avatar(gray):
    """Create a coarse, four-tone pixel portrait."""
    width, height = gray.size

    tiny_width = min(64, width)
    tiny_height = max(
        1,
        round(height * tiny_width / width)
    )

    tiny = gray.resize(
        (tiny_width, tiny_height),
        Image.Resampling.BOX
    )

    # Keep four gray levels: 0, 85, 170, 255.
    tiny = tiny.point([
        (value // 32) * 255 / 7
        for value in range(256)
    ])

    return tiny.resize(
        gray.size,
        Image.Resampling.NEAREST
    )


def funny_image(source, live=False):
    """Fixed-center funhouse mirror; no face or eye detection."""
    import cv2

    gray = np.asarray(
        source.convert("L"),
        dtype=np.uint8
    )

    height, width = gray.shape

    strength = min(
        0.85,
        max(0.0, FUNNY_STRENGTH)
    )

    key = (width, height, strength)
    maps = _funny_maps.get(key)

    if maps is None:
        yy, xx = np.mgrid[
            0:height,
            0:width
        ].astype(np.float32)

        cx = (width - 1) * 0.50
        cy = (height - 1) * 0.47

        radius_x = max(
            1.0,
            (width - 1) * 0.60
        )

        radius_y = max(
            1.0,
            (height - 1) * 0.65
        )

        dx = xx - cx
        dy = yy - cy

        distance = np.sqrt(
            (dx / radius_x) ** 2
            + (dy / radius_y) ** 2
        )

        transition = np.clip(
            (distance - 0.45) / 0.55,
            0.0,
            1.0
        )

        smooth_transition = (
            transition * transition
            * (3.0 - 2.0 * transition)
        )

        factor = (
            1.0
            - strength * (1.0 - smooth_transition)
        )

        map_x = np.clip(
            cx + dx * factor,
            0,
            width - 1
        ).astype(np.float32)

        map_y = np.clip(
            cy + dy * factor,
            0,
            height - 1
        ).astype(np.float32)

        maps = (map_x, map_y)

        # Retain live and capture maps without unbounded growth.
        if len(_funny_maps) >= 2:
            _funny_maps.pop(
                next(iter(_funny_maps))
            )

        _funny_maps[key] = maps

    result = cv2.remap(
        gray,
        maps[0],
        maps[1],
        interpolation=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE
    )

    return Image.fromarray(result)


def filter_grayscale(source, filter_name, live=False):
    gray = ImageOps.autocontrast(source.convert("L"))

    if filter_name == "Pixel Avatar":
        return pixel_avatar(gray)

    if filter_name == "Funny":
        return funny_image(gray, live=live)

    if filter_name == "Outline":
        return outline_sketch(gray)

    return gray


def monochrome(image, filter_name):
    if filter_name == "Outline" and not OUTLINE_DITHER:
        return image.point(
            lambda p: 0 if p < OUTLINE_THRESHOLD else 255,
            mode="1"
        )

    return image.convert(
        "1",
        dither=Image.Dither.FLOYDSTEINBERG
    )


def apply_filter(surface, filter_name):
    source = Image.frombytes(
        "RGB",
        surface.get_size(),
        pygame.image.tostring(surface, "RGB")
    )

    gray = filter_grayscale(
        source,
        filter_name,
        live=True
    )

    result = monochrome(gray, filter_name)

    if filter_name is None:
        return surface.copy(), result

    preview_image = (
        gray
        if filter_name in ("Outline", "Pixel Avatar", "Funny")
        else result
    ).convert("RGB")

    preview = pygame.image.fromstring(
        preview_image.tobytes(),
        preview_image.size,
        "RGB"
    ).copy()

    return preview, result


# ============================================================
# PHOTO COMPOSITION
# ============================================================

def compose_image(photos, mode, filter_name=None, color=False):
    if len(photos) != mode.count:
        raise ValueError("Incorrect photo count for selected mode")

    photos = [
        photo.convert("RGB") if color
        else filter_grayscale(photo, filter_name)
        for photo in photos
    ]

    if mode == PhotoMode.SINGLE_PHOTO:
        photo = photos[0]

        image = photo.resize(
            (
                PRINTER_WIDTH,
                max(
                    1,
                    round(photo.height * PRINTER_WIDTH / photo.width)
                )
            ),
            Image.Resampling.LANCZOS
        )

    else:
        margin = 8
        gap = 8

        columns = 2 if mode == PhotoMode.PHOTO_GRID else 1
        rows = mode.count // columns

        width = (
            PRINTER_WIDTH - 2 * margin
            - (columns - 1) * gap
        ) // columns

        height = width * 3 // 4

        image = Image.new(
            "RGB" if color else "L",
            (
                PRINTER_WIDTH,
                2 * margin + rows * height + (rows - 1) * gap
            ),
            "white"
        )

        for index, photo in enumerate(photos):
            crop = ImageOps.fit(
                photo,
                (width, height),
                method=Image.Resampling.LANCZOS
            )

            row, column = divmod(index, columns)

            image.paste(
                crop,
                (
                    margin + column * (width + gap),
                    margin + row * (height + gap)
                )
            )

    return image


def compose_output(photos, mode, filter_name=None):
    return monochrome(
        compose_image(photos, mode, filter_name),
        filter_name
    )


def make_review_preview(photos, mode, filter_name=None):
    image = compose_image(
        photos,
        mode,
        filter_name,
        color=filter_name is None
    )

    image = ImageOps.contain(
        image,
        PREVIEW_SIZE,
        Image.Resampling.LANCZOS
    ).convert("RGB")

    return pygame.image.fromstring(
        image.tobytes(),
        image.size,
        "RGB"
    ).copy()


def save_output(
    photos, mode, output_dir, filter_name=None, path=None
):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    suffix = {
        PhotoMode.SINGLE_PHOTO: "single",
        PhotoMode.PHOTO_STRIP: "strip",
        PhotoMode.PHOTO_GRID: "grid"
    }[mode]

    path = path or output_dir / (
        time.strftime("%Y%m%d-%H%M%S")
        + "-"
        + uuid4().hex[:8]
        + "-"
        + suffix
        + ".png"
    )

    compose_output(
        photos,
        mode,
        filter_name
    ).save(path)

    return path


# ============================================================
# REAL THERMAL PRINTER
# ============================================================

def print_png(path, device="/dev/usb/lp0"):
    """
    Print an image using ESC/POS GS v 0 raster commands.

    Uses the same 48-pixel band method that was
    successfully tested with the DFRobot printer.
    """

    print("Opening printer:", device)

    with Image.open(path) as image_file:
        image = image_file.convert("1")

    if image.width != PRINTER_WIDTH:
        new_height = max(
            1,
            round(
                image.height * PRINTER_WIDTH / image.width
            )
        )

        image = image.resize(
            (PRINTER_WIDTH, new_height),
            Image.Resampling.NEAREST
        )

    print("Image dimensions:", image.size)

    with open(device, "wb", buffering=0) as printer:

        printer.write(b"\x1b@")

        for top in range(0, image.height, PRINTER_BAND_HEIGHT):

            band = image.crop((
                0,
                top,
                PRINTER_WIDTH,
                min(
                    top + PRINTER_BAND_HEIGHT,
                    image.height
                )
            ))

            # Pillow: 1 = white.
            # Printer raster: 1 = black.
            raster = bytes(
                byte ^ 0xFF
                for byte in band.tobytes()
            )

            width_bytes = PRINTER_WIDTH // 8
            height = band.height

            header = (
                b"\x1d\x76\x30\x00"
                + width_bytes.to_bytes(2, "little")
                + height.to_bytes(2, "little")
            )

            printer.write(header + raster)
            printer.flush()

            time.sleep(0.2)

        printer.write(b"\n\n\n")
        printer.flush()

    print("Print data sent:", path)


# ============================================================
# PHOTOBOOTH STATE MACHINE
# ============================================================

class Session:
    def __init__(self, now):
        self.state = State.IDLE
        self.state_started = now
        self.selected_mode = PhotoMode.SINGLE_PHOTO
        self.photo = None
        self.photos = []
        self.output_path = None
        self.error = None

    def enter(self, state, now):
        self.state = state
        self.state_started = now

        if state in (State.IDLE, State.COUNTDOWN):
            self.photo = None

        print("State:", state.name)

    def fail(self, error, now):
        self.photos.clear()
        self.output_path = None
        self.error = str(error)
        self.enter(State.IDLE, now)
        print("Session failed:", self.error)

    def advance(
        self,
        now,
        shutter=False,
        retake=False,
        mode=False
    ):
        if retake and self.state in (
            State.COUNTDOWN,
            State.CAPTURING,
            State.PROCESSING,
            State.REVIEW
        ):
            self.photos.clear()
            self.output_path = None
            self.error = None
            self.enter(State.IDLE, now)
            return

        elapsed = now - self.state_started

        if self.state == State.IDLE:
            if mode:
                modes = tuple(PhotoMode)
                index = modes.index(self.selected_mode)
                self.selected_mode = modes[
                    (index + 1) % len(modes)
                ]

            if shutter:
                self.photos.clear()
                self.output_path = None
                self.error = None
                self.enter(State.COUNTDOWN, now)

        elif self.state == State.COUNTDOWN:
            if elapsed >= 3.0:
                self.enter(State.CAPTURING, now)

        elif self.state == State.CAPTURING:
            if elapsed >= 1.0 and self.photo is not None:
                self.photos.append(self.photo)

                if len(self.photos) < self.selected_mode.count:
                    self.enter(State.COUNTDOWN, now)
                else:
                    self.enter(State.PROCESSING, now)

        elif self.state == State.PROCESSING:
            if elapsed >= 1.0 and self.output_path is not None:
                self.enter(State.REVIEW, now)

        elif self.state == State.REVIEW and shutter:
            self.enter(State.PRINTING, now)

        elif self.state == State.PRINTING:
            # A background worker controls completion.
            pass


# ============================================================
# PYGAME UI
# ============================================================

def draw_ui(
    screen,
    session,
    filter_index,
    image,
    font_small,
    font_message,
    font_countdown,
    now,
    camera_failed=False,
    font_button=None
):
    screen.fill(BLACK)

    if image is not None:
        rect = image.get_rect().fit(
            pygame.Rect(PREVIEW_POS, PREVIEW_SIZE)
        )

        screen.blit(
            pygame.transform.smoothscale(image, rect.size),
            rect
        )

    header = (24, 24, 24)
    pygame.draw.rect(screen, header, (0, 0, 320, 24))

    mode = {
        PhotoMode.SINGLE_PHOTO: "Single Photo",
        PhotoMode.PHOTO_STRIP: "Strip (4)",
        PhotoMode.PHOTO_GRID: "Grid (4)"
    }[session.selected_mode]

    label = font_small.render(
        "Mode: " + mode,
        True,
        WHITE
    )
    screen.blit(
        label,
        label.get_rect(midleft=(8, 12))
    )

    label = font_small.render(
        "Filter: " + filter_label(filter_index),
        True,
        GRAY
    )
    screen.blit(
        label,
        label.get_rect(midright=(312, 12))
    )

    state = session.state

    button_labels = (
        ("Quit", 36, True),
        ("Mode", 92, state == State.IDLE),
        (
            "Filter",
            204,
            state in (
                State.IDLE,
                State.COUNTDOWN,
                State.REVIEW
            )
        ),
    )

    for caption, y, enabled in button_labels:
        color = GRAY if enabled else (70, 70, 70)
        pygame.draw.line(screen, color, (0, y), (2, y))

        text = (font_button or font_small).render(
            caption, True, color
        )
        screen.blit(
            text,
            text.get_rect(midleft=(4, y))
        )

    elapsed = now - session.state_started
    message = None
    status = "Green: Capture"

    if state == State.COUNTDOWN:
        message = str(max(1, 3 - int(elapsed)))
        status = "Photo {} of {}".format(
            len(session.photos) + 1,
            session.selected_mode.count
        )

    elif state == State.CAPTURING:
        status = "Capturing {} of {}".format(
            len(session.photos) + 1,
            session.selected_mode.count
        )

    elif state == State.PROCESSING:
        message = "Processing..."
        status = {
            PhotoMode.SINGLE_PHOTO: "Preparing photo",
            PhotoMode.PHOTO_STRIP: "Making your photo strip",
            PhotoMode.PHOTO_GRID: "Making your photo grid"
        }[session.selected_mode]

    elif state == State.REVIEW:
        status = "Green: Print    Red: Back"

    elif state == State.PRINTING:
        message = "Printing..."
        status = "Sending to printer"

    elif camera_failed:
        message = "Camera unavailable"
        status = "Restart the application"

    elif session.error:
        message = "Print/photo failed"
        status = "Check terminal; retry"

    elif image is None:
        message = "Ready!"

    if message is not None:
        font = (
            font_countdown
            if state == State.COUNTDOWN
            else font_message
        )

        text = font.render(message, True, WHITE)
        rect = text.get_rect(center=(160, 120))

        pygame.draw.rect(
            screen,
            BLACK,
            rect.inflate(16, 8),
            border_radius=6
        )

        screen.blit(text, rect)

    text = font_small.render(status, True, GRAY)
    screen.blit(
        text,
        text.get_rect(center=(160, 228))
    )


# ============================================================
# MAIN
# ============================================================

def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--desktop",
        action="store_true",
        help="Use desktop window instead of PiTFT"
    )

    parser.add_argument(
        "--camera",
        action="store_true",
        help="Use the Raspberry Pi camera"
    )

    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).parent / "output")
    )

    parser.add_argument(
        "--camera-size",
        default=DEFAULT_CAMERA_SIZE
    )

    parser.add_argument(
        "--live-size",
        default=DEFAULT_LIVE_SIZE
    )

    parser.add_argument(
        "--printer-device",
        default="/dev/usb/lp0",
        help="USB printer device"
    )

    args = parser.parse_args()

    try:
        camera_size = parse_size(args.camera_size)
        live_size = parse_size(args.live_size)
    except (ValueError, TypeError):
        parser.error("Camera sizes must be positive WxH values")

    GPIO = None
    pitft = None
    camera = None
    print_executor = None
    flash_ready = False
    flash_request = False

    try:
        # ----------------------------------------------------
        # GPIO / PiTFT setup
        # ----------------------------------------------------

        if not args.desktop:
            os.environ["SDL_MOUSEDRV"] = "dummy"
            os.environ["SDL_MOUSEDEV"] = "/dev/null"
            os.environ["DISPLAY"] = ""

            import RPi.GPIO as GPIO
            import pigame

            GPIO.setmode(GPIO.BCM)
            if args.camera:
                GPIO.setup(FLASH_PIN, GPIO.OUT, initial=GPIO.LOW)
                flash_ready = True

            for pin in BUTTON_PINS:
                GPIO.setup(
                    pin,
                    GPIO.IN,
                    pull_up_down=GPIO.PUD_UP
                )

        pygame.init()

        if not args.desktop:
            pitft = pigame.PiTft()

            for pin in (
                SHUTTER_PIN,
                FILTER_PIN,
                RETAKE_PIN,
                MODE_PIN
            ):
                GPIO.add_event_detect(
                    pin,
                    GPIO.FALLING,
                    bouncetime=50
                )

        screen = pygame.display.set_mode((320, 240))
        pygame.display.set_caption("Mini Photobooth")
        pygame.mouse.set_visible(False)

        font_title = pygame.font.Font(None, 30)
        font_message = pygame.font.Font(None, 30)
        font_small = pygame.font.Font(None, 18)
        font_button = pygame.font.Font(None, 14)
        font_countdown = pygame.font.Font(None, 88)

        clock = pygame.time.Clock()

        # ----------------------------------------------------
        # Camera setup
        # ----------------------------------------------------

        if args.camera:
            from picamera2 import Picamera2
            from libcamera import controls

            camera = Picamera2()

            config = camera.create_preview_configuration(
                main={
                    "size": camera_size,
                    "format": "BGR888"
                },
                controls={
                    "AfMode": controls.AfModeEnum.Continuous
                },
                queue=False
            )

            camera.configure(config)
            camera.start(show_preview=False)

        # ----------------------------------------------------
        # Session setup
        # ----------------------------------------------------

        live_frame = None
        live_filtered_frame = None

        filter_index = len(FILTER_NAMES)
        filter_touch = pygame.Rect(FILTER_TOUCH)

        review_photo = None

        frame_job = None
        frame_job_started = None
        job_is_photo = False
        camera_failed = False

        session = Session(time.monotonic())

        print_executor = ThreadPoolExecutor(max_workers=1)
        print_future = None

        action_pins = (
            SHUTTER_PIN,
            FILTER_PIN,
            RETAKE_PIN,
            MODE_PIN
        )

        button_states = {
            SHUTTER_PIN: (
                State.IDLE,
                State.REVIEW
            ),
            FILTER_PIN: (
                State.IDLE,
                State.COUNTDOWN,
                State.REVIEW
            ),
            RETAKE_PIN: (
                State.COUNTDOWN,
                State.CAPTURING,
                State.PROCESSING,
                State.REVIEW
            ),
            MODE_PIN: (
                State.IDLE,
            ),
        }

        buttons = {
            pin: DebouncedButton(
                (
                    False
                    if GPIO is None
                    else GPIO.input(pin) == GPIO.LOW
                ),
                session.state_started
            )
            for pin in action_pins
        }

        keys_down = set()
        running = True

        # ----------------------------------------------------
        # Main Pygame loop
        # ----------------------------------------------------

        while running:
            if pitft is not None:
                pitft.update()

            now = time.monotonic()

            shutter_pressed = False
            retake_pressed = False
            mode_pressed = False
            filter_pressed = False

            # -----------------------------------------------
            # Keyboard / mouse events
            # -----------------------------------------------

            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False

                elif event.type == pygame.KEYDOWN:
                    if event.key in (
                        pygame.K_ESCAPE,
                        pygame.K_q
                    ):
                        running = False

                    elif event.key not in keys_down:
                        keys_down.add(event.key)

                        if event.key == pygame.K_SPACE:
                            shutter_pressed = True
                        elif event.key == pygame.K_r:
                            retake_pressed = True
                        elif event.key == pygame.K_m:
                            mode_pressed = True
                        elif event.key == pygame.K_f:
                            filter_pressed = True

                elif event.type == pygame.KEYUP:
                    keys_down.discard(event.key)

                elif event.type == pygame.MOUSEBUTTONDOWN:
                    if event.button == 1:
                        if filter_touch.collidepoint(event.pos):
                            filter_pressed = True

            # -----------------------------------------------
            # Physical GPIO buttons
            # -----------------------------------------------

            if GPIO is not None:
                if GPIO.input(QUIT_PIN) == GPIO.LOW:
                    running = False

                presses = {}

                for pin in action_pins:
                    eligible = (
                        session.state in button_states[pin]
                    )

                    presses[pin] = buttons[pin].update(
                        GPIO.input(pin) == GPIO.LOW,
                        now,
                        GPIO.event_detected(pin),
                        eligible
                    )

                shutter_pressed |= presses[SHUTTER_PIN]
                filter_pressed |= presses[FILTER_PIN]
                retake_pressed |= presses[RETAKE_PIN]
                mode_pressed |= presses[MODE_PIN]

            if not running:
                break

            # -----------------------------------------------
            # Cancel capture if Stop pressed
            # -----------------------------------------------

            if retake_pressed and session.state in (
                State.COUNTDOWN,
                State.CAPTURING,
                State.PROCESSING,
                State.REVIEW
            ):
                if flash_request:
                    GPIO.output(FLASH_PIN, GPIO.LOW)
                session.advance(now, retake=True)

                job_is_photo = False
                review_photo = None

                shutter_pressed = False
                retake_pressed = False
                mode_pressed = False
                filter_pressed = False

            state = session.state
            camera_timed_out = False

            # -----------------------------------------------
            # Camera and photo processing
            # -----------------------------------------------

            try:
                filter_changed = (
                    filter_pressed
                    and state in (
                        State.IDLE,
                        State.COUNTDOWN,
                        State.REVIEW
                    )
                )

                if filter_changed:
                    filter_index = (
                        filter_index + 1
                    ) % FILTER_STEPS

                    if live_frame is not None:
                        live_filtered_frame, _ = apply_filter(
                            live_frame,
                            current_filter_name(filter_index)
                        )

                if frame_job is not None:
                    try:
                        array = frame_job.get_result(timeout=0)

                    except TimeoutError:
                        if (
                            now - frame_job_started
                            >= CAMERA_TIMEOUT_SECONDS
                        ):
                            camera_timed_out = True
                            raise RuntimeError(
                                "Camera timed out; restart with --camera"
                            )

                    else:
                        if flash_request:
                            request = array
                            try:
                                GPIO.output(FLASH_PIN, GPIO.LOW)
                                array = request.make_array("main")
                            finally:
                                request.release()
                                flash_request = False

                        frame = pygame.image.frombuffer(
                            array.tobytes(),
                            camera_size,
                            "RGB"
                        ).copy()

                        if job_is_photo:
                            session.photo = frame

                        else:
                            live_frame = pygame.transform.smoothscale(
                                frame,
                                live_size
                            )

                            live_filtered_frame, _ = apply_filter(
                                live_frame,
                                current_filter_name(filter_index)
                            )

                        frame_job = None

                needs_photo = (
                    state == State.CAPTURING
                    and session.photo is None
                )

                if (
                    camera is not None
                    and frame_job is None
                    and (
                        (
                            state == State.IDLE
                            and session.error is None
                        )
                        or state == State.COUNTDOWN
                        or needs_photo
                    )
                ):
                    job_is_photo = needs_photo

                    if needs_photo and flash_ready:
                        GPIO.output(FLASH_PIN, GPIO.HIGH)
                        flash_request = True
                        # Wait for an exposure that starts after the ring is on.
                        frame_job = camera.capture_request(wait=False, flush=True)
                    else:
                        frame_job = camera.capture_array(
                            "main",
                            wait=False
                        )

                    frame_job_started = now

                if camera is None and needs_photo:
                    session.photo = pygame.Surface((320, 240))
                    session.photo.fill(GRAY)

                    label = font_title.render(
                        "Sample photo "
                        + str(len(session.photos) + 1),
                        True,
                        BLACK
                    )

                    session.photo.blit(label, (60, 100))

                if (
                    (
                        state == State.PROCESSING
                        and session.output_path is None
                    )
                    or (
                        state == State.REVIEW
                        and filter_changed
                    )
                ):
                    photos = [
                        Image.frombytes(
                            "RGB",
                            photo.get_size(),
                            pygame.image.tostring(photo, "RGB")
                        )
                        for photo in session.photos
                    ]

                    session.output_path = save_output(
                        photos,
                        session.selected_mode,
                        args.output_dir,
                        current_filter_name(filter_index),
                        session.output_path
                    )

                    review_photo = make_review_preview(
                        photos,
                        session.selected_mode,
                        current_filter_name(filter_index)
                    )

                    print("Saved:", session.output_path)

            except Exception as error:
                if flash_request:
                    GPIO.output(FLASH_PIN, GPIO.LOW)
                    flash_request = False
                if camera_timed_out:
                    try:
                        camera.close()
                    except Exception:
                        pass

                    camera = None
                    args.camera = False
                    live_frame = None
                    camera_failed = True

                frame_job = None
                session.fail(error, now)

                shutter_pressed = False
                retake_pressed = False
                mode_pressed = False

            # -----------------------------------------------
            # State transitions
            # -----------------------------------------------

            session.advance(
                now,
                shutter_pressed and not camera_failed,
                retake_pressed,
                mode_pressed
            )

            state = session.state

            # ===============================================
            # REAL PRINTER INTEGRATION
            # ===============================================

            if (
                state == State.PRINTING
                and print_future is None
            ):
                if session.output_path is None:
                    session.fail(
                        "No image available to print",
                        now
                    )

                else:
                    print_future = print_executor.submit(
                        print_png,
                        str(session.output_path),
                        args.printer_device
                    )

                    print("Printing:", session.output_path)

            if (
                print_future is not None
                and print_future.done()
            ):
                try:
                    print_future.result()
                    print("Print data sent successfully!")

                    if session.state == State.PRINTING:
                        session.enter(State.IDLE, now)

                except Exception as error:
                    session.fail(
                        "Printer error: " + str(error),
                        now
                    )

                finally:
                    print_future = None

            state = session.state

            # -----------------------------------------------
            # Render PiTFT screen
            # -----------------------------------------------

            if state in (
                State.IDLE,
                State.COUNTDOWN
            ):
                image = live_filtered_frame

            elif state in (
                State.REVIEW,
                State.PRINTING
            ):
                image = review_photo

            else:
                image = session.photo

            draw_ui(
                screen,
                session,
                filter_index,
                image,
                font_small,
                font_message,
                font_countdown,
                now,
                camera_failed,
                font_button
            )

            pygame.display.flip()
            clock.tick(FPS)

    except KeyboardInterrupt:
        pass

    finally:
        if flash_ready:
            GPIO.output(FLASH_PIN, GPIO.LOW)
        if print_executor is not None:
            print_executor.shutdown(wait=True)

        try:
            if camera is not None:
                camera.close()

        finally:
            try:
                if pitft is not None:
                    del pitft

            finally:
                try:
                    if GPIO is not None:
                        GPIO.cleanup()

                finally:
                    pygame.quit()


if __name__ == "__main__":
    main()
