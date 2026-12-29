"""Deterministic portrait layouts. Measure every text run before painting it."""
from functools import lru_cache
import os
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFont, ImageOps

W, H = 1200, 1600
INK, PAPER, BLUE, GOLD = '#191D35', '#FAFAFE', '#314DC3', '#FFBE59'
MUTED, RULE, ORANGE, NOTE = '#595D72', '#D6D9E6', '#BD4128', '#ECEDFF'
LOGOS = Path(__file__).parent / 'assets' / 'edition'


@lru_cache(maxsize=80)
def font(size, bold=False):
    root = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    for path in (root / ('msyhbd.ttc' if bold else 'msyh.ttc'),
                 Path('/usr/share/fonts/opentype/noto') / ('NotoSansCJK-Bold.ttc' if bold else 'NotoSansCJK-Regular.ttc')):
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    raise ValueError('缺少中文字体：需要微软雅黑或 Noto Sans CJK')


def _wrap(value, face, width):
    result, line = [], ''
    for token in re.findall(r'[a-zA-Z0-9]+(?:[./-][a-zA-Z0-9]+)*[,:;!?.)]*|.', value):
        if line and face.getlength(line + token) > width:
            tail = ''
            if token in '，。！？；：、”％%】）》)' or line[-1] in '“（《【(':
                tail, line = line[-1], line[:-1]
            result.append(line.rstrip())
            line = tail
        line = (line + token).lstrip()
    return [*result, line]


class Page:
    def __init__(self, color=PAPER):
        self.image = Image.new('RGB', (W, H), color)
        self.d = ImageDraw.Draw(self.image)

    def text(self, value, x, y, w, h, size, *, bold=False, color=INK, minimum=26, align='left', gap=1.36):
        value = ' '.join(str(value).split())
        for px in range(size, min(size, minimum) - 1, -1):
            face = font(px, bold)
            lines = _wrap(value, face, w)
            advance = round(px * gap)
            if (len(lines) - 1) * advance + px * 1.12 > h:
                continue
            boxes = [face.getbbox(line, anchor='lt') for line in lines]
            if any(b[2] - b[0] > w or b[3] + i * advance > h for i, b in enumerate(boxes)):
                continue
            for i, (line, box) in enumerate(zip(lines, boxes)):
                offset = w - box[2] if align == 'right' else -box[0]
                self.d.text((x + offset, y + i * advance), line, font=face, fill=color, anchor='lt')
            return y + len(lines) * advance
        raise ValueError('EDITION_LAYOUT_OVERFLOW: ' + value[:45])

    def photo(self, path, rect, *, crop=False):
        x, y, width, height = rect
        with Image.open(path) as im:
            im = im.convert('RGBA')
            img = (ImageOps.fit if crop else ImageOps.contain)(im, (width, height), Image.Resampling.LANCZOS)
            self.image.paste(img, (x + (width - img.width) // 2, y + (height - img.height) // 2), img)

    def rule(self, y, color=RULE):
        self.d.line((68, y, 1132, y), fill=color, width=2)

    def header(self, name, date, n, total, dark=False):
        color = PAPER if dark else INK
        self.d.rectangle((68, 61, 87, 100), fill=GOLD if dark else ORANGE)
        self.text(name, 110, 62, 490, 48, 35, bold=True, color=color)
        self.text(date.replace('-', '.'), 609, 65, 270, 44, 32, color=color, align='right')
        self.text(f'{n:02} / {total:02}', 908, 62, 224, 48, 35, bold=True, color=color, align='right')
        self.rule(136, MUTED if dark else INK)



def _cover(data, date):
    p = Page(INK)
    p.header('每日 AI 讯息', date, 1, 4, True)
    p.text('Reset', 63, 207, 540, 194, 169, color=GOLD, bold=True)
    p.text('快报', 595, 204, 455, 192, 162, color=PAPER, bold=True)
    p.d.rounded_rectangle((58, 448, 1142, 1228), 32, fill='#FFFFFF')
    for i, brand in enumerate(data['brands']):
        y = 448 + 195 * i
        if i:
            p.d.line((105, y, 1095, y), fill=RULE, width=2)
        p.photo(LOGOS / (brand['icon'] + '.png'), (105, y + 50, 94, 94))
        p.text(brand['name'], 228, y + 74, 275, 70, 49, bold=True)
        value = brand['text']
        if brand.get('reset_date') == date:
            p.d.line([(1026, y + 97), (1046, y + 117), (1085, y + 74)],
                     fill='#078547', width=11, joint='curve')
        elif value == '无':
            p.text(value, 550, y + 74, 538, 70, 44, color=MUTED, align='right')
        else:
            top = 75 if font(38).getlength(value) <= 566 else 47
            p.text(value, 522, y + top, 566, 138, 38, color=BLUE, minimum=28, gap=1.26)
    p.text('其他平台', 72, 1329, 244, 75, 51, color=GOLD, bold=True)
    if data['notice'] == '无':
        p.text('无', 340, 1332, 749, 68, 46, color=PAPER, align='right')
    else:
        p.text(data['notice'], 331, 1330, 790, 204, 42, color=PAPER, minimum=28)
    return p


def _models(data, date):
    p = Page()
    p.header('每日 AI 讯息', date, 2, 4)
    p.text('模型发布速读', 63, 202, 1000, 126, 100, bold=True)
    p.text('按报道日期整理，非模型首次上线时间', 70, 350, 1060, 52, 32, color=MUTED)
    height = 1045 // len(data['releases'])
    for i, release in enumerate(data['releases']):
        y = 428 + i * height
        p.rule(y)
        p.text(f'{i + 1:02}', 67, y + 34, 135, 87, 65, bold=True, color=BLUE)
        p.text(release['name'], 211, y + 34, 922, 76, 61, bold=True)
        p.text(release['date'][5:].replace('-', '/'), 68, y + 127, 130, 46, 30, color=MUTED)
        p.text(release['vendor'] + '  /  ' + release['text'], 213, y + 126, 916, height - 143,
               39, minimum=27, gap=1.35)
    return p


def _analysis(data, path, date):
    p = Page('#FFFFFF')
    p.header('每日 AI 讯息', date, 3, 4)
    lead = data['papers'][0]
    p.text('论文精读   /   01', 68, 174, 1060, 46, 35, bold=True, color=BLUE)
    p.text(lead['title'], 66, 236, 1068, 184, 54, bold=True, minimum=24, gap=1.15)
    p.photo(path, (45, 440, 1110, 436))
    p.text(f"原论文  Fig. {lead['figure']['number']}    /    arXiv:{lead['id']}v1",
           68, 898, 1060, 46, 29, color=MUTED)
    p.rule(966)
    for i, (key, title, start, height) in enumerate([('flow', '架构', 1000, 161),
                                                     ('innovation', '创新', 1180, 133),
                                                     ('value', '应用', 1332, 138)]):
        p.text(title, 69, start, 144, 55, 37, color=BLUE, bold=True)
        p.text(lead[key], 221, start, 911, height, 34, minimum=25, gap=1.29)
    return p


def _papers(data, date):
    p = Page()
    p.header('每日 AI 讯息', date, 4, 4)
    p.text('再读两篇论文', 63, 202, 1070, 130, 100, bold=True)
    for i, row in enumerate(data['papers'][1:]):
        y = 421 + 520 * i
        p.rule(y)
        p.text(f"0{i + 2}    /    arXiv:{row['id']}     {row['date']}", 69, y + 47,
               1050, 54, 33, color=BLUE, bold=True)
        bottom = p.text(row['title'], 67, y + 120, 1066, 188, 54, bold=True, minimum=24, gap=1.15)
        p.text(row['text'], 69, bottom + 18, 1060, y + 474 - bottom, 43, minimum=26, gap=1.34)
    return p


def _news(story, path, date, n, total):
    p = Page('#FFFDF8')
    p.header('每日新闻', date, n, total)
    lead = n == 1
    image_h = 469 if lead else 570
    p.photo(path, (68, 168, 1064, image_h), crop=True)
    y = 203 + image_h
    p.text('头条' if lead else '要闻' if story['major'] else '快讯', 69, y, 150, 53, 37,
           bold=True, color=ORANGE)
    p.text('AI 插画  /  非现场照片', 578, y + 2, 553, 52, 29, color=MUTED, align='right')
    p.text(story['title'], 65, y + 78, 1070, 83, 65, bold=True, minimum=42)
    p.text(story['detail'], 70, y + 190, 1060, (1241 if lead else 1452) - y - 190,
           44 if not lead else 41, minimum=29, gap=1.34)
    if lead:
        p.d.rectangle((68, 1261, 1132, 1452), fill=NOTE)
        p.text('短评', 94, 1297, 120, 60, 38, color=BLUE, bold=True)
        p.text(story['comment'], 240, 1295, 853, 143, 34, minimum=25, gap=1.3)
    return p


def render_edition(data, paths, date, dest):
    dest.mkdir(parents=True, exist_ok=True)
    if 'stories' in data:
        pages = (_news(row, path, date, i, len(paths))
                 for i, (row, path) in enumerate(zip(data['stories'], paths, strict=True), 1))
    else:
        pages = (_cover(data, date), _models(data, date), _analysis(data, paths[0], date), _papers(data, date))
    outputs = []
    for i, p in enumerate(pages, 1):
        target = dest / f'{i:02}.png'
        p.image.save(target, compress_level=4)
        outputs.append(target)
    return outputs
