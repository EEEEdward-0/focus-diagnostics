"""Windows 桌面表情，通过分层窗口提交带透明度的动画帧。"""

import argparse
import ctypes
import math
import random
import sys
import time
from ctypes import wintypes as win

from PIL import Image, ImageDraw, ImageFont

from .media_cover import PILL_HEIGHT, MusicCover, cover_placement, open_music_client
from .playback import NOTE_LIFETIME, PREVIEW_BPM, OutputMeter, PlaybackMotion

TITLE = "FocusNotch"
WIDTH, HEIGHT = 280, 48
COVER_PADDING = 44
FOLLOW_SECONDS = 0.30
DROWSY_SECONDS = 12.0
SLEEP_SECONDS = 24.0
HOLD_SECONDS = 0.45
COLLAPSE_BOX = (194, 7, 42, 22)
EXPRESSIONS = {
    10: ("happy", "开心"), 11: ("curious", "好奇"), 12: ("surprised", "惊讶"),
    13: ("guitar", "弹吉他"), 14: ("drums", "敲架子鼓"), 15: ("piano", "弹钢琴"),
}
INSTRUMENTS = {20: ("guitar", "吉他"), 21: ("drums", "架子鼓"), 22: ("piano", "钢琴")}
INSTRUMENT_NAMES = ("guitar", "drums", "piano")
EXPRESSION_SECONDS = 1.7
EXPRESSION_BLEND_SECONDS = 0.22


def ease_unit(value):
    t = max(0, min(1, value))
    return t * t * (3 - 2 * t)


class Controls:
    def __init__(self):
        self.expanded = False
        self.reveal = 0.0
        self.press = None

    def on_collapse_button(self, point):
        x, y = point
        left, top, width, height = COLLAPSE_BOX
        return self.expanded and self.reveal >= 0.82 and left <= x <= left + width and top <= y <= top + height

    def begin(self, now, point):
        self.press = (now, point, self.on_collapse_button(point))

    def advance(self, now, point, dt):
        if self.press:
            start, origin, button = self.press
            if math.dist(origin, point) > 7:
                self.press = None
            elif not button and now - start >= HOLD_SECONDS:
                self.expanded = not self.expanded
                self.press = None
        target = float(self.expanded)
        self.reveal += (target - self.reveal) * (1 - math.exp(-max(0, min(dt, 0.1)) * 16))

    def end(self, point):
        pressed_button = self.press is not None and self.press[2]
        self.press = None
        if pressed_button and self.on_collapse_button(point):
            self.expanded = False


class Face:
    def __init__(self, now):
        self.cursor = None
        self.moved = now
        self.last_music = now
        self.last_frame = now
        self.next_blink = now + 3.5
        self.look_x = self.look_y = 0.0
        self.lid = 1.0
        self.sleep_strength = 0.0
        self.expression = None
        self.expression_started = now
        self.previous_expressions = {}
        self.instrument = "guitar"
        self.instrument_started = now
        self.previous_instruments = {"guitar": 1.0}

    def react(self, now, expression):
        self.previous_expressions = self.reactions(now)
        self.expression_started = now
        self.expression = expression
        self.moved = now
        self.next_blink = now + 3.5

    def reactions(self, now):
        if not self.expression:
            return {}
        elapsed = now - self.expression_started
        blend = ease_unit(elapsed / EXPRESSION_BLEND_SECONDS)
        weights = {name: weight * (1 - blend) for name, weight in self.previous_expressions.items()}
        fade = ease_unit((EXPRESSION_SECONDS - elapsed) / 0.24)
        weights[self.expression] = weights.get(self.expression, 0) + blend * fade
        return {name: weight for name, weight in weights.items() if weight > 0}

    def select_instrument(self, now, instrument):
        self.previous_instruments = self.instrument_mix(now)
        self.instrument_started = now
        self.instrument = instrument

    def instrument_mix(self, now):
        blend = ease_unit((now - self.instrument_started) / 0.32)
        return {name: self.previous_instruments.get(name, 0) * (1 - blend) + blend * (name == self.instrument)
                for name in INSTRUMENT_NAMES}

    def performance_motion(self, now, openness, music, weights):
        auto, stroke = music
        preview = {name: weights.get(name, 0) * openness for name in INSTRUMENT_NAMES}
        manual = sum(preview.values())
        auto = ease_unit(auto) * (1 - min(1, sum(weights.values()) * openness))
        # 两种触发交叠时混合拨弦轨迹，保留相位连续性。
        if auto + manual:
            preview_stroke = math.sin(now * math.tau * PREVIEW_BPM / 60)
            stroke = (auto * stroke + manual * preview_stroke) / (auto + manual)
        mix = self.instrument_mix(now)
        parts = {name: auto * mix[name] + preview[name] for name in INSTRUMENT_NAMES}
        instrument = max(parts, key=parts.get)
        runner_up = max(weight for name, weight in parts.items() if name != instrument)
        # 交接时先淡出旧乐器，再淡入新乐器，避免小药丸内同时挤入两件。
        return instrument, parts[instrument] - runner_up, sum(parts.values()), stroke, parts["drums"] + parts["piano"]

    def step(self, now, cursor, eye_center, playing_music=False):
        dt = min(now - self.last_frame, 0.1)
        self.last_frame = now
        if cursor != self.cursor:
            if now - max(self.moved, self.last_music) >= SLEEP_SECONDS:
                self.react(now, "surprised")
            self.cursor = cursor
            self.moved = now
        idle = now - self.moved
        dx, dy = (value - center for value, center in zip(cursor, eye_center))
        # 停下后让双眼平滑回中，限制眼对整体的移动范围。
        gain = 4.6 / max(85, math.hypot(dx, dy)) if idle < FOLLOW_SECONDS else 0
        ease = 1 - math.exp(-dt * (17 if gain else 5.5))
        self.look_x += (dx * gain - self.look_x) * ease
        self.look_y += (dy * gain - self.look_y) * ease
        if playing_music:
            self.last_music = now
        idle = now - max(self.moved, self.last_music)
        drowsy = min(1.0, max(0.0, (idle - DROWSY_SECONDS) / (SLEEP_SECONDS - DROWSY_SECONDS)))
        target_lid = 0.0 if idle >= SLEEP_SECONDS else 1.0 - 0.45 * drowsy
        self.lid += (target_lid - self.lid) * (1 - math.exp(-dt * 10))
        since_blink = now - self.next_blink
        if since_blink >= 0.19:
            self.next_blink = now + random.uniform(3.0, 6.4)
        blink = 1.0
        if 0 <= since_blink < 0.19:
            blink = abs(since_blink - 0.075) / (0.075 if since_blink < 0.075 else 0.115)
        openness = self.lid * blink
        if idle >= SLEEP_SECONDS and openness < 0.16:
            self.sleep_strength = 1.0
        else:
            self.sleep_strength *= math.exp(-dt * 12)
        return idle, openness


class Art:
    def __init__(self, dpi_scale, cover_space=False):
        self.u = max(3, math.ceil(dpi_scale * 3))
        self.padding = COVER_PADDING if cover_space else 0
        self.size = (round((WIDTH + self.padding * 2) * dpi_scale), round(HEIGHT * dpi_scale))
        self.cover_source = self.cover_tile = None
        self.notch_side = self.make_notch_side()
        # 两个轮廓从同一侧按同一方向采样，切换时可逐点插值。
        angles = [-math.pi * (0.5 + index / (len(self.notch_side) - 1))
                  for index in range(len(self.notch_side))]
        radius = PILL_HEIGHT / 2
        self.pill_side = [(98 + radius * math.cos(angle), 24 + radius * math.sin(angle)) for angle in angles]
        self.fonts = [ImageFont.load_default(round(n * self.u)) for n in (8, 10, 12)]
        try:
            self.panel_font = ImageFont.truetype("msyh.ttc", 11 * self.u)
            self.collapse_label = "收起"
        except OSError:
            self.panel_font = self.fonts[-1]
            self.collapse_label = "Collapse"

    def box(self, x, y, width, height):
        return tuple(round(value * self.u) for value in (x, y, x + width, y + height))

    def make_notch_side(self):
        # 同一条五次曲线连接上下边，两端的斜率和曲率都平滑归零。
        side = []
        for step in range(65):
            t = step / 64
            easing = t ** 3 * (10 + t * (-15 + 6 * t))
            side.append((4 + 54 * t, 36 * easing))
        return side

    def outline(self, reveal):
        left = [(px + (nx - px) * reveal, py + (ny - py) * reveal)
                for (px, py), (nx, ny) in zip(self.pill_side, self.notch_side)]
        points = left + [(WIDTH - x, y) for x, y in reversed(left)]
        return [(round(x * self.u), round(y * self.u)) for x, y in points]

    def draw_eye(self, draw, x, y, width, height, color, smile):
        if not smile:
            draw.rounded_rectangle(self.box(x - width / 2, y - height / 2, width, height),
                                   radius=min(width, height) * self.u / 2, fill=color)
            return
        # 从椭圆的中轴过渡到弯起的眼形，两端以相同半径封圆。
        axis_x, axis_y = max(0, width - height) / 2, max(0, height - width) / 2
        radius = (min(width, height) / 2 * (1 - smile) + 1.7 * smile)
        points = []
        for step in range(-6, 7):
            t = step / 6
            px = x + t * (axis_x * (1 - smile) + 5.5 * smile)
            py = y + t * axis_y * (1 - smile) + (4 * t * t - 2.5) * smile
            points.append((px, py))
        draw.line([(round(px * self.u), round(py * self.u)) for px, py in points],
                  fill=color, width=max(1, round(2 * radius * self.u)), joint="curve")
        for px, py in (points[0], points[-1]):
            draw.ellipse(self.box(px - radius, py - radius, 2 * radius, 2 * radius), fill=color)

    def instrument_brush(self, x, y, amount, scale):
        def tinted(color):
            return tuple(round(base + (channel - base) * amount) for base, channel in zip((9, 9, 16), color))

        def point(dx, dy):
            return round((x + dx * scale) * self.u), round((y + dy * scale) * self.u)

        def box(dx, dy, width, height):
            return (*point(dx, dy), *point(dx + width, dy + height))

        return tinted, point, box

    def draw_guitar(self, draw, x, y, stroke, amount, scale):
        tinted, point, box = self.instrument_brush(x, y, amount, scale)
        wood, neck, strings = (tinted(color) for color in ((234, 143, 93), (218, 165, 117), (255, 224, 174)))
        # 两个相叠的琴身圆瓣，斜琴颈和随输出电平摆动的拨弦手。
        draw.ellipse(box(-10, -2, 15, 13), fill=wood)
        draw.ellipse(box(-2, -6, 11, 11), fill=wood)
        draw.line((point(2, 0), point(20, -10)), fill=neck, width=round(4 * self.u * scale))
        draw.rounded_rectangle(box(17, -13, 7, 5), radius=self.u * scale, fill=neck)
        draw.ellipse(box(-1.5, -1.5, 4, 4), fill=tinted((64, 36, 32)))
        draw.line((point(-5, 4), point(19, -10)), fill=strings, width=round(self.u * scale))
        hand = tinted((203, 241, 250))
        draw.ellipse(box(10, -6, 4, 4), fill=hand)
        draw.ellipse(box(-5 + 2 * stroke, 1 + 5 * stroke, 5, 4), fill=hand)

    def draw_mitten(self, draw, box, x, y, side, tinted):
        # 袖口在外侧，拇指朝内，让小尺寸下也能辨认出左右手。
        draw.ellipse(box(x + 4 * side - 2.5, y - 2.1, 5, 4.2), fill=tinted((103, 158, 174)))
        draw.ellipse(box(x - 4.2, y - 3.6, 8.4, 7.2), fill=tinted((203, 241, 250)))
        draw.ellipse(box(x - 3 * side - 1.7, y + 0.4, 3.4, 3.4), fill=tinted((158, 215, 234)))

    def draw_drums(self, draw, x, y, stroke, amount, scale):
        tinted, point, box = self.instrument_brush(x, y, amount, scale)
        shell, drumhead, cymbal = (tinted(color) for color in ((215, 91, 120), (246, 194, 196), (255, 199, 91)))
        width = max(1, round(self.u * scale))
        draw.line((point(20, -8), point(20, 10)), fill=cymbal, width=width)
        draw.ellipse(box(13, -10 + stroke, 13, 4), fill=cymbal)
        for cx in (-8, 4):
            draw.rounded_rectangle(box(cx, -3, 10, 8), radius=2 * self.u * scale, fill=shell)
            draw.ellipse(box(cx, -5, 10, 4), fill=drumhead)
        draw.ellipse(box(0, 1, 14, 13), fill=shell)
        draw.ellipse(box(2, 3, 10, 9), fill=drumhead)
        for side in (-1, 1):
            strike = side * stroke
            grip_x, grip_y = 1 + 15 * side, -8 + 3 * strike
            draw.line((point(grip_x, grip_y), point(3 + 6 * side, -9 + 3.5 * strike)),
                      fill=tinted((248, 225, 185)), width=width)
            self.draw_mitten(draw, box, grip_x, grip_y, side, tinted)

    def draw_piano(self, draw, x, y, stroke, amount, scale):
        tinted, _, box = self.instrument_brush(x, y, amount, scale)
        body, ivory, dark, active = (
            tinted(color) for color in ((80, 101, 131), (241, 240, 229), (27, 38, 58), (126, 235, 223))
        )
        draw.rounded_rectangle(box(-10, -5, 33, 17), radius=3 * self.u * scale, fill=body)
        for index in range(7):
            pressure = max(0, -stroke) if index == 1 else max(0, stroke) if index == 5 else 0
            key = tuple(round(base + (played - base) * pressure) for base, played in zip(ivory, active))
            draw.rounded_rectangle(box(-8 + 4.2 * index, -3, 3.7, 12),
                                   radius=self.u * scale / 2, fill=key)
        for index in (0, 1, 3, 4, 5):
            draw.rectangle(box(-5.5 + 4.2 * index, -3, 2.5, 7), fill=dark)
        for side in (-1, 1):
            self.draw_mitten(draw, box, 4.5 + 8.5 * side, -5.2 + 3 * side * stroke, side, tinted)

    def draw_note(self, draw, center_y, age, strength):
        # 自绘八分音符，字形不依赖系统字体。
        color = tuple(round(bg + (fg - bg) * strength)
                      for bg, fg in zip((9, 9, 16), (135, 200, 218)))
        x, y = 86, center_y - 3 - 5 * age / NOTE_LIFETIME
        draw.ellipse(self.box(x, y + 7, 5.4, 3.8), fill=color)
        draw.rounded_rectangle(self.box(x + 4, y, 1.4, 9), radius=self.u / 2, fill=color)
        flag = ((4.4, 0), (6.8, 1), (8.9, 2.5), (8.9, 4), (7.5, 3), (4.4, 2.5))
        draw.polygon([(round((x + dx) * self.u), round((y + dy) * self.u)) for dx, dy in flag], fill=color)

    def add_cover(self, image, cover, inset, point):
        source, slot = cover
        if source is None or slot is None or slot.opacity <= 0.01 or slot.inset != inset:
            return
        size = round(slot.diameter * self.u)
        art_size = round(size * 0.74)
        if source is not self.cover_source:
            self.cover_source = source
            tile = source.convert("RGBA")
            mask = Image.new("L", tile.size)
            ImageDraw.Draw(mask).ellipse((0, 0, tile.width - 1, tile.height - 1), fill=255)
            tile.putalpha(mask)
            self.cover_tile = tile
        mount = Image.new("RGBA", (size, size))
        hovered = point is not None and slot.hit(point)
        ImageDraw.Draw(mount).ellipse((0, 0, size - 1, size - 1),
                                      fill="#2d3a46" if hovered else "#171e29")
        offset = (size - art_size) // 2
        mount.alpha_composite(self.cover_tile.resize((art_size, art_size), Image.Resampling.LANCZOS), (offset, offset))
        if slot.opacity < 0.995:
            mount.putalpha(mount.getchannel("A").point([round(i * slot.opacity) for i in range(256)]))
        image.alpha_composite(mount, (round((self.padding + slot.x) * self.u - size / 2),
                                      round(slot.y * self.u - size / 2)))

    def draw_sleeping(self, image, now, center_y, width, height, color, strength):
        expression = Image.new("RGBA", (84 * self.u, 30 * self.u))
        draw = ImageDraw.Draw(expression)
        for x in (10, 38):
            self.draw_eye(draw, x, 15, width, height, color, 0)
        for index, font in enumerate(self.fonts):
            drift = (now * 0.55 + index / 3) % 1
            x = (49 + 5 * index + 2 * drift) * self.u
            y = (13 - 2 * index - 3 * drift) * self.u
            draw.text((x, y), "Z" if index == 2 else "z", font=font,
                      fill=("#6c8d97", "#82a9b2", "#8ebac4")[index])
        # 按可见像素边界居中，让移动的 zZ 也参与整组对齐。
        expression = expression.crop(expression.getbbox())
        if strength < 1:
            expression.putalpha(expression.getchannel("A").point([round(i * strength) for i in range(256)]))
        image.alpha_composite(expression, (round((image.width - expression.width) / 2),
                                            round(center_y * self.u - expression.height / 2)))

    def frame(self, face, now, idle, openness, controls=None, point=None, music=(0, 0),
              cover=(None, None), note_started=None):
        reveal = controls.reveal if controls else 0
        image = Image.new("RGBA", (WIDTH * self.u, HEIGHT * self.u))
        draw = ImageDraw.Draw(image)
        draw.polygon(self.outline(reveal), fill="#090910")
        sleeping = idle >= SLEEP_SECONDS and openness < 0.16
        breathing = math.sin(now * math.tau / (4.4 if idle < SLEEP_SECONDS else 5.5))
        center_y = 24 - 6 * reveal
        # 发光眼对整体看向指针，睡眠表情使用独立的居中布局。
        x_offset = face.look_x
        y = center_y + 0.75 * face.look_y + 0.35 * breathing
        eye_height = max(2.4, 15 * openness)
        eye_width = 10.5 + openness
        sleep_strength = 1 if sleeping else face.sleep_strength
        awake = 1 - sleep_strength
        weights = face.reactions(now)
        instrument, visible, playing, stroke, front = face.performance_motion(now, openness, music, weights)
        visible *= awake
        playing *= awake
        front *= awake
        # 演奏时保留居中视线，向右跟视时单独移动吉他。
        right_gaze = ease_unit(face.look_x / 3.2)
        x_offset += 1.8 * right_gaze * (playing - front)
        y += (1.3 * playing - 0.75 * front) * stroke - (8 + 0.38 * face.look_y) * front
        if awake > 0.01:
            light = round(241 + 8 * breathing)
            color = tuple(round(bg + (value - bg) * awake)
                          for bg, value in zip((9, 9, 16), (light - 38, light, min(255, light + 9))))
            curious = weights.get("curious", 0) * openness
            surprised = weights.get("surprised", 0) * openness
            happy = weights.get("happy", 0) * openness
            for side in (-1, 1):
                x = WIDTH / 2 + side * 14 + x_offset
                self.draw_eye(draw, x, y - side * 2.8 * curious, eye_width + 3.2 * surprised,
                              eye_height + side * 3.5 * curious + 4 * surprised, color, happy)
        if sleep_strength > 0.01:
            light = round(191 + 8 * breathing)
            self.draw_sleeping(image, now, center_y, 10.5, 2.4, (light - 38, light, light + 9), sleep_strength)
        if playing > 0.015:
            if face.expression in INSTRUMENT_NAMES and (note_started is None or face.expression_started > note_started):
                note_started = face.expression_started
            if note_started is not None:
                age = now - note_started
                strength = ease_unit(age / 0.12) * ease_unit((NOTE_LIFETIME - age) / 0.37)
                if strength > 0:
                    self.draw_note(draw, center_y, age, strength * min(1, 2 * playing))
        if visible > 0.015:
            # 乐器和双手在脸前，直接遮住与前景重叠的眼睛部分。
            silhouette = image.getchannel("A")
            if instrument == "guitar":
                shift = right_gaze * (playing - front)
                self.draw_guitar(draw, WIDTH / 2 + 32 + 5 * (1 - visible) + 5 * shift,
                                 center_y + 3 + 4 * (1 - visible) + 2.5 * shift,
                                 stroke, visible, 1 - 0.06 * shift)
            else:
                # 架子鼓、钢琴在表情正前方，留出上方空间给双眼和跟视。
                drums = instrument == "drums"
                scale = 0.72 if drums else 0.84
                render = self.draw_drums if drums else self.draw_piano
                center_x = WIDTH / 2 + 0.65 * face.look_x
                anchor_x = center_x - (9 if drums else 6.5) * scale
                render(draw, anchor_x, center_y + 7, stroke, visible, scale)
            image.putalpha(silhouette)
        if reveal > 0.82:
            x, y, width, height = COLLAPSE_BOX
            hovered = point is not None and controls.on_collapse_button(point)
            draw.rounded_rectangle(self.box(x, y, width, height), radius=8 * self.u,
                                   fill="#293745" if hovered else "#191f2b")
            draw.text(((x + width / 2) * self.u, (y + height / 2) * self.u), self.collapse_label,
                      anchor="mm", font=self.panel_font, fill="#e3eff5")
        if self.padding:
            surface = Image.new("RGBA", ((WIDTH + 2 * self.padding) * self.u, HEIGHT * self.u))
            # 右侧徽标从药丸后方弹出，刘海内的凹位则绘制在面板之上。
            self.add_cover(surface, cover, False, point)
            surface.alpha_composite(image, (self.padding * self.u, 0))
            self.add_cover(surface, cover, True, point)
            image = surface
        return image.resize(self.size, Image.Resampling.LANCZOS).convert("RGBa").tobytes("raw", "BGRa")


class BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("size", win.DWORD), ("width", win.LONG), ("height", win.LONG),
        ("planes", win.WORD), ("bits", win.WORD), ("compression", win.DWORD),
        ("image_size", win.DWORD), ("x", win.LONG), ("y", win.LONG),
        ("used", win.DWORD), ("important", win.DWORD),
    ]


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes, function.restype = arguments, result
    return function


def show(seconds, music_enabled):
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    scale = user.GetDpiForSystem() / 96
    art = Art(scale, cover_space=True)
    width, height = art.size
    left = (user.GetSystemMetrics(0) - width) // 2
    create_window = bind(
        user, "CreateWindowExW", win.HWND, win.DWORD, win.LPCWSTR, win.LPCWSTR, win.DWORD,
        win.INT, win.INT, win.INT, win.INT, win.HWND, win.HMENU, win.HINSTANCE, win.LPVOID,
    )
    # 保留分层窗口的透明像素穿透，通过 SS_NOTIFY 让可见区域收到鼠标消息。
    hwnd = create_window(0x08080088, "Static", TITLE, 0x80000100, left, 0, width, height,
                         None, None, None, None)
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())
    destroy = bind(user, "DestroyWindow", win.BOOL, win.HWND)
    create_dc = bind(gdi, "CreateCompatibleDC", win.HDC, win.HDC)
    delete_dc = bind(gdi, "DeleteDC", win.BOOL, win.HDC)
    delete_bitmap = bind(gdi, "DeleteObject", win.BOOL, win.HGDIOBJ)
    select = bind(gdi, "SelectObject", win.HGDIOBJ, win.HDC, win.HGDIOBJ)
    create_bitmap = bind(gdi, "CreateDIBSection", win.HBITMAP, win.HDC,
                         ctypes.POINTER(BitmapInfo), win.UINT, ctypes.POINTER(win.LPVOID), win.HANDLE, win.DWORD)
    update = bind(user, "UpdateLayeredWindow", win.BOOL, win.HWND, win.HDC,
                  ctypes.POINTER(win.POINT), ctypes.POINTER(win.SIZE), win.HDC,
                  ctypes.POINTER(win.POINT), win.DWORD, ctypes.POINTER(ctypes.c_ubyte), win.DWORD)
    set_pos = bind(user, "SetWindowPos", win.BOOL, win.HWND, win.HWND, win.INT, win.INT,
                   win.INT, win.INT, win.UINT)
    hotkey = bind(user, "RegisterHotKey", win.BOOL, win.HWND, win.INT, win.UINT, win.UINT)
    unregister = bind(user, "UnregisterHotKey", win.BOOL, win.HWND, win.INT)
    cursor_pos = bind(user, "GetCursorPos", win.BOOL, ctypes.POINTER(win.POINT))
    peek = bind(user, "PeekMessageW", win.BOOL, ctypes.POINTER(win.MSG), win.HWND, win.UINT, win.UINT, win.UINT)
    dispatch = bind(user, "DispatchMessageW", win.LPARAM, ctypes.POINTER(win.MSG))
    get_key = bind(user, "GetAsyncKeyState", ctypes.c_short, win.INT)
    menu_create = bind(user, "CreatePopupMenu", win.HMENU)
    menu_add = bind(user, "AppendMenuW", win.BOOL, win.HMENU, win.UINT, win.WPARAM, win.LPCWSTR)
    menu_show = bind(user, "TrackPopupMenu", win.UINT, win.HMENU, win.UINT, win.INT, win.INT,
                     win.INT, win.HWND, win.LPVOID)
    menu_destroy = bind(user, "DestroyMenu", win.BOOL, win.HMENU)
    foreground = bind(user, "GetForegroundWindow", win.HWND)
    activate = bind(user, "SetForegroundWindow", win.BOOL, win.HWND)
    post = bind(user, "PostMessageW", win.BOOL, win.HWND, win.UINT, win.WPARAM, win.LPARAM)

    def context_menu(x, y, expanded, instrument):
        menu = menu_create()
        if not menu:
            return 0
        active_window = foreground()

        def add_submenu(title, entries, selected=None):
            child = menu_create()
            if not child:
                return
            for action, (name, label) in entries.items():
                menu_add(child, 8 if name == selected else 0, action, label)
            if not menu_add(menu, 0x10, child, title):
                menu_destroy(child)

        try:
            menu_add(menu, 0, 1, "收起为药丸" if expanded else "切换为贴屏刘海")
            add_submenu("试试表情", EXPRESSIONS)
            add_submenu("演奏乐器", INSTRUMENTS, instrument)
            menu_add(menu, 8 if music_enabled else 0, 4, "跟随系统播放演奏")
            menu_add(menu, 0x800, 0, None)
            menu_add(menu, 0, 3, "关闭桌面浮层")
            activate(hwnd)
            return menu_show(menu, 0x0182, x, y, 0, hwnd, None)
        finally:
            post(hwnd, 0, 0, 0)  # 让系统菜单在点击外部后正常消失。
            if active_window and active_window != hwnd and foreground() == hwnd:
                activate(active_window)
            menu_destroy(menu)

    dc = create_dc(None)
    pixels = win.LPVOID()
    bitmap = create_bitmap(dc, BitmapInfo(ctypes.sizeof(BitmapInfo), width, -height, 1, 32),
                           0, ctypes.byref(pixels), None, 0) if dc else None
    previous = select(dc, bitmap) if bitmap else None
    covers = None
    try:
        if not previous:
            raise ctypes.WinError(ctypes.get_last_error())
        if not hotkey(hwnd, 1, 0x4003, 0x7A) or not hotkey(hwnd, 2, 0x4003, 0x7B):
            raise RuntimeError("Ctrl+Alt+F11 or Ctrl+Alt+F12 is already in use.")
        start = time.monotonic()
        face = Face(start)
        controls = Controls()
        covers = MusicCover()
        displayed_cover, pressed_cover = None, None
        cover_progress = 0.0
        slot = None
        music = PlaybackMotion()
        meter = None
        meter_retry_at = 0
        previous_frame = start
        message, pointer = win.MSG(), win.POINT()
        source, destination, size = win.POINT(), win.POINT(left, 0), win.SIZE(width, height)
        blend = (ctypes.c_ubyte * 4)(0, 0, 255, 1)
        first = True
        while seconds is None or time.monotonic() - start < seconds:
            now = time.monotonic()
            was_expanded = controls.expanded
            while peek(ctypes.byref(message), None, 0, 0, 1):
                if message.message == 0x0312:
                    if message.wParam == 2:
                        return
                    if message.wParam == 1:
                        controls.expanded = not controls.expanded
                        controls.press = None
                elif message.hWnd == hwnd and message.message in (0x0201, 0x0202, 0x0205):
                    x = ctypes.c_short(message.lParam & 0xffff).value
                    y = ctypes.c_short((message.lParam >> 16) & 0xffff).value
                    local = (x / scale - art.padding, y / scale)
                    if message.message == 0x0201:
                        if covers.track is not None and slot is not None and slot.hit(local):
                            pressed_cover = covers.track
                            controls.press = None
                        else:
                            pressed_cover = None
                            controls.begin(now, local)
                    elif message.message == 0x0202:
                        if pressed_cover is not None and pressed_cover is covers.track and slot and slot.hit(local):
                            open_music_client(pressed_cover.source)
                        else:
                            controls.end(local)
                        pressed_cover = None
                    else:
                        pressed_cover = None
                        controls.press = None
                        action = context_menu(left + x, y, controls.expanded, face.instrument)
                        if action == 1:
                            controls.expanded = not controls.expanded
                        elif action == 3:
                            return
                        elif action == 4:
                            music_enabled = not music_enabled
                            if not music_enabled:
                                meter = None
                            meter_retry_at = 0
                        elif action in EXPRESSIONS:
                            face.react(time.monotonic(), EXPRESSIONS[action][0])
                        elif action in INSTRUMENTS:
                            face.select_instrument(time.monotonic(), INSTRUMENTS[action][0])
                elif message.message in (0x0010, 0x0012):
                    return
                else:
                    dispatch(ctypes.byref(message))
            cursor_pos(ctypes.byref(pointer))
            point = ((pointer.x - left) / scale - art.padding, pointer.y / scale)
            now = time.monotonic()
            # 在窗口外松开时可能收不到抬键消息，这里同时检查物理按键状态。
            if controls.press and not (get_key(0x01) & 0x8000):
                controls.press = None
            controls.advance(now, point, now - previous_frame)
            if controls.expanded and not was_expanded:
                face.react(now, "happy")
            if music_enabled and meter is None and now >= meter_retry_at:
                try:
                    meter = OutputMeter()
                except (ImportError, OSError):
                    meter_retry_at = now + 5
            peak = meter.read(now) if meter else 0
            dt = min(now - previous_frame, 0.1)
            motion = music.step(now, dt, peak)
            track_cover = covers.track
            if track_cover is not None:
                displayed_cover = track_cover
                cover_progress = min(1, cover_progress + dt / 0.4)
            else:
                cover_progress = max(0, cover_progress - dt / 0.26)
                if cover_progress == 0:
                    displayed_cover = None
            slot = cover_placement(controls.reveal, cover_progress)
            previous_frame = now
            idle, openness = face.step(now, point, (WIDTH / 2, 24 - 6 * controls.reveal), music.active)
            cover = displayed_cover.image if displayed_cover else None
            frame = art.frame(face, now, idle, openness, controls, point, motion, (cover, slot), music.note_started)
            ctypes.memmove(pixels, frame, len(frame))
            # 以带预乘 alpha 的 BGRA 帧交给 Windows 合成器，圆角直接与桌面混合。
            if not update(hwnd, None, destination, size, dc, source, 0, blend, 2):
                raise ctypes.WinError(ctypes.get_last_error())
            if first:
                set_pos(hwnd, win.HWND(-1), 0, 0, 0, 0, 0x0053)
                first = False
            time.sleep(max(0.001, (1 / 50 if idle < 1 else 1 / 30) - (time.monotonic() - now)))
    finally:
        if covers is not None:
            covers.close()
        unregister(hwnd, 1)
        unregister(hwnd, 2)
        if previous:
            select(dc, previous)
        if bitmap:
            delete_bitmap(bitmap)
        if dc:
            delete_dc(dc)
        destroy(hwnd)


def main():
    parser = argparse.ArgumentParser(description="Windows desktop notch")
    parser.add_argument("--seconds", type=float, help="Close automatically after this many seconds")
    parser.add_argument("--music", action="store_true", help="React to the default Windows playback device")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("The desktop notch requires Windows.")
    if args.seconds is not None and (not math.isfinite(args.seconds) or args.seconds <= 0):
        parser.error("--seconds must be positive and finite.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, win.BOOL, win.LPCWSTR]
    kernel.CreateMutexW.restype = win.HANDLE
    kernel.CloseHandle.argtypes = [win.HANDLE]
    instance = kernel.CreateMutexW(None, False, r"Local\FocusDiagnosticsNotch")
    error = ctypes.get_last_error()
    if not instance:
        raise ctypes.WinError(error)
    try:
        if error != 183:  # 已有实例时，避免叠放第二个刘海。
            show(args.seconds, args.music)
    finally:
        kernel.CloseHandle(instance)


if __name__ == "__main__":
    main()
