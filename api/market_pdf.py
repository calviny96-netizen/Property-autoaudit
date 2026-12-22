"""The Home PDF: market demand next to the company's own stock, as an Indonesian A4 report.

Every figure comes from ``market_report.report_snapshot``, the answer Home shows; nothing is counted here.
Blue always means the market, green always means the team.
"""
import math
from datetime import date, datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from dashboard_pdf import CATEGORY_ID, money, nice_step, number, pretty_day, pretty_range
from report import _logo_path

WIB = ZoneInfo('Asia/Jakarta')
WIDTH, HEIGHT = A4
MARGIN = 36
CONTENT = WIDTH - 2 * MARGIN
RIGHT = WIDTH - MARGIN
TOP, BOTTOM = HEIGHT - 100, 58

MARKET, TEAM = '#2a52d6', '#3ba272'
NAVY, LIGHT, AMBER, HOT = '#0b2a6f', '#8fa8ee', '#d97706', '#dc2626'
INK, TEXT, MUTED, RULE, SOFT, TINT, GREY, SLATE = ('#111827', '#374151', '#6b7280', '#e5e7eb', '#f5f7fb', '#e8edfb', '#cbd5e1', '#94a3b8')
UP, DOWN = '#15803d', '#b42318'
REGULAR, MEDIUM, SEMI, BOLD = 'Inter', 'Inter-Medium', 'Inter-SemiBold', 'Inter-Bold'

DAYS_ID = ['Sen', 'Sel', 'Rab', 'Kam', 'Jum', 'Sab', 'Min']
HOUR_BINS = [('< 06', 0, 6), ('06–08', 6, 8), ('08–10', 8, 10), ('10–12', 10, 12), ('12–14', 12, 14), ('14–16', 14, 16),
             ('16–18', 16, 18), ('18–20', 18, 20), ('20–22', 20, 22), ('≥ 22', 22, 24)]
DEAL_ID = {'sale': 'Beli', 'rent': 'Sewa', 'both': 'Beli atau sewa', 'unknown': 'Tidak disebut'}
DEAL_COLOR = {'rent': MARKET, 'sale': LIGHT, 'both': SLATE, 'unknown': GREY}
APPENDIX_ROWS = 400


# ---------------------------------------------------------------- text
@lru_cache(maxsize=1)
def _fonts():
    folder = Path(__file__).resolve().parent / 'fonts'
    for name, file in ((REGULAR, 'Regular'), (MEDIUM, 'Medium'), (SEMI, 'SemiBold'), (BOLD, 'Bold')):
        pdfmetrics.registerFont(TTFont(name, str(folder / f'Inter-{file}.ttf')))
    return frozenset(pdfmetrics.getFont(REGULAR).face.charToGlyph)


def clean(text):
    """Names come from WhatsApp: drop emoji and other characters the font cannot draw."""
    known = _fonts()
    return ' '.join(''.join(c if ord(c) in known else ' ' for c in str(text or '')).split())


def width(text, font, size):
    return pdfmetrics.stringWidth(text, font, size)


def clip(text, font, size, room):
    text = clean(text)
    if width(text, font, size) <= room:
        return text
    while text and width(text + '…', font, size) > room:
        text = text[:-1]
    return text.rstrip() + '…'


def decimal(value):
    return f'{value:.1f}'.replace('.', ',')


def share(part, whole):
    return f'{decimal(100 * part / whole if whole else 0)}%'


def category(key):
    return CATEGORY_ID.get(key, str(key).title()) if key != 'unknown' else 'Tidak terbaca'


def price(row):
    """"Jual Rp2,4 M" / "Sewa Rp45 jt/th"; both when the listing offers both."""
    def amount(low, high, basis):
        value = low or high
        return (money(value).replace('Rp ', 'Rp') + {'per_m2': '/m²', 'per_year': '/th', 'per_month': '/bln'}.get(basis or '', '')) if value else ''
    sale, rent = amount(row['price_min'], row['price_max'], row['price_basis']), amount(row['rent_price_min'], row['rent_price_max'], row['rent_price_basis'] or 'per_year')
    kind = row['transaction_type']
    if kind == 'both' and rent:
        return ' · '.join(p for p in (sale and 'Jual ' + sale, 'Sewa ' + rent) if p)
    if kind == 'rent':
        return 'Sewa ' + (rent or sale) if rent or sale else 'Sewa'
    return ('Jual ' + sale if kind in ('sale', 'both') else sale) if sale else '-'


def area(low, high):
    """Square metres in the Indonesian style: 14.000 or 58,5 or 90–120."""
    def one(value):
        value = round(float(value), 1)
        return number(int(value)) if value == int(value) else f'{number(int(value))},{round(value * 10) % 10}'
    parts = [one(value) for value in (low, high) if value]
    return '–'.join(dict.fromkeys(parts)) or '-'


def highlights(items):
    """(title, explanation) of every fact, in Indonesian."""
    out = []
    for fact in items:
        if fact['kind'] == 'region':
            areas = ' dan '.join(f"{a['label']} ({number(a['buyers'])} buyer)" for a in fact['areas'])
            out.append((f"{fact['label']} paling dicari: {number(fact['buyers'])} dari {number(fact['total'])} buyer ({share(fact['buyers'], fact['total'])}).",
                        f'Terbanyak di {areas}.' if areas else 'Dihitung dari semua chat WA.'))
        elif fact['kind'] == 'opportunity':
            stock = f"tim hanya punya {number(fact['stock'])} listing siap" if fact['stock'] else 'tim belum punya listing siap'
            out.append((f"Stok {category(fact['category']).lower()} untuk {'disewa' if fact['transaction'] == 'rent' else 'dibeli'} di {fact['area_label']} kurang.",
                        f"{number(fact['buyers'])} buyer mencari, {stock}."))
        elif fact['kind'] == 'stale':
            out.append((f"{number(fact['listings'])} listing tim sudah lebih dari 30 hari tidak diposting.",
                        f"Itu {share(fact['listings'], fact['total'])} dari stok siap. Cek apakah unitnya masih tersedia."))
    return out


def team_scope(team, long=True):
    if team['everyone']:
        return 'semua pesan, karena keyword perusahaan belum diisi' if long else 'semua pesan'
    if team['mode'] == 'sales':
        return 'hanya nomor di Sales watchlist'
    return clip('hanya pesan dengan keyword: ' + ', '.join(team['terms']), REGULAR, 9, CONTENT - 80)


def period_kind(period):
    return {'month': 'bulanan', 'last_month': 'bulanan'}.get(period['key'], 'mingguan' if period['days'] == 7 else 'periode')


# ---------------------------------------------------------------- drawing
class Page:
    def __init__(self, output, data, company, generated, total):
        _fonts()
        self.c = canvas.Canvas(output, pagesize=A4)
        self.data, self.company, self.generated, self.total, self.number = data, clean(company) or 'Auto Audit', generated, total, 0
        self.logo = ImageReader(str(_logo_path()))
        period = data['period']
        self.dates = pretty_range(date.fromisoformat(period['date_from']), date.fromisoformat(period['date_to']))
        self.compared = pretty_range(date.fromisoformat(period['compare_from']), date.fromisoformat(period['compare_to']))
        self.c.setTitle(f'Laporan Dashboard {self.company} {self.dates}')

    def text(self, x, y, text, font=REGULAR, size=9, color=TEXT, align='l'):
        self.c.setFont(font, size)
        self.c.setFillColor(HexColor(color))
        {'l': self.c.drawString, 'r': self.c.drawRightString, 'c': self.c.drawCentredString}[align](x, y, text)

    def box(self, x, y, w, h, fill=None, stroke=None, radius=6):
        if w <= 0:
            return
        if fill:
            self.c.setFillColor(HexColor(fill))
        if stroke:
            self.c.setStrokeColor(HexColor(stroke))
            self.c.setLineWidth(.7)
        self.c.roundRect(x, y, w, h, min(radius, w / 2, h / 2), fill=int(bool(fill)), stroke=int(bool(stroke)))

    def rule(self, y, x=MARGIN, right=RIGHT):
        self.c.setStrokeColor(HexColor(RULE))
        self.c.setLineWidth(.7)
        self.c.line(x, y, right, y)

    def bar(self, x, y, w, h, color, upright=False):
        """A bar with a square foot and a rounded end (at the right, or on top when ``upright``)."""
        if w <= 0 or h <= 0:
            return
        r = min(2.5, w / 2, h / 2)
        path = self.c.beginPath()
        path.moveTo(x, y)
        if upright:
            path.lineTo(x, y + h - r)
            path.curveTo(x, y + h, x, y + h, x + r, y + h)
            path.lineTo(x + w - r, y + h)
            path.curveTo(x + w, y + h, x + w, y + h, x + w, y + h - r)
            path.lineTo(x + w, y)
        else:
            path.lineTo(x + w - r, y)
            path.curveTo(x + w, y, x + w, y, x + w, y + r)
            path.lineTo(x + w, y + h - r)
            path.curveTo(x + w, y + h, x + w, y + h, x + w - r, y + h)
            path.lineTo(x, y + h)
        path.close()
        self.c.setFillColor(HexColor(color))
        self.c.drawPath(path, fill=1, stroke=0)

    def dot(self, x, y, color):
        self.box(x, y, 7, 7, color, radius=2)

    def legend(self, items, y, right=RIGHT):
        x = right - sum(width(label, REGULAR, 8.5) + 25 for label, _ in items) + 14
        for label, color in items:
            self.dot(x, y, color)
            self.text(x + 11, y + .5, label, size=8.5)
            x += width(label, REGULAR, 8.5) + 25

    def delta(self, x, y, value, size=8, align='l', suffix=''):
        """Change on the period before; "-" without an earlier number to compare with."""
        if value is None:
            self.text(x, y, '-' if align == 'r' else 'belum ada pembanding', size=size, color=MUTED, align=align)
            return
        if value == 0:
            self.text(x, y, 'tetap' + suffix, size=size, color=MUTED, align=align)
            return
        label, color = f'{decimal(abs(value))}%', UP if value > 0 else DOWN
        left = x if align == 'l' else x - width(label + suffix, MEDIUM, size) - 9
        middle, path = y + size * .36, self.c.beginPath()
        tip = 2.8 if value > 0 else -2.8
        path.moveTo(left, middle - tip * .85)
        path.lineTo(left + 6, middle - tip * .85)
        path.lineTo(left + 3, middle + tip)
        path.close()
        self.c.setFillColor(HexColor(color))
        self.c.drawPath(path, fill=1, stroke=0)
        self.text(left + 9, y, label, MEDIUM, size, color)
        self.text(left + 9 + width(label, MEDIUM, size), y, suffix, size=size, color=MUTED)

    def new(self, title=None, subtitle=None):
        if self.number:
            self.c.showPage()
        self.number += 1
        self.c.drawImage(self.logo, MARGIN - 2, HEIGHT - 58, width=86, height=35, mask='auto', preserveAspectRatio=True, anchor='w')
        self.text(RIGHT, HEIGHT - 37, clip(self.company, SEMI, 9.5, 260), SEMI, 9.5, INK, 'r')
        self.text(RIGHT, HEIGHT - 50, f"Laporan {period_kind(self.data['period'])} · {self.dates}", size=8, color=MUTED, align='r')
        self.rule(HEIGHT - 68)
        self.rule(42)
        self.text(MARGIN, 28, f'Auto Audit · dibuat {self.generated}', size=7.5, color=MUTED)
        self.text(RIGHT, 28, f'Hal. {self.number} dari {self.total}', MEDIUM, 7.5, MUTED, 'r')
        if not title:
            return HEIGHT - 82
        self.text(MARGIN, TOP, clip(title, BOLD, 18, CONTENT), BOLD, 18, NAVY)
        self.text(MARGIN, TOP - 17, clip(subtitle, REGULAR, 9.5, CONTENT), size=9.5, color=MUTED)
        return TOP - 50

    def heading(self, x, y, title, subtitle=''):
        self.text(x, y, title, SEMI, 11, INK)
        self.text(x, y - 13, subtitle, size=8, color=MUTED)

    def columns(self, y, cells):
        self.box(MARGIN, y - 7, CONTENT, 22, SOFT, radius=4)
        for x, label, align in cells:
            self.text(x, y, label, SEMI, 8, MUTED, align)

    def empty(self, x, y, message):
        self.text(x, y, message, size=9, color=MUTED)

    def tiles(self, y, items):
        gap = 10
        w = (CONTENT - gap * (len(items) - 1)) / len(items)
        for index, (label, card, note) in enumerate(items):
            x = MARGIN + index * (w + gap)
            self.box(x, y, w, 82, '#ffffff', RULE, 8)
            self.text(x + 12, y + 63, label, MEDIUM, 8.5, MUTED)
            self.text(x + 12, y + 35, number(card['value']), BOLD, 22, INK)
            if note:
                self.text(x + 12, y + 14, note, size=8, color=MUTED)
            else:
                self.delta(x + 12, y + 14, card['change'], suffix=' dari sebelumnya')

    def bars(self, x, y, w, h, title, subtitle, rows, label_width, total=None):
        """A panel with one horizontal bar per (label, value, color)."""
        self.box(x, y - h, w, h, '#ffffff', RULE, 8)
        self.heading(x + 14, y - 22, title, subtitle)
        if not any(value for _, value, _ in rows):
            self.empty(x + 14, y - 62, 'Belum ada data pada periode ini.')
            return
        top, step = max(value for _, value, _ in rows), (h - 66) / len(rows)
        full = w - label_width - 28 - (66 if total else 30)
        for index, (label, value, color) in enumerate(rows):
            line = y - 60 - index * step
            self.text(x + 14, line, clip(label, MEDIUM, 8.8, label_width - 6), MEDIUM, 8.8, INK)
            self.bar(x + 14 + label_width, line - 2, full * value / top, 11, color)
            end = x + 14 + label_width + full * value / top + 6
            self.text(end, line, number(value), SEMI, 8.8, INK)
            if total:
                self.text(end + width(number(value), SEMI, 8.8) + 5, line, share(value, total), size=8.2, color=MUTED)

    def split(self, x, y, w, h, parts, total):
        """One bar cut into (value, color, dark text) parts, with the share printed where it fits."""
        parts = [part for part in parts if part[0]]
        room = w - 2 * max(0, len(parts) - 1)
        for value, color, dark in parts:
            size = room * value / total
            self.box(x, y, size, h, color, radius=4)
            label = share(value, total)
            if size > width(label, SEMI, 9.2) + 16:
                self.text(x + 8, y + h / 2 - 3.3, label, SEMI, 9.2, INK if dark else '#ffffff')
            x += size + 2

    def axis(self, base, height, maximum):
        step = nice_step(maximum)
        top = max(step, math.ceil(maximum / step) * step)
        for index in range(int(top / step) + 1):
            value = index * step
            line = base + height * value / top
            self.rule(line, MARGIN + 28)
            self.text(MARGIN + 21, line - 3, number(value), size=8, color=MUTED, align='r')
        return top

    def day_labels(self, base, labels, bucket):
        slot = (CONTENT - 28) / max(len(labels), 1)
        every = max(1, math.ceil(46 / slot))
        for index, iso in enumerate(labels):
            if index % every == 0:
                day = date.fromisoformat(iso)
                label = f'{DAYS_ID[day.weekday()]} {day.day}' if len(labels) <= 7 and bucket == 'day' else f'{day.day}/{day.month}'
                self.text(MARGIN + 28 + slot * (index + .5), base - 14, label, size=8.2, color=MUTED, align='c')
        return slot


# ---------------------------------------------------------------- pages
def summary_page(p):
    data, market, team = p.data, p.data['market'], p.data['team']
    y = p.new() - 104
    p.box(MARGIN, y, CONTENT, 104, NAVY, radius=10)
    p.text(MARGIN + 20, y + 76, f"LAPORAN {period_kind(data['period']).upper()}", SEMI, 8, '#a9c0ff')
    p.text(MARGIN + 20, y + 48, 'Permintaan market dan stok tim', BOLD, 21, '#ffffff')
    p.text(MARGIN + 20, y + 24, clip(f'{p.company}  ·  {p.dates}  ·  dibandingkan dengan {p.compared}', REGULAR, 9.5, CONTENT - 40), size=9.5, color='#dbe4ff')

    def layer(y, color, title, note, tiles):
        p.dot(MARGIN, y, color)
        p.text(MARGIN + 13, y, title, SEMI, 12, INK)
        p.text(MARGIN + 21 + width(title, SEMI, 12), y, note, size=9, color=MUTED)
        p.tiles(y - 94, tiles)
        return y - 94
    cards, own = market['cards'], team['cards']
    y = layer(y - 32, MARKET, 'Market', 'semua orang yang posting di chat WA', [
        ('Buyer unik', cards['buyers'], ''), ('Posting buyer', cards['posts'], ''),
        ('Pengirim buyer', cards['senders'], ''), ('Listing diposting', cards['listings'], '')])
    y = layer(y - 32, TEAM, 'Tim kita', team_scope(team), [
        ('Buyer dari tim', own['buyers'], ''), ('Listing diposting', own['listings'], ''),
        ('Match Hot + Warm', own['matches'], ''), ('Listing siap', own['ready'], 'stok semua tanggal')])
    y -= 42
    p.text(MARGIN, y, 'Yang perlu diketahui', SEMI, 12, INK)
    y -= 6
    items = highlights(data['facts'])
    if not items:
        p.empty(MARGIN, y - 22, 'Belum ada data yang cukup pada periode ini.')
    for index, (title, detail) in enumerate(items):
        y -= 50
        p.c.setFillColor(HexColor(TINT))
        p.c.circle(MARGIN + 11, y + 13, 11, fill=1, stroke=0)
        p.text(MARGIN + 11, y + 9.6, str(index + 1), BOLD, 9.5, MARKET, 'c')
        p.text(MARGIN + 32, y + 16, clip(title, SEMI, 10, CONTENT - 32), SEMI, 10, INK)
        p.text(MARGIN + 32, y + 1, clip(detail, REGULAR, 9, CONTENT - 32), size=9)
        if index < len(items) - 1:
            p.rule(y - 15, MARGIN + 32)
    p.box(MARGIN, 58, CONTENT, 46, SOFT, radius=8)
    p.text(MARGIN + 14, 86, 'Sumber data', SEMI, 8.5, INK)
    p.text(MARGIN + 14, 71, f"{number(market['source']['messages'])} pesan dari {number(market['source']['chats'])} chat WA yang di-upload. "
           'Buyer unik = isi request yang sama dihitung satu kali.', size=8.5)


def region_page(p):
    market = p.data['market']
    y = p.new('Di mana buyer mencari', 'Buyer dari semua chat WA dibandingkan dengan listing siap milik tim. Nama kawasan digabung ke wilayahnya.')
    notes = ['Satu buyer bisa menyebut beberapa wilayah.']
    if market['no_location']:
        notes.append(f"{number(market['no_location'])} buyer tidak menyebut lokasi.")
    if market['unknown_location']:
        notes.append(f"{number(market['unknown_location'])} menyebut lokasi yang belum dikenali.")
    p.heading(MARGIN, y, 'Buyer per wilayah', ' '.join(notes))
    y -= 40
    x = (MARGIN + 10, MARGIN + 118, MARGIN + 345, MARGIN + 430, RIGHT - 10)
    p.columns(y, [(x[0], 'Wilayah', 'l'), (x[1], 'Buyer (market)', 'l'), (x[2], 'Perubahan', 'r'), (x[3], 'Listing siap', 'r'), (x[4], 'Listing per buyer', 'r')])
    rows = market['regions']
    if not rows:
        p.empty(x[0], y - 28, 'Belum ada lokasi yang terbaca pada periode ini.')
        return
    top = max(row['buyers'] for row in rows)
    for index, row in enumerate(rows):
        y -= 27
        p.text(x[0], y, clip(row['label'], MEDIUM, 9.5, 104), SEMI if index == 0 else MEDIUM, 9.5, INK)
        size = 140 * row['buyers'] / top
        p.bar(x[1], y - 2, size, 11, MARKET)
        p.text(x[1] + size + 6, y, number(row['buyers']), SEMI, 9, INK)
        p.delta(x[2], y, row['change'], 8.5, 'r')
        p.text(x[3], y, number(row['stock']), MEDIUM, 9.5, INK, 'r')
        p.text(x[4], y, decimal(row['stock'] / row['buyers']) if row['buyers'] else '-', MEDIUM, 9.5, INK, 'r')
        p.rule(y - 10)
    panels = market['areas']
    if not panels:
        return
    y -= 48
    gap = 16
    w = (CONTENT - gap) / 2
    top = max(max(row['buyers'], row['stock'], 1) for panel in panels for row in panel['rows'])
    for index, panel in enumerate(panels):
        left = MARGIN + index * (w + gap)
        p.box(left, y - 262, w, 278, '#ffffff', RULE, 8)
        p.text(left + 14, y - 6, f"Kawasan di {panel['label']}", SEMI, 10.5, INK)
        p.dot(left + 14, y - 26, MARKET)
        p.text(left + 25, y - 25, 'Buyer', size=8)
        p.dot(left + 62, y - 26, TEAM)
        p.text(left + 73, y - 25, 'Listing siap tim', size=8)
        full = w - 142
        for line, row in enumerate(panel['rows']):
            middle = y - 52 - line * 35
            p.text(left + 14, middle - 3, clip(row['label'], MEDIUM, 8.8, 84), MEDIUM, 8.8, INK)
            for value, color, shift in ((row['buyers'], MARKET, 2), (row['stock'], TEAM, -9)):
                p.bar(left + 102, middle + shift, full * value / top, 9, color)
                p.text(left + 107 + full * value / top, middle + shift + 1.4, number(value), MEDIUM, 8, INK)


def demand_page(p):
    market = p.data['market']
    total = market['cards']['buyers']['value']
    y = p.new('Apa yang dicari', f'Jenis properti, tujuan, dan budget dari {number(total)} buyer unik di semua chat WA.') + 12
    known = [c for c in market['categories'] if c['key'] != 'unknown']
    rows = [(category(c['key']), c['value'], MARKET) for c in known[:6]]
    if known[6:]:
        rows.append(('Lainnya', sum(c['value'] for c in known[6:]), MARKET))
    rows += [(category('unknown'), c['value'], GREY) for c in market['categories'] if c['key'] == 'unknown']
    p.bars(MARGIN, y, CONTENT, 250, 'Jenis properti', f'Jumlah buyer dan porsinya dari {number(total)} buyer', rows, 104, total)
    y -= 266
    p.box(MARGIN, y - 104, CONTENT, 104, '#ffffff', RULE, 8)
    p.heading(MARGIN + 14, y - 22, 'Beli atau sewa', 'Tujuan yang disebut buyer')
    if total:
        deals = market['transactions']
        p.split(MARGIN + 14, y - 72, CONTENT - 28, 24, [(d['value'], DEAL_COLOR.get(d['key'], GREY), d['key'] != 'rent') for d in deals], total)
        x = MARGIN + 14
        for deal in deals:
            label = f"{DEAL_ID.get(deal['key'], deal['label'])}  {number(deal['value'])}"
            p.dot(x, y - 92, DEAL_COLOR.get(deal['key'], GREY))
            p.text(x + 11, y - 91, label, size=8.5)
            x += width(label, REGULAR, 8.5) + 32
    else:
        p.empty(MARGIN + 14, y - 62, 'Belum ada data pada periode ini.')
    y -= 120
    budget, w = market['budget'], (CONTENT - 16) / 2

    def bands(labels, values, color):
        return [((label[0] + ' ' if label[0] in '<>' else '') + 'Rp' + label.lstrip('<>').replace('/th', ''), value, color) for label, value in zip(labels, values)]
    p.bars(MARGIN, y, w, 216, 'Budget beli', f"{number(sum(budget['sale']))} buyer menyebut harga total", bands(budget['labels'], budget['sale'], LIGHT), 84)
    p.bars(MARGIN + w + 16, y, w, 216, 'Budget sewa per tahun', f"{number(sum(budget['rent']))} buyer menyebut harga sewa", bands(budget['rent_labels'], budget['rent'], MARKET), 84)
    if budget['skipped']:
        p.text(MARGIN, y - 232, f"{number(budget['skipped'])} buyer tidak menyebut budget yang bisa dibandingkan.", size=8.5, color=MUTED)


def opportunity_page(p):
    market, overview = p.data['market'], p.data['overview']
    y = p.new('Peluang untuk tim', 'Kombinasi kawasan dan jenis properti yang banyak dicari, sedangkan listing siap milik tim sedikit.')
    p.heading(MARGIN, y, 'Kekurangan stok terbesar', 'Urut dari selisih buyer dan listing siap yang paling besar')
    y -= 40
    x = (MARGIN + 10, MARGIN + 150, MARGIN + 235, MARGIN + 315, MARGIN + 385, MARGIN + 410)
    p.columns(y, [(x[0], 'Kawasan', 'l'), (x[1], 'Jenis', 'l'), (x[2], 'Tujuan', 'l'), (x[3], 'Buyer', 'r'), (x[4], 'Listing siap', 'r'), (x[5], 'Tindakan', 'l')])
    if not market['opportunities']:
        y -= 28
        p.empty(x[0], y, 'Tidak ada kekurangan stok yang menonjol pada periode ini.')
    for row in market['opportunities']:
        y -= 25
        p.text(x[0], y, clip(row['area_label'], SEMI, 9.5, 132), SEMI, 9.5, INK)
        p.text(x[1], y, clip(category(row['category']), REGULAR, 9.2, 80), size=9.2)
        p.text(x[2], y, DEAL_ID[row['transaction']], size=9.2)
        p.text(x[3], y, number(row['buyers']), SEMI, 9.5, INK, 'r')
        p.text(x[4], y, number(row['stock']), SEMI, 9.5, INK, 'r')
        p.text(x[5], y, f"Cari {number(row['short'])} listing lagi", MEDIUM, 9, MARKET)
        p.rule(y - 9)
    y -= 46
    matches = overview['matches']
    p.heading(MARGIN, y, 'Match baru', 'Pasangan buyer dan listing dari upload periode ini; salah satu sisinya milik tim')
    y -= 26
    w = (CONTENT - 20) / 3
    for index, (label, value, note, color) in enumerate((('Hot', matches['hot'], 'Hubungi lebih dulu', HOT), ('Warm', matches['warm'], 'Cek detail, lalu tawarkan', AMBER),
                                                         ('Custom', matches.get('custom', 0), 'Dipisah dari angka utama', SLATE))):
        left = MARGIN + index * (w + 10)
        p.box(left, y - 78, w, 78, '#ffffff', RULE, 8)
        p.dot(left + 14, y - 21, color)
        p.text(left + 26, y - 20.5, label, SEMI, 9.5, INK)
        p.text(left + 14, y - 48, number(value), BOLD, 21, INK)
        p.text(left + 14, y - 66, note, size=8.5, color=MUTED)
    y -= 110
    trend = overview['trend']
    hot = trend['matches_hot']
    warm = [max(0, t - h - c) for t, h, c in zip(trend['matches'], hot, trend['matches_custom'])]
    weekly = overview['period']['bucket'] == 'week'
    p.heading(MARGIN, y, f"Hot dan Warm per {'minggu' if weekly else 'hari'}", 'Tanggal match ditemukan')
    if not any(hot) and not any(warm):
        p.empty(MARGIN, y - 38, 'Tidak ada match Hot atau Warm baru pada periode ini.')
        return
    p.legend([('Hot', HOT), ('Warm', AMBER)], y)
    base = BOTTOM + 18
    height = min(150, y - 42 - base)
    base = y - 42 - height
    top = p.axis(base, height, max(h + w for h, w in zip(hot, warm)))
    slot = p.day_labels(base, trend['labels'], overview['period']['bucket'])
    size = min(24, slot * .7)
    for index, (h, w) in enumerate(zip(hot, warm)):
        left = MARGIN + 28 + slot * (index + .5) - size / 2
        low, high = height * h / top, height * w / top
        gap = 1.5 if h and w and high > 3 else 0
        p.bar(left, base, size, low, HOT, upright=not w)
        p.bar(left, base + low + gap, size, high - gap, AMBER, upright=True)
        if h + w and slot >= 22:
            p.text(left + size / 2, base + low + high + 5, number(h + w), SEMI, 8.8, INK, 'c')


def _shade(part):
    low, high = (232, 237, 251), (27, 58, 168)
    return '#%02x%02x%02x' % tuple(round(a + (b - a) * part) for a, b in zip(low, high))


def activity_page(p):
    market = p.data['market']
    posts, total = market['posts'], market['cards']['posts']['value']
    y = p.new('Kapan WA paling ramai', f'{number(total)} posting buyer dari semua chat WA, termasuk request yang diposting ulang.')
    p.heading(MARGIN, y, f"Posting buyer per {'minggu' if posts['bucket'] == 'week' else 'hari'}", f'Dibandingkan dengan {p.compared}')
    if not total:
        p.empty(MARGIN, y - 38, 'Belum ada posting buyer pada periode ini.')
        return
    p.legend([('Periode ini', MARKET), ('Sebelumnya', GREY)], y)
    base, height = y - 214, 166
    top = p.axis(base, height, max(posts['current'] + posts['previous']))
    slot = p.day_labels(base, posts['labels'], posts['bucket'])
    size = min(20, slot * .4)
    for index, (now, before) in enumerate(zip(posts['current'], posts['previous'])):
        middle = MARGIN + 28 + slot * (index + .5)
        p.bar(middle - size - .5, base, size, height * before / top, GREY, upright=True)
        p.bar(middle + .5, base, size, height * now / top, MARKET, upright=True)
        if now and slot >= 40:
            p.text(middle + size / 2 + .5, base + height * now / top + 5, number(now), SEMI, 8.8, INK, 'c')
    y = base - 54
    p.heading(MARGIN, y, 'Posting buyer per jam', 'Makin gelap, makin ramai. Jam dalam WIB.')
    y -= 34
    grid = [[sum(row[low:high]) for _, low, high in HOUR_BINS] for row in market['hours']]
    left, tall = 46, 27
    w, busiest = (CONTENT - left) / len(HOUR_BINS), max(map(max, grid))
    for column, (label, _, _) in enumerate(HOUR_BINS):
        p.text(MARGIN + left + w * (column + .5), y, label, size=7.8, color=MUTED, align='c')
    for line, row in enumerate(grid):
        bottom = y - 10 - (line + 1) * tall
        p.text(MARGIN, bottom + 10, DAYS_ID[line], MEDIUM, 8.4, INK)
        for column, value in enumerate(row):
            part = value / busiest
            p.box(MARGIN + left + w * column + 1, bottom + 1, w - 2, tall - 2, _shade(part) if value else SOFT, radius=3)
            p.text(MARGIN + left + w * (column + .5), bottom + 10, number(value), MEDIUM, 8, '#ffffff' if part > .62 else INK if value else MUTED, 'c')
    sums = [sum(row[column] for row in grid) for column in range(len(HOUR_BINS))]
    peak = sums.index(max(sums))
    y -= 10 + 7 * tall + 40
    p.box(MARGIN, y - 12, CONTENT, 34, SOFT, radius=8)
    p.text(MARGIN + 14, y + 1, f'Paling ramai jam {HOUR_BINS[peak][0]} WIB: {number(sums[peak])} dari {number(total)} posting ({share(sums[peak], total)}).', MEDIUM, 9.2, INK)


def team_pages(p):
    team = p.data['team']
    ready, ages = team['cards']['ready']['value'], team['ages']
    lines = team['sales']
    who = {'sales': 'nomor di Sales watchlist', 'phone': 'nomor HP', 'sender': 'pengirim'}[team['group_by']]
    subtitle = f'{number(ready)} listing siap dari {number(sum(1 for s in lines if s["ready"]))} {who}.'
    y = p.new('Stok dan aktivitas tim', subtitle)
    p.box(MARGIN, y - 70, CONTENT, 84, '#ffffff', RULE, 8)
    p.text(MARGIN + 14, y - 6, 'Umur stok sejak posting terakhir', SEMI, 10.5, INK)
    parts = (('≤ 7 hari', ages['week'], TEAM, False), ('8–30 hari', ages['month'], LIGHT, True), ('> 30 hari', ages['old'], AMBER, False))
    counted = sum(part[1] for part in parts)
    if counted:
        p.split(MARGIN + 14, y - 40, CONTENT - 28, 22, [part[1:] for part in parts], counted)
        x = MARGIN + 14
        for label, value, color, _ in parts:
            caption = f'{label}  {number(value)} listing'
            p.dot(x, y - 58, color)
            p.text(x + 11, y - 57, caption, size=8.5)
            x += width(caption, REGULAR, 8.5) + 34
    else:
        p.empty(MARGIN + 14, y - 38, 'Belum ada listing siap.')
    y -= 104
    x = (MARGIN + 10, MARGIN + 142, MARGIN + 345, MARGIN + 402, RIGHT - 10)

    def header(y, title):
        p.heading(MARGIN, y, title, 'Urut dari listing siap terbanyak. Listing yang diposting dua sales dihitung di keduanya.')
        p.columns(y - 40, [(x[0], 'Sales' if team['group_by'] == 'sales' else 'Pengirim' if team['group_by'] == 'sender' else 'Nomor HP', 'l'), (x[1], 'Listing siap', 'l'),
                           (x[2], 'Diposting', 'r'), (x[3], 'Buyer', 'r'), (x[4], 'Tidak diposting > 30 hari', 'r')])
        return y - 40
    y = header(y, 'Ringkasan per sales')
    if not lines:
        p.empty(x[0], y - 28, 'Belum ada listing dari tim.')
        return
    shown, top = lines[:60], max(max(s['ready'] for s in lines), 1)
    for row in shown:
        if y - 22 < BOTTOM + 8:
            y = header(p.new('Stok dan aktivitas tim', subtitle), 'Ringkasan per sales (lanjutan)')
        y -= 22
        p.text(x[0], y, clip(row['label'], MEDIUM, 9.2, 124), MEDIUM, 9.2, INK)
        size = 118 * row['ready'] / top
        p.bar(x[1], y - 2, size, 10, TEAM)
        p.text(x[1] + size + 6, y, number(row['ready']), SEMI, 8.8, INK)
        p.text(x[2], y, number(row['listings']), MEDIUM, 9.2, INK, 'r')
        p.text(x[3], y, number(row['buyers']), MEDIUM, 9.2, INK, 'r')
        p.text(x[4], y, f"{number(row['old'])}  ({share(row['old'], row['ready'])})" if row['ready'] else '-', MEDIUM, 9.2, INK, 'r')
        p.rule(y - 8)
    if y - 24 < BOTTOM:
        y = header(p.new('Stok dan aktivitas tim', subtitle), 'Ringkasan per sales (lanjutan)')
    if lines[len(shown):]:
        y -= 20
        p.text(x[0], y, f'dan {number(len(lines) - len(shown))} lainnya', size=8.5, color=MUTED)
    y -= 24
    cards = team['cards']
    p.text(x[0], y, 'Total unik', BOLD, 9.5, INK)
    p.text(x[1], y, number(ready), BOLD, 9.5, INK)
    p.text(x[2], y, number(cards['listings']['value']), BOLD, 9.5, INK, 'r')
    p.text(x[3], y, number(cards['buyers']['value']), BOLD, 9.5, INK, 'r')
    p.text(x[4], y, f"{number(ages['old'])}  ({share(ages['old'], ready)})", BOLD, 9.5, INK, 'r')


def appendix_pages(p):
    sales = [row for row in p.data['team']['sales'] if row['recent']]
    if not sales:
        return
    total = p.data['team']['cards']['listings']['value']
    title = 'Lampiran: listing per sales'
    subtitle = f"{number(total)} listing diposting pada {p.dates}. Ditampilkan maksimal 10 listing siap terbaru per sales."
    y = p.new(title, subtitle)
    x = (MARGIN + 10, MARGIN + 62, MARGIN + 130, MARGIN + 266, MARGIN + 340, RIGHT - 10)
    printed = 0

    def header(y, row, more=''):
        name = clip(row['label'], SEMI, 11.5, 230)
        p.text(MARGIN, y, name, SEMI, 11.5, INK)
        note = '  ·  '.join(part for part in (row['phone'], more or f"{number(row['listings'])} diposting dari {number(row['ready'])} listing siap") if part)
        p.text(MARGIN + width(name, SEMI, 11.5) + 8, y, note, size=8.5, color=MUTED)
        p.columns(y - 24, [(x[0], 'ID', 'l'), (x[1], 'Jenis', 'l'), (x[2], 'Lokasi', 'l'), (x[3], 'LT / LB (m²)', 'l'), (x[4], 'Harga', 'l'), (x[5], 'Diposting', 'r')])
        return y - 26
    for row in sales:
        if printed >= APPENDIX_ROWS:
            break
        # A name never stands alone at the foot of a page.
        if y - 26 - 19 * min(3, len(row['recent'])) < BOTTOM:
            y = p.new(title, subtitle)
        y = header(y, row)
        for item in row['recent']:
            if y - 19 < BOTTOM:
                y = header(p.new(title, subtitle), row, 'lanjutan')
            y -= 19
            land, building = (area(item[f'{side}_area_min'], item[f'{side}_area_max']) for side in ('land', 'building'))
            cells = (item['public_id'] or '-', category(item['primary_category'] or 'unknown') if item['primary_category'] else '-',
                     ', '.join(str(place).title() for place in (item['locations'] or [])[:2]) or '-', f'{land} / {building}', price(item))
            for index, cell in enumerate(cells):
                font, color = (MEDIUM if index == 0 else REGULAR), (INK if index in (0, 4) else TEXT)
                p.text(x[index], y, clip(cell, font, 8.6, (x[index + 1] - x[index] - 6) if index < 4 else 128), font, 8.6, color)
            day = date.fromisoformat(item['posted'])
            p.text(x[5], y, pretty_day(day).rsplit(' ', 1)[0], size=8.6, align='r')
            p.rule(y - 6.5)
            printed += 1
        rest = row['listings'] - len(row['recent'])
        if rest > 0:
            y -= 18
            p.text(x[0], y, f'dan {number(rest)} listing lainnya', size=8.2, color=MUTED)
        y -= 32


def build(data, company, generated, total):
    output = BytesIO()
    p = Page(output, data, company, generated, total)
    for draw in (summary_page, region_page, demand_page, opportunity_page, activity_page, team_pages, appendix_pages):
        draw(p)
    p.c.save()
    return output.getvalue(), p.number


def render(data, company, now=None):
    now = now or datetime.now(WIB)
    generated = f'{pretty_day(now.date())} {now:%H:%M} WIB'
    # Drawn twice: the first pass only finds out how many pages there are.
    _, pages = build(data, company, generated, 0)
    return build(data, company, generated, pages)[0]
