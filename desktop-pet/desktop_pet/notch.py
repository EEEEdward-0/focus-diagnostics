"""Windows 桌面表情，通过分层窗口提交带透明度的动画帧。"""

import argparse
import ctypes
import math
import os
import random
import re
import sys
import time
from collections import deque
from ctypes import wintypes as win
from dataclasses import replace
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from .lyrics import (
    ANNOTATION_SETTING,
    ONLINE_SETTING,
    LyricAnimation,
    LyricPopup,
    Lyrics,
)
from .media_cover import (
    PILL_HEIGHT,
    MusicCover,
    cover_placement,
    open_music_client,
    transport_cover,
    transport_hit,
    transport_points,
)
from .monitor import Monitor
from .notifications import NotificationWatcher, begin_notification_access
from .playback import NOTE_LIFETIME, PREVIEW_BPM, OutputMeter, PlaybackMotion

TITLE = "DesktopPet"
UI_CONTROL = "#202c3b"
UI_TEXT = "#edf5fc"
HANGUL = re.compile(r"[ᄀ-ᇿ㄰-㆏ꥠ-꥿가-퟿]")
OPACITY_SETTING = ONLINE_SETTING.with_name("opacity.txt")
LYRIC_LAYOUT_SETTING = ONLINE_SETTING.with_name("lyrics-layout.txt")
AUTO_YIELD_DISABLED = ONLINE_SETTING.with_name("auto-yield-disabled.flag")
NOTIFICATION_SETTING = ONLINE_SETTING.with_name("windows-notifications.flag")
KARAOKE_SETTING = ONLINE_SETTING.with_name("lyrics-karaoke.flag")
WIDTH, HEIGHT = 280, 48
COVER_PADDING = 44
LYRIC_SURFACE_HEIGHT = 120
NOTICE_ROW_HEIGHT = 38
PROGRESS_BOX = (82, 40, 116, 8)
MONITOR_RIGHT_EDGE = 28
FOLLOW_SECONDS = 0.43
GAZE_RELEASE_SECONDS = 0.32
DROWSY_SECONDS = 12.0
SLEEP_SECONDS = 24.0
HOLD_SECONDS = 0.45
COLLAPSE_BOX = (209, 9, 35, 18)
EXPRESSIONS = {
    10: ("happy", "开心"), 11: ("curious", "好奇"), 12: ("surprised", "惊讶"),
    13: ("guitar", "弹吉他"), 14: ("drums", "敲架子鼓"), 15: ("piano", "弹钢琴"),
    16: ("wink", "眨单眼"), 17: ("peek", "偷偷看"), 18: ("sparkle", "眼睛一亮"),
    40: ("scan", "左右张望"), 41: ("blush", "害羞脸红"), 42: ("glasses", "戴上眼镜"),
    43: ("dizzy", "转晕了"), 44: ("rain", "眼角冒泪"), 45: ("confetti", "撒彩纸"),
    46: ("whistle", "吹口哨"), 47: ("effort", "努力憋住"), 48: ("thumbs_up", "点赞"),
    49: ("heart", "比心"), 50: ("wave", "挥手"), 51: ("question", "问号脸"),
    52: ("startled", "吓一跳"), 53: ("yawn", "打哈欠"),
}
INSTRUMENTS = {20: ("guitar", "吉他"), 21: ("drums", "架子鼓"), 22: ("piano", "钢琴")}
IDLE_EXPRESSIONS = (
    "happy", "curious", "wink", "peek", "sparkle", "scan", "blush", "glasses", "dizzy", "rain",
    "confetti", "whistle", "effort", "thumbs_up", "heart", "wave", "question",
)
INSTRUMENT_NAMES = ("guitar", "drums", "piano")
EXPRESSION_SECONDS = 1.7
EXPRESSION_BLEND_SECONDS = 0.22


def ease_unit(value):
    t = max(0, min(1, value))
    return t * t * (3 - 2 * t)


def drowsy_yawn(idle):
    phase = idle - (SLEEP_SECONDS - 2.4)
    return ease_unit(phase / 0.42) * ease_unit((1.55 - phase) / 0.5)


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
        self.idle_expression = None
        self.idle_started = now
        self.idle_strength = 0.0
        self.idle_delay = random.uniform(4.5, 7.5)
        self.next_idle = now + self.idle_delay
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
        moved = cursor != self.cursor
        if moved:
            if now - max(self.moved, self.last_music) >= SLEEP_SECONDS:
                self.react(now, "startled")
            self.cursor = cursor
            self.moved = now
        idle = now - self.moved
        dx, dy = (value - center for value, center in zip(cursor, eye_center))
        # 近处保留小位移，远处逐步收敛，避免固定半径之外只剩同一个视线位置。
        attention = 1 - ease_unit((idle - FOLLOW_SECONDS) / GAZE_RELEASE_SECONDS)
        reach = attention / (42 + math.hypot(dx, dy))
        target_x, target_y = 6.4 * dx * reach, 5.6 * dy * reach
        ease = -math.expm1(-dt * (9 + 20 * attention))
        self.look_x += (target_x - self.look_x) * ease
        self.look_y += (target_y - self.look_y) * ease
        if playing_music:
            self.last_music = now
        idle = now - max(self.moved, self.last_music)
        if moved or playing_music:
            self.next_idle = now + self.idle_delay
        idle_allowed = not (moved or playing_music) and 3 <= idle < DROWSY_SECONDS and not self.reactions(now)
        if idle_allowed and now >= self.next_idle:
            self.idle_expression = random.choice([mood for mood in IDLE_EXPRESSIONS if mood != self.idle_expression])
            self.idle_started = now
            self.idle_delay = random.uniform(5.0, 8.0)
            self.next_idle = now + self.idle_delay
        age = now - self.idle_started
        idle_target = (ease_unit(age / 0.24) * ease_unit((1.45 - age) / 0.35)
                       if idle_allowed and self.idle_expression is not None else 0)
        self.idle_strength += (idle_target - self.idle_strength) * -math.expm1(-dt * 20)

        drowsy = ease_unit((idle - DROWSY_SECONDS) / (SLEEP_SECONDS - DROWSY_SECONDS))
        closing = ease_unit((idle - SLEEP_SECONDS + 1.35) / 1.35)
        target_lid = (1 - 0.42 * drowsy) * (1 - closing)
        self.lid += (target_lid - self.lid) * -math.expm1(-dt * 10)
        since_blink = now - self.next_blink
        if since_blink >= 0.19:
            self.next_blink = now + random.uniform(3.0, 6.4)
        blink = 1.0
        if 0 <= since_blink < 0.19:
            blink = abs(since_blink - 0.075) / (0.075 if since_blink < 0.075 else 0.115)
        openness = self.lid * blink
        asleep = ease_unit((idle - SLEEP_SECONDS + 1.1) / 1.65)
        self.sleep_strength = max(asleep, self.sleep_strength * math.exp(-dt * 12))
        return idle, openness


class Art:
    def __init__(self, dpi_scale, cover_space=False, lyric_space=False):
        self.u = max(3, math.ceil(dpi_scale * 3))
        self.padding = COVER_PADDING if cover_space else 0
        self.height = LYRIC_SURFACE_HEIGHT + NOTICE_ROW_HEIGHT if lyric_space else HEIGHT
        self.lyric_panel_width = 0
        self.lyric_text_size = 13
        self.size = (round((WIDTH + self.padding * 2) * dpi_scale), round(self.height * dpi_scale))
        self.cover_source = self.cover_tile = None
        self.cover_mounts = {}
        self.notch_side = self.make_notch_side()
        # 两个轮廓从同一侧按同一方向采样，切换时可逐点插值。
        angles = [-math.pi * (0.5 + index / (len(self.notch_side) - 1))
                  for index in range(len(self.notch_side))]
        radius = PILL_HEIGHT / 2
        self.pill_side = [(98 + radius * math.cos(angle), 24 + radius * math.sin(angle)) for angle in angles]
        self.fonts = [ImageFont.load_default(round(n * self.u)) for n in (8, 10, 12)]
        try:
            self.metric_font = ImageFont.truetype("seguisb.ttf", 11 * self.u)
            self.network_font = self.metric_font.font_variant(size=9 * self.u)
        except OSError:
            self.metric_font = self.fonts[-1]
            self.network_font = self.fonts[0]
        self.network_unit_font = self.network_font.font_variant(size=round(7.5 * self.u))
        self.network_small_font = self.network_font.font_variant(size=round(7 * self.u))
        try:
            self.panel_font = ImageFont.truetype("msyh.ttc", 11 * self.u)
            self.lyric_font = ImageFont.truetype("msyh.ttc", 13 * self.u)
            self.collapse_label = "收起"
        except OSError:
            self.panel_font = self.fonts[-1]
            self.lyric_font = self.fonts[-1]
            self.collapse_label = "Collapse"

        try:
            self.korean_lyric_font = ImageFont.truetype("malgun.ttf", 13 * self.u)
        except OSError:
            self.korean_lyric_font = self.lyric_font
        self.notice_fonts = tuple(self.panel_font.font_variant(size=n * self.u) for n in range(11, 15))

    def set_lyric_layout(self, panel_width, font_size):
        self.lyric_panel_width = panel_width
        if font_size != self.lyric_text_size:
            self.lyric_text_size = font_size
            self.lyric_font = self.lyric_font.font_variant(size=font_size * self.u)
            self.korean_lyric_font = self.korean_lyric_font.font_variant(size=font_size * self.u)
            self.font_for_lyric.cache_clear()
            self.lyric_width.cache_clear()

    def box(self, x, y, width, height):
        return tuple(round(value * self.u) for value in (x, y, x + width, y + height))

    def draw_network(self, draw, x, y, label, color):
        divider = round((x - 0.5) * self.u)
        draw.line((divider, round((y - 3) * self.u), divider, round((y + 3) * self.u)), fill="#52677c",
                  width=max(1, round(self.u / 2)))
        for index, rate in enumerate(label.split()):
            left = x - 29 if index == 0 else x + 3
            right = x - 4 if index == 0 else x + MONITOR_RIGHT_EDGE
            value = rate[1:].rstrip("BKMGT")
            unit = rate[len(value) + 1:]
            edge = right - self.network_unit_font.getlength(unit) / self.u - (0.8 if unit else 0)
            font = (self.network_font if self.network_font.getlength(value) <= (edge - left - 5) * self.u
                    else self.network_small_font)
            self.right_ink(draw, right, y, unit, self.network_unit_font, "#abc0d3")
            self.right_ink(draw, edge, y, value, font, color)
            direction = 1 if index == 0 else -1
            mid = (left + 2) * self.u
            tip = (y + 2.5 * direction) * self.u
            ink = "#87d6ff" if index == 0 else "#d5bbff"
            draw.line((mid, (y - 2.5 * direction) * self.u, mid, tip), fill=ink, width=max(1, self.u // 2))
            draw.line(((left * self.u, (y + direction * 0.4) * self.u), (mid, tip),
                       ((left + 4) * self.u, (y + direction * 0.4) * self.u)), fill=ink, width=max(1, self.u // 2))

    def right_ink(self, draw, x, y, text, font, fill):
        if text:
            ink, offset = font.getmask2(text, anchor="rm")
            bounds = ink.getbbox()
            right = offset[0] + bounds[2] if bounds else 0
            draw.text((round(x * self.u) - right, y * self.u), text, anchor="rm", font=font, fill=fill)

    def draw_transport(self, surface, slot, playing, actions, progress):
        overlay = Image.new("RGBA", surface.size)
        draw = ImageDraw.Draw(overlay)
        alpha = round(255 * ease_unit(progress))
        y = slot.y
        for action, x, radius in transport_points(slot, progress):
            if action not in actions and (action == "toggle" or "seek" not in actions):
                continue
            x += self.padding
            draw.ellipse(self.box(x - radius, y - radius, 2 * radius, 2 * radius), fill=(32, 44, 59, alpha))
            if action == "toggle" and playing:
                for offset in (-4, 1):
                    draw.rounded_rectangle(self.box(x + offset, y - 5, 2.5, 10), self.u, fill=(244, 246, 250, alpha))
            else:
                direction = -1 if action == "previous" else 1
                for offset in ((-3, 2) if action != "toggle" else (0,)):
                    center = x + offset
                    points = ((center - 2.5 * direction, y - 4), (center + 3 * direction, y),
                              (center - 2.5 * direction, y + 4))
                    draw.polygon([(px * self.u, py * self.u) for px, py in points], fill=(244, 246, 250, alpha))
        surface.alpha_composite(overlay)

    def make_notch_side(self):
        # 同一条五次曲线连接上下边，两端的斜率和曲率都平滑归零。
        side = []
        for step in range(65):
            t = step / 64
            easing = t ** 3 * (10 + t * (-15 + 6 * t))
            side.append((4 + 54 * t, 36 * easing))
        return side

    def outline(self, reveal, monitoring=False):
        extra = 1.10 if monitoring else 1
        left = [(WIDTH / 2 + (px - WIDTH / 2) * extra * (1 - reveal) + (nx - WIDTH / 2) * reveal,
                 py + (ny - py) * reveal)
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
        edge = tinted((151, 78, 57))
        wood = tinted((235, 153, 101))
        highlight = tinted((255, 186, 124))
        neck = tinted((178, 113, 80))
        string = tinted((253, 224, 185))
        dark = tinted((71, 39, 36))
        sleeve = tinted((105, 163, 178))
        hand = tinted((205, 242, 249))
        finger = tinted((163, 218, 231))
        unit = max(1, round(self.u * scale))
        fine = max(1, round(0.38 * self.u * scale))

        draw.ellipse(box(-10.5, -2.5, 15.5, 14.0), fill=edge)
        draw.ellipse(box(-2.5, -6.4, 12, 12), fill=edge)
        draw.ellipse(box(-9.3, -2.0, 14.2, 12), fill=wood)
        draw.ellipse(box(-2.1, -5.7, 10.7, 10.2), fill=wood)
        draw.arc(box(-8.8, -1.5, 12.8, 10.6), 50, 168, fill=highlight, width=fine)
        draw.line((point(3.5, 0.1), point(20, -9.5)), fill=neck, width=4 * unit)
        draw.line((point(3.5, -0.8), point(19.7, -10.2)), fill=highlight, width=fine)
        draw.polygon([point(17.7, -10.3), point(22.8, -14.0), point(25.3, -10.8),
                      point(20.1, -7.7)], fill=neck)
        for peg_x, peg_y in ((20.6, -13.0), (23.0, -14.2), (23.3, -10.0)):
            draw.ellipse(box(peg_x - 0.65, peg_y - 0.65, 1.3, 1.3), fill=string)
        for distance in (6.7, 9.7, 12.5, 15.0, 17.3):
            height = 2.2 - 0.57 * distance
            draw.line((point(distance - 0.8, height - 1.4), point(distance + 0.8, height + 1.4)),
                      fill=dark, width=fine)
        draw.ellipse(box(-2.2, -1.7, 5.2, 5.2), fill=highlight)
        draw.ellipse(box(-1.6, -1.1, 4.0, 4.0), fill=dark)
        draw.rounded_rectangle(box(-6.3, 3.1, 3.0, 3.3), radius=fine, fill=dark)

        # 拨弦手横扫弦面，弦在接触位置轻微偏移。
        sweep = math.copysign(abs(stroke) ** 0.8, stroke)
        for position in (-0.52, 0, 0.52):
            draw.line((point(-5, 4.9 + position), point(0.8, 1.0 + position + 0.8 * sweep),
                       point(21, -10.3 + position)), fill=string, width=fine)

        fret_x = 12.1 + 1.1 * (1 - stroke * stroke)
        fret_y = 2.2 - 0.57 * fret_x
        draw.line((point(fret_x + 3.8, fret_y + 3.5), point(fret_x + 0.8, fret_y + 1.1)),
                  fill=sleeve, width=2 * unit)
        draw.ellipse(box(fret_x - 1.9, fret_y - 2.4, 4.2, 4.7), fill=hand)
        draw.line((point(fret_x - 1.3, fret_y - 0.8), point(fret_x, fret_y - 1.5)), fill=finger, width=fine)

        pick_x = -1.9 + 1.6 * sweep
        pick_y = 0.8 + 4.2 * sweep
        draw.line((point(pick_x - 4.8, pick_y + 2.1), point(pick_x - 1.0, pick_y + 0.5)),
                  fill=sleeve, width=2 * unit)
        draw.ellipse(box(pick_x - 2.7, pick_y - 1.7, 4.8, 3.8), fill=hand)
        draw.polygon([point(pick_x + 1, pick_y - 0.4), point(pick_x + 2.7, pick_y),
                      point(pick_x + 1.7, pick_y + 1.5)], fill=highlight)

    def draw_mitten(self, draw, box, x, y, side, tinted):
        # 袖口在外侧，拇指朝内，让小尺寸下也能辨认出左右手。
        draw.ellipse(box(x + 4 * side - 2.5, y - 2.1, 5, 4.2), fill=tinted((103, 158, 174)))
        draw.ellipse(box(x - 4.2, y - 3.6, 8.4, 7.2), fill=tinted((203, 241, 250)))
        draw.ellipse(box(x - 3 * side - 1.7, y + 0.4, 3.4, 3.4), fill=tinted((158, 215, 234)))

    def draw_drums(self, draw, x, y, stroke, amount, scale):
        tinted, point, box = self.instrument_brush(x, y, amount, scale)
        shell = tinted((189, 76, 107))
        shell_light = tinted((235, 112, 136))
        rim = tinted((151, 167, 187))
        head = tinted((245, 213, 207))
        metal = tinted((229, 184, 94))
        metal_light = tinted((252, 216, 122))
        wood = tinted((248, 225, 185))
        width = max(1, round(self.u * scale))
        fine = max(1, width // 2)
        hit = max(0, stroke) ** 2
        draw.line((point(21, -7), point(21, 11)), fill=rim, width=fine)
        draw.line((point(18, 11), point(21, 8), point(24, 11)), fill=rim, width=fine)
        cymbal_shift = 1.5 * hit
        draw.ellipse(box(15, -8 + cymbal_shift, 12, 3.4 - hit), fill=metal)
        draw.arc(box(15, -8 + cymbal_shift, 12, 3.4 - hit), 180, 350, fill=metal_light, width=fine)
        draw.ellipse(box(20.3, -8.5 + cymbal_shift, 1.4, 1.4), fill=metal_light)

        for cx, pressure in ((-8, max(0, -stroke)), (4, 0)):
            draw.rounded_rectangle(box(cx, -3, 10, 8), radius=2 * self.u * scale, fill=shell)
            draw.line((point(cx + 2, 0), point(cx + 2, 4)), fill=shell_light, width=fine)
            draw.ellipse(box(cx - 0.4, -5, 10.8, 4.5), fill=rim)
            draw.ellipse(box(cx + 0.5, -4.5 + pressure * 0.5, 9, 3.2 - pressure * 0.45), fill=head)
            if pressure > 0.55:
                draw.ellipse(box(cx + 3.2, -3.9, 3.4, 1.5), outline=metal_light, width=fine)
        draw.ellipse(box(-1, 1, 15, 13), fill=shell_light)
        draw.ellipse(box(0, 1.7, 13, 11.6), fill=rim)
        draw.ellipse(box(1.2, 2.8, 10.6, 9.4), fill=tinted((55, 64, 83)))
        draw.ellipse(box(7.7, 8.4, 2.0, 1.8), fill=tinted((86, 100, 117)))

        for side, target_x, target_y in ((-1, -3, -3.1), (1, 21, -6.6 + cymbal_shift)):
            pressure = max(0, side * stroke)
            grip_x = 4 + 14 * side
            grip_y = -8.2 + 2.2 * pressure
            tip_y = target_y - 8 * (1 - pressure)
            draw.line((point(grip_x, grip_y), point(target_x, tip_y)), fill=wood, width=width)
            draw.ellipse(box(target_x - 0.75, tip_y - 0.65, 1.5, 1.3), fill=wood)
            self.draw_mitten(draw, box, grip_x, grip_y, side, tinted)

    def draw_piano(self, draw, x, y, stroke, amount, scale):
        tinted, point, box = self.instrument_brush(x, y, amount, scale)
        body = tinted((54, 71, 93))
        edge = tinted((114, 140, 165))
        dark = tinted((24, 34, 50))
        hand = tinted((203, 241, 250))
        inset = max(1, round(self.u * scale / 2))
        draw.rounded_rectangle(box(-10, -5, 33, 17), radius=3 * self.u * scale, fill=body)
        draw.line((point(-8, -4.1), point(21, -4.1)), fill=edge, width=inset)
        for index in range(7):
            pressure = max(0, -stroke) if index == 1 else max(0, stroke) if index == 5 else 0
            key_x = -8 + 4.2 * index
            dip = 1.2 * pressure
            key = tinted((round(241 - 29 * pressure), round(240 + 2 * pressure), round(229 + 13 * pressure)))
            draw.rounded_rectangle(box(key_x, -3 + dip, 3.7, 12 - dip),
                                   radius=inset, fill=key)
            draw.rectangle(box(key_x + 0.3, 7.5 + dip * 0.4, 3.1, 1.3),
                           fill=tinted((183, 191, 192)))
        for index in (0, 1, 3, 4, 5):
            key_x = -5.5 + 4.2 * index
            draw.rounded_rectangle(box(key_x, -3, 2.5, 7), radius=inset, fill=dark)
            draw.line((point(key_x + 0.6, -2.2), point(key_x + 0.6, 1.8)), fill=edge, width=inset)
        for side, key_x in ((-1, -1.9), (1, 14.9)):
            pressure = max(0, side * stroke)
            palm_y = -7.1 + 3.0 * pressure
            self.draw_mitten(draw, box, key_x, palm_y, side, tinted)
            for offset, length in ((-1.7, 2.4), (0, 3.9), (1.7, 2.9)):
                reach = length + pressure * (2.6 if offset == 0 else 0.8)
                draw.rounded_rectangle(box(key_x + offset - 0.6, palm_y + 1, 1.2, reach),
                                       radius=inset, fill=hand)

    def draw_note(self, draw, center_y, age, strength, left=86):
        # 自绘八分音符，字形不依赖系统字体。
        color = tuple(round(bg + (fg - bg) * strength)
                      for bg, fg in zip((9, 9, 16), (135, 200, 218)))
        x, y = left, center_y - 3 - 5 * age / NOTE_LIFETIME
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
            self.cover_mounts.clear()
        hovered = point is not None and slot.hit(point)
        key = size, hovered
        mount = self.cover_mounts.get(key)
        if mount is None:
            mount = Image.new("RGBA", (size, size))
            ImageDraw.Draw(mount).ellipse((0, 0, size - 1, size - 1),
                                          fill="#2d3a46" if hovered else "#171e29")
            offset = (size - art_size) // 2
            tile = self.cover_tile.resize((art_size, art_size), Image.Resampling.LANCZOS)
            mount.alpha_composite(tile, (offset, offset))
            if len(self.cover_mounts) >= 16:
                self.cover_mounts.pop(next(iter(self.cover_mounts)))
            self.cover_mounts[key] = mount
        if slot.opacity < 0.995:
            mount = mount.copy()
            mount.putalpha(mount.getchannel("A").point([round(i * slot.opacity) for i in range(256)]))
        image.alpha_composite(mount, (round((self.padding + slot.x) * self.u - size / 2),
                                      round(slot.y * self.u - size / 2)))

    def draw_idle_details(self, draw, x, y, side, phase, weights):
        def tint(rgb, strength):
            return tuple(round(base + (value - base) * strength)
                         for base, value in zip((9, 9, 16), rgb))

        if (strength := weights.get("blush", 0)) > 0.01:
            px = x + side * 7
            draw.ellipse(self.box(px - 3.5, y + 4, 7, 3), fill=tint((243, 118, 144), strength))
        if (strength := weights.get("glasses", 0)) > 0.01:
            ink = tint((150, 205, 236), strength)
            draw.rounded_rectangle(self.box(x - 11, y - 7, 22, 14), radius=4 * self.u,
                                   outline=ink, width=max(1, round(self.u * 1.3)))
            if side < 0:
                draw.line((x * self.u + 11 * self.u, y * self.u,
                           x * self.u + 17 * self.u, y * self.u), fill=ink, width=self.u)
        if (strength := weights.get("dizzy", 0)) > 0.01:
            ink = tint((204, 184, 246), strength)
            points = []
            for step in range(24):
                angle = step * 0.55 + phase * math.tau * side
                radius = step * 0.22
                points.append(((x + math.cos(angle) * radius) * self.u,
                               (y + math.sin(angle) * radius) * self.u))
            draw.line(points, fill=ink, width=max(1, round(self.u * 1.3)))
        if (strength := weights.get("rain", 0)) > 0.01:
            fall = 2 * (1 - math.cos(phase * math.tau))
            px, py = x + side * 5, y + 3 + fall
            ink = tint((99, 192, 249), strength)
            draw.polygon([((px + dx) * self.u, (py + dy) * self.u)
                          for dx, dy in ((0, -3), (2, 0), (1, 2), (-1, 2), (-2, 0))], fill=ink)
        if (strength := weights.get("confetti", 0)) > 0.01:
            for index, rgb in enumerate(((250, 143, 114), (245, 220, 132), (144, 222, 218))):
                drift = math.sin(phase * math.tau + index)
                px = x + side * (7 + index * 4 + drift)
                py = y - 7 + (index - 1) ** 2 * 2 + drift
                draw.rounded_rectangle(self.box(px, py, 2.2, 3.2), radius=self.u * 0.6,
                                       fill=tint(rgb, strength))

    def draw_thumbs_up(self, draw, center_y, strength):
        scale = 0.72 + 0.28 * strength
        x, y = WIDTH / 2 + 29, center_y - 4 - 3 * strength
        hand = ((0, 4), (2, 4), (5, 0), (6, -3), (8, -3), (9, -1), (8, 3),
                (14, 3), (16, 5), (14, 10), (12, 12), (3, 12), (0, 10))
        ink = tuple(round(base + (bright - base) * strength)
                    for base, bright in zip((9, 9, 16), (180, 232, 247)))
        cuff = tuple(round(base + (bright - base) * strength)
                     for base, bright in zip((9, 9, 16), (90, 166, 192)))
        draw.polygon([((x + dx * scale) * self.u, (y + dy * scale) * self.u) for dx, dy in hand], fill=ink)
        draw.rounded_rectangle(self.box(x - 3.5 * scale, y + 4 * scale, 3 * scale, 8 * scale),
                               radius=self.u * scale, fill=cuff)

    def draw_reaction_marks(self, draw, y, phase, weights):
        def color(rgb, amount):
            return tuple(round(base + (value - base) * amount)
                         for base, value in zip((9, 9, 16), rgb))

        x = WIDTH / 2 + 34
        if (heart := weights.get("heart", 0)) > 0.01:
            size = heart * (0.75 + 0.25 * math.sin(math.pi * ease_unit(phase / 0.8)))
            cy = y - 3 * heart
            ink = color((248, 130, 153), heart)
            for side in (-1, 1):
                draw.ellipse(self.box(x + (side * 3 - 4) * size, cy - 6 * size, 8 * size, 8 * size), fill=ink)
            draw.polygon([((x + dx * size) * self.u, (cy + dy * size) * self.u)
                          for dx, dy in ((-6, -1), (6, -1), (0, 7))], fill=ink)
        if (wave := weights.get("wave", 0)) > 0.01:
            angle = wave * math.sin(math.tau * min(1, phase / 1.25) * 2) * 0.48
            roll, tilt = math.cos(angle), math.sin(angle)
            hand = ((-3, 5), (-5, 1), (-7, -1), (-6, -3), (-3, -1), (-3, -8), (-1, -8),
                    (0, -3), (1, -9), (3, -9), (3, -3), (5, -7), (7, -6), (6, 2), (3, 6))
            draw.polygon([((x + dx * roll - dy * tilt) * self.u,
                           (y + dx * tilt + dy * roll - 2 * wave) * self.u) for dx, dy in hand],
                         fill=color((162, 227, 242), wave))
        if (question := weights.get("question", 0)) > 0.01:
            lift = ease_unit(phase / 0.45) * 3
            draw.text((x * self.u, (y - lift) * self.u), "?", anchor="mm", font=self.fonts[-1],
                      fill=color((203, 186, 247), question))
        if (startle := weights.get("startled", 0)) > 0.01:
            pulse = ease_unit((0.95 - phase) / 0.48) * 0.8 + 0.2
            draw.text((x * self.u, (y - 4 - 3 * pulse) * self.u), "!", anchor="mm", font=self.fonts[-1],
                      fill=color((247, 218, 148), startle * pulse))

    def draw_snoring(self, draw, now, center_y, strength):
        for index, font in enumerate(self.fonts):
            drift = (1 - math.cos(math.tau * (now * 0.48 + index / 3))) / 2
            visible = (0.62 + 0.38 * drift) * strength
            x = WIDTH / 2 + 16 + 4.2 * index + 1.8 * drift
            y = center_y + 4.1 - 2.2 * index - 2.0 * drift
            ink = tuple(round(base + (bright - base) * visible)
                        for base, bright in zip((9, 9, 16), (133, 183, 198)))
            draw.text((x * self.u, y * self.u), "Z" if index == 2 else "z",
                      anchor="mm", font=font, fill=ink)

    @lru_cache(maxsize=96)
    def font_for_lyric(self, text):
        return self.korean_lyric_font if HANGUL.search(text) else self.lyric_font

    @lru_cache(maxsize=96)
    def lyric_width(self, text):
        return self.font_for_lyric(text).getlength(text)

    def lyric_center_x(self, span, width, progress):
        overflow = max(0, span - (width - 24 * self.u))
        return width / 2 + overflow * (0.5 - max(0, min(1, progress)))

    @lru_cache(maxsize=12)
    def lyric_masks(self, width, height):
        area = Image.new("L", (width, height))
        ImageDraw.Draw(area).rounded_rectangle((0, 0, width - 1, height - 1), radius=12 * self.u, fill=255)
        viewport = Image.new("L", area.size)
        ImageDraw.Draw(viewport).rectangle((11 * self.u, 0, width - 11 * self.u, height - 1), fill=255)
        viewport = ImageChops.multiply(viewport, area)
        return area, viewport

    def draw_lyrics(self, surface, current, previous, transition, progress, popup,
                    previous_scroll=1.0, reveal=0.0, highlight=None):
        weight = 1 - (1 - transition) ** 2 if previous[0] else 1
        travel = ease_unit(transition) if previous[0] else 1
        width = min(284 * self.u, max(map(self.lyric_width, current)))
        old_width = min(284 * self.u, max(map(self.lyric_width, previous))) if previous[0] else width
        if self.lyric_panel_width:
            width = min(self.lyric_panel_width * self.u, surface.width - 12 * self.u)
        else:
            width = math.ceil(old_width + (width - old_width) * weight) + 24 * self.u
        current_rows = sum(bool(text) for text in current)
        old_rows = sum(bool(text) for text in previous) if previous[0] else current_rows
        extra = max(0, self.lyric_text_size - 13)
        spacing = 16 + extra
        current_height = 31 + extra if current_rows == 1 else 22 + extra + spacing * (current_rows - 1)
        old_height = 31 + extra if old_rows == 1 else 22 + extra + spacing * (old_rows - 1)
        height = round((old_height + (current_height - old_height) * travel) * self.u)
        panel = Image.new("RGBA", (width, height))
        area, viewport = self.lyric_masks(width, height)
        panel.paste((17, 23, 34, 232), mask=area)
        for (text, *secondary), opacity, shift, active in (
            (previous, (1 - travel) ** 2, -6 * travel, False),
            (current, travel, 4 * (1 - travel), True),
        ):
            if not text or opacity <= 0:
                continue
            line = Image.new("RGBA", panel.size)
            draw = ImageDraw.Draw(line)
            alpha = round(255 * opacity)
            font = self.font_for_lyric(text)
            span = self.lyric_width(text)
            scroll = progress if active else previous_scroll
            center = (self.lyric_center_x(span, width, scroll), (13 + shift) * self.u)
            if active and highlight is not None:
                draw.text(center, text, anchor="mm", font=font, fill=(140, 163, 185, alpha))
                if highlight > 0:
                    whole = int(highlight)
                    advance = font.getlength(text[:whole])
                    if whole < len(text):
                        advance += (font.getlength(text[:whole + 1]) - advance) * (highlight - whole)
                    edge = round(center[0] - span / 2 + advance)
                    lit = Image.new("RGBA", line.size)
                    highlight_draw = ImageDraw.Draw(lit)
                    highlight_draw.text(center, text, anchor="mm", font=font, fill=(131, 233, 246, alpha))
                    clip = Image.new("L", line.size)
                    ImageDraw.Draw(clip).rectangle((0, 0, edge, height), fill=255)
                    lit.putalpha(ImageChops.multiply(lit.getchannel("A"), clip))
                    line.alpha_composite(lit)
            else:
                draw.text(center, text, anchor="mm", font=font, fill=(234, 244, 255, alpha))
            for row, caption in enumerate(filter(None, secondary)):
                caption_x = self.lyric_center_x(self.lyric_width(caption), width, progress if active else previous_scroll)
                draw.text((caption_x, (27 + extra + spacing * row + shift) * self.u), caption, anchor="mm",
                          font=self.font_for_lyric(caption), fill=(186, 208, 226, alpha))
            line.putalpha(ImageChops.multiply(line.getchannel("A"), viewport))
            panel.alpha_composite(line)
        eased = ease_unit(popup)
        x = (surface.width - width) // 2
        y = round((50 + 3 * reveal - 17 * (1 - eased)) * self.u)
        y = min(y, LYRIC_SURFACE_HEIGHT * self.u - height)
        hidden = max(0, HEIGHT * self.u - y)
        if hidden < height:
            panel = panel.crop((0, hidden, width, height))
            panel.putalpha(panel.getchannel("A").point([round(value * eased) for value in range(256)]))
            surface.alpha_composite(panel, (x, y + hidden))

    def draw_playback_progress(self, surface, fraction, paused, seekable=True):
        x, y, width, height = PROGRESS_BOX
        x += self.padding
        draw = ImageDraw.Draw(surface)
        draw.rounded_rectangle(self.box(x, y, width, height - 1), radius=3.5 * self.u, fill="#252d3a")
        knob = x + 4 + (width - 8) * fraction
        fill, dot = ("#62788a", "#a0b4c4") if paused else ("#83e4ed", "#e5fcff")
        draw.rounded_rectangle(self.box(x + 2, y + 2, knob - x, 3), radius=self.u, fill=fill)
        if seekable:
            draw.ellipse(self.box(knob - 2.5, y + 1, 5, 5), fill=dot)

    def draw_audio_wave(self, surface, slot, levels, transport_progress):
        opacity = slot.opacity * (1 - ease_unit(transport_progress / 0.45))
        opacity *= ease_unit(max(levels) / 0.07)
        if opacity <= 0:
            return
        width, height = (24, 17) if slot.inset else (36, 24)
        ink = Image.new("RGBA", (width * self.u, height * self.u))
        draw = ImageDraw.Draw(ink)
        for index, level in enumerate(levels):
            strength = level
            bar = 2 + (height - 4) * strength
            if slot.inset:
                x, y = 2 + 4 * index, (height - bar) / 2
            else:
                x, y = 4 + 6 * index, height - 1 - bar
            draw.rounded_rectangle(self.box(x, y, 2, bar),
                                   radius=self.u, fill=(135, 225, 235, round((175 + 55 * strength) * opacity)))
        x = self.padding + slot.x + slot.diameter / 2 + (4 if slot.inset else 2)
        track_center = PROGRESS_BOX[1] + (PROGRESS_BOX[3] - 1) / 2
        y = slot.y - height / 2 if slot.inset else track_center + 1 - height
        surface.alpha_composite(ink, (round(x * self.u), round(y * self.u)))

    def draw_notice(self, image, reveal, monitoring, notice, age, compact=False):
        closing = ease_unit((age - 2.67) / 0.46)
        expansion = ease_unit(age / 0.34) * (1 - closing)
        descent = ease_unit((age - 0.075) / 0.37) * (
            1 - ease_unit((age - 2.60) / 0.39))
        visibility = ease_unit((age - 0.12) / 0.34) * (
            1 - ease_unit((age - 2.59) / 0.27))
        if not expansion and not descent:
            return image

        points = self.outline(reveal, monitoring)
        center = WIDTH * self.u / 2
        left = min(x for x, _ in points)
        top = min(y for _, y in points)
        bottom = max(y for _, y in points)
        shift = min(33 * self.u, max(0, left - 5 * self.u)) * expansion
        drop = 0 if compact else min(27, self.height - HEIGHT) * self.u * descent
        outline = [(x + (-shift if x < center else shift), y) for x, y in points]
        if drop:
            radius = 17 * self.u
            edge = left - shift
            target_bottom = bottom + drop
            side_count = len(points) // 2
            side = []
            for index in range(side_count):
                t = index / (side_count - 1)
                if t < 0.25:
                    angle = math.pi * (1.5 - 2 * t)
                    x = edge + radius + radius * math.cos(angle)
                    y = top + radius + radius * math.sin(angle)
                elif t > 0.75:
                    angle = math.pi * (1 - 2 * (t - 0.75))
                    x = edge + radius + radius * math.cos(angle)
                    y = target_bottom - radius + radius * math.sin(angle)
                else:
                    x = edge
                    y = top + radius + (target_bottom - top - 2 * radius) * (2 * t - 0.5)
                side.append((x, y))
            target = side + [(2 * center - x, y) for x, y in reversed(side)]
            outline = [(x + (tx - x) * descent,
                        y + drop * (y - top) / (bottom - top)
                        + (ty - (y + drop * (y - top) / (bottom - top))) * descent)
                       for (x, y), (tx, ty) in zip(outline, target, strict=True)]
        panel_height = max(image.height, math.ceil(max(y for _, y in outline)) + 1)
        panel = Image.new("RGBA", (image.width, panel_height))
        draw = ImageDraw.Draw(panel)
        draw.polygon(outline, fill="#090910")
        silhouette = panel.getchannel("A")
        content = image.copy()
        face_alpha = content.getchannel("A").point(lambda value: round(value * (1 - visibility)))
        content.putalpha(ImageChops.multiply(face_alpha, silhouette.crop((0, 0, image.width, image.height))))
        panel.alpha_composite(content)
        if not visibility:
            return panel

        y = 24 - 6 * reveal + drop / self.u / 2
        ink = Image.new("RGBA", panel.size)
        detail = min(1.0, drop / (27 * self.u))
        left_edge = min(x for x, _ in outline) / self.u
        right_edge = max(x for x, _ in outline) / self.u
        self.draw_notice_content(ink, notice, age, left_edge, right_edge, y, detail, round(255 * visibility))
        blur = 2.4 * (1 - ease_unit(age / 0.44)) + 1.6 * closing
        if blur > 0.05:
            ink = ink.filter(ImageFilter.GaussianBlur(blur * self.u))
        ink.putalpha(ImageChops.multiply(ink.getchannel("A"), silhouette))
        panel.alpha_composite(ink)
        return panel

    def draw_notice_content(self, ink, notice, age, left_edge, right_edge, y, detail, alpha):
        draw = ImageDraw.Draw(ink)
        font = self.notice_fonts[round(3 * detail)]
        tile = 22 + 10 * detail
        x = left_edge + 19 + 5 * detail
        gap = 8 + 3 * detail
        text_x = x + tile + gap
        available = max(0, right_edge - text_x - 19) * self.u

        source = " ".join(notice.split())
        text = source[:48]
        if font.getlength(text) > available or text != source:
            while text and font.getlength(text + "…") > available:
                text = text[:-1]
            text += "…"

        draw.rounded_rectangle(self.box(x, y - tile / 2, tile, tile), radius=round(tile * 0.29 * self.u),
                               fill=(27, 49, 56, alpha))
        icon_size = round(tile * self.u)
        icon = Image.new("RGBA", (icon_size, icon_size))
        icon_draw = ImageDraw.Draw(icon)
        center = icon_size / (2 * self.u)
        bell = 0.77 + 0.23 * detail
        tint = (144, 226, 220, alpha)
        icon_draw.arc(self.box(center - 4.5 * bell, center - 7 * bell, 9 * bell, 12 * bell),
                      180, 360, fill=tint, width=self.u)
        bell_points = [(-4.5, -1), (-4.5, 2), (-6, 4), (6, 4), (4.5, 2), (4.5, -1)]
        icon_draw.line([((center + px * bell) * self.u, (center + py * bell) * self.u)
                        for px, py in bell_points], fill=tint, width=self.u, joint="curve")
        icon_draw.ellipse(self.box(center - bell, center + 5.5 * bell, 2 * bell, 2 * bell), fill=tint)
        swing = (age - 0.28) / 0.48
        if 0 < swing < 1:
            angle = 16 * math.sin(2 * math.tau * swing) * (1 - swing) ** 1.6
            icon = icon.rotate(angle, Image.Resampling.BICUBIC,
                               center=(icon_size / 2, icon_size / 2 - 5 * bell * self.u))
        ink.alpha_composite(icon, (round(x * self.u), round((y - tile / 2) * self.u)))
        text_left, text_top, _, text_bottom = font.getbbox(text)
        draw.text((text_x * self.u - text_left, y * self.u - (text_top + text_bottom) / 2),
                  text, font=font, fill=(236, 244, 250, alpha))

    def draw_playback_notice(self, surface, notice, age):
        visibility = ease_unit(age / 0.30) * (1 - ease_unit((age - 2.68) / 0.45))
        if not visibility:
            return
        width, height = round(156 * self.u), round(30 * self.u)
        card = Image.new("RGBA", (width, height))
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=10 * self.u, fill="#0e141e")
        self.draw_notice_content(card, notice, age, 0, width / self.u, 15, 0, 255)
        card.putalpha(card.getchannel("A").point(lambda value: round(value * visibility)))
        x = (surface.width - width) // 2
        bounds = surface.getchannel("A").getbbox()
        content_bottom = bounds[3] if bounds is not None else HEIGHT * self.u
        y = content_bottom + round((7 - 4 * (1 - visibility)) * self.u)
        surface.alpha_composite(card, (x, y))

    def frame(self, face, now, idle, openness, controls=None, point=None, music=(0, 0),
              cover=(None, None), note_started=None, metrics=None, lyric="", translation="",
              lyric_transition=(("", ""), 1.0), lyric_progress=0.0,
              transport=None, lyric_popup=1.0, lyric_third="", playback_progress=None, playback_paused=False,
              hover_detail="", playback_seekable=True, notice=None, wave_levels=None, lyric_highlight=None):
        reveal = controls.reveal if controls else 0
        image = Image.new("RGBA", (WIDTH * self.u, HEIGHT * self.u))
        draw = ImageDraw.Draw(image)
        draw.polygon(self.outline(reveal, metrics is not None), fill="#090910")
        breathing = math.sin(now * math.tau / 4.4)
        center_y = 24 - 6 * reveal
        if metrics is not None:
            network_x = 165 - 3 * reveal
            for index, offset in enumerate((-7, 7)):
                y = center_y + offset
                name, value = metrics[index * 2].split()
                draw.text(((86 - 2 * reveal) * self.u, y * self.u), name, anchor="lm",
                          font=self.network_font, fill="#a9b9cb")
                self.right_ink(draw, 131 - 2 * reveal, y, value, self.metric_font, "#f1f8ff")
                if index == 0:
                    self.draw_network(draw, network_x, y, metrics[1], "#f1f8ff")
                else:
                    name, value = metrics[3].split()
                    draw.text(((network_x - 14) * self.u, y * self.u), name, anchor="lm",
                              font=self.network_font, fill="#a9b9cb")
                    self.right_ink(draw, network_x + MONITOR_RIGHT_EDGE, y, value,
                                   self.metric_font, "#f1f8ff")
        # 发光眼对整体看向指针，睡眠表情使用独立的居中布局。
        x_offset = face.look_x
        y = center_y + 0.75 * face.look_y + 0.35 * breathing
        eye_height = max(2.4, 15 * openness)
        eye_width = 10.5 + openness
        sleep_strength = face.sleep_strength
        awake = 1 - sleep_strength
        weights = face.reactions(now)
        manual_expression = bool(weights)
        if not manual_expression and (yawn := drowsy_yawn(idle)) > 0:
            weights["yawn"] = yawn
        if face.idle_expression is not None and face.idle_strength > 0.005:
            weights.setdefault(face.idle_expression, face.idle_strength)
        instrument, visible, playing, stroke, front = face.performance_motion(now, openness, music, weights)
        visible *= awake
        playing *= awake
        front *= awake
        # 演奏时保留居中视线，向右跟视时单独移动吉他。
        right_gaze = ease_unit(face.look_x / 3.2)
        x_offset += 1.8 * right_gaze * (playing - front)
        y += (1.3 * playing - 0.75 * front) * stroke - (8 + 0.38 * face.look_y) * front
        if metrics is None:
            light = round(241 + 8 * breathing - 47 * sleep_strength)
            color = (light - 38, light, min(255, light + 9))
            curious = weights.get("curious", 0) * openness
            surprised = weights.get("surprised", 0) * openness
            thumbs_up = weights.get("thumbs_up", 0) * awake
            heart = weights.get("heart", 0) * awake
            happy = max(weights.get("happy", 0) * awake, thumbs_up * 0.72, heart * 0.9)
            wink = weights.get("wink", 0) * awake
            peek = weights.get("peek", 0) * awake
            sparkle = weights.get("sparkle", 0) * awake
            phase = max(0, now - (face.idle_started if face.idle_strength > 0.01 and not manual_expression
                                  else face.expression_started))
            startled = weights.get("startled", 0) * awake
            startled *= 0.24 + 0.76 * math.exp(-phase * 3.8)
            yawn = weights.get("yawn", 0) * awake
            question = weights.get("question", 0) * awake
            scan = weights.get("scan", 0) * math.sin(phase * math.tau * 1.1) * 6
            dizzy = weights.get("dizzy", 0) * awake
            effort = weights.get("effort", 0) * awake
            glasses = weights.get("glasses", 0) * awake
            rain = weights.get("rain", 0) * awake
            for side in (-1, 1):
                x = WIDTH / 2 + side * 14 + (x_offset + 3.5 * peek + scan - side * 2.2 * effort + side * 2.8 * startled) * awake
                x -= 9 * sleep_strength
                eye_y = (y - side * (2.8 * curious + 2.7 * question) - 1.2 * peek
                         + 1.1 * rain - 2.5 * startled + 1.5 * yawn) * awake
                eye_y += (center_y + 3.2) * sleep_strength
                height = eye_height + side * 3.5 * curious + 4 * surprised + 2.2 * sparkle + 5 * startled
                squeeze = max(effort * (0.76 + 0.13 * math.sin(phase * 19)), rain * 0.63,
                              glasses * 0.32, yawn * 0.85)
                if side < 0:
                    squeeze = max(squeeze, wink)
                height += (2.4 - height) * squeeze
                width = eye_width + 3.2 * surprised + 1.3 * sparkle + 2 * effort
                eye_color = tuple(round(base + (bright - base) * (1 - dizzy))
                                  for base, bright in zip((9, 9, 16), color))
                self.draw_eye(draw, x, eye_y, width * awake + 10.5 * sleep_strength,
                              height * awake + 2.4 * sleep_strength, eye_color, max(happy, 0.65 * rain))
                if sparkle > 0.01:
                    gx, gy = x + side * 8, eye_y - 6
                    radius = 2.6 * sparkle
                    ink = tuple(round(base + (bright - base) * sparkle)
                                for base, bright in zip((9, 9, 16), (162, 234, 245)))
                    draw.polygon([((gx + dx * radius) * self.u, (gy + dy * radius) * self.u)
                                  for dx, dy in ((0, -1), (0.65, 0), (0, 1), (-0.65, 0))], fill=ink)
                if awake > 0.01:
                    self.draw_idle_details(draw, x, eye_y, side, phase, weights)
            if weights:
                self.draw_reaction_marks(draw, y, phase, weights)
            if thumbs_up > 0.01:
                self.draw_thumbs_up(draw, y, thumbs_up)
            if (whistle := weights.get("whistle", 0)) > 0.01:
                age = max(0, phase - 0.54)
                fade = ease_unit(age / 0.15) * ease_unit((0.72 - age) / 0.20)
                self.draw_note(draw, y, age, whistle * fade, left=WIDTH / 2 + 28)
            if sleep_strength > 0.01:
                self.draw_snoring(draw, now, center_y, sleep_strength)
        if metrics is None and playing > 0.015:
            if face.expression in INSTRUMENT_NAMES and (note_started is None or face.expression_started > note_started):
                note_started = face.expression_started
            if note_started is not None:
                age = now - note_started
                strength = ease_unit(age / 0.12) * ease_unit((NOTE_LIFETIME - age) / 0.37)
                if strength > 0:
                    self.draw_note(draw, center_y, age, strength * min(1, 2 * playing))
        if metrics is None and visible > 0.015:
            # 乐器和双手在脸前，直接遮住与前景重叠的眼睛部分。
            silhouette = image.getchannel("A")
            if instrument == "guitar":
                shift = right_gaze * (playing - front)
                self.draw_guitar(draw, WIDTH / 2 + 32 + 5 * (1 - visible) + 5 * shift - 3 * reveal,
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
                                   fill="#2d4055" if hovered else UI_CONTROL)
            draw.text(((x + width / 2) * self.u, (y + height / 2) * self.u), self.collapse_label,
                      anchor="mm", font=self.panel_font, fill="#e3eff5")
        separate_notice = (notice is not None and self.padding and self.height > LYRIC_SURFACE_HEIGHT
                           and (playback_progress is not None or cover[1] is not None or lyric or any(music)))
        if notice is not None and not separate_notice:
            title, age = notice
            image = self.draw_notice(image, reveal, metrics is not None, title, age, compact=bool(lyric))
        if self.padding:
            surface = Image.new("RGBA", ((WIDTH + 2 * self.padding) * self.u, self.height * self.u))
            # 右侧徽标从药丸后方弹出，刘海内的凹位则绘制在面板之上。
            artwork = cover
            if transport is not None and cover[1] is not None and "toggle" in transport[1]:
                slot = cover[1]
                artwork = (cover[0], replace(slot, opacity=slot.opacity * (1 - 0.94 * ease_unit(transport[2]))))
            self.add_cover(surface, artwork, False, point)
            surface.alpha_composite(image, (self.padding * self.u, 0))
            self.add_cover(surface, artwork, True, point)
            if wave_levels is not None and cover[0] is not None and cover[1] is not None:
                slot = cover[1]
                if not slot.inset or metrics is None:
                    self.draw_audio_wave(surface, slot, wave_levels, transport[2] if transport is not None else 0)
            if transport is not None and cover[0] is not None and cover[1] is not None:
                self.draw_transport(surface, cover[1], *transport)
            if playback_progress is not None:
                self.draw_playback_progress(surface, playback_progress, playback_paused, playback_seekable)
            if hover_detail:
                right = (self.padding + PROGRESS_BOX[0] - 4) * self.u
                font = self.panel_font if any("\u4e00" <= char <= "\u9fff" for char in hover_detail) else self.network_font
                width = min(right, font.getlength(hover_detail) + 10 * self.u)
                badge = ImageDraw.Draw(surface)
                badge.rounded_rectangle((right - width, 35 * self.u, right, 48 * self.u),
                                        radius=6 * self.u, fill=UI_CONTROL)
                badge.text((right - width / 2, 41.5 * self.u), hover_detail, anchor="mm",
                           font=font, fill=UI_TEXT)
            image = surface
            if lyric and self.height > HEIGHT:
                self.draw_lyrics(surface, (lyric, translation, lyric_third), *lyric_transition[:2], lyric_progress,
                                 lyric_popup, *lyric_transition[2:], reveal=reveal, highlight=lyric_highlight)
            if separate_notice:
                self.draw_playback_notice(surface, *notice)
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


def clock_text(seconds):
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def hover_detail_target(point, reveal, monitoring, has_progress):
    x, y = point
    bar_x, bar_y, bar_width, bar_height = PROGRESS_BOX
    if has_progress and bar_x <= x <= bar_x + bar_width and bar_y <= y < bar_y + bar_height:
        return "playback"
    center_y = 24 - 6 * reveal
    if monitoring and 84 <= x <= 194 and center_y - 14 <= y < center_y + 14:
        return (2 if y >= center_y else 0) + (1 if x >= 133 else 0)
    return None


def saved_opacity():
    try:
        return max(25, min(100, int(OPACITY_SETTING.read_text(encoding="utf-8"))))
    except (OSError, ValueError):
        return 100


def style_settings_window(window, scale):
    from tkinter import ttk

    from PIL import ImageTk

    background, paper, ink, accent = "#f4f5f7", "#ffffff", "#20242c", "#3267c9"
    window.configure(background=background)
    style = ttk.Style(window)
    style.theme_use("clam")
    style.configure("Pet.TFrame", background=background)
    style.configure("PetCard.TFrame", background=paper)
    style.configure("PetGroup.TFrame", background=background)
    style.configure("Pet.Horizontal.TScale", background=paper, troughcolor=paper)
    style.configure("Pet.TLabel", background=paper, foreground=ink, font=("Microsoft YaHei UI", 10))
    style.configure("PetTitle.TLabel", background=background, foreground=ink,
                    font=("Microsoft YaHei UI", 15, "bold"))
    style.configure("PetValue.TLabel", background=paper, foreground="#596579",
                    font=("Segoe UI", 10, "bold"))
    style.configure("Pet.TSeparator", background="#e5e8ee")
    style.configure("Pet.TButton", background=background, foreground="#32568e", padding=(12, 7), font=("Microsoft YaHei UI", 9))
    style.configure("PetPrimary.TButton", background=background, foreground=paper, padding=(18, 7),
                    font=("Microsoft YaHei UI", 9, "bold"))

    photos = []

    def rounded(width, height, color, radius, stroke=None):
        width, height = round(width * scale), round(height * scale)
        factor = 3
        shape = Image.new("RGBA", (width * factor, height * factor))
        draw = ImageDraw.Draw(shape)
        draw.rounded_rectangle((0, 0, shape.width - 1, shape.height - 1), radius=radius * scale * factor,
                               fill=color, outline=stroke, width=max(1, round(scale * factor)))
        photo = ImageTk.PhotoImage(shape.resize((width, height), Image.Resampling.LANCZOS), master=window)
        photos.append(photo)
        return photo

    inset = max(1, round(scale * 10))
    card = rounded(28, 28, paper, 11, "#e4e7ed")
    style.element_create("Pet.card", "image", card, border=inset, sticky="nsew")
    style.layout("PetGroup.TFrame", [("Pet.card", {"sticky": "nsew"})])

    track = rounded(20, 4, "#d8dee8", 2)
    knob = rounded(19, 19, paper, 10, "#b9c5d6")
    focused = rounded(19, 19, paper, 10, accent)
    style.element_create("Pet.trough", "image", track, border=max(1, round(scale * 3)), sticky="ew")
    style.element_create("Pet.slider", "image", knob, ("focus", focused), ("active", focused))
    style.layout("Pet.Horizontal.TScale", [("Pet.trough", {"sticky": "ew", "children": [
        ("Pet.slider", {"side": "left", "sticky": ""}),
    ]})])

    for key, normal, active, focus in (
        ("Pet", "#e9edf4", "#dce6f4", accent),
        ("PetPrimary", accent, "#285ab7", "#173e87"),
    ):
        idle_image = rounded(24, 24, normal, 8)
        active_image = rounded(24, 24, active, 8)
        focus_image = rounded(24, 24, normal, 8, focus)
        element = f"{key}.action"
        style.element_create(element, "image", idle_image, ("pressed", active_image),
                             ("active", active_image), ("focus", focus_image),
                             border=max(1, round(scale * 8)), sticky="nsew")
        style.layout(f"{key}.TButton", [(element, {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]}),
        ]})])
    window.pet_style_images = photos


def style_settings_title(window):
    user = ctypes.WinDLL("user32")
    root = bind(user, "GetAncestor", win.HWND, win.HWND, win.UINT)
    hwnd = root(window.winfo_id(), 2)
    dwm = ctypes.WinDLL("dwmapi")
    set_attribute = bind(dwm, "DwmSetWindowAttribute", win.LONG, win.HWND, win.DWORD, win.LPVOID, win.DWORD)
    if hwnd:
        for attribute, color in ((20, 0), (34, 0x00EDE7E4), (35, 0x00F7F5F4), (36, 0x002C2420)):
            value = win.DWORD(color)
            set_attribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))


def saved_lyric_layout():
    try:
        width, font = map(int, LYRIC_LAYOUT_SETTING.read_text(encoding="utf-8").split())
    except (OSError, ValueError):
        return 0, 13
    return max(144, min(350, width)) if width else 0, max(10, min(16, font))


def overlay_hits(frame, width, height, x, y):
    return 0 <= x < width and 0 <= y < height and frame[(y * width + x) * 4 + 3] > 24


def desktop_scale(screen_width, dpi):
    return min(dpi / 96, screen_width / (WIDTH + 2 * COVER_PADDING))


def show(seconds, music_enabled, monitoring=False):
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    get_system_metrics = bind(user, "GetSystemMetrics", win.INT, win.INT)
    get_system_dpi = bind(user, "GetDpiForSystem", win.UINT)
    screen_width = get_system_metrics(0)
    scale = desktop_scale(screen_width, get_system_dpi())
    art = Art(scale, cover_space=True, lyric_space=True)
    lyric_layout = saved_lyric_layout()
    art.set_lyric_layout(*lyric_layout)
    width, height = art.size
    left = (screen_width - width) // 2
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
    message_box = bind(user, "MessageBoxW", win.INT, win.HWND, win.LPCWSTR, win.LPCWSTR, win.UINT)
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
    translate = bind(user, "TranslateMessage", win.BOOL, ctypes.POINTER(win.MSG))
    dispatch = bind(user, "DispatchMessageW", win.LPARAM, ctypes.POINTER(win.MSG))
    get_key = bind(user, "GetAsyncKeyState", ctypes.c_short, win.INT)
    menu_create = bind(user, "CreatePopupMenu", win.HMENU)
    menu_add = bind(user, "AppendMenuW", win.BOOL, win.HMENU, win.UINT, win.WPARAM, win.LPCWSTR)
    menu_show = bind(user, "TrackPopupMenu", win.UINT, win.HMENU, win.UINT, win.INT, win.INT,
                     win.INT, win.HWND, win.LPVOID)
    menu_destroy = bind(user, "DestroyMenu", win.BOOL, win.HMENU)
    foreground = bind(user, "GetForegroundWindow", win.HWND)
    window_rect = bind(user, "GetWindowRect", win.BOOL, win.HWND, ctypes.POINTER(win.RECT))
    window_pid = bind(user, "GetWindowThreadProcessId", win.DWORD, win.HWND, ctypes.POINTER(win.DWORD))
    shell_window = bind(user, "GetShellWindow", win.HWND)()
    show_window = bind(user, "ShowWindow", win.BOOL, win.HWND, win.INT)
    get_style = bind(user, "GetWindowLongW", win.LONG, win.HWND, win.INT)
    set_style = bind(user, "SetWindowLongW", win.LONG, win.HWND, win.INT, win.LONG)
    normal_style = get_style(hwnd, -20)
    activate = bind(user, "SetForegroundWindow", win.BOOL, win.HWND)
    post = bind(user, "PostMessageW", win.BOOL, win.HWND, win.UINT, win.WPARAM, win.LPARAM)

    annotations = {32: ("original", "原文"), 33: ("romaji", "日语罗马音"), 34: ("translation", "中文翻译")}

    def context_menu(x, y, expanded, instrument, monitoring, lyrics_on, selected_lyrics):
        menu = menu_create()
        if not menu:
            return 0
        active_window = foreground()

        def add_submenu(title, entries, checked):
            child = menu_create()
            if not child:
                return
            for action, label in entries:
                flags = 0x800 if action == 0 else 8 if action in checked else 0
                menu_add(child, flags, action, label)
            if not menu_add(menu, 0x10, child, title):
                menu_destroy(child)

        try:
            add_submenu("外观", [
                (1, "收起为药丸" if expanded else "切换为贴屏刘海"),
                (35, "透明度…"),
                (54, "自动避让前台窗口"),
            ], {54} if auto_yield else set())
            add_submenu("歌词", [
                (6, "显示同步歌词"), (65, "联网查找歌词"), (64, "逐字卡拉 OK"), (55, "歌词外观…"), (0, None),
                *((action, label) for action, (_, label) in annotations.items()),
                *([(0, None), (37, "重新匹配当前歌曲")] if covers.timeline is not None else []),
            ], ({6} if lyrics_on else set()) | ({64} if karaoke else set()) | ({65} if lyrics_online else set())
                | {action for action, (value, _) in annotations.items() if value in selected_lyrics})
            add_submenu("表情与演奏", [
                (4, "跟随音乐播放器演奏"),
                *((action, label) for action, (_, label) in INSTRUMENTS.items()),
                (0, None),
                *((action, label) for action, (_, label) in EXPRESSIONS.items()),
            ], {action for action, (name, _) in INSTRUMENTS.items() if name == instrument}
                | ({4} if music_enabled else set()))
            menu_add(menu, 8 if monitoring else 0, 5, "系统监控")
            notification_label = (f"Windows 通知 · {notifications.status}" if notifications is not None
                                  else notification_status or "显示 Windows 通知")
            add_submenu("通知", [(62, notification_label), (63, "预览通知动效"), (66, "Windows 通知权限设置…")],
                        {62} if notifications is not None else set())
            if covers.track is not None:
                menu_add(menu, 0, 31, "打开音乐播放器")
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
    bitmap = previous = None
    pixels = win.LPVOID()

    def resize_surface(width, height):
        nonlocal bitmap, previous, pixels
        address = win.LPVOID()
        replacement = create_bitmap(dc, BitmapInfo(ctypes.sizeof(BitmapInfo), width, -height, 1, 32),
                                    0, ctypes.byref(address), None, 0)
        if not replacement:
            raise ctypes.WinError(ctypes.get_last_error())
        replaced = select(dc, replacement)
        if not replaced:
            delete_bitmap(replacement)
            raise ctypes.WinError(ctypes.get_last_error())
        if bitmap:
            delete_bitmap(bitmap)
        else:
            previous = replaced
        bitmap, pixels = replacement, address

    covers = None
    monitor = None
    slider_window = None
    notifications = None
    notification_request = None
    opacity_changed = False
    layout_changed = False
    opacity = saved_opacity()
    try:
        if not dc:
            raise ctypes.WinError(ctypes.get_last_error())
        resize_surface(width, height)
        if not hotkey(hwnd, 1, 0x4003, 0x7A) or not hotkey(hwnd, 2, 0x4003, 0x7B):
            raise RuntimeError("Ctrl+Alt+F11 or Ctrl+Alt+F12 is already in use.")
        start = time.monotonic()
        monitor = Monitor(start) if monitoring else None
        face = Face(start)
        controls = Controls()
        covers = MusicCover()
        lyrics = Lyrics()
        lyric_animation = LyricAnimation()
        lyric_popup = LyricPopup()
        previous_timeline = None
        lyrics_on, lyrics_online = True, ONLINE_SETTING.is_file()
        try:
            saved = ANNOTATION_SETTING.read_text(encoding="utf-8").strip()
        except OSError:
            saved = "translation"
        legacy = {"translation": "original,translation", "romaji": "original,romaji", "off": "original"}
        selected_lyrics = set(legacy.get(saved, saved.removeprefix("fields:")).split(",")) & {"original", "romaji", "translation"}
        displayed_cover, pressed_cover = None, None
        transport_visible = False
        transport_progress = 0.0
        cover_progress = 0.0
        slot = None
        music = PlaybackMotion()
        meter = None
        meter_retry_at = 0
        wave_levels = deque([0.0] * 5, maxlen=5)
        wave_sample_at = start
        wave_level = 0.0
        wave_reference = 0.04
        previous_frame = start
        notifications = NotificationWatcher() if NOTIFICATION_SETTING.is_file() else None
        notification_status = ""

        def start_notifications():
            try:
                NOTIFICATION_SETTING.touch()
            except OSError:
                pass
            return NotificationWatcher()
        karaoke = KARAOKE_SETTING.is_file()
        notice_title = notice_started = None
        message, pointer = win.MSG(), win.POINT()
        source, destination, size = win.POINT(), win.POINT(left, 0), win.SIZE(width, height)
        display_check_at = start
        auto_yield = not AUTO_YIELD_DISABLED.is_file()
        click_through = False
        yield_fade = 0.0
        overlay_frame = None
        yield_hidden = False
        yield_until = 0.0
        owner_pid = os.getpid()
        overlap = win.RECT()
        active_pid = win.DWORD()
        blend = (ctypes.c_ubyte * 4)(0, 0, round(opacity * 255 / 100), 1)

        def change_opacity(value):
            nonlocal opacity, opacity_changed
            if value != opacity:
                opacity = value
                opacity_changed = True

        def close_slider():
            nonlocal opacity_changed, layout_changed
            slider_window.withdraw()
            if layout_changed:
                try:
                    LYRIC_LAYOUT_SETTING.write_text(f"{lyric_layout[0]} {lyric_layout[1]}", encoding="utf-8")
                except OSError:
                    pass
                layout_changed = False
            if opacity_changed:
                try:
                    OPACITY_SETTING.write_text(str(opacity), encoding="utf-8")
                except OSError:
                    pass
                opacity_changed = False

        def show_slider(x, y, for_lyrics=False):
            nonlocal slider_window
            import tkinter as tk
            from tkinter import ttk

            if slider_window is None:
                slider_window = tk.Tk()
                slider_window.withdraw()
                slider_window.resizable(False, False)
                style_settings_window(slider_window, scale)
                slider_window.attributes("-topmost", True)
                slider_window.protocol("WM_DELETE_WINDOW", close_slider)
                slider_window.bind("<Escape>", lambda _: close_slider())
            close_slider()
            for widget in slider_window.winfo_children():
                widget.destroy()
            title = "歌词外观" if for_lyrics else "桌宠透明度"
            slider_window.title(title)
            panel = ttk.Frame(slider_window, style="Pet.TFrame", padding=(18, 13, 18, 16))
            panel.pack(fill="both", expand=True)
            ttk.Label(panel, text=title, style="PetTitle.TLabel").pack(anchor="w", pady=(0, 12))
            group = ttk.Frame(panel, style="PetGroup.TFrame", padding=(14, 11, 14, 4))
            group.pack(fill="x", pady=(0, 13))

            def add_slider(name, value, low, high, apply, suffix="", initial_label=None):
                header = ttk.Frame(group, style="PetCard.TFrame")
                header.pack(fill="x")
                ttk.Label(header, text=name, style="Pet.TLabel").pack(side="left")
                amount = ttk.Label(header, text=initial_label or f"{value}{suffix}", style="PetValue.TLabel")
                amount.pack(side="right")

                def on_change(raw):
                    changed = round(float(raw))
                    amount.configure(text=f"{changed}{suffix}")
                    apply(changed)

                slider = ttk.Scale(group, from_=low, to=high, length=round(272 * scale),
                                   style="Pet.Horizontal.TScale")
                slider.set(value)
                slider.configure(command=on_change)
                slider.pack(fill="x", pady=(6, 11))
                return slider

            if for_lyrics:
                def set_layout(width, font):
                    nonlocal lyric_layout, layout_changed
                    if (width, font) != lyric_layout:
                        lyric_layout = width, font
                        layout_changed = True
                        art.set_lyric_layout(*lyric_layout)

                scale_control = add_slider("歌词栏宽度", lyric_layout[0] or 308, 144, 350,
                                          lambda width: set_layout(width, lyric_layout[1]),
                                          initial_label=None if lyric_layout[0] else "自动")
                ttk.Separator(group, orient="horizontal", style="Pet.TSeparator").pack(fill="x", pady=(0, 9))
                add_slider("字号", lyric_layout[1], 10, 16, lambda font: set_layout(lyric_layout[0], font))

                def auto_width():
                    set_layout(0, lyric_layout[1])
                    close_slider()

                ttk.Button(panel, text="恢复自动宽度", command=auto_width, style="Pet.TButton").pack(side="left")
            else:
                scale_control = add_slider("不透明度", opacity, 25, 100, change_opacity, "%")
            ttk.Button(panel, text="完成", command=close_slider, style="PetPrimary.TButton").pack(anchor="e")
            slider_window.update_idletasks()
            x = min(max(0, x), max(0, slider_window.winfo_screenwidth() - slider_window.winfo_reqwidth()))
            y = min(max(0, y), max(0, slider_window.winfo_screenheight() - slider_window.winfo_reqheight() - 36))
            slider_window.geometry(f"+{x}+{y}")
            slider_window.deiconify()
            style_settings_title(slider_window)
            slider_window.lift()
            scale_control.focus_set()

        playback_progress = None
        pressed_progress = None
        hovered_detail = None
        hover_started = start
        bar_x, bar_y, bar_width, bar_height = PROGRESS_BOX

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
                    target = transport_hit(slot, local, transport_progress, covers.actions)
                    on_progress = (playback_progress is not None and bar_x <= local[0] <= bar_x + bar_width
                                   and bar_y <= local[1] < bar_y + bar_height)
                    if message.message == 0x0201:
                        pressed_progress = None
                        if y / scale >= HEIGHT or on_progress:
                            controls.press = pressed_cover = None
                            if on_progress and "position" in covers.actions:
                                pressed_progress = covers.timeline
                        elif covers.track is not None and covers.timeline is not None and target is not None:
                            pressed_cover = (covers.track, covers.timeline, target, now + HOLD_SECONDS, False)
                            controls.press = None
                        else:
                            pressed_cover = None
                            controls.begin(now, local)
                    elif message.message == 0x0202:
                        if pressed_progress is not None:
                            current = covers.timeline
                            if on_progress and current is not None and current.identity == pressed_progress.identity:
                                fraction = (local[0] - bar_x - 4) / (bar_width - 8)
                                covers.seek_to(pressed_progress, fraction)
                            pressed_progress = None
                        elif pressed_cover is not None:
                            track, song, action, due, repeated = pressed_cover
                            if track is covers.track and action == target and not repeated:
                                if action == "open":
                                    open_music_client(track.source)
                                elif now >= due and action in ("previous", "next") and "seek" in covers.actions:
                                    covers.command("rewind" if action == "previous" else "forward", song)
                                elif action in covers.actions:
                                    covers.command(action, song)
                        else:
                            controls.end(local)
                        pressed_cover = None
                    else:
                        pressed_cover = pressed_progress = None
                        controls.press = None
                        action = context_menu(left + x, y, controls.expanded, face.instrument, monitor is not None,
                                              lyrics_on, selected_lyrics)
                        if action == 1:
                            controls.expanded = not controls.expanded
                        elif action == 3:
                            return
                        elif action == 4:
                            music_enabled = not music_enabled
                            if not music_enabled:
                                meter = None
                            meter_retry_at = 0
                        elif action == 5:
                            monitor = Monitor(time.monotonic()) if monitor is None else None
                        elif action == 62:
                            if notifications is not None:
                                notifications.close()
                                notifications = None
                                notification_status = ""
                                notice_title = notice_started = None
                                try:
                                    NOTIFICATION_SETTING.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            elif notification_request is None:
                                try:
                                    allowed, notification_request = begin_notification_access()
                                    if allowed:
                                        notifications = start_notifications()
                                    else:
                                        notification_status = ("正在等待 Windows 授权" if notification_request is not None
                                                               else "权限未开启 · 点击重试")
                                except (ImportError, OSError, RuntimeError):
                                    notification_status = "无法请求权限 · 点击重试"
                        elif action == 66:
                            try:
                                os.startfile("ms-settings:privacy-notifications")
                            except OSError:
                                notification_status = "无法打开 Windows 权限设置"
                        elif action == 63:
                            notice_title, notice_started = "通知预览", time.monotonic()
                        elif action == 6:
                            lyrics_on = not lyrics_on
                        elif action == 65:
                            if lyrics_online:
                                lyrics_online = False
                                try:
                                    ONLINE_SETTING.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            elif message_box(hwnd, "允许把正在播放的歌名、歌手、专辑和曲长发送给歌词来源吗？",
                                             "联网查找歌词", 0x124) == 6:
                                lyrics_online = True
                                lyrics_on = True
                                try:
                                    ONLINE_SETTING.touch()
                                except OSError:
                                    pass
                        elif action == 64:
                            karaoke = not karaoke
                            try:
                                if karaoke:
                                    KARAOKE_SETTING.touch()
                                else:
                                    KARAOKE_SETTING.unlink(missing_ok=True)
                            except OSError:
                                pass
                        elif action in annotations:
                            selected_lyrics.symmetric_difference_update({annotations[action][0]})
                            try:
                                ANNOTATION_SETTING.write_text("fields:" + ",".join(sorted(selected_lyrics)), encoding="utf-8")
                            except OSError:
                                pass
                        elif action == 37:
                            lyrics_on = True
                            if not selected_lyrics:
                                selected_lyrics.add("original")
                            lyrics.refresh(covers.timeline, lyrics_online)
                        elif action == 54:
                            auto_yield = not auto_yield
                            try:
                                if auto_yield:
                                    AUTO_YIELD_DISABLED.unlink(missing_ok=True)
                                else:
                                    AUTO_YIELD_DISABLED.touch()
                            except OSError:
                                pass
                        elif action in (35, 55):
                            show_slider(left + x, y + round(12 * scale), for_lyrics=action == 55)
                        elif action == 31 and covers.track is not None:
                            open_music_client(covers.track.source)
                        elif action in EXPRESSIONS:
                            face.react(time.monotonic(), EXPRESSIONS[action][0])
                        elif action in INSTRUMENTS:
                            face.select_instrument(time.monotonic(), INSTRUMENTS[action][0])
                elif message.message in (0x0010, 0x0012):
                    return
                else:
                    translate(ctypes.byref(message))
                    dispatch(ctypes.byref(message))
            if slider_window is not None and slider_window.state() != "withdrawn":
                slider_window.update()
            now = time.monotonic()
            if now >= display_check_at:
                display_check_at = now + 0.5
                current_width = get_system_metrics(0)
                current_scale = desktop_scale(current_width, get_system_dpi())
                if current_width > 0 and current_scale > 0 and (current_width, current_scale) != (screen_width, scale):
                    if current_scale != scale:
                        replacement_art = Art(current_scale, cover_space=True, lyric_space=True)
                        replacement_art.set_lyric_layout(*lyric_layout)
                        if replacement_art.size != art.size:
                            resize_surface(*replacement_art.size)
                            size = win.SIZE(*replacement_art.size)
                            overlay_frame = None
                        art, scale = replacement_art, current_scale
                    screen_width = current_width
                    left = (screen_width - art.size[0]) // 2
                    destination.x = left
                    controls.press = pressed_cover = pressed_progress = None
                    first = True
            if notification_request is not None and notification_request.status.name != "STARTED":
                try:
                    if notification_request.get_results().name == "ALLOWED":
                        notifications = start_notifications()
                    else:
                        notification_status = "权限未开启 · 点击重试"
                except (OSError, RuntimeError):
                    notification_status = "无法请求权限 · 点击重试"
                notification_request = None
            cursor_pos(ctypes.byref(pointer))
            point = ((pointer.x - left) / scale - art.padding, pointer.y / scale)
            # 在窗口外松开时可能收不到抬键消息，这里同时检查物理按键状态。
            if controls.press and not (get_key(0x01) & 0x8000):
                controls.press = None
            if pressed_cover is not None:
                track, song, action, due, repeated = pressed_cover
                if (not (get_key(0x01) & 0x8000) or track is not covers.track
                        or transport_hit(slot, point, transport_progress, covers.actions) != action):
                    pressed_cover = None
                elif action in ("previous", "next") and "seek" in covers.actions and now >= due:
                    covers.command("rewind" if action == "previous" else "forward", song)
                    pressed_cover = (track, song, action, now + 0.35, True)
            controls.advance(now, point, now - previous_frame)
            if controls.expanded and not was_expanded:
                face.react(now, "happy")
            timeline = covers.timeline
            current_song = timeline if timeline is not None and timeline.rate > 0 else None
            if timeline is not None and (
                previous_timeline is None or timeline.identity != previous_timeline.identity
                or (timeline.rate > 0 and abs(timeline.position_at(now) - previous_timeline.position_at(now)) > 2.0)
            ):
                lyric_animation = LyricAnimation()
                lyric_popup = LyricPopup()
            previous_timeline = timeline
            audio_source = current_song.source if current_song is not None else ""
            sample_audio = audio_source if music_enabled or covers.track is not None else ""
            if sample_audio and meter is None and now >= meter_retry_at:
                try:
                    meter = OutputMeter()
                except (ImportError, OSError):
                    meter_retry_at = now + 5
            peak = meter.read(now, sample_audio) if meter else 0
            dt = min(now - previous_frame, 0.1)
            # 演奏和音量柱复用同一个播放器峰值采样。
            motion = music.step(now, dt, peak, eligible=music_enabled and bool(audio_source))
            wave_level += (peak - wave_level) * (1 - math.exp(-dt * (42 if peak > wave_level else 23)))
            wave_reference += (peak - wave_reference) * (1 - math.exp(-dt / 0.72))
            if now >= wave_sample_at:
                wave_sample_at = now + 0.046
                # 用近期响度作为基准，避免高音量时五根柱子同时顶满。
                ratio = max(0.001, wave_level) / max(0.018, wave_reference)
                strength = max(0.0, min(1.0, 0.48 + 0.49 * math.log2(ratio)))
                wave_levels.append(strength * ease_unit(wave_level / 0.026))
            track_cover = covers.track
            if track_cover is not None:
                displayed_cover = track_cover
                cover_progress = min(1, cover_progress + dt / 0.4)
            else:
                cover_progress = max(0, cover_progress - dt / 0.26)
                if cover_progress == 0:
                    displayed_cover = None
            resting_slot = cover_placement(controls.reveal, cover_progress)
            slot = transport_cover(resting_slot, transport_progress, roomy=monitor is None)
            transport_visible = bool(covers.track is not None and slot.opacity >= 0.65 and (
                slot.hit(point) or (transport_visible and abs(point[0] - slot.x) <= slot.diameter / 2 + 25
                                    and abs(point[1] - slot.y) <= slot.diameter / 2 + 3)
            ))
            if pressed_cover is None:
                transport_progress = max(0, min(1, transport_progress + dt * (6 if transport_visible else -7)))
            slot = transport_cover(resting_slot, transport_progress, roomy=monitor is None)
            previous_frame = now
            idle, openness = face.step(now, point, (WIDTH / 2, 24 - 6 * controls.reveal), music.active)
            cover = displayed_cover.image if displayed_cover else None
            metrics = monitor.read(now) if monitor is not None else None
            original, translated = lyrics.read(current_song, now, lyrics_on and bool(selected_lyrics),
                                               lyrics_online)
            progress = lyrics.progress
            if lyrics.showing_line:
                rows = tuple(filter(None, (
                    original if "original" in selected_lyrics else "",
                    lyrics.romanization(original) if "romaji" in selected_lyrics else "",
                    translated if "translation" in selected_lyrics else "",
                )))
            else:
                rows = (original,)
            rows = (rows + ("", "", ""))[:3]
            (lyric, translation, third), popup = lyric_popup.update(rows, dt)
            lyric_highlight = (lyrics.highlight if karaoke and "original" in selected_lyrics
                               and lyric == original else None)
            if lyric_highlight is not None and lyric:
                progress = lyric_highlight / len(lyric)
            transition = (*lyric_animation.update((lyric, translation, third), now, progress),
                          lyric_animation.previous_scroll)
            playback_progress = timeline.fraction(now) if timeline is not None else None
            detail_target = hover_detail_target(point, controls.reveal, monitor is not None,
                                                playback_progress is not None)
            if detail_target != hovered_detail:
                hovered_detail, hover_started = detail_target, now
            hover_detail = ""
            if hovered_detail is not None and now - hover_started >= 0.32:
                if hovered_detail == "playback":
                    hover_detail = f"{clock_text(playback_progress * timeline.duration)} / {clock_text(timeline.duration)}"
                    if "position" not in covers.actions:
                        hover_detail += " · 只读"
                else:
                    hover_detail = monitor.details[hovered_detail]
            failure = covers.seek_failure
            if failure and timeline is not None and timeline.identity == failure[0] and now < failure[1]:
                hover_detail = "播放器未能跳转"
            media_target = (timeline is not None and (
                (track_cover is not None and (
                    resting_slot.hit(point) or transport_hit(slot, point, transport_progress, covers.actions) is not None
                )) or (detail_target == "playback" and "position" in covers.actions)
            ))
            bypass_yield = bool(get_key(0x10) & 0x8000) or media_target
            if auto_yield and not bypass_yield:
                if overlay_frame is not None and overlay_hits(
                    overlay_frame, size.cx, size.cy, pointer.x - left, pointer.y
                ):
                    active = foreground()
                    if (active and active not in (hwnd, shell_window)
                            and window_pid(active, ctypes.byref(active_pid)) and active_pid.value != owner_pid
                            and window_rect(active, ctypes.byref(overlap))
                            and overlap.left <= pointer.x < overlap.right and overlap.top <= pointer.y < overlap.bottom):
                        yield_until = now + 0.14
                should_yield = now < yield_until
            else:
                yield_until = 0
                should_yield = False
            notice = None
            notice_visible = not should_yield and yield_fade == 0
            if notice_started is not None:
                if not notice_visible:
                    # 避让期间暂停通知的展示计时。
                    notice_started += min(dt, max(0, now - notice_started))
                elif now - notice_started >= 3.13:
                    notice_title = notice_started = None
            if notice_started is None and notifications is not None and notice_visible:
                notice_title = notifications.next()
                if notice_title is not None:
                    notice_started = now
            if notice_started is not None:
                notice = notice_title, now - notice_started
            if should_yield:
                yield_fade = min(1.0, yield_fade + dt / 0.18)
            else:
                yield_fade = max(0.0, yield_fade - dt / 0.25)
            pass_through = not bypass_yield and (should_yield or yield_fade > 0)
            if pass_through != click_through:
                # 点击穿透独立于淡出，避让开始即生效。
                set_style(hwnd, -20, normal_style | (0x20 if pass_through else 0))
                set_pos(hwnd, None, 0, 0, 0, 0, 0x0037)
                click_through = pass_through
                if click_through:
                    controls.press = pressed_cover = pressed_progress = None

            if yield_fade == 1:
                if not yield_hidden:
                    show_window(hwnd, 0)
                    yield_hidden = True
            else:
                if yield_hidden:
                    first = True
                    yield_hidden = False
                overlay_frame = art.frame(face, now, idle, openness, controls, point, motion, (cover, slot),
                                          music.note_started, metrics, lyric, translation, transition, progress,
                                          (covers.playing, covers.actions, transport_progress)
                                          if transport_progress else None,
                                          popup, third, playback_progress, not covers.playing, hover_detail,
                                          "position" in covers.actions, notice, tuple(wave_levels), lyric_highlight)
                ctypes.memmove(pixels, overlay_frame, len(overlay_frame))
                # 用整层透明度淡出，保留每个像素的原始位置。
                blend[2] = round(opacity * 255 / 100 * (1 - ease_unit(yield_fade)))
                if not update(hwnd, None, destination, size, dc, source, 0, blend, 2):
                    raise ctypes.WinError(ctypes.get_last_error())
                if first:
                    set_pos(hwnd, win.HWND(-1), 0, 0, 0, 0, 0x0053)
                    first = False
            animating_face = metrics is None and (
                face.idle_strength > 0.01 or 0.01 < face.sleep_strength < 0.99 or drowsy_yawn(idle) > 0
            )
            playing_instrument = metrics is None and music.active
            fps = 60 if notice is not None or playing_instrument or lyric_highlight is not None or 0 < yield_fade < 1 else 50 if idle < 1 or animating_face else 30
            time.sleep(max(0.001, 1 / fps - (time.monotonic() - now)))
    finally:
        if slider_window is not None:
            close_slider()
            slider_window.destroy()
        if notification_request is not None:
            notification_request.cancel()
        if notifications is not None:
            notifications.close()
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
    parser.add_argument("--music", action="store_true", help="React to supported music players")
    parser.add_argument("--monitor", action="store_true", help="Start in the system monitor view")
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
            show(args.seconds, args.music, args.monitor)
    finally:
        kernel.CloseHandle(instance)


if __name__ == "__main__":
    main()
