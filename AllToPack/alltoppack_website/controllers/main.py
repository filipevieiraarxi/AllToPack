# -*- coding: utf-8 -*-
import base64
import io
import json
import re
import subprocess
import tempfile
import os

from odoo import http
from odoo.http import request
from odoo.tools import html_escape, html2plaintext
from odoo.tools.misc import find_in_path
from markupsafe import Markup
from odoo.addons.website_sale.controllers.main import WebsiteSale

try:
    from PIL import Image
except ImportError:
    Image = None


def _prepare_svg_for_pdf(svg_text, target_width_px=1000):
    """Prepara o SVG do dieline para ser renderizado pelo motor Qt WebKit do
    wkhtmltopdf, que tem duas limitações relevantes aqui:

    1. Não suporta DOCTYPE/ENTITY custom (usados para reaproveitar estilos
       nas linhas do dieline) — o SVG falha a analisar e sai em branco.
       Resolvido substituindo cada entidade pelo seu valor literal.
    2. Não respeita `width:100%`/`object-fit` em <svg> (CSS moderno) — o
       elemento fica cortado no tamanho do viewport em vez de escalar.
       Resolvido definindo width/height explícitos em px no próprio <svg>,
       mantendo a proporção original.

    :return: tuple (svg_text_pronto, width, height) em px do SVG original.
    """
    entities = dict(re.findall(r"<!ENTITY\s+(\S+)\s+'([^']*)'", svg_text))
    if entities:
        svg_text = re.sub(r'&(\w+);', lambda m: entities.get(m.group(1), m.group(0)), svg_text)
    svg_text = re.sub(r'<!DOCTYPE[^>[]*(\[.*?\])?>', '', svg_text, flags=re.DOTALL)

    width = height = None
    m = re.search(r'<svg\b[^>]*>', svg_text)
    if m:
        svg_tag = m.group(0)
        wm = re.search(r'\bwidth="([\d.]+)"', svg_tag)
        hm = re.search(r'\bheight="([\d.]+)"', svg_tag)
        if wm and hm:
            width, height = float(wm.group(1)), float(hm.group(1))
            new_tag = svg_tag
            if 'viewBox=' not in new_tag:
                new_tag = new_tag[:-1] + ' viewBox="0 0 %g %g">' % (width, height)
            target_height_px = target_width_px * height / width
            new_tag = re.sub(r'\swidth="[\d.]+"', ' width="%g"' % target_width_px, new_tag)
            new_tag = re.sub(r'\sheight="[\d.]+"', ' height="%g"' % target_height_px, new_tag)
            svg_text = svg_text.replace(svg_tag, new_tag, 1)

    return svg_text, width, height


def _downscale_data_url(data_url, target_w_px, target_h_px):
    """Redimensiona/recomprime um data URI raster para o tamanho de exibição
    real no PDF (em px do documento final).

    O motor Qt WebKit do wkhtmltopdf falha a carregar <img src="data:..."> ou
    <image> quando o data URI é grande (ex. logos originais de várias
    centenas de KB, resolução muito superior ao necessário no PDF) — o
    resultado é um ícone de "imagem quebrada" em vez do logo. Redimensionar
    para o tamanho real de exibição (tipicamente poucas centenas de px) e
    recomprimir como JPEG reduz o data URI para poucos KB, dentro do limite
    que o motor consegue carregar.
    """
    if Image is None or not data_url.startswith('data:image/'):
        return data_url
    try:
        header, b64_data = data_url.split(',', 1)
        raw = base64.b64decode(b64_data)
        img = Image.open(io.BytesIO(raw))
        img.load()
        w = max(1, int(round(target_w_px)))
        h = max(1, int(round(target_h_px)))
        # Margem de 2x para não perder nitidez em ecrãs/zoom do PDF.
        img = img.convert('RGBA')
        img.thumbnail((w * 2, h * 2), Image.LANCZOS)
        bg = Image.new('RGB', img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        out = io.BytesIO()
        bg.save(out, format='JPEG', quality=85, optimize=True)
        return 'data:image/jpeg;base64,%s' % base64.b64encode(out.getvalue()).decode('ascii')
    except Exception:
        return data_url


def _extract_raster_images_to_overlays(svg_text, target_width_px, orig_width, orig_height):
    """Remove do SVG os <image href="data:image/{png,jpeg,...};..."> (logos
    raster) e devolve (svg_sem_essas_images, lista_de_divs_overlay_html).

    O motor Qt WebKit do wkhtmltopdf não renderiza <image>/<foreignObject>
    com data URIs raster razoavelmente grandes quando estão dentro de um
    <svg> (sai em branco no PDF, mesmo que o mesmo data URI funcione
    perfeitamente num <img> HTML normal). Para contornar isto, extraímos
    esses elementos do SVG e desenhamo-los como <img> HTML sobrepostos via
    CSS absolute, na mesma posição/escala, por cima do SVG (que mantém só
    o traçado do dieline + os logos vectoriais, que esses sim renderizam
    bem inline).

    :param target_width_px: largura final (px) a que o SVG vai ser
        escalado em _prepare_svg_for_pdf — necessário para converter as
        coordenadas x/y/width/height (em px do SVG original) para px do
        documento HTML final.
    """
    if not orig_width or not orig_height:
        return svg_text, []
    scale = target_width_px / orig_width

    pattern = re.compile(
        r'<image\s+href="(data:image/(?!svg\+xml)[^"]+)"\s+'
        r'x="([\-\d.]+)"\s+y="([\-\d.]+)"\s+width="([\d.]+)"\s+height="([\d.]+)"'
        r'(\s+transform="rotate\(([\-\d.]+)\s+([\-\d.]+)\s+([\-\d.]+)\)")?'
        r'[^/]*/>'
    )

    overlays = []

    def _repl(m):
        href, x, y, w, h = m.group(1), float(m.group(2)), float(m.group(3)), float(m.group(4)), float(m.group(5))
        rot, rcx, rcy = m.group(7), m.group(8), m.group(9)
        sx, sy, sw, sh = x * scale, y * scale, w * scale, h * scale
        transform = ''
        if rot:
            # O Qt WebKit do wkhtmltopdf só aplica rotação em <img> com o
            # prefixo -webkit- (a propriedade CSS3 "transform" sem prefixo
            # é ignorada nesta versão).
            scx, scy = float(rcx) * scale, float(rcy) * scale
            transform = (
                ' -webkit-transform:rotate(%sdeg); -webkit-transform-origin:%gpx %gpx;'
            ) % (rot, scx - sx, scy - sy)
        small_href = _downscale_data_url(href, sw, sh)
        overlays.append(
            '<img src="%s" style="position:absolute;left:%gpx;top:%gpx;width:%gpx;height:%gpx;%s"/>'
            % (small_href, sx, sy, sw, sh, transform)
        )
        return ''

    svg_text = pattern.sub(_repl, svg_text)
    return svg_text, overlays


def _html_to_pdf_bytes(html, page_size_args):
    """Converte um documento HTML completo em PDF (bytes) via wkhtmltopdf.

    :param page_size_args: lista de argumentos CLI do wkhtmltopdf que
        definem o tamanho/orientação da página (ex. ['--page-size', 'A4']
        ou ['--page-width', '420mm', '--page-height', '297mm']).
    """
    try:
        wkhtmltopdf_bin = find_in_path('wkhtmltopdf')
    except IOError:
        wkhtmltopdf_bin = 'wkhtmltopdf'

    html_fd, html_path = tempfile.mkstemp(suffix='.html', prefix='atp_dieline.tmp.')
    pdf_fd, pdf_path = tempfile.mkstemp(suffix='.pdf', prefix='atp_dieline.tmp.')
    os.close(pdf_fd)
    try:
        with os.fdopen(html_fd, 'wb') as f:
            f.write(html.encode('utf-8'))

        command_args = [
            wkhtmltopdf_bin,
            '--quiet',
            '--enable-local-file-access',
        ] + page_size_args + [
            '--margin-top', '5',
            '--margin-bottom', '5',
            '--margin-left', '5',
            '--margin-right', '5',
            html_path, pdf_path,
        ]
        process = subprocess.run(command_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if process.returncode != 0:
            raise RuntimeError('wkhtmltopdf falhou: %s' % process.stderr.decode(errors='replace'))

        with open(pdf_path, 'rb') as f:
            return f.read()
    finally:
        for path in (html_path, pdf_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _svg_to_pdf_bytes(svg_text):
    """Converte um SVG (string) do dieline em PDF (bytes) via wkhtmltopdf."""
    svg_text, width, height = _prepare_svg_for_pdf(svg_text)
    landscape = bool(width and height and width > height)

    target_width_px = 1000
    svg_text, overlays = _extract_raster_images_to_overlays(
        svg_text, target_width_px, width, height)

    overlay_html = ''.join(overlays)
    target_height_px = (target_width_px * height / width) if width and height else target_width_px

    head = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"/>'
        '<style>*{margin:0;padding:0;}'
        '.atp-pdf-wrap{position:relative;width:%gpx;height:%gpx;}'
        '.atp-pdf-wrap img{display:block;}'
        '</style></head><body><div class="atp-pdf-wrap">'
    ) % (target_width_px, target_height_px)
    html = head + svg_text + overlay_html + '</div></body></html>'

    page_size_args = ['--page-size', 'A4']
    if landscape:
        page_size_args += ['--orientation', 'Landscape']
    return _html_to_pdf_bytes(html, page_size_args)


# Margem (mm) à volta do conjunto de logos na página de tamanho real.
_LOGO_PAGE_MARGIN_MM = 20
# Tamanhos de página ISO-A disponíveis (mm, retrato) para a página de logos —
# escolhe-se o menor que couber o conjunto de logos à escala 1:1.
_ISO_A_SIZES_MM = [
    ('A4', 210, 297), ('A3', 297, 420), ('A2', 420, 594),
    ('A1', 594, 841), ('A0', 841, 1189),
]


def _logos_real_size_pdf_bytes(logos):
    """Gera uma página PDF com os logos dados desenhados à escala real
    (1mm do logo = 1mm no papel), lado a lado, com legenda por logo.

    :param logos: lista de dicts {dataUrl, widthMM, heightMM, label}
    :return: bytes do PDF (1 página) ou None se não houver logos válidos.
    """
    items = [lg for lg in logos if lg.get('dataUrl') and lg.get('widthMM') and lg.get('heightMM')]
    if not items:
        return None

    gap_mm = 15
    label_h_mm = 8
    total_w = sum(lg['widthMM'] for lg in items) + gap_mm * (len(items) - 1)
    total_h = max(lg['heightMM'] for lg in items) + label_h_mm

    content_w = total_w + _LOGO_PAGE_MARGIN_MM * 2
    content_h = total_h + _LOGO_PAGE_MARGIN_MM * 2

    page_w_mm = page_h_mm = None
    for _name, pw, ph in _ISO_A_SIZES_MM:
        # tenta em retrato e em paisagem, usa a 1ª orientação ISO que caiba
        if content_w <= pw and content_h <= ph:
            page_w_mm, page_h_mm = pw, ph
            break
        if content_w <= ph and content_h <= pw:
            page_w_mm, page_h_mm = ph, pw
            break
    if page_w_mm is None:
        # Maior que A0: usa o tamanho exacto do conteúdo (+ margem) como
        # tamanho de página customizado.
        page_w_mm, page_h_mm = content_w, content_h

    # Posiciona os logos lado a lado, alinhados pela base, bloco centrado na página.
    max_h = max(lg['heightMM'] for lg in items)
    imgs_html = []
    x_mm = (page_w_mm - total_w) / 2.0
    y_base_mm = (page_h_mm - total_h) / 2.0
    for lg in items:
        w_mm, h_mm = lg['widthMM'], lg['heightMM']
        small_href = _downscale_data_url(lg['dataUrl'], w_mm * 4, h_mm * 4)  # ~4px/mm (~100dpi)
        y_mm = y_base_mm + (max_h - h_mm)
        label = html_escape(lg.get('label') or '')
        imgs_html.append(
            '<div style="position:absolute;left:%gmm;top:%gmm;width:%gmm;">'
            '<img src="%s" style="display:block;width:%gmm;height:%gmm;"/>'
            '<div style="margin-top:2mm;font:3mm Arial,sans-serif;text-align:center;color:#333;">%s (%g × %g mm)</div>'
            '</div>'
            % (x_mm, y_mm, w_mm, small_href, w_mm, h_mm, label, w_mm, h_mm)
        )
        x_mm += w_mm + gap_mm

    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"/>'
        '<style>*{margin:0;padding:0;}body{position:relative;}</style>'
        '</head><body>' + ''.join(imgs_html) + '</body></html>'
    )
    page_size_args = ['--page-width', '%gmm' % page_w_mm, '--page-height', '%gmm' % page_h_mm]
    return _html_to_pdf_bytes(html, page_size_args)


def _append_pdf_page(base_pdf_bytes, extra_pdf_bytes):
    """Concatena as páginas de extra_pdf_bytes a seguir a base_pdf_bytes."""
    if not extra_pdf_bytes:
        return base_pdf_bytes
    try:
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter()
        for pdf_bytes in (base_pdf_bytes, extra_pdf_bytes):
            reader = PdfReader(io.BytesIO(pdf_bytes))
            for page in reader.pages:
                writer.add_page(page)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception:
        return base_pdf_bytes


def _build_axis_mapper(coords, dim0, other0, dim_new, other_new, tol=0.15):
    """Constrói um mapeador piecewise old_x -> new_x para um eixo do SVG
    planificado onde painéis de comprimento DIM0 (ex. L) e OTHER0 (ex. W)
    alternam lado a lado (ex. tubo RSC: front(L) | right(W) | back(L) | left(W)).

    Um único factor global (dim_new/dim0) aplicado a todo o eixo distorce os
    segmentos que na verdade pertencem a OTHER0 e desalinha as juntas entre
    painéis adjacentes (o "degrau" visível no modelo 3D ao mudar só uma
    medida) — por isso cada segmento entre vincos consecutivos é classificado
    e escalado pelo seu próprio factor, com a posição reconstruída de forma
    cumulativa (nunca por multiplicação directa da coordenada antiga).

    `coords`: todas as coordenadas únicas desse eixo encontradas no SVG
    (pontos de vinco/corte — as fronteiras entre painéis).
    Devolve (mapper_fn, factor_default, zones, ppmm) — factor_default serve de
    fallback para outros atributos (ex. width/rx) que não sejam coordenadas de
    posição; ppmm (pixels por mm) é exposto para quem precisa de converter um
    valor absoluto em mm (ex. profundidade de aba) para px neste mesmo eixo.
    """
    bps = sorted(set(coords))
    if len(bps) < 2 or dim0 <= 0:
        zones = []
        fallback = dim_new / dim0 if dim0 else 1.0
        return (lambda x: x * fallback), fallback, zones, fallback

    segs = [(bps[i], bps[i + 1]) for i in range(len(bps) - 1)]
    # px/mm estimado a partir do maior segmento do eixo entre as duas
    # dimensões candidatas (dim0 e other0) — a maior parede do tubo pode ser
    # DIM0 ou OTHER0 dependendo de qual dimensão é maior nesta chamada.
    ppmm = max(b - a for a, b in segs) / max(dim0, other0 or dim0)
    # segmentos bem menores que a menor dimensão esperada são folgas de corte/
    # cola, não paredes reais — nunca escalam.
    fixed_gap_px = min(dim0, other0 or dim0) * ppmm * 0.3

    table = [(bps[0], bps[0])]
    cum_new = bps[0]
    zones = []  # (a_old, b_old, kind) kind: 'dim' | 'other' | 'fixed' — exposto
    # para quem precisa de saber, por coordenada do OUTRO eixo, se um ponto
    # cai numa zona "dim" (ex. L) ou "other" (ex. W) — usado por
    # _build_y_mapper para dar à profundidade de cada aba o factor cruzado
    # certo (aba sob parede L escala por W, aba sob parede W escala por L).
    for a, b in segs:
        width = b - a
        if width <= fixed_gap_px:
            factor, kind = 1.0, 'fixed'
        elif abs(width - dim0 * ppmm) <= dim0 * ppmm * tol:
            factor, kind = (dim_new / dim0), 'dim'
        elif other0 > 0 and abs(width - other0 * ppmm) <= other0 * ppmm * tol:
            factor, kind = ((other_new / other0) if other0 else 1.0), 'other'
        else:
            factor, kind = 1.0, 'fixed'  # segmento não reconhecido: não arriscar distorcer
        cum_new += width * factor
        table.append((b, cum_new))
        zones.append((a, b, kind))

    def mapper(x):
        for i in range(len(table) - 1):
            a_old, a_new = table[i]
            b_old, b_new = table[i + 1]
            if a_old <= x <= b_old or i == len(table) - 2:
                if b_old == a_old:
                    return a_new
                t = (x - a_old) / (b_old - a_old)
                return a_new + t * (b_new - a_new)
        return x

    return mapper, (dim_new / dim0), zones, ppmm


def _build_y_mapper(y_coords, x_zones, x_ppmm, L0, W0, H0, L, W, H, tol=0.08):
    """Constrói o mapeador (x, y) -> new_y para o eixo vertical do SVG
    planificado (tubo RSC): 3 zonas sempre na mesma ordem — aba de topo,
    parede (altura H), aba de fundo.

    A parede (zona central) tem altura H e escala por sy=H/H0, sempre.

    Regra de fabrico RSC (confirmada: "In a standard RSC, all four flaps
    on each end are the same length, and the outer pair is sized to half
    the box width" — as 4 abas de um lado têm sempre o MESMO comprimento
    entre si, igual a metade da LARGURA (W) da caixa; https://en.wikipedia.org/wiki/Corrugated_box_design
    e fontes de fabricantes de dieline RSC consultadas 2026-12-16).
    Por isso a profundidade da aba depende SÓ de W (nunca de L), e é
    idêntica nas 4 abas de cima e nas 4 de baixo:
        depth_new = (W - gap_mm) / 2
    onde gap_mm é a folga/sobreposição de montagem absoluta (em mm),
    medida uma única vez no próprio desenho original:
        gap_mm = W0 - 2 * depth_old_mm
    Um gap positivo é folga (abas mais curtas que o encaixe W0/2 perfeito);
    negativo é sobreposição intencional (margem de cola/fecho hermético).
    Em ambos os casos o valor absoluto é preservado ao escalar — nunca
    desaparece nem é amplificado proporcionalmente.

    NOTA histórica (2026-12-16): uma versão anterior differenciava a
    profundidade por zona X (dim='parede L'→escalava com W relativo,
    other='parede W'→com L) — produzia profundidades DIFERENTES entre os
    dois pares de abas e nalguns casos coordenadas negativas (colapso).
    Outra versão fixava a profundidade (nunca escalar) — também errada,
    pois ignorava a regra real (depth=W/2) e deixava buracos/sobreposições
    ao mudar W. A fórmula acima (só W, igual nas 4 abas) é a correcta.

    As 2 fronteiras entre as 3 zonas Y (topo/parede/fundo) são localizadas
    estruturalmente (as maiores transições a partir de cada ponta do eixo),
    não por comparação a H0/W0 em valor absoluto — o desenho CAD real pode
    ter escalas X/Y distintas. Pequenos saltos internos à zona central
    (bisel/corte da aba de cola) ficam agrupados nela e escalam com sy.
    """
    bps = sorted(set(y_coords))
    sy_fallback = H / H0 if H0 else 1.0
    if len(bps) < 4 or H0 <= 0:
        return (lambda x, y: y * sy_fallback)

    segs = [(bps[i], bps[i + 1]) for i in range(len(bps) - 1)]
    widths = [b - a for a, b in segs]
    total = bps[-1] - bps[0]
    big_threshold = total * 0.08

    i = 0
    while i < len(widths) and widths[i] < big_threshold:
        i += 1
    j = len(widths) - 1
    while j >= 0 and widths[j] < big_threshold:
        j -= 1

    if i >= len(widths) or j < 0 or i > j:
        # Sem 3 zonas claras (ex. caixa sem abas de topo/fundo distintas):
        # mantém o comportamento simples anterior.
        return (lambda x, y: y * sy_fallback)

    top_end = bps[i + 1]
    bot_start = bps[j]
    sy = H / H0

    # Profundidade original (típica) da aba, medida no próprio desenho —
    # usa só o segmento GRANDE identificado por i/j (widths[i] a partir do
    # topo, widths[j] a partir do fundo), não (top_end - bps[0]), que
    # incluiria também pequenos segmentos de margem/corte diagonal da
    # ponta da aba, inflacionando a base de referência.
    depth_old_typical = (widths[i] + widths[j]) / 2.0
    if depth_old_typical <= 0:
        depth_old_typical = 1.0
    depth_old_mm = (depth_old_typical / x_ppmm) if x_ppmm else 0.0

    gap_mm = W0 - 2.0 * depth_old_mm
    target_depth_mm = (W - gap_mm) / 2.0
    depth_factor = (target_depth_mm * x_ppmm) / depth_old_typical if x_ppmm else (W / W0 if W0 else 1.0)

    mid_h_old = bot_start - top_end
    mid_h_new = mid_h_old * sy
    top_end_new = top_end  # a fronteira de cima não se desloca verticalmente
    bot_start_new = top_end_new + mid_h_new

    def mapper(x, y):
        # Profundidade da aba: SEMPRE o mesmo factor, qualquer que seja a
        # parede (L ou W) que a sustenta — depende só de W (ver docstring).
        if y <= top_end:
            depth_old = top_end - y
            return top_end_new - depth_old * depth_factor
        elif y >= bot_start:
            depth_old = y - bot_start
            return bot_start_new + depth_old * depth_factor
        else:
            t = y - top_end
            return top_end_new + t * sy

    return mapper


def _tube4_scan(svg_text):
    """Varrimento partilhado por _build_tube4_x_mapper e
    _build_tube4_y_mapper: segmentos estruturais (red/blue) das <line>, e
    ppmm derivado do raio do corte em arco das pontas das abas (fixo em
    20mm neste estilo de desenho, confirmado nos SVGs reais de
    FEFCO_0215/FEFCO_0216 — ver _scale_dieline_svg_tube4). Devolve
    (segs, ppmm) — ppmm é None se não houver nenhum <path> com arco.
    """
    def resolve_color(line_tag):
        if 'rgb(255,0,0)' in line_tag:
            return 'R'
        if 'rgb(0,0,255)' in line_tag:
            return 'B'
        return None

    segs = []
    for tag in re.findall(r'<line\b[^>]*/?>', svg_text):
        color = resolve_color(tag)
        if not color:
            continue
        attrs = dict(re.findall(r'([\w:-]+)="(-?[0-9]+(?:\.[0-9]+)?)"', tag))
        if 'x1' not in attrs:
            continue
        x1, y1 = float(attrs['x1']), float(attrs['y1'])
        x2, y2 = float(attrs['x2']), float(attrs['y2'])
        segs.append((color, x1, y1, x2, y2))

    ppmm = None
    m = re.search(r'<path\b[^>]*\bd="[^"]*[Aa]\s*([0-9]+(?:\.[0-9]+)?)[\s,]+([0-9]+(?:\.[0-9]+)?)', svg_text)
    if m:
        rx = float(m.group(1))
        if rx > 0:
            ppmm = rx / 20.0
    return segs, ppmm


def _tube4_y_band(segs):
    """Banda Y do tubo (topo/fundo da zona de parede, antes das abas): as
    2 linhas azuis horizontais com maior comprimento total coberto —
    ver _build_tube4_x_mapper. Devolve (band_top, band_bot) ou None."""
    horiz_blue = [(min(x1, x2), max(x1, x2), y1) for c, x1, y1, x2, y2 in segs
                  if c == 'B' and abs(y1 - y2) < 0.5]
    if not horiz_blue:
        return None
    by_y = {}
    for a, b, y in horiz_blue:
        key = round(y, 1)
        by_y[key] = by_y.get(key, 0.0) + (b - a)
    top2 = sorted(by_y.items(), key=lambda kv: -kv[1])[:2]
    if len(top2) < 2:
        return None
    return min(top2[0][0], top2[1][0]), max(top2[0][0], top2[1][0])


def _build_tube4_x_mapper(svg_text, L0, W0, L, W, tol=0.15):
    """Mapeador piecewise do eixo X para o tubo de 4 paredes W|L|W|L dos
    SVGs reais de FEFCO_0215/FEFCO_0216 (ver _scale_dieline_svg_tube4).

    Localiza a banda Y do tubo (ver _tube4_y_band) e só considera
    vincos/cortes verticais que tocam essa banda como fronteiras de
    parede — ignora o resto da geometria (abas, painel articulado, cortes
    diagonais), que tem muitos mais breakpoints X sem relação com as
    paredes e que distorceriam a classificação se incluídos.

    Devolve (mapper_fn, factor_default) — factor_default é o sx "simples"
    (L/L0), usado como fallback para geometria fora do tubo (abas, path
    livre do painel articulado) tal como no 0201.
    """
    sx_fallback = L / L0 if L0 else 1.0

    segs, ppmm = _tube4_scan(svg_text)
    band = _tube4_y_band(segs)
    if band is None or ppmm is None:
        return (lambda x: x * sx_fallback), sx_fallback
    band_top, band_bot = band

    xs = set()
    for c, x1, y1, x2, y2 in segs:
        if abs(x1 - x2) < 0.5:
            ymin, ymax = min(y1, y2), max(y1, y2)
            if ymin <= band_bot + 2 and ymax >= band_top - 2:
                xs.add(round(x1, 1))
    bps = sorted(xs)
    # juntar pontos próximos (duplo traço do mesmo vinco/corte) — tolerância
    # maior que o clustering do 0201 porque este SVG desenha cada vinco com
    # 2-3 troços ligeiramente desencontrados (±15px) em vez de 1 só.
    clustered = []
    for v in bps:
        if clustered and v - clustered[-1] < 20:
            clustered[-1] = (clustered[-1] + v) / 2.0
            continue
        clustered.append(v)
    if len(clustered) < 2:
        return (lambda x: x * sx_fallback), sx_fallback

    seg_bounds = [(clustered[i], clustered[i + 1]) for i in range(len(clustered) - 1)]
    table = [(clustered[0], clustered[0])]
    # zones[i] classifica seg_bounds[i] ('L'/'W'/'fixed') — usado por
    # _build_tube4_y_mapper para saber, dado um X, a que parede (e logo a
    # que dimensão OPOSTA) uma aba de topo/fundo nessa coluna pertence.
    zones = []
    cum_new = clustered[0]
    for a, b in seg_bounds:
        width_mm = (b - a) / ppmm
        if abs(width_mm - L0) <= L0 * tol:
            factor = L / L0 if L0 else 1.0
            zones.append('L')
        elif W0 > 0 and abs(width_mm - W0) <= W0 * tol:
            factor = W / W0
            zones.append('W')
        else:
            factor = 1.0  # margem/cola — nunca escala
            zones.append('fixed')
        cum_new += (b - a) * factor
        table.append((b, cum_new))

    first_old, first_new = table[0]
    last_old, last_new = table[-1]

    def mapper(x):
        # fora do intervalo do tubo (margens do desenho, abas, painel
        # articulado): desloca pelo mesmo offset da fronteira mais próxima
        # em vez de extrapolar pelo factor do segmento vizinho — um ponto
        # bem fora da tabela (ex. margem esquerda do desenho) não pertence
        # a nenhuma parede, escalá-lo pelo factor de L ou W amplificaria o
        # deslocamento para muito longe da posição esperada.
        if x < first_old:
            return x + (first_new - first_old)
        if x > last_old:
            return x + (last_new - last_old)
        for i in range(len(table) - 1):
            a_old, a_new = table[i]
            b_old, b_new = table[i + 1]
            if a_old <= x <= b_old:
                if b_old == a_old:
                    return a_new
                t = (x - a_old) / (b_old - a_old)
                return a_new + t * (b_new - a_new)
        return x

    # zone_of_x(x): devolve 'L'/'W'/'fixed' da coluna de parede que contém x
    # (clampado às fronteiras do tubo para X fora do intervalo — abas e
    # margens pertencem sempre à parede do tubo mais próxima).
    def zone_of_x(x):
        if not zones:
            return 'fixed'
        if x <= clustered[0]:
            return zones[0]
        if x >= clustered[-1]:
            return zones[-1]
        for i in range(len(seg_bounds)):
            a, b = seg_bounds[i]
            if a <= x <= b:
                return zones[i]
        return 'fixed'

    mapper.zone_of_x = zone_of_x
    return mapper, sx_fallback


def _build_tube4_y_mapper(svg_text, L0, W0, H0, L, W, H, mapx=None):
    """Mapeador do eixo Y para o tubo de 4 paredes dos SVGs reais de
    FEFCO_0215/FEFCO_0216 (ver _scale_dieline_svg_tube4): 3 zonas — aba de
    topo, parede do tubo (altura H), aba de fundo — mesma estrutura do
    RSC/FEFCO_0201.

    NÃO se reaproveita _build_y_mapper directamente — essa função localiza
    as 2 fronteiras das zonas por "a maior transição a partir de cada
    ponta do eixo Y", o que neste SVG mais complexo (abas com corte
    diagonal, vários sub-troços por vinco) pode não coincidir com a banda
    real do tubo. Aqui usa-se a MESMA banda Y (via _tube4_y_band, linhas
    azuis horizontais mais compridas) já validada pelo mapeador X — band_top
    e band_bot SÃO as 2 fronteiras, sem heurística extra.

    Regra de profundidade — DIFERENTE no topo e no fundo, confirmado por
    inspecção directa da estrutura (red/blue) do SVG de referência
    (2026-12-16, FEFCO_0216):

    - TOPO: 4 abas simples, uma por parede, SEM entrelaçamento entre elas
      (cada uma tem uma única depth uniforme, 152mm no SVG de referência,
      igual nas 4 — sem relação visível cruzada W↔L nas abas de topo deste
      tipo). Usa-se aqui a regra cruzada por parede-mãe (depth da aba de
      uma parede L → metade de W novo; depth da aba de uma parede W →
      metade de L novo), medida POR ZONA X (ver mapx.zone_of_x) para que
      cada parede use a SUA PRÓPRIA depth original — não uma média global
      (testado: uma depth média entre topo e fundo dava gap_mm negativo
      sem sentido físico, porque topo e fundo nem têm a mesma estrutura).

    - FUNDO: padrão de autotravamento (tuck-lock) ENTRELAÇADO — a aba de
      uma parede estende sub-partes (103/123/143/151/171/191mm no SVG de
      referência) que atravessam a fronteira X para dentro do território
      da parede vizinha; classificar cada ponta por zona X distorceria
      esse entrelaçamento (a ponta mais funda de uma aba W fica do lado X
      da parede L adjacente, não seria "a profundidade da aba L"). Em vez
      de tentar modelar a física exacta do tuck-lock, o fundo inteiro
      escala por um único factor uniforme W/W0 — mantém toda a proporção
      interna do entrelaçamento (nada se distorce nem se sobrepõe entre
      sub-partes) e nunca produz buraco/sobreposição porque segue sempre
      a mesma dimensão (W) que already determina o gap entre as paredes.

    Bug que isto corrige (confirmado 2026-12-16, mesmo SVG): com sy=H/H0
    uniforme em todo o Y (1ª versão), a profundidade de ambas as abas
    reagia a H e nunca a W — buraco ao aumentar W, sobreposição ao
    diminuir, e o inverso com H; e com uma única depth "típica" (média
    topo+fundo, 2ª versão), o gap_mm dava negativo e, a partir de H<=160,
    a profundidade fixa da aba de fundo (~191mm) passava a exceder a
    altura da parede do tubo, fazendo o engine 3D (maxH dominado pela aba
    em vez da parede real) parecer trocar a orientação dos eixos.
    """
    sy_fallback = H / H0 if H0 else 1.0
    segs, ppmm = _tube4_scan(svg_text)
    band = _tube4_y_band(segs)
    if band is None or ppmm is None or W0 <= 0 or L0 <= 0 or mapx is None or not hasattr(mapx, 'zone_of_x'):
        return (lambda x, y: y * sy_fallback)
    band_top, band_bot = band
    sy = H / H0 if H0 else 1.0
    sw = W / W0 if W0 else 1.0

    # TOPO: depth original por zona (L ou W), maior extensão estrutural
    # além da fronteira — cada zona com a sua própria depth, sem misturar
    # com o fundo (estrutura diferente, ver docstring acima).
    above = [(x1, x2, band_top - min(y1, y2)) for c, x1, y1, x2, y2 in segs if min(y1, y2) < band_top]

    # Ilhas de X contíguas acima da banda (cada ilha = uma aba de topo
    # inteira, ou o painel articulado no caso do 0215) — cada ilha usa UMA
    # ÚNICA zona (a mais frequente entre os seus pontos), nunca zone_of_x
    # ponto a ponto por X individual.
    # Bug que isto corrige (confirmado 2026-12-16, FEFCO_0215, W=250): a
    # aresta onde o painel articulado dobra sobre a sua parede-mãe tem os
    # 2 extremos em colunas X a poucos px uma da outra (~2mm, traço duplo
    # do desenho), mas que por estarem muito perto da fronteira entre a
    # zona W e a zona L do tubo, zone_of_x(x) ponto a ponto dava zonas
    # DIFERENTES para os 2 extremos — a mesma aresta (fisicamente
    # horizontal) ficava com profundidades/novo-Y diferentes em cada
    # ponta, partindo a continuidade do polígono e fazendo o parser DCEL
    # dividir o painel articulado em pedaços extra (só se notava a partir
    # de W suficientemente longe de W0 para os 2 factores de zona
    # divergirem o bastante — por isso W=300/350 pareciam OK mas W=250
    # quebrava).
    def _island_zone_map(items):
        if not items:
            return {}
        spans = sorted(((min(x1, x2), max(x1, x2)) for x1, x2, d in items))
        islands = []
        for lo, hi in spans:
            if islands and lo <= islands[-1][1] + 20:
                islands[-1] = (islands[-1][0], max(islands[-1][1], hi))
            else:
                islands.append((lo, hi))

        def zone_for_island(lo, hi):
            counts = {}
            for x1, x2, d in items:
                if min(x1, x2) >= lo - 1 and max(x1, x2) <= hi + 1:
                    for x in (x1, x2):
                        z = mapx.zone_of_x(x)
                        counts[z] = counts.get(z, 0) + 1
            return max(counts, key=counts.get) if counts else 'fixed'

        return [(lo, hi, zone_for_island(lo, hi)) for lo, hi in islands]

    above_islands = _island_zone_map(above)

    def island_zone_of_x(x):
        for lo, hi, z in above_islands:
            if lo - 1 <= x <= hi + 1:
                return z
        return mapx.zone_of_x(x)

    # Canto FIXO do painel articulado (FEFCO_0215): dentro da ilha onde a
    # aba de topo tem profundidade muito maior que as outras 3 (a lingueta
    # longa, não uma aba simples de 1 depth só), há um fold azul horizontal
    # intermédio que separa a ponta arredondada (raio de corte fixo, nunca
    # varia com L/W/H) do corpo que deve escalar com a zona cruzada.
    # Bug que isto corrige (confirmado 2026-12-16, FEFCO_0215): sem esta
    # distinção, o factor cruzado era aplicado a toda a altura da lingueta,
    # fazendo a ponta arredondada crescer/encolher com W, quando fisicamente
    # só o corpo livre do painel deve escalar — o utilizador confirmou este
    # modelo físico explicitamente. Por cada ilha, toma-se o fold horizontal
    # intermédio MAIS PRÓXIMO da ponta (menor y, maior "depth_old" a partir
    # de band_top) caso haja mais que um — confirmado por inspecção directa
    # do SVG de referência: há 2 folds intermédios nesta ilha (y=240.31,
    # ~40mm da ponta em y=126.92; e y=1099.21, a ~3mm da banda em y=1107.7,
    # que é só o traço duplo do vinco junto ao tubo, não uma fronteira
    # canto/corpo) — o de menor y é sempre o que delimita o canto fixo.
    corner_bound_by_island = {}
    for lo, hi, z in above_islands:
        candidates = []
        for c, x1, y1, x2, y2 in segs:
            if c != 'B' or abs(y1 - y2) >= 0.5:
                continue
            if y1 >= band_top - 0.5:
                continue
            seg_lo, seg_hi = min(x1, x2), max(x1, x2)
            if seg_lo >= lo - 1 and seg_hi <= hi + 1:
                candidates.append(y1)
        if candidates:
            corner_bound_by_island[(lo, hi)] = min(candidates)

    def corner_bound_of_x(x):
        for (lo, hi), y_bound in corner_bound_by_island.items():
            if lo - 1 <= x <= hi + 1:
                return y_bound
        return None

    # Depth original por zona, medida só até à fronteira do canto fixo
    # (quando a ilha tiver uma) — nunca até ao topo absoluto, senão o canto
    # fixo entraria na depth que decide o factor cruzado e seria arrastado
    # pela escala do corpo (ver bug descrito acima de corner_bound_by_island).
    # is_lid_zone[z] marca que a zona z corresponde à ilha do painel
    # articulado (lid), não a uma aba simples — ver factor_for abaixo.
    is_lid_zone = {'L': False, 'W': False}

    def depth_old_top_by_zone(items):
        by_zone = {'L': 0.0, 'W': 0.0}
        for x1, x2, d in items:
            cb = corner_bound_of_x(x1)
            if cb is None:
                cb2 = corner_bound_of_x(x2)
            else:
                cb2 = cb
            cb_y = cb if cb is not None else cb2
            d_eff = (band_top - cb_y) if cb_y is not None else d
            z1, z2 = island_zone_of_x(x1), island_zone_of_x(x2)
            for z in (z1, z2):
                if z in by_zone and d_eff > by_zone[z]:
                    by_zone[z] = d_eff
                    if cb_y is not None:
                        is_lid_zone[z] = True
        return by_zone

    depth_old_top = depth_old_top_by_zone(above)

    # FEFCO_0215: a lid é uma EXCEPÇÃO à regra cruzada normal — não é um
    # par de abas simétricas que fecham para um gap central (por isso,
    # não divide por 2), é uma peça ÚNICA que cobre a caixa inteira e tem
    # de atravessar praticamente toda a largura W para fechar contra as
    # abas laterais do lado oposto (confirmado explicitamente pelo
    # utilizador, 2026-12-16: "esta lid cobre a caixa por inteiro ao
    # contrário de outras abas... escala com W... mas é uma regra de
    # excepção").
    # Bug que isto corrige (confirmado 2026-12-16): a fórmula genérica
    # (gap_mm = opp_dim0 - 2*depth_old_mm; target = (opp_dim_new -
    # gap_mm)/2) assume DUAS abas simétricas e divide o crescimento por 2
    # — aplicada à lid (peça única), subestimava o crescimento a metade
    # do necessário (ex: W 300→350, body deveria crescer ~50mm mas só
    # crescia ~25mm), deixando um espaço entre a ponta da lid e a parede/
    # aba lateral onde deveria encaixar. Modelo de peça única: gap_mm =
    # opp_dim0 - depth_old_mm (sem ×2), target = opp_dim_new - gap_mm
    # (sem ÷2) — a lid absorve DIRECTAMENTE toda a variação de W.
    def factor_for(depth_old_px, opp_dim0, single_span):
        if depth_old_px <= 0 or opp_dim0 <= 0:
            return sy
        depth_old_mm = depth_old_px / ppmm
        opp_dim_new = L if opp_dim0 == L0 else W
        if single_span:
            gap_mm = opp_dim0 - depth_old_mm
            target_depth_mm = opp_dim_new - gap_mm
        else:
            gap_mm = opp_dim0 - 2.0 * depth_old_mm
            target_depth_mm = (opp_dim_new - gap_mm) / 2.0
        return (target_depth_mm * ppmm) / depth_old_px

    # factor do topo por zona: aba sobre parede L usa W0 como dim. oposta;
    # aba sobre parede W usa L0.
    top_factor = {
        'L': factor_for(depth_old_top['L'], W0, is_lid_zone['L']),
        'W': factor_for(depth_old_top['W'], L0, is_lid_zone['W']),
    }

    mid_h_new = (band_bot - band_top) * sy
    band_top_new = band_top
    band_bot_new = band_top_new + mid_h_new

    def mapper(x, y):
        if y <= band_top:
            cb_y = corner_bound_of_x(x)
            zone = island_zone_of_x(x)
            factor_key = zone if zone in ('L', 'W') else 'L'
            if cb_y is not None and y < cb_y:
                # Canto fixo: offset constante a partir da fronteira
                # corpo/canto, que por sua vez já escalou com top_factor —
                # preserva o tamanho exacto do canto (raio de corte fixo),
                # só desloca a posição dele conforme o corpo cresce/encolhe.
                cb_depth_old = band_top - cb_y
                cb_y_new = band_top_new - cb_depth_old * top_factor[factor_key]
                return cb_y_new - (cb_y - y)
            depth_old = band_top - y
            return band_top_new - depth_old * top_factor[factor_key]
        elif y >= band_bot:
            depth_old = y - band_bot
            return band_bot_new + depth_old * sw
        else:
            t = y - band_top
            return band_top_new + t * sy

    return mapper


def _scale_dieline_svg_tube4(svg_text, L0, W0, H0, L, W, H):
    """Escala o SVG do dieline para box_type FEFCO_0215/FEFCO_0216.

    Estes dois tipos têm um SVG próprio (confirmado por inspecção directa,
    2026-12-16): um tubo central de 4 paredes alternadas W|L|W|L ao longo do
    eixo X (tal como o RSC/FEFCO_0201), mas com abas de fecho (topo/fundo)
    de geometria mais complexa — cortes diagonais e, no caso do 0215, um
    painel extra articulado a 90° fora da faixa X do tubo (uma aba de
    fecho/trava, não uma 5ª parede).

    O bug que isto corrige: `_scale_dieline_svg_uniform` aplica um único
    factor global sx=L/L0 a TODO o eixo X — mas como X contém paredes W e L
    alternadas, isso distorce as paredes W (que deviam escalar por W/W0) e
    faz o campo W não ter NENHUM efeito visual (só actualiza o texto da
    cota). Aqui, o eixo X usa um mapeador piecewise dedicado que classifica
    cada segmento entre vincos/cortes consecutivos por proximidade (em mm)
    a L0 ou W0, e escala cada parede pelo seu próprio factor mantendo as
    juntas alinhadas — ver _build_tube4_x_mapper.

    NOTA (2026-12-16): NÃO se usa aqui o _build_axis_mapper genérico do
    0201 — ele estima ppmm como max(largura_de_segmento)/max(L0,W0), o que
    neste SVG apanha um segmento sem relação com as paredes reais (texto de
    cota, painel articulado) e desclassifica quase tudo como "fixed"
    (confirmado em teste: só 2 dos 4 segmentos da parede eram reconhecidos).
    Aqui o ppmm é derivado do raio do corte em arco das pontas das abas
    (confirmado nos SVGs reais de 0215 e 0216: raio sempre 56.69px — fixo
    em 20mm pelo estilo de desenho, não depende do produto) — muito mais
    fiável que tentar inferir ppmm a partir de larguras de segmento ou das
    próprias linhas de cota (testado: as witness-lines verdes têm um
    prolongamento de leader que NÃO é proporcional ao valor, por isso dão
    um ppmm inconsistente se usadas por regressão).

    O eixo Y usa um mapeador dedicado (_build_tube4_y_mapper), diferente
    no topo e no fundo (geometrias diferentes, confirmado por inspecção):
    topo = regra cruzada por parede-mãe (depth de cada aba de topo segue a
    dimensão OPOSTA à sua própria parede, L ou W, nunca H); fundo = escala
    uniforme por W/W0 (padrão de autotravamento entrelaçado entre paredes
    vizinhas, não decomponível por zona sem distorcer o entrelaçamento,
    mas que nunca gera buraco/sobreposição ao seguir sempre W). Nunca
    depende de H em nenhum dos dois casos — ver docstring de
    _build_tube4_y_mapper para o histórico de bugs que isto corrige.
    """
    if not svg_text or L0 <= 0 or H0 <= 0:
        return svg_text

    sy = H / H0
    sw = W / W0 if W0 > 0 else 1.0

    mapx, sx_fallback = _build_tube4_x_mapper(svg_text, L0, W0, L, W)
    mapy = _build_tube4_y_mapper(svg_text, L0, W0, H0, L, W, H, mapx)

    def scale_tag_coords(tag_text):
        def get(attr):
            mm = re.search(r'\b%s="(-?[0-9]+(?:\.[0-9]+)?)"' % attr, tag_text)
            return float(mm.group(1)) if mm else None

        new_vals = {}
        for xa, ya in (('x1', 'y1'), ('x2', 'y2'), ('x', 'y'), ('cx', 'cy')):
            xv, yv = get(xa), get(ya)
            if xv is None or yv is None:
                continue
            new_vals[xa] = mapx(xv)
            new_vals[ya] = mapy(xv, yv)

        def repl_attr(m):
            attr, val = m.group(1), float(m.group(2))
            if attr in new_vals:
                val = new_vals[attr]
            elif attr == 'rx':
                val *= sx_fallback
            elif attr == 'ry':
                val *= sy
            elif attr == 'width':
                val *= sx_fallback
            elif attr == 'height':
                val *= sy
            return '%s="%g"' % (attr, val)
        return re.sub(
            r'\b(x1|y1|x2|y2|cx|cy|rx|ry|width|height|x|y)="(-?[0-9]+(?:\.[0-9]+)?)"',
            repl_attr, tag_text,
        )
    svg = re.sub(r'<(?:line|rect|circle|ellipse)\b[^>]*/?>', lambda m: scale_tag_coords(m.group(0)), svg_text)

    def scale_vb(m):
        parts = m.group(1).split()
        if len(parts) == 4:
            x0, y0 = float(parts[0]), float(parts[1])
            parts[0] = '%g' % mapx(x0)
            parts[1] = '%g' % mapy(x0, y0)
            parts[2] = '%g' % (float(parts[2]) * sx_fallback)
            parts[3] = '%g' % (float(parts[3]) * sy)
        return 'viewBox="%s"' % ' '.join(parts)
    svg = re.sub(r'viewBox="([^"]+)"', scale_vb, svg)

    def scale_matrix(m):
        vals = m.group(1).split()
        if len(vals) == 6:
            try:
                a, b, c, d, e, f = [float(v) for v in vals]
                return 'transform="matrix(%s)"' % ' '.join(
                    '%g' % v for v in [a, b, c, d, mapx(e), mapy(e, f)])
            except ValueError:
                pass
        return m.group(0)
    svg = re.sub(r'transform="matrix\(([^)]+)\)"', scale_matrix, svg)

    def scale_path(m):
        # Coordenadas ABSOLUTAS (M/L/T/início de S,Q,C/ponto final de A) usam
        # mapx (piecewise) em vez de sx_fallback — senão o ponto onde o path
        # (ex. arco de canto de aba) deveria coincidir com o fim de uma
        # <line> vizinha (já escalada por mapx) fica desalinhado quando
        # sx_fallback != factor da zona local, partindo a continuidade do
        # polígono: o DCEL deixa de conseguir fechar essa face e descarta-a
        # ("a aba desaparece" — bug confirmado nas abas de fundo não
        # rectangulares do FEFCO_0216/0215, que terminam num <path> de arco).
        # rx/ry (raio) e deltas relativos de curvas continuam a usar
        # sx_fallback/sy — são comprimentos, não posições, e mapx/mapy só
        # fazem sentido para posições absolutas. mapy depende do X do MESMO
        # ponto (profundidade de aba cruzada) — cur_x guarda o último X
        # absoluto visto, para usar como referência ao mapear o Y seguinte.
        d = m.group(1)
        out = []
        tokens = re.findall(
            r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
        i = 0
        cur_x = [0.0]
        while i < len(tokens):
            tok = tokens[i]
            if re.match(r'^[A-Za-z]$', tok):
                cmd = tok
                out.append(cmd)
                i += 1
                while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                    c_low = cmd.lower()
                    if c_low == 'h':
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                    elif c_low == 'v':
                        out.append('%g' % mapy(cur_x[0], float(tokens[i]))); i += 1
                    elif c_low in ('m', 'l', 't'):
                        xv = float(tokens[i]); cur_x[0] = xv
                        out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                            out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low in ('s', 'q'):
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low == 'c':
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low == 'a':
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1  # rx
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1  # ry
                        if i < len(tokens): out.append(tokens[i]); i += 1   # x-rotation
                        if i < len(tokens): out.append(tokens[i]); i += 1   # large-arc
                        if i < len(tokens): out.append(tokens[i]); i += 1   # sweep
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1  # x
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1  # y
                    elif c_low == 'z':
                        break
                    else:
                        out.append(tokens[i]); i += 1
            else:
                out.append(tok); i += 1
        return 'd="%s"' % ' '.join(out)
    svg = re.sub(r'\bd="([^"]+)"', scale_path, svg)

    def update_green_tspan(m):
        full_text = m.group(0)
        attrs = m.group(1)
        body = m.group(2)
        if 'rgb(0,128,0)' not in full_text:
            return full_text
        is_vert = bool(re.search(r'matrix\s*\(\s*0[\s,]', attrs))
        new_body = re.sub(
            r'<tspan([^>]*)>([0-9]+\.?[0-9]*)</tspan>',
            lambda tm: '<tspan%s>%s</tspan>' % (
                tm.group(1),
                _scale_dim_value(float(tm.group(2)), is_vert, L0, W0, H0, sx_fallback, sy, sw)
            ),
            body,
        )
        return '<text%s>%s</text>' % (attrs, new_body)
    svg = re.sub(r'<text(\b[^>]*)>(.*?)</text>', update_green_tspan, svg, flags=re.DOTALL)

    # Compensar coordenadas Y negativas — a profundidade da aba (regra
    # cruzada, depende de W) pode crescer o suficiente, em valores extremos
    # de W, para ultrapassar a margem superior original do desenho e sair
    # com y negativo (mesmo tratamento que o 0201, ver _scale_dieline_svg).
    all_y = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    min_y = min(all_y) if all_y else 0.0
    dy = -min_y if min_y < 0 else 0.0
    if dy:
        def shift_y(m):
            return '%s="%g"' % (m.group(1), float(m.group(2)) + dy)
        svg = re.sub(r'\b(y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', shift_y, svg)

        def shift_vb(m):
            parts = m.group(1).split()
            if len(parts) == 4:
                parts[1] = '%g' % (float(parts[1]) + dy)
            return 'viewBox="%s"' % ' '.join(parts)
        svg = re.sub(r'viewBox="([^"]+)"', shift_vb, svg)

        # As coordenadas Y absolutas dentro de <path d="..."> (arcos de
        # canto das abas) NÃO são tocadas pelo re.sub acima (y1/y2/y/cy só
        # casam atributos de tag, não valores dentro de d="...") — sem este
        # shift dedicado, o arco fica desalinhado (~dy px) do fim da <line>
        # adjacente já deslocada, partindo o polígono e fazendo o parser
        # descartar essa face (confirmado 2026-12-16, FEFCO_0216, W=350: é
        # este o motivo exacto de "as abas de baixo desaparecem"). Mesma
        # tokenização do scale_path, só a deslocar Y em vez de o mapear.
        def shift_path_y(m):
            d = m.group(1)
            tokens = re.findall(
                r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
            out = []
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                if re.match(r'^[A-Za-z]$', tok):
                    cmd = tok
                    out.append(cmd)
                    i += 1
                    c_low = cmd.lower()
                    while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                        if c_low == 'h':
                            out.append(tokens[i]); i += 1
                        elif c_low == 'v':
                            out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low in ('m', 'l', 't'):
                            out.append(tokens[i]); i += 1
                            if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low in ('s', 'q'):
                            for _ in range(2):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'c':
                            for _ in range(4):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'a':
                            for _ in range(5):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'z':
                            break
                        else:
                            out.append(tokens[i]); i += 1
                else:
                    out.append(tok); i += 1
            return 'd="%s"' % ' '.join(out)
        svg = re.sub(r'\bd="([^"]+)"', shift_path_y, svg)

    all_y_final = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    if all_y_final:
        new_height = max(all_y_final)

        def set_svg_height(m):
            return '%sheight="%g"' % (m.group(1), new_height)
        svg = re.sub(
            r'(<svg\b[^>]*?)\bheight="[0-9]+(?:\.[0-9]+)?"',
            set_svg_height, svg, count=1,
        )

    return svg


def _0422_scan(svg_text):
    """Varrimento de linhas estruturais (red/blue) + ppmm do SVG real de
    FEFCO_0422 (tabuleiro auto-lock de 1 peça, confirmado com o cliente).
    ppmm vem do raio do arco de canto (fixo em 3mm neste estilo de desenho
    — confirmado no SVG real do produto 48: raio 8.5px, e esse mesmo
    px/mm é reproduzido de forma independente pelos próprios rótulos
    verdes de cota em pelo menos 5 zonas distintas do desenho)."""
    def resolve_color(line_tag):
        if 'rgb(255,0,0)' in line_tag:
            return 'R'
        if 'rgb(0,0,255)' in line_tag:
            return 'B'
        return None

    segs = []
    for tag in re.findall(r'<line\b[^>]*/?>', svg_text):
        color = resolve_color(tag)
        if not color:
            continue
        attrs = dict(re.findall(r'([\w:-]+)="(-?[0-9]+(?:\.[0-9]+)?)"', tag))
        if 'x1' not in attrs:
            continue
        x1, y1 = float(attrs['x1']), float(attrs['y1'])
        x2, y2 = float(attrs['x2']), float(attrs['y2'])
        segs.append((color, x1, y1, x2, y2))

    ppmm = None
    m = re.search(r'<path\b[^>]*\bd="[^"]*[Aa]\s*([0-9]+(?:\.[0-9]+)?)[\s,]+([0-9]+(?:\.[0-9]+)?)', svg_text)
    if m:
        rx = float(m.group(1))
        if rx > 0:
            ppmm = rx / 3.0
    return segs, ppmm


def _0422_cluster(vals, min_gap=1.0):
    bps = sorted(set(round(v, 2) for v in vals))
    clustered = []
    for v in bps:
        if clustered and v - clustered[-1] < min_gap:
            continue
        clustered.append(v)
    return clustered


def _classify_0422_zone(width_mm, L0, W0, H0, tol=0.1):
    """Classifica um segmento do eixo X ou Y do FEFCO_0422 pela sua largura
    real (mm, via ppmm) contra a estrutura conhecida deste tipo (tabuleiro
    auto-lock de 1 peça): paredes = H (+/- pequena margem fixa de
    construção), lingueta de canto = fracção de H (0.57/0.42 no eixo X,
    0.37/0.33 no eixo Y — a lingueta tem um corte diagonal que a separa em
    2 segmentos com proporções fixas de H), base = zona central que
    depende de L+W (eixo X, o comprimento da parede comprida inclui a
    sobreposição da lingueta de topo/fundo) ou só de W (eixo Y, a largura
    dobrada da base). Confirmado por inspecção directa do SVG real do
    produto 48 (120x80x100mm) — todas as zonas batem certo com estas
    fórmulas dentro de ~0.1% de erro. Devolve (kind, fn) onde fn(L,W,H)
    calcula a nova largura em mm, ou (None, None) se a zona for uma folga
    fixa de corte/cola (nunca escala, como no 0201/tube4)."""
    candidates = [
        # rótulo combinado da lingueta de canto no eixo X: o SVG desenha UMA
        # única witness-line verde a abranger as 3 sub-zonas geométricas da
        # lingueta (bevel fixo 4mm + tab_57 + tab_42 = 103mm no produto de
        # referência) em vez de uma cota por sub-zona, e a mesma zona
        # fundida é usada para escalar a lingueta como bloco rígido (ver
        # _0422_merge_corner_segments) — por isso tem de ser reconhecida
        # ANTES de 'wall_x' (101mm), que cairia dentro da tolerância normal
        # de 103mm. NOTA: matematicamente 0.57+0.42==0.99, por isso esta
        # entrada teria o mesmo valor de referência que uma hipotética
        # 'corner_full_x' separada — mantém-se UMA só entrada (corner_lock_x)
        # para que a fusão em _0422_merge_corner_segments e a classificação
        # do rótulo verde cheguem sempre ao mesmo kind (bug corrigido nesta
        # versão: tê-las como 2 entradas distintas fazia a fusão falhar
        # porque o span fundido classificava como a OUTRA entrada).
        ('corner_lock_x', 4.0 + H0 * 0.57 + H0 * 0.42, lambda L, W, H: 4.0 + H * 0.57 + H * 0.42),
        ('wall_x', H0 + 1.0, lambda L, W, H: H + 1.0),
        ('wall_y', H0 - 2.0, lambda L, W, H: H - 2.0),
        ('tab_57', H0 * 0.57, lambda L, W, H: H * 0.57),
        ('tab_42', H0 * 0.42, lambda L, W, H: H * 0.42),
        ('tab_37', H0 * 0.37, lambda L, W, H: H * 0.37),
        ('tab_33', H0 * 0.33, lambda L, W, H: H * 0.33),
        ('corner_lock_y', 3.0 + H0 * 0.37 + H0 * 0.33, lambda L, W, H: 3.0 + H * 0.37 + H * 0.33),
        ('base_x', 2 * (L0 + W0 - 1), lambda L, W, H: 2 * (L + W - 1)),
        ('base_y', 2 * W0 + 3, lambda L, W, H: 2 * W + 3),
    ]
    best = None
    for name, ref, fn in candidates:
        if ref <= 0:
            continue
        if abs(width_mm - ref) <= max(ref * tol, 1.0):
            if best is None or abs(width_mm - ref) < abs(width_mm - best[1]):
                best = (name, ref, fn)
    if best is None:
        return None, None
    return best[0], best[2]


def _0422_merge_corner_segments(bps, ppmm, L0, W0, H0, merged_kind, sub_kinds):
    """Funde as sub-zonas consecutivas da lingueta de canto (bevel fixo +
    tab_A + tab_B) numa só fronteira ANTES de classificar — mesma técnica
    usada em _build_tube4_y_mapper para a zona de autotravamento (fundo):
    tratar a lingueta inteira como UMA peça rígida que escala por um único
    factor uniforme, em vez de decompor em sub-zonas independentes.

    Bug que isto corrige (confirmado por simulação com o SVG real do
    produto 48, L/W a ±15%): a lingueta tem um corte DIAGONAL (ver <path
    d="...A 8.5 8.5..."> nos cantos) que liga as suas 2 sub-zonas — ao
    escalar cada sub-zona pelo seu próprio factor (mesmo que ambos
    dependam só de H), a posição exacta do vértice onde a diagonal
    encontra a parede lateral desloca-se um pouco de forma diferente em X
    e em Y, o suficiente para que o parser DCEL (fullSharedEdge/adjacência
    por EPS=4) deixe de reconhecer a aresta verdadeira entre a lingueta e
    a sua parede-mãe e agarre, em vez disso, a parede lateral vizinha —
    partindo a árvore de dobras (abas saltam de parede, confirmado
    visualmente no /dieline). Fundir as sub-zonas garante que a lingueta
    inteira mantém as suas proporções internas EXACTAS (incluindo a
    diagonal), só a reposicionando/escalando como bloco.
    """
    # Classifica cada segmento bruto primeiro.
    raw = []
    for a, b in zip(bps, bps[1:]):
        width_mm = (b - a) / ppmm
        kind, fn = _classify_0422_zone(width_mm, L0, W0, H0)
        raw.append([a, b, kind, fn])

    # Expande cada zona em sub_kinds para incluir também os segmentos
    # 'fixed' (kind=None, folga pequena) imediatamente antes/depois dela,
    # desde que esse segmento fixo seja claramente pequeno (bevel de
    # construção, nunca a zona central da base) — depois funde tudo num só
    # bloco rígido que escala pela fórmula merged_kind (avaliada no span
    # total original, não na soma das sub-fórmulas).
    FIXED_MAX_MM = 10.0
    n = len(raw)
    merge_group = [False] * n
    # Encontra cada "ilha" de zonas consecutivas em sub_kinds, e funde com
    # ela só o segmento fixo imediatamente adjacente que fica do lado da
    # BORDA do desenho (índice 0 ou n-1) — nunca o fixo do lado interior,
    # que separa a lingueta de uma zona diferente (wall_x, base_x). Os
    # cantos desta caixa ficam sempre nas pontas da lista de fronteiras
    # (a lingueta é a peça mais exterior do desenho), por isso esta regra
    # simples (em vez de olhar para o kind do vizinho do vizinho) basta.
    i = 0
    while i < n:
        if raw[i][2] not in sub_kinds:
            i += 1
            continue
        j = i
        while j < n and raw[j][2] in sub_kinds:
            j += 1
        # ilha = índices [i, j). Funde o fixo em i-1 só se i-1 == 0 (início
        # absoluto do desenho); funde o fixo em j só se j == n-1 (fim
        # absoluto, ou seja, j é o último índice válido de raw).
        for k in range(i, j):
            merge_group[k] = True
        if i == 1 and raw[0][2] is None and (raw[0][1] - raw[0][0]) / ppmm <= FIXED_MAX_MM:
            merge_group[0] = True
        if j == n - 1 and raw[j][2] is None and (raw[j][1] - raw[j][0]) / ppmm <= FIXED_MAX_MM:
            merge_group[j] = True
        i = j

    out = []
    i = 0
    while i < n:
        if not merge_group[i]:
            out.append(tuple(raw[i]))
            i += 1
            continue
        j = i
        while j < n and merge_group[j]:
            j += 1
        a, b = raw[i][0], raw[j - 1][1]
        merged_width_mm = (b - a) / ppmm
        mkind, mfn = _classify_0422_zone(merged_width_mm, L0, W0, H0)
        if mkind == merged_kind:
            out.append((a, b, mkind, mfn))
        else:
            # não bateu com a fórmula do bloco fundido (span inesperado) —
            # mantém os segmentos originais em vez de arriscar um factor
            # errado para uma geometria que não reconhece.
            out.extend(tuple(r) for r in raw[i:j])
        i = j
    return out


def _build_0422_x_mapper(svg_text, L0, W0, H0, L, W, H):
    """Mapeador piecewise do eixo X do FEFCO_0422 — ver _classify_0422_zone
    e _scale_dieline_svg_0422. Só considera linhas VERTICAIS (x1==x2) como
    fronteiras de zona (as horizontais são do outro eixo; misturar os dois
    cria fronteiras falsas nos pontos médios onde um vinco/corte longo é
    desenhado em 2 troços, ex. x=1578.25 — confirmado bug nesta tentativa).

    A lingueta de canto (bevel+tab_57+tab_42) é fundida numa só zona rígida
    antes de escalar — ver _0422_merge_corner_segments."""
    segs, ppmm = _0422_scan(svg_text)
    sx_fallback = L / L0 if L0 else 1.0
    if ppmm is None:
        return (lambda x: x * sx_fallback), sx_fallback

    xs = [x1 for c, x1, y1, x2, y2 in segs if abs(x1 - x2) < 0.5]
    bps = _0422_cluster(xs)
    if len(bps) < 2:
        return (lambda x: x * sx_fallback), sx_fallback

    zones = _0422_merge_corner_segments(
        bps, ppmm, L0, W0, H0, 'corner_lock_x', ('tab_57', 'tab_42'))

    table = [(bps[0], bps[0])]
    cum_new = bps[0]
    for a, b, kind, fn in zones:
        width_mm = (b - a) / ppmm
        new_width_mm = fn(L, W, H) if fn else width_mm
        cum_new += new_width_mm * ppmm
        table.append((b, cum_new))

    first_old, first_new = table[0]
    last_old, last_new = table[-1]

    def mapper(x):
        if x < first_old:
            return x + (first_new - first_old)
        if x > last_old:
            return x + (last_new - last_old)
        for i in range(len(table) - 1):
            a_old, a_new = table[i]
            b_old, b_new = table[i + 1]
            if a_old <= x <= b_old:
                if b_old == a_old:
                    return a_new
                t = (x - a_old) / (b_old - a_old)
                return a_new + t * (b_new - a_new)
        return x

    return mapper, sx_fallback


def _build_0422_y_mapper(svg_text, L0, W0, H0, L, W, H):
    """Mapeador piecewise do eixo Y do FEFCO_0422 — ver _build_0422_x_mapper
    (mesma lógica, mas só considera linhas HORIZONTAIS como fronteiras, e
    funde a lingueta tab_37+tab_33 em vez de tab_57+tab_42)."""
    segs, ppmm = _0422_scan(svg_text)
    sy_fallback = H / H0 if H0 else 1.0
    if ppmm is None:
        return (lambda x, y: y * sy_fallback), sy_fallback

    ys = [y1 for c, x1, y1, x2, y2 in segs if abs(y1 - y2) < 0.5]
    bps = _0422_cluster(ys)
    if len(bps) < 2:
        return (lambda x, y: y * sy_fallback), sy_fallback

    zones = _0422_merge_corner_segments(
        bps, ppmm, L0, W0, H0, 'corner_lock_y', ('tab_37', 'tab_33'))

    table = [(bps[0], bps[0])]
    cum_new = bps[0]
    for a, b, kind, fn in zones:
        width_mm = (b - a) / ppmm
        new_width_mm = fn(L, W, H) if fn else width_mm
        cum_new += new_width_mm * ppmm
        table.append((b, cum_new))

    first_old, first_new = table[0]
    last_old, last_new = table[-1]

    def mapper(x, y):
        if y < first_old:
            return y + (first_new - first_old)
        if y > last_old:
            return y + (last_new - last_old)
        for i in range(len(table) - 1):
            a_old, a_new = table[i]
            b_old, b_new = table[i + 1]
            if a_old <= y <= b_old:
                if b_old == a_old:
                    return a_new
                t = (y - a_old) / (b_old - a_old)
                return a_new + t * (b_new - a_new)
        return y

    return mapper, sy_fallback


def _scale_dieline_svg_0422(svg_text, L0, W0, H0, L, W, H):
    """Escala o SVG do dieline para box_type FEFCO_0422 (tabuleiro
    auto-lock de 1 peça — confirmado com o cliente, 2026-12-18).

    O fallback _scale_dieline_svg_uniform (sx/sy globais) não serve aqui:
    confirmado pelo cliente que W não tinha nenhum efeito visual, L
    distorcia as abas, e H tinha efeito duvidoso — porque X mistura zonas
    de parede (H) com a zona central da base (L+W) e Y mistura zonas de
    parede (H), lingueta de canto (fracções de H) e a base dobrada (W),
    tudo sob um único factor global que só pode estar certo para UM
    desses casos de cada vez.

    Em vez disso usa mapeadores piecewise dedicados (_build_0422_x_mapper/
    _build_0422_y_mapper) que classificam cada zona entre vincos/cortes
    consecutivos pela sua largura real (mm, via ppmm derivado do raio do
    arco de canto — ver _0422_scan) contra as fórmulas conhecidas da
    estrutura deste tipo (ver _classify_0422_zone): cada zona escala pela
    SUA dimensão própria (H, L+W, ou W), mantendo as juntas alinhadas —
    mesma técnica do tubo 0215/0216 (_scale_dieline_svg_tube4), adaptada à
    estrutura própria do tabuleiro auto-lock.

    Mesma estrutura de aplicação que o tube4: <line>/<rect>/<circle> via
    scale_tag_coords, viewBox, transform="matrix(...)" e <path d="..."> via
    mapx/mapy; textos verdes actualizados com o valor real em mm; depois
    compensação de Y negativo e do atributo height do <svg> raiz, igual ao
    0201/tube4.
    """
    if not svg_text or L0 <= 0 or H0 <= 0 or W0 <= 0:
        return svg_text

    sy = H / H0
    sw = W / W0 if W0 > 0 else 1.0

    mapx, sx_fallback = _build_0422_x_mapper(svg_text, L0, W0, H0, L, W, H)
    mapy, sy_fallback = _build_0422_y_mapper(svg_text, L0, W0, H0, L, W, H)

    def scale_tag_coords(tag_text):
        def get(attr):
            mm = re.search(r'\b%s="(-?[0-9]+(?:\.[0-9]+)?)"' % attr, tag_text)
            return float(mm.group(1)) if mm else None

        new_vals = {}
        for xa, ya in (('x1', 'y1'), ('x2', 'y2'), ('x', 'y'), ('cx', 'cy')):
            xv, yv = get(xa), get(ya)
            if xv is None or yv is None:
                continue
            new_vals[xa] = mapx(xv)
            new_vals[ya] = mapy(xv, yv)

        def repl_attr(m):
            attr, val = m.group(1), float(m.group(2))
            if attr in new_vals:
                val = new_vals[attr]
            elif attr == 'rx':
                val *= sx_fallback
            elif attr == 'ry':
                val *= sy_fallback
            elif attr == 'width':
                val *= sx_fallback
            elif attr == 'height':
                val *= sy_fallback
            return '%s="%g"' % (attr, val)
        return re.sub(
            r'\b(x1|y1|x2|y2|cx|cy|rx|ry|width|height|x|y)="(-?[0-9]+(?:\.[0-9]+)?)"',
            repl_attr, tag_text,
        )
    svg = re.sub(r'<(?:line|rect|circle|ellipse)\b[^>]*/?>', lambda m: scale_tag_coords(m.group(0)), svg_text)

    def scale_vb(m):
        parts = m.group(1).split()
        if len(parts) == 4:
            x0, y0 = float(parts[0]), float(parts[1])
            parts[0] = '%g' % mapx(x0)
            parts[1] = '%g' % mapy(x0, y0)
            parts[2] = '%g' % (float(parts[2]) * sx_fallback)
            parts[3] = '%g' % (float(parts[3]) * sy_fallback)
        return 'viewBox="%s"' % ' '.join(parts)
    svg = re.sub(r'viewBox="([^"]+)"', scale_vb, svg)

    def scale_matrix(m):
        vals = m.group(1).split()
        if len(vals) == 6:
            try:
                a, b, c, d, e, f = [float(v) for v in vals]
                return 'transform="matrix(%s)"' % ' '.join(
                    '%g' % v for v in [a, b, c, d, mapx(e), mapy(e, f)])
            except ValueError:
                pass
        return m.group(0)
    svg = re.sub(r'transform="matrix\(([^)]+)\)"', scale_matrix, svg)

    def scale_path(m):
        d = m.group(1)
        out = []
        tokens = re.findall(
            r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
        i = 0
        cur_x = [0.0]
        while i < len(tokens):
            tok = tokens[i]
            if re.match(r'^[A-Za-z]$', tok):
                cmd = tok
                out.append(cmd)
                i += 1
                while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                    c_low = cmd.lower()
                    if c_low == 'h':
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                    elif c_low == 'v':
                        out.append('%g' % mapy(cur_x[0], float(tokens[i]))); i += 1
                    elif c_low in ('m', 'l', 't'):
                        xv = float(tokens[i]); cur_x[0] = xv
                        out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                            out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low in ('s', 'q'):
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy_fallback)); i += 1
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low == 'c':
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy_fallback)); i += 1
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1
                    elif c_low == 'a':
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1  # rx
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy_fallback)); i += 1  # ry
                        if i < len(tokens): out.append(tokens[i]); i += 1   # x-rotation
                        if i < len(tokens): out.append(tokens[i]); i += 1   # large-arc
                        if i < len(tokens): out.append(tokens[i]); i += 1   # sweep
                        if i < len(tokens):
                            xv = float(tokens[i]); cur_x[0] = xv
                            out.append('%g' % mapx(xv)); i += 1  # x
                        if i < len(tokens): out.append('%g' % mapy(xv, float(tokens[i]))); i += 1  # y
                    elif c_low == 'z':
                        break
                    else:
                        out.append(tokens[i]); i += 1
            else:
                out.append(tok); i += 1
        return 'd="%s"' % ' '.join(out)
    svg = re.sub(r'\bd="([^"]+)"', scale_path, svg)

    def update_green_tspan_0422(m):
        full_text = m.group(0)
        attrs = m.group(1)
        body = m.group(2)
        if 'rgb(0,128,0)' not in full_text:
            return full_text

        def repl_tspan(tm):
            orig = float(tm.group(2))
            # O valor original do rótulo verde É a largura real (mm) da
            # sua própria zona (confirmado por inspecção: rótulo "103.0"
            # == largura medida dessa zona via ppmm) — por isso classifica-
            # se directamente pela MESMA tabela usada para a geometria
            # (_classify_0422_zone), em vez da heurística genérica
            # _scale_dim_value (por proximidade a L0/W0/H0), que classifica
            # mal zonas como a lingueta de canto (103mm, perto de L0=120
            # dentro da tolerância de 15%, mas na verdade uma fracção de H).
            kind, fn = _classify_0422_zone(orig, L0, W0, H0)
            new_val = fn(L, W, H) if fn else orig
            if abs(new_val - round(new_val)) < 0.05:
                text = '%d.0' % round(new_val)
            else:
                text = '%.1f' % new_val
            return '<tspan%s>%s</tspan>' % (tm.group(1), text)

        new_body = re.sub(
            r'<tspan([^>]*)>([0-9]+\.?[0-9]*)</tspan>',
            repl_tspan,
            body,
        )
        return '<text%s>%s</text>' % (attrs, new_body)
    svg = re.sub(r'<text(\b[^>]*)>(.*?)</text>', update_green_tspan_0422, svg, flags=re.DOTALL)

    all_y = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    min_y = min(all_y) if all_y else 0.0
    dy = -min_y if min_y < 0 else 0.0
    if dy:
        def shift_y(m):
            return '%s="%g"' % (m.group(1), float(m.group(2)) + dy)
        svg = re.sub(r'\b(y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', shift_y, svg)

        def shift_vb(m):
            parts = m.group(1).split()
            if len(parts) == 4:
                parts[1] = '%g' % (float(parts[1]) + dy)
            return 'viewBox="%s"' % ' '.join(parts)
        svg = re.sub(r'viewBox="([^"]+)"', shift_vb, svg)

        def shift_path_y(m):
            d = m.group(1)
            tokens = re.findall(
                r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
            out = []
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                if re.match(r'^[A-Za-z]$', tok):
                    cmd = tok
                    out.append(cmd)
                    i += 1
                    c_low = cmd.lower()
                    while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                        if c_low == 'h':
                            out.append(tokens[i]); i += 1
                        elif c_low == 'v':
                            out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low in ('m', 'l', 't'):
                            out.append(tokens[i]); i += 1
                            if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low in ('s', 'q'):
                            for _ in range(2):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'c':
                            for _ in range(4):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'a':
                            for _ in range(5):
                                if i < len(tokens): out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append(tokens[i]); i += 1
                            if i < len(tokens):
                                out.append('%g' % (float(tokens[i]) + dy)); i += 1
                        elif c_low == 'z':
                            break
                        else:
                            out.append(tokens[i]); i += 1
                else:
                    out.append(tok); i += 1
            return 'd="%s"' % ' '.join(out)
        svg = re.sub(r'\bd="([^"]+)"', shift_path_y, svg)

    all_y_final = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    if all_y_final:
        new_height = max(all_y_final)

        def set_svg_height(m):
            return '%sheight="%g"' % (m.group(1), new_height)
        svg = re.sub(
            r'(<svg\b[^>]*?)\bheight="[0-9]+(?:\.[0-9]+)?"',
            set_svg_height, svg, count=1,
        )

    return svg


def _scale_dieline_svg_uniform(svg_text, L0, W0, H0, L, W, H):
    """Escala simples (sx/sy globais) para qualquer box_type que não seja o
    RSC — ver nota em _scale_dieline_svg sobre porque a lógica piecewise
    (pensada só para o layout de painéis do tubo RSC/FEFCO_0201) parte
    outros tipos de caixa (abas na posição errada, painéis colapsados).
    Aqui escala-se tudo uniformemente por eixo: não fica geometricamente
    perfeito (juntas/abas podem não alinhar ao pixel), mas nunca distorce
    nem colapsa painéis — é um fallback seguro até haver mapeadores
    dedicados por tipo FEFCO.
    """
    if not svg_text or L0 <= 0 or H0 <= 0 or W0 <= 0:
        return svg_text

    sx = L / L0
    sy = H / H0
    sw = W / W0

    def scale_tag_coords(tag_text):
        def repl_attr(m):
            attr, val = m.group(1), float(m.group(2))
            if attr in ('x1', 'x2', 'x', 'cx', 'rx', 'width'):
                val *= sx
            elif attr in ('y1', 'y2', 'y', 'cy', 'ry', 'height'):
                val *= sy
            return '%s="%g"' % (attr, val)
        return re.sub(
            r'\b(x1|y1|x2|y2|cx|cy|rx|ry|width|height|x|y)="(-?[0-9]+(?:\.[0-9]+)?)"',
            repl_attr, tag_text,
        )
    svg = re.sub(r'<(?:line|rect|circle|ellipse)\b[^>]*/?>', lambda m: scale_tag_coords(m.group(0)), svg_text)

    def scale_vb(m):
        parts = m.group(1).split()
        if len(parts) == 4:
            parts[0] = '%g' % (float(parts[0]) * sx)
            parts[1] = '%g' % (float(parts[1]) * sy)
            parts[2] = '%g' % (float(parts[2]) * sx)
            parts[3] = '%g' % (float(parts[3]) * sy)
        return 'viewBox="%s"' % ' '.join(parts)
    svg = re.sub(r'viewBox="([^"]+)"', scale_vb, svg)

    def scale_matrix(m):
        vals = m.group(1).split()
        if len(vals) == 6:
            try:
                a, b, c, d, e, f = [float(v) for v in vals]
                return 'transform="matrix(%s)"' % ' '.join(
                    '%g' % v for v in [a, b, c, d, e * sx, f * sy])
            except ValueError:
                pass
        return m.group(0)
    svg = re.sub(r'transform="matrix\(([^)]+)\)"', scale_matrix, svg)

    def scale_path(m):
        d = m.group(1)
        out = []
        tokens = re.findall(
            r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if re.match(r'^[A-Za-z]$', tok):
                cmd = tok
                out.append(cmd)
                i += 1
                while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                    c_low = cmd.lower()
                    if c_low == 'h':
                        out.append('%g' % (float(tokens[i]) * sx)); i += 1
                    elif c_low == 'v':
                        out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low in ('m', 'l', 't'):
                        out.append('%g' % (float(tokens[i]) * sx)); i += 1
                        if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                            out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low in ('s', 'q'):
                        out.append('%g' % (float(tokens[i]) * sx)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low == 'c':
                        for _ in range(3):
                            if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx)); i += 1
                            if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low == 'a':
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx)); i += 1  # rx
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1  # ry
                        if i < len(tokens): out.append(tokens[i]); i += 1   # x-rotation
                        if i < len(tokens): out.append(tokens[i]); i += 1   # large-arc
                        if i < len(tokens): out.append(tokens[i]); i += 1   # sweep
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx)); i += 1  # x
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1  # y
                    elif c_low == 'z':
                        break
                    else:
                        out.append(tokens[i]); i += 1
            else:
                out.append(tok); i += 1
        return 'd="%s"' % ' '.join(out)
    svg = re.sub(r'\bd="([^"]+)"', scale_path, svg)

    def update_green_tspan(m):
        full_text = m.group(0)
        attrs = m.group(1)
        body = m.group(2)
        if 'rgb(0,128,0)' not in full_text:
            return full_text
        is_vert = bool(re.search(r'matrix\s*\(\s*0[\s,]', attrs))
        new_body = re.sub(
            r'<tspan([^>]*)>([0-9]+\.?[0-9]*)</tspan>',
            lambda tm: '<tspan%s>%s</tspan>' % (
                tm.group(1),
                _scale_dim_value(float(tm.group(2)), is_vert, L0, W0, H0, sx, sy, sw)
            ),
            body,
        )
        return '<text%s>%s</text>' % (attrs, new_body)
    svg = re.sub(r'<text(\b[^>]*)>(.*?)</text>', update_green_tspan, svg, flags=re.DOTALL)

    return svg


def _scale_dieline_svg(svg_text, L0, W0, H0, L, W, H, box_type=None):
    """Escala o SVG do dieline de (L0,W0,H0) para (L,W,H).

    IMPORTANTE: a estratégia piecewise abaixo (mapeadores por eixo) só está
    validada para box_type == 'FEFCO_0201' (RSC) — ela assume um layout de
    painéis específico desse tipo (ver docstrings de _build_axis_mapper e
    _build_y_mapper: tubo front(L)|right(W)|back(L)|left(W) e exactamente 3
    zonas verticais aba-parede-aba). Para qualquer outro box_type, essas
    heurísticas classificam mal as zonas e distorcem/colapsam painéis que
    não existem nesse layout — por isso aqui despacha-se para um fallback
    de escala uniforme (_scale_dieline_svg_uniform) nesses casos.

    NOTA 2026-12-16: tentei duas vezes estender a técnica COMPLETA do 0201
    (eixo X e Y piecewise) a FEFCO_0200/0215/0216, assumindo que
    partilhavam o layout do tubo por usarem todos _rscAnimGroups no parser
    JS (dieline_parser.js) — ERRADO em ambas as tentativas. _rscAnimGroups
    só classifica animGroup (ordem de animação), não implica layout físico
    igual. Confirmado comparando os SVGs REAIS na BD "alltopack_clean": o
    0201 (produto 45) tem um desenho simples (tubo puro, 4 paredes, abas
    rectangulares) — mas o 0215 (produto 46) e o 0216 (produto 47) têm
    ficheiros SVG PRÓPRIOS e bem mais complexos (painel extra de fecho
    articulado, abas com cortes diagonais na base). CADA PRODUTO TEM O SEU
    PRÓPRIO SVG DESENHADO À MÃO — não há um SVG "canónico" por box_type a
    assumir; antes de incluir um box_type num destes dispatches, inspeccionar
    o SVG real do produto de referência (box_dieline_svg), nunca inferir do
    box_type ou do template JS.

    Dispatch actual:
    - FEFCO_0201: eixo X e Y piecewise completos (ver abaixo).
    - FEFCO_0215/FEFCO_0216: confirmado por inspecção que têm o mesmo tubo
      central de 4 paredes W|L|W|L ao longo de X que o 0201 — usa
      _scale_dieline_svg_tube4, com mapeadores dedicados de eixo X
      (_build_tube4_x_mapper) e eixo Y (_build_tube4_y_mapper, mesma regra
      cruzada de profundidade de aba do 0201: depende só de W, nunca de H).
    - FEFCO_0422: tabuleiro auto-lock de 1 peça (confirmado com o cliente,
      2026-12-18) — usa _scale_dieline_svg_0422, com mapeadores piecewise
      próprios (_build_0422_x_mapper/_build_0422_y_mapper) que classificam
      cada zona pela estrutura conhecida deste tipo (paredes=H, lingueta
      de canto=fracção de H, base=L+W ou W — ver _classify_0422_zone).
    - Todos os outros: _scale_dieline_svg_uniform (sx/sy globais).

    Estratégia (apenas para FEFCO_0201):
    - eixo X: o SVG planificado tem painéis de comprimento L e W lado a lado
      (ex. tubo RSC: front(L) | right(W) | back(L) | left(W), mais abas).
      Um factor global sx=L/L0 distorceria os painéis de largura W e
      desalinharia as juntas — por isso o eixo X usa um mapeador piecewise
      (_build_axis_mapper) que escala cada painel pelo seu próprio eixo
      (L ou W) e mantém as juntas coincidentes.
    - eixo Y: o SVG tem 3 zonas verticais — aba de topo, parede (altura H),
      aba de fundo. A parede (zona central) escala por sy=H/H0. A
      profundidade da aba (topo e fundo) NUNCA escala — fica sempre igual
      ao desenho original, qualquer que seja a parede (L ou W) que a
      sustenta — ver _build_y_mapper.
    - W não afecta a largura do SVG onde é L mas afecta os painéis W (eixo X,
      via mapeador) e a largura das abas nesses painéis (mesmo mapeador),
      e as cotas verdes que representam W são actualizadas pelo factor W/W0.

    Os textos verdes (<tspan> dentro de <text fill:rgb(0,128,0)>) são
    actualizados com os novos valores em mm.
    """
    if not svg_text or L0 <= 0 or H0 <= 0:
        return svg_text

    if box_type in ('FEFCO_0215', 'FEFCO_0216'):
        return _scale_dieline_svg_tube4(svg_text, L0, W0, H0, L, W, H)

    if box_type == 'FEFCO_0422':
        return _scale_dieline_svg_0422(svg_text, L0, W0, H0, L, W, H)

    if box_type != 'FEFCO_0201':
        return _scale_dieline_svg_uniform(svg_text, L0, W0, H0, L, W, H)

    sy = H / H0  # factor Y de fallback (height/rx, ver nota acima)
    sw = W / W0 if W0 > 0 else 1.0  # factor W (para cotas verdes de W)

    # Recolher todas as coordenadas X/Y existentes no SVG para construir os
    # mapeadores piecewise de cada eixo (painéis L vs W em X; aba vs parede em Y).
    x_coords = [float(v) for v in re.findall(r'\b(?:x1|x2|x|cx)="(-?[0-9]+(?:\.[0-9]+)?)"', svg_text)]
    mapx, sx_fallback, x_zones, x_ppmm = _build_axis_mapper(x_coords, L0, W0, L, W)
    y_coords = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg_text)]
    mapy = _build_y_mapper(y_coords, x_zones, x_ppmm, L0, W0, H0, L, W, H)

    # ── 1. Escalar atributos de coordenadas ──────────────────────────
    # O mapeamento de y depende do x do MESMO ponto (a profundidade de uma
    # aba depende de qual parede — L ou W — está por baixo dela).
    def scale_tag_coords(tag_text):
        pairs = [('x1', 'y1'), ('x2', 'y2'), ('x', 'y'), ('cx', 'cy')]
        attr_re = r'\b%s="(-?[0-9]+(?:\.[0-9]+)?)"'

        def get(attr):
            mm = re.search(attr_re % attr, tag_text)
            return float(mm.group(1)) if mm else None

        new_vals = {}
        for xa, ya in pairs:
            xv, yv = get(xa), get(ya)
            if xv is None or yv is None:
                continue
            new_vals[xa] = mapx(xv)
            new_vals[ya] = mapy(xv, yv)

        def repl_attr(m):
            attr = m.group(1)
            val = float(m.group(2))
            if attr in new_vals:
                val = new_vals[attr]
            elif attr == 'rx':
                val *= sx_fallback
            elif attr == 'ry':
                val *= sy
            elif attr == 'width':
                val *= sx_fallback
            elif attr == 'height':
                val *= sy
            return '%s="%g"' % (attr, val)

        return re.sub(
            r'\b(x1|y1|x2|y2|cx|cy|rx|ry|width|height|x|y)="(-?[0-9]+(?:\.[0-9]+)?)"',
            repl_attr,
            tag_text,
        )

    svg = re.sub(r'<(?:line|rect|circle|ellipse)\b[^>]*/?>', lambda m: scale_tag_coords(m.group(0)), svg_text)

    # viewBox — fallback simples (não é um ponto de painel específico)
    def scale_vb(m):
        parts = m.group(1).split()
        if len(parts) == 4:
            parts[0] = '%g' % mapx(float(parts[0]))
            parts[1] = '%g' % mapy(float(parts[0]), float(parts[1]))
            parts[2] = '%g' % (float(parts[2]) * sx_fallback)
            parts[3] = '%g' % (float(parts[3]) * sy)
        return 'viewBox="%s"' % ' '.join(parts)
    svg = re.sub(r'viewBox="([^"]+)"', scale_vb, svg)

    # transform="matrix(a b c d e f)" — escalar e (tx) e f (ty)
    def scale_matrix(m):
        vals = m.group(1).split()
        if len(vals) == 6:
            try:
                a, b, c, d, e, f = [float(v) for v in vals]
                new_e = mapx(e)
                new_f = mapy(e, f)
                return 'transform="matrix(%s)"' % ' '.join(
                    '%g' % v for v in [a, b, c, d, new_e, new_f])
            except ValueError:
                pass
        return m.group(0)
    svg = re.sub(r'transform="matrix\(([^)]+)\)"', scale_matrix, svg)

    # <path d="..."> — escalar comandos M, L, H, V, A, C, S, Q, T
    # (usa sx_fallback, não o mapeador piecewise: paths livres não se prestam
    # a segmentação por painel; mantém o comportamento anterior para eles)
    def scale_path(m):
        d = m.group(1)
        out = []
        tokens = re.findall(
            r'[MmLlHhVvAaZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?', d)
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if re.match(r'^[A-Za-z]$', tok):
                cmd = tok
                out.append(cmd)
                i += 1
                # consumir parâmetros numéricos seguintes
                while i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                    c_low = cmd.lower()
                    if c_low == 'h':
                        out.append('%g' % (float(tokens[i]) * sx_fallback))
                        i += 1
                    elif c_low == 'v':
                        out.append('%g' % (float(tokens[i]) * sy))
                        i += 1
                    elif c_low in ('m', 'l', 't'):
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens) and not re.match(r'^[A-Za-z]$', tokens[i]):
                            out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low in ('s', 'q'):
                        out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low == 'c':
                        for _ in range(3):
                            if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1
                            if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1
                    elif c_low == 'a':
                        # rx ry x-rot large-arc sweep dx dy
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1  # rx
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1  # ry
                        if i < len(tokens): out.append(tokens[i]); i += 1   # x-rotation
                        if i < len(tokens): out.append(tokens[i]); i += 1   # large-arc
                        if i < len(tokens): out.append(tokens[i]); i += 1   # sweep
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sx_fallback)); i += 1  # x
                        if i < len(tokens): out.append('%g' % (float(tokens[i]) * sy)); i += 1  # y
                    elif c_low == 'z':
                        break
                    else:
                        out.append(tokens[i]); i += 1
            else:
                out.append(tok); i += 1
        return 'd="%s"' % ' '.join(out)

    svg = re.sub(r'\bd="([^"]+)"', scale_path, svg)

    # ── 2. Actualizar textos verdes com valores correctos em mm ─────
    # Os textos verdes são dimensões cotadas. Cada <tspan> tem um valor
    # numérico em px (= mm na escala original). Após scaling, o valor
    # real em mm é: valor_original * factor_correcto.
    # O factor correcto é determinado pelo transform do <text>:
    #   - matrix(0,-1,...) ou matrix(0,1,...) → eixo vertical → sy ou sw
    #   - matrix(1,0,...) → eixo horizontal → sx ou sw
    # Não sabemos se é L, W ou H sem contexto, mas a heurística é:
    #   vertical transform → H (sy)
    #   horizontal transform → L ou W
    # Para horizontal: se o valor original ≈ W0 → sw; se ≈ L0 → sx;
    # caso contrário → sx (default).

    def update_green_tspan(m):
        full_text = m.group(0)
        attrs = m.group(1)
        body  = m.group(2)
        # só processar textos verdes
        if 'rgb(0,128,0)' not in full_text:
            return full_text
        is_vert = bool(re.search(r'matrix\s*\(\s*0[\s,]', attrs))

        new_body = re.sub(
            r'<tspan([^>]*)>([0-9]+\.?[0-9]*)</tspan>',
            lambda tm: '<tspan%s>%s</tspan>' % (
                tm.group(1),
                _scale_dim_value(float(tm.group(2)), is_vert, L0, W0, H0, sx_fallback, sy, sw)
            ),
            body,
        )
        return '<text%s>%s</text>' % (attrs, new_body)

    svg = re.sub(r'<text(\b[^>]*)>(.*?)</text>', update_green_tspan, svg, flags=re.DOTALL)

    # ── 3. Compensar coordenadas Y negativas ────────────────────────
    # As abas sob parede L e sob parede W agora escalam por factores
    # diferentes (sw vs sl) e já não partilham necessariamente a mesma
    # linha externa — a aba mais profunda pode ultrapassar a margem
    # original do desenho e sair com y negativo. Desloca todo o SVG para
    # baixo o suficiente para repor a menor coordenada Y dentro da área
    # visível (um deslocamento global de origem: não distorce proporções,
    # só reposiciona o desenho — a moldura externa pode ficar ligeiramente
    # irregular, aceite como trade-off pelo utilizador).
    all_y = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    min_y = min(all_y) if all_y else 0.0
    dy = -min_y if min_y < 0 else 0.0
    if dy:
        def shift_y(m):
            return '%s="%g"' % (m.group(1), float(m.group(2)) + dy)
        svg = re.sub(r'\b(y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', shift_y, svg)

        def shift_vb(m):
            parts = m.group(1).split()
            if len(parts) == 4:
                parts[1] = '%g' % (float(parts[1]) + dy)
            return 'viewBox="%s"' % ' '.join(parts)
        svg = re.sub(r'viewBox="([^"]+)"', shift_vb, svg)

    # O atributo height do <svg> raiz nunca reflectiu o conteúdo real (nem
    # antes desta correcção) — recalcula-o a partir do max_y real das
    # coordenadas já transformadas (+ dy do shift acima), para a moldura
    # visível não cortar nenhuma aba.
    all_y_final = [float(v) for v in re.findall(r'\b(?:y1|y2|y|cy)="(-?[0-9]+(?:\.[0-9]+)?)"', svg)]
    if all_y_final:
        new_height = max(all_y_final)

        def set_svg_height(m):
            return '%sheight="%g"' % (m.group(1), new_height)
        svg = re.sub(
            r'(<svg\b[^>]*?)\bheight="[0-9]+(?:\.[0-9]+)?"',
            set_svg_height, svg, count=1,
        )

    return svg


def _scale_dim_value(orig, is_vert, L0, W0, H0, sx, sy, sw):
    """Determina o factor correcto para um valor de cota verde e devolve string."""
    tol = 0.15
    if is_vert:
        if abs(orig - H0) < max(H0 * tol, 5):
            factor = sy
        elif abs(orig - W0) < max(W0 * tol, 5):
            factor = sw
        else:
            factor = sy
    else:
        if abs(orig - L0) < max(L0 * tol, 5):
            factor = sx
        elif abs(orig - W0) < max(W0 * tol, 5):
            factor = sw
        else:
            factor = sx
    new_val = orig * factor
    if abs(new_val - round(new_val)) < 0.05:
        return '%d.0' % round(new_val)
    return '%.1f' % new_val


class PackagingController(http.Controller):

    def _category_card(self, rec, ih):
        tagline = html2plaintext(rec.website_description or '').strip()
        return {
            'id': rec.id,
            'name': rec.name,
            'has_image': bool(rec.image_1920),
            'tagline': tagline.splitlines()[0] if tagline else '',
            'has_children': bool(rec.child_id),
            'url': '/produtos/%s' % ih._slug(rec) if rec.child_id else '/shop?category=%d' % rec.id,
        }

    @http.route(['/produtos', '/packaging'], type='http', auth='public', website=True)
    def packaging_index(self, **kwargs):
        recs = request.env['product.public.category'].sudo().search(
            [('parent_id', '=', False)],
            order='sequence, name',
        )
        ih = request.env['ir.http']
        categories = [self._category_card(rec, ih) for rec in recs]
        return request.render('alltoppack_website.packaging_index', {'categories': categories})

    @http.route('/produtos/<path:slug>', type='http', auth='public', website=True)
    def packaging_category(self, slug, **kwargs):
        # extract id from slug (format: name-ID)
        try:
            cat_id = int(slug.rsplit('-', 1)[-1])
        except (ValueError, IndexError):
            return request.not_found()
        cat = request.env['product.public.category'].sudo().browse(cat_id)
        if not cat.exists():
            return request.not_found()
        ih = request.env['ir.http']
        if cat.child_id:
            children = [self._category_card(c, ih) for c in cat.child_id.sorted('sequence')]
            return request.render('alltoppack_website.packaging_subcategory', {
                'parent': cat,
                'categories': children,
            })
        return request.redirect('/shop?category=%d' % cat.id)


class DielineController(http.Controller):

    def _dieline_values(self, product_id):
        """Contexto partilhado pelas páginas /dieline e /personalizar.

        O SVG-dieline é SEMPRE o attachment do produto (box_dieline_svg).
        box_type (FEFCO code) é passado ao engine para que o TemplateMapper
        correcto seja aplicado na construção da árvore de dobras.
        """
        values = {
            'product': None,
            'box_type': 'GENERIC',
            'box_l': 0,
            'box_w': 0,
            'box_h': 0,
            'dieline_svg_url': '',
            'product_variant_id': 0,
            'product_price': 0.0,
            'order_artwork_json': '{}',
            'readonly_mode': False,
        }
        if product_id:
            try:
                product = request.env['product.template'].sudo().browse(int(product_id))
            except (ValueError, TypeError):
                product = None
            if product and product.exists():
                values['product'] = product
                values['box_type'] = product.box_type or 'GENERIC'
                values['box_l'] = int(product.box_l) if product.box_l else 0
                values['box_w'] = int(product.box_w) if product.box_w else 0
                values['box_h'] = int(product.box_h) if product.box_h else 0
                values['product_variant_id'] = product.product_variant_ids[0].id if product.product_variant_ids else 0
                values['product_price'] = product.list_price
                if product.box_dieline_svg:
                    values['dieline_svg_url'] = '/dieline/svg/%d' % product.id
        return values

    @http.route('/dieline', type='http', auth='public', website=True)
    def dieline_page(self, product_id=None, **kwargs):
        """Página do configurador 3D (completo, com sidebar de opções)."""
        return request.render('alltoppack_website.dieline_page', self._dieline_values(product_id))

    @http.route('/personalizar', type='http', auth='public', website=True)
    def personalizar_page(self, product_id=None, **kwargs):
        """Página "Vamos dar forma à sua marca" — layout do Figma com os steps
        Formato / Material e Impressão / O seu Design / Quantidade, e a
        "Vista 3D" a mostrar apenas a janela do configurador (sem a sidebar
        de opções da página /dieline)."""
        return request.render('alltoppack_website.personalizar_page', self._dieline_values(product_id))

    @http.route('/dieline/svg/<int:product_id>', type='http', auth='public', website=True)
    def dieline_svg(self, product_id, **kwargs):
        """Serve o SVG-dieline anotado guardado no attachment do produto."""
        product = request.env['product.template'].sudo().browse(product_id)
        if not product.exists() or not product.box_dieline_svg:
            return request.not_found()
        try:
            data = base64.b64decode(product.box_dieline_svg)
        except (ValueError, TypeError):
            return request.not_found()
        return request.make_response(data, headers=[
            ('Content-Type', 'image/svg+xml'),
            ('Content-Length', str(len(data))),
            ('Cache-Control', 'no-cache'),
        ])

    @http.route('/dieline/svg/scaled', type='json', auth='public', methods=['POST'])
    def dieline_svg_scaled(self, product_id, box_l, box_w, box_h, **kwargs):
        """Devolve o SVG do dieline escalado para L/W/H pedidos, para o
        configurador 3D reconstruir o modelo ao vivo quando o utilizador
        muda as medidas (ver dieline_engine.js: rebuild())."""
        product = request.env['product.template'].sudo().browse(int(product_id))
        if not product.exists() or not product.box_dieline_svg:
            return {'error': 'not_found'}
        try:
            raw = base64.b64decode(product.box_dieline_svg).decode('utf-8')
        except (ValueError, TypeError):
            return {'error': 'not_found'}

        L0, W0, H0 = product._atp_dims()
        try:
            L, W, H = float(box_l), float(box_w), float(box_h)
        except (TypeError, ValueError):
            return {'error': 'invalid_dims'}
        if L <= 0 or W <= 0 or H <= 0:
            return {'error': 'invalid_dims'}

        svg_text = raw
        if L0 and W0 and H0 and (L != L0 or W != W0 or H != H0):
            svg_text = _scale_dieline_svg(raw, L0, W0, H0, L, W, H, box_type=product.box_type)
        return {'svg': svg_text}

    @http.route('/dieline/artwork/save', type='json', auth='user', methods=['POST'])
    def save_artwork(self, product_id, artwork, **kwargs):
        """Guarda o artwork JSON {face_key: data_url} no produto."""
        product = request.env['product.template'].sudo().browse(int(product_id))
        if not product.exists():
            return {'ok': False, 'error': 'Produto não encontrado'}
        product.box_artwork = json.dumps(artwork)
        return {'ok': True}

    @http.route('/dieline/artwork/load', type='http', auth='public', website=True)
    def load_artwork(self, product_id, **kwargs):
        """Devolve o artwork JSON guardado no produto."""
        product = request.env['product.template'].sudo().browse(int(product_id))
        if not product.exists():
            return request.make_response('{}', headers=[('Content-Type', 'application/json')])
        return request.make_response(product.box_artwork or '{}',
            headers=[('Content-Type', 'application/json')])

    # ── Dieline na Sale Order ────────────────────────────────────────

    @http.route('/dieline/order/save', type='json', auth='public', methods=['POST'])
    def save_order_dieline(self, product_id, box_type, box_l, box_w, box_h,
                           artwork_json, svg_front=None, svg_back=None,
                           order_line_id=None, **kwargs):
        """Guarda (ou actualiza) a configuração de dieline para uma linha de encomenda.

        Devolve o ID do registo sale.order.dieline criado/actualizado.
        """
        env = request.env['sale.order.dieline'].sudo()

        L = float(box_l or 0)
        W = float(box_w or 0)
        H = float(box_h or 0)

        # Gerar SVG escalado a partir do SVG original do produto
        scaled_svg_b64 = False
        pid = int(product_id) if product_id else 0
        if pid and L > 0 and H > 0:
            product = request.env['product.template'].sudo().browse(pid)
            if product.exists() and product.box_dieline_svg:
                try:
                    raw = base64.b64decode(product.box_dieline_svg)
                    svg_text = raw.decode('utf-8', errors='replace')
                    pL, pW, pH = product._atp_dims()
                    L0 = pL or L
                    W0 = pW or W
                    H0 = pH or H
                    scaled = _scale_dieline_svg(svg_text, L0, W0, H0, L, W, H, box_type=product.box_type)
                    scaled_svg_b64 = base64.b64encode(scaled.encode('utf-8')).decode('ascii')
                except Exception:
                    pass

        vals = {
            'product_id':   pid or False,
            'box_type':     box_type or '',
            'box_l':        L,
            'box_w':        W,
            'box_h':        H,
            'artwork_json': artwork_json or '{}',
            'svg_front':    svg_front or '',
            'svg_back':     svg_back or '',
        }
        if scaled_svg_b64:
            vals['dieline_svg'] = scaled_svg_b64
            vals['dieline_svg_fname'] = 'dieline_scaled.svg'

        if order_line_id:
            try:
                line = request.env['sale.order.line'].sudo().browse(int(order_line_id))
                if line.exists():
                    vals['order_line_id'] = line.id
            except (ValueError, TypeError):
                pass

        rec = env.create(vals)
        return {'ok': True, 'dieline_config_id': rec.id}

    @http.route('/dieline/order/preview/<int:config_id>', type='http', auth='public', website=True)
    def order_dieline_preview(self, config_id, **kw):
        """Página de preview do dieline de uma encomenda (read-only)."""
        rec = request.env['sale.order.dieline'].sudo().browse(config_id)
        if not rec.exists():
            return request.not_found()
        # Usar SVG escalado da order se existir, senão o original do produto
        if rec.dieline_svg:
            svg_url = '/dieline/order/svg/%d' % rec.id
        elif rec.product_id:
            svg_url = '/dieline/svg/%d' % rec.product_id.id
        else:
            svg_url = ''
        values = {
            'product': rec.product_id or None,
            'box_type': rec.box_type or 'GENERIC',
            'box_l': int(rec.box_l),
            'box_w': int(rec.box_w),
            'box_h': int(rec.box_h),
            'dieline_svg_url': svg_url,
            'product_variant_id': 0,
            'product_price': 0.0,
            'order_artwork_json': Markup(rec.artwork_json or '{}'),
            'readonly_mode': True,
        }
        return request.render('alltoppack_website.dieline_page', values)

    @http.route('/dieline/order/svg/<int:config_id>', type='http', auth='user', website=True)
    def order_dieline_svg(self, config_id, **kwargs):
        """Serve o SVG do dieline guardado na configuração da encomenda."""
        rec = request.env['sale.order.dieline'].sudo().browse(config_id)
        if not rec.exists() or not rec.dieline_svg:
            return request.not_found()
        try:
            data = base64.b64decode(rec.dieline_svg)
        except (ValueError, TypeError):
            return request.not_found()
        fname = 'dieline_%d.svg' % config_id
        return request.make_response(data, headers=[
            ('Content-Type', 'image/svg+xml; charset=utf-8'),
            ('Content-Disposition', 'attachment; filename="%s"' % fname),
            ('Content-Length', str(len(data))),
            ('Cache-Control', 'no-cache'),
        ])

    def _build_order_dieline_svg(self, rec, side):
        """Constrói o SVG escalado com todos os logos + cotas injectados para uma encomenda."""
        svg_text = None
        if rec.dieline_svg:
            try:
                svg_text = base64.b64decode(rec.dieline_svg).decode('utf-8', errors='replace')
            except Exception:
                pass
        if not svg_text and rec.product_id and rec.product_id.box_dieline_svg:
            try:
                raw_bytes = base64.b64decode(rec.product_id.box_dieline_svg)
                for enc in ('utf-8', 'utf-16', 'latin-1'):
                    try:
                        raw = raw_bytes.decode(enc)
                        break
                    except Exception:
                        raw = None
                raw = raw or raw_bytes.decode('utf-8', errors='replace')
                prod = rec.product_id
                pL, pW, pH = prod._atp_dims()
                L0 = pL or rec.box_l
                W0 = pW or rec.box_w
                H0 = pH or rec.box_h
                if (rec.box_l != L0 or rec.box_h != H0) and L0 and H0:
                    svg_text = _scale_dieline_svg(raw, L0, W0, H0, rec.box_l, rec.box_w, rec.box_h, box_type=prod.box_type)
                else:
                    svg_text = raw
            except Exception:
                pass
        if not svg_text:
            return None

        try:
            artwork = json.loads(rec.artwork_json or '{}')
            prefix = '__logo__' if side == 'front' else '__logo_back__'
            side_artwork = {k: v for k, v in artwork.items() if k.startswith(prefix)}
            # side='back' = Exterior (fisicamente o verso da folha) — espelhar
            # horizontalmente para ficar igual à orientação do editor Logo2D
            # (ver isMirrored/mirrorSvgX em dieline_logo2d.js).
            svg_text = _inject_logos_into_svg(
                svg_text, side_artwork, rec.product_id, rec, mirror=(side == 'back'))
        except Exception:
            pass

        return svg_text

    @http.route('/dieline/order/<int:config_id>/svg/<string:side>', type='http', auth='public')
    def order_dieline_svg_side(self, config_id, side, **kwargs):
        """Serve o SVG escalado com todos os logos + cotas injectados."""
        if side not in ('front', 'back'):
            return request.not_found()
        rec = request.env['sale.order.dieline'].sudo().browse(config_id)
        if not rec.exists():
            return request.not_found()

        svg_text = self._build_order_dieline_svg(rec, side)
        if not svg_text:
            return request.not_found()

        fname = 'dieline_%s_%d.svg' % (side, config_id)
        return request.make_response(svg_text.encode('utf-8'), headers=[
            ('Content-Type', 'image/svg+xml; charset=utf-8'),
            ('Content-Disposition', 'attachment; filename="%s"' % fname),
            ('Cache-Control', 'no-cache'),
        ])

    @http.route('/dieline/order/<int:config_id>/pdf/<string:side>', type='http', auth='public')
    def order_dieline_pdf_side(self, config_id, side, **kwargs):
        """Serve o dieline (com logos + cotas) convertido para PDF."""
        if side not in ('front', 'back'):
            return request.not_found()
        rec = request.env['sale.order.dieline'].sudo().browse(config_id)
        if not rec.exists():
            return request.not_found()

        svg_text = self._build_order_dieline_svg(rec, side)
        if not svg_text:
            return request.not_found()

        try:
            pdf_data = _svg_to_pdf_bytes(svg_text)
        except Exception:
            return request.not_found()

        try:
            artwork = json.loads(rec.artwork_json or '{}')
            prefix = '__logo__' if side == 'front' else '__logo_back__'
            logos = []
            for key, lg in artwork.items():
                if not key.startswith(prefix) or not lg or not lg.get('dataUrl'):
                    continue
                size_mm = float(lg.get('sizeMM', 0) or 0)
                aspect = float(lg.get('aspect', 1) or 1)
                if size_mm <= 0:
                    continue
                logos.append({
                    'dataUrl': lg['dataUrl'],
                    'widthMM': size_mm,
                    'heightMM': size_mm * aspect,
                    'label': lg.get('panelKey') or key,
                })
            logos_pdf = _logos_real_size_pdf_bytes(logos)
            pdf_data = _append_pdf_page(pdf_data, logos_pdf)
        except Exception:
            pass

        fname = 'dieline_%s_%d.pdf' % (side, config_id)
        return request.make_response(pdf_data, headers=[
            ('Content-Type', 'application/pdf'),
            ('Content-Disposition', 'attachment; filename="%s"' % fname),
            ('Content-Length', str(len(pdf_data))),
            ('Cache-Control', 'no-cache'),
        ])

    # ── Galeria de logos do cliente ──────────────────────────────────

    @http.route('/dieline/logo/upload', type='json', auth='user', methods=['POST'])
    def logo_upload(self, name, data_url, **kwargs):
        """Guarda um logo como attachment do parceiro actual."""
        partner = request.env.user.partner_id
        if not partner:
            return {'ok': False}
        # data_url = "data:image/png;base64,AAAA..."
        try:
            header, b64data = data_url.split(',', 1)
            mimetype = header.split(';')[0].replace('data:', '') or 'image/png'
            image_data = base64.b64decode(b64data)
        except Exception:
            return {'ok': False, 'error': 'data_url inválido'}

        logo = request.env['atp.partner.logo'].sudo().create({
            'partner_id': partner.id,
            'name': name or 'logo',
            'image': base64.b64encode(image_data).decode('ascii'),
            'image_fname': name or 'logo.png',
            'mimetype': mimetype,
        })
        return {'ok': True, 'id': logo.id, 'name': logo.name}

    @http.route('/dieline/logo/list', type='json', auth='user', methods=['POST'])
    def logo_list(self, **kwargs):
        """Devolve a lista de logos guardados pelo parceiro actual."""
        partner = request.env.user.partner_id
        if not partner:
            return []
        logos = request.env['atp.partner.logo'].sudo().search(
            [('partner_id', '=', partner.id)], order='create_date desc')
        result = []
        for lg in logos:
            data_url = ''
            if lg.image:
                mime = lg.mimetype or 'image/png'
                data_url = 'data:%s;base64,%s' % (mime, lg.image.decode('ascii') if isinstance(lg.image, bytes) else lg.image)
            result.append({'id': lg.id, 'name': lg.name, 'dataUrl': data_url})
        return result

    @http.route('/dieline/logo/delete', type='json', auth='user', methods=['POST'])
    def logo_delete(self, logo_id, **kwargs):
        """Remove um logo da galeria do parceiro."""
        partner = request.env.user.partner_id
        logo = request.env['atp.partner.logo'].sudo().browse(int(logo_id))
        if logo.exists() and logo.partner_id.id == partner.id:
            logo.unlink()
            return {'ok': True}
        return {'ok': False}


def _logo_dataurl_to_svg_element(data_url, x, y, w, h, rot_attr=''):
    """Constrói o elemento SVG que desenha o logo na posição/tamanho dados.

    Para logos SVG (data:image/svg+xml), o conteúdo é inlinado como <svg>
    aninhado em vez de <image href="data:image/svg+xml;...">: o motor
    Qt WebKit usado pelo wkhtmltopdf não renderiza SVG-dentro-de-SVG
    referenciado via data URI em <image> (sai em branco no PDF), mas
    processa normalmente SVG nativo inline.
    Para logos raster (PNG/JPEG), <image href="data:..."> funciona bem
    (neste SVG servido diretamente ao browser). NOTA: no caminho do PDF
    (_svg_to_pdf_bytes), estes <image> raster são removidos do SVG e
    substituídos por <img> HTML sobrepostos — ver
    _extract_raster_images_to_overlays — porque o wkhtmltopdf não
    renderiza <image> nem <foreignObject><img> com data URIs grandes
    dentro de um <svg>.
    """
    if data_url.startswith('data:image/svg+xml'):
        try:
            header, b64_data = data_url.split(',', 1)
            inner_svg = base64.b64decode(b64_data).decode('utf-8', errors='replace')
            inner_tag_m = re.search(r'<svg\b[^>]*>', inner_svg)
            inner_tag = inner_tag_m.group(0) if inner_tag_m else ''
            vb_m = re.search(r'viewBox="([^"]+)"', inner_tag)
            if vb_m:
                view_box = vb_m.group(1)
            else:
                iw_m = re.search(r'\bwidth="([\d.]+)"', inner_tag)
                ih_m = re.search(r'\bheight="([\d.]+)"', inner_tag)
                view_box = '0 0 %s %s' % (
                    iw_m.group(1) if iw_m else '100',
                    ih_m.group(1) if ih_m else '100',
                )
            m = re.match(r'.*?<svg\b[^>]*>(.*)</svg>\s*$', inner_svg, re.DOTALL)
            inner_content = m.group(1) if m else inner_svg
            return '<svg x="%g" y="%g" width="%g" height="%g" viewBox="%s" preserveAspectRatio="xMidYMid meet"%s>%s</svg>' % (
                x, y, w, h, view_box, rot_attr, inner_content)
        except Exception:
            pass  # fallback para <image> abaixo se o parsing falhar

    return '<image href="%s" x="%g" y="%g" width="%g" height="%g"%s preserveAspectRatio="xMidYMid meet"/>' % (
        data_url, x, y, w, h, rot_attr)


def _inject_logos_into_svg(svg_text, artwork, prod, rec, mirror=False):
    """Injeta todos os logos do artwork_json no SVG escalado, com cotas em mm.

    `mirror=True` (lado Exterior / 'back'): espelha horizontalmente todo o
    desenho de fundo + posições dos logos — fisicamente corresponde a virar
    a folha ao contrário, igual ao que o editor Logo2D já faz (ver
    isMirrored/mirrorSvgX em dieline_logo2d.js). A IMAGEM de cada logo
    recebe uma contra-transformação para continuar legível (não espelhada).
    """
    import math, re

    if not artwork and not mirror:
        return svg_text

    # Escala entre o SVG original do produto e o SVG desta encomenda
    pL, _pW, pH = prod._atp_dims() if prod else (0.0, 0.0, 0.0)
    sx = (rec.box_l / pL) if pL else 1.0
    sy = (rec.box_h / pH) if pH else 1.0

    # Ler viewBox/width do SVG para saber o viewBox original (para escalar dielineX/Y)
    # O SVG pode ter width/height em px — usamos o viewBox se disponível
    vb_scale_x, vb_scale_y = 1.0, 1.0
    svg_w = 0.0
    m_vb = re.search(r'viewBox=["\']([^"\']+)["\']', svg_text)
    m_w  = re.search(r'<svg[^>]+width=["\']([0-9.]+)["\']', svg_text)
    m_h  = re.search(r'<svg[^>]+height=["\']([0-9.]+)["\']', svg_text)
    if m_w:
        try:
            svg_w = float(m_w.group(1))
        except Exception:
            svg_w = 0.0
    if m_vb and m_w and m_h:
        try:
            vb = [float(v) for v in m_vb.group(1).split()]
            svg_w, svg_h = float(m_w.group(1)), float(m_h.group(1))
            if vb[2] and vb[3]:
                vb_scale_x = svg_w / vb[2]
                vb_scale_y = svg_h / vb[3]
        except Exception:
            pass

    def _mirror_x(x):
        return (svg_w - x) if (mirror and svg_w > 0) else x

    # Densidade px/mm real do SVG (coordenadas já escaladas para o tamanho da
    # encomenda) — usada para que o texto/seta das cotas tenha sempre o mesmo
    # tamanho FÍSICO (mm) legível, em vez de um nº fixo de "px" que fica
    # minúsculo em caixas grandes (ex.: 12px numa tela de ~9900px de largura
    # é ilegível mesmo com zoom, porque o zoom amplia tudo proporcionalmente).
    px_per_mm = (m_w and float(m_w.group(1)) / rec.box_l) if (m_w and rec.box_l) else 1.0
    if not px_per_mm or px_per_mm <= 0:
        px_per_mm = 1.0
    DIM_FONT_MM = 1.8   # altura do texto da cota, em mm reais
    dim_font_px = DIM_FONT_MM * px_per_mm
    dim_offset_px = dim_font_px * 1.3   # offset perpendicular da etiqueta
    dim_arrow_px = dim_font_px * 0.65   # tamanho da seta

    def dim_line_svg(x1, y1, x2, y2, label_mm):
        dx, dy = x2 - x1, y2 - y1
        length = math.sqrt(dx * dx + dy * dy)
        if length < 2:
            return ''
        ux, uy = dx / length, dy / length
        # offset perpendicular para a etiqueta
        px, py = -uy * dim_offset_px, ux * dim_offset_px
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        ar = dim_arrow_px
        ax1 = x2 - ar * ux + ar * 0.35 * uy
        ay1 = y2 - ar * uy - ar * 0.35 * ux
        ax2 = x2 - ar * ux - ar * 0.35 * uy
        ay2 = y2 - ar * uy + ar * 0.35 * ux
        stroke = '#0d9488'
        lbl = '%g mm' % round(label_mm, 1)
        lbl_w = max(dim_font_px * 4.3, len(lbl) * dim_font_px * 0.58)
        lbl_h = dim_font_px * 1.5
        return (
            '<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="%s" stroke-width="%g" stroke-dasharray="%g %g"/>'
            '<polygon points="%g,%g %g,%g %g,%g" fill="%s"/>'
            '<rect x="%g" y="%g" width="%g" height="%g" fill="white" fill-opacity="0.9"/>'
            '<text x="%g" y="%g" font-size="%g" font-weight="bold" font-family="Arial,sans-serif" '
            'fill="%s" text-anchor="middle" dominant-baseline="middle">%s</text>'
        ) % (
            x1, y1, x2, y2, stroke, max(1.5, dim_font_px * 0.12), dim_font_px * 0.4, dim_font_px * 0.25,
            x2, y2, ax1, ay1, ax2, ay2, stroke,
            mx + px - lbl_w / 2, my + py - lbl_h / 2, lbl_w, lbl_h,
            mx + px, my + py, dim_font_px, stroke, lbl,
        )

    # Pré-calcular o bbox escalado (SVG-px desta encomenda) de cada logo,
    # para que as cotas entre logos vizinhos parem no logo mais próximo em
    # vez de atravessarem até ao extremo da caixa/painel.
    def _scale_pt(v, is_x):
        return float(v) * (sx * vb_scale_x if is_x else sy * vb_scale_y)

    all_bboxes = []
    for logo in artwork.values():
        pd = logo.get('posDims') if logo else None
        bb = pd.get('bbox') if pd else None
        if not bb:
            continue
        bx_min, bx_max = _scale_pt(bb['minX'], True), _scale_pt(bb['maxX'], True)
        if mirror and svg_w > 0:
            bx_min, bx_max = _mirror_x(bx_max), _mirror_x(bx_min)
        all_bboxes.append({
            'minX': bx_min, 'maxX': bx_max,
            'minY': _scale_pt(bb['minY'], False), 'maxY': _scale_pt(bb['maxY'], False),
        })

    EPS = 1  # px mínimo de sobreposição para considerar "mesma banda"

    def _clamp_ext_to_neighbors(b_minx, b_maxx, b_miny, b_maxy, e_minx, e_maxx, e_miny, e_maxy):
        """Para cada direção, se outro logo bbox estiver no caminho (mesma
        banda perpendicular, entre este logo e o extremo actual), aproxima
        o extremo dessa direcção à borda mais próxima do logo vizinho.
        Devolve também, por direcção, se o extremo bateu num logo vizinho
        (True) ou se chegou ao limite real da caixa/painel (False) — usado
        para não desenhar a mesma cota partilhada duas vezes (uma por cada
        um dos dois logos adjacentes)."""
        hit_min_x = hit_max_x = hit_min_y = hit_max_y = False
        for ob in all_bboxes:
            if ob['minX'] == b_minx and ob['maxX'] == b_maxx and ob['minY'] == b_miny and ob['maxY'] == b_maxy:
                continue  # é o próprio logo
            overlap_v = min(ob['maxY'], b_maxy) - max(ob['minY'], b_miny) > EPS
            overlap_h = min(ob['maxX'], b_maxx) - max(ob['minX'], b_minx) > EPS
            if overlap_v:
                # Vizinho à esquerda: a sua borda direita fica entre e_minx e o logo
                if ob['maxX'] <= b_minx and ob['maxX'] > e_minx:
                    e_minx = ob['maxX']
                    hit_min_x = True
                # Vizinho à direita
                if ob['minX'] >= b_maxx and ob['minX'] < e_maxx:
                    e_maxx = ob['minX']
                    hit_max_x = True
            if overlap_h:
                if ob['maxY'] <= b_miny and ob['maxY'] > e_miny:
                    e_miny = ob['maxY']
                    hit_min_y = True
                if ob['minY'] >= b_maxy and ob['minY'] < e_maxy:
                    e_maxy = ob['minY']
                    hit_max_y = True
        return e_minx, e_maxx, e_miny, e_maxy, hit_min_x, hit_max_x, hit_min_y, hit_max_y

    inject = []
    for _logo_key, logo in artwork.items():
        if not logo or not logo.get('dataUrl'):
            continue

        data_url = logo['dataUrl']
        size_mm  = float(logo.get('sizeMM', 80))
        rot      = float(logo.get('rot', 0))
        aspect   = float(logo.get('aspect', 1)) or 1

        # Coordenadas centro do logo no SVG escalado da encomenda
        # Preferência: dielineX/Y (em px do SVG original) × escala do produto
        dx0 = logo.get('dielineX')
        dy0 = logo.get('dielineY')
        svgW0 = logo.get('svgW')  # largura em px no SVG original
        svgH0 = logo.get('svgH')  # altura em px no SVG original

        if dx0 is None or dy0 is None:
            continue  # sem coordenadas, não é possível injectar

        lx = _mirror_x(float(dx0) * sx * vb_scale_x)
        ly = float(dy0) * sy * vb_scale_y

        # Dimensões em px no SVG escalado
        if svgW0 and svgH0:
            lw = float(svgW0) * sx * vb_scale_x
            lh = float(svgH0) * sy * vb_scale_y
        else:
            # fallback: estimar a partir de sizeMM e escala
            # PPM ≈ svgW / (prod.box_l + prod.box_w * 2 + ...) — não conhecido aqui
            # Usar sx/sy como proxy (1 mm ≈ sx px)
            lw = size_mm * sx
            lh = size_mm * aspect * sy

        rot_attr = ''
        if rot:
            # Espelho horizontal inverte o sentido de rotação (como ver um
            # relógio ao espelho) — negar o ângulo para a imagem do logo
            # continuar a rodar no mesmo sentido visual que no editor 2D.
            rot_draw = -rot if mirror else rot
            rot_attr = ' transform="rotate(%g %g %g)"' % (rot_draw, lx, ly)

        img_x, img_y = lx - lw / 2, ly - lh / 2
        img_tag = _logo_dataurl_to_svg_element(data_url, img_x, img_y, lw, lh, rot_attr)
        inject.append(img_tag)

        # Cotas de POSIÇÃO (distância do logo às bordas do painel) — as mesmas
        # que aparecem no 2D logo. Coords vêm em SVG-px do original → escalar.
        pd = logo.get('posDims')
        if pd and pd.get('bbox') and pd.get('ext'):
            bb = pd['bbox']
            ex = pd['ext']

            def _sx(v):
                return float(v) * sx * vb_scale_x

            def _sy(v):
                return float(v) * sy * vb_scale_y

            b_minx, b_maxx = _sx(bb['minX']), _sx(bb['maxX'])
            b_miny, b_maxy = _sy(bb['minY']), _sy(bb['maxY'])
            e_minx0, e_maxx0 = _sx(ex['minX']), _sx(ex['maxX'])
            e_miny0, e_maxy0 = _sy(ex['minY']), _sy(ex['maxY'])
            if mirror and svg_w > 0:
                # Espelhar X troca qual era o mínimo/máximo (min_novo = W - max_antigo)
                b_minx, b_maxx = _mirror_x(b_maxx), _mirror_x(b_minx)
                e_minx0, e_maxx0 = _mirror_x(e_maxx0), _mirror_x(e_minx0)
            # Se outro logo estiver no caminho (mesma banda), a cota pára na
            # borda desse logo em vez de atravessar até ao extremo da caixa —
            # evita duas cotas sobrepostas quando há vários logos em fila.
            (e_minx, e_maxx, e_miny, e_maxy,
             hit_min_x, hit_max_x, hit_min_y, hit_max_y) = _clamp_ext_to_neighbors(
                b_minx, b_maxx, b_miny, b_maxy, e_minx0, e_maxx0, e_miny0, e_maxy0)
            mid_x = (b_minx + b_maxx) / 2.0
            mid_y = (b_miny + b_maxy) / 2.0

            # px-finais por mm (constante para este logo): derivado da relação
            # conhecida entre o valor em mm já gravado (pd.get(...), calculado
            # no browser com geo.unit) e a distância em px ANTES do clamp aos
            # vizinhos — assim não é preciso conhecer geo.unit aqui, e o
            # resultado é exacto (não uma aproximação proporcional).
            # mirror troca qual label (left/right) corresponde a qual lado,
            # já que min/max em X foram trocados acima.
            pd_left, pd_right = (pd.get('right', 0), pd.get('left', 0)) if mirror else (pd.get('left', 0), pd.get('right', 0))
            px_per_mm = None
            for _lbl, _dist in ((pd_left, b_minx - e_minx0),
                                 (pd_right, e_maxx0 - b_maxx),
                                 (pd.get('top', 0), b_miny - e_miny0),
                                 (pd.get('bottom', 0), e_maxy0 - b_maxy)):
                if _lbl and _lbl > 1 and _dist > 1:
                    px_per_mm = _dist / _lbl
                    break

            def _mm(dist_px):
                return (dist_px / px_per_mm) if px_per_mm else 0

            # seta aponta para o logo (do extremo/logo vizinho até à borda do logo).
            # Left/top desenham-se sempre; right/bottom só quando NÃO batem num
            # logo vizinho — quando batem, essa mesma cota (distância igual)
            # já é desenhada como "left"/"top" pelo logo do outro lado, por
            # isso omite-se aqui para não duplicar a linha/valor.
            inject.append(dim_line_svg(e_minx, mid_y, b_minx, mid_y, _mm(b_minx - e_minx)))
            if not hit_max_x:
                inject.append(dim_line_svg(e_maxx, mid_y, b_maxx, mid_y, _mm(e_maxx - b_maxx)))
            inject.append(dim_line_svg(mid_x, e_miny, mid_x, b_miny, _mm(b_miny - e_miny)))
            if not hit_max_y:
                inject.append(dim_line_svg(mid_x, e_maxy, mid_x, b_maxy, _mm(e_maxy - b_maxy)))

    svg_text = svg_text.rstrip()

    # Separar <svg ...> (head) do conteúdo (body) e do fecho </svg>, para
    # poder envolver só o BODY original (dieline de fundo) num <g> espelhado
    # quando mirror=True — os logos/cotas injetados (`inject`) já têm as
    # suas próprias coordenadas pré-calculadas em espaço espelhado (ver
    # _mirror_x), por isso entram FORA desse <g>, senão seriam espelhados
    # uma segunda vez.
    m_open = re.search(r'<svg\b[^>]*>', svg_text)
    if mirror and svg_w > 0 and m_open:
        head = svg_text[:m_open.end()]
        body = svg_text[m_open.end():]
        if body.endswith('</svg>'):
            body = body[:-6]
        body = '<g transform="translate(%g,0) scale(-1,1)">%s</g>' % (svg_w, body)
    else:
        head = svg_text[:m_open.end()] if m_open else ''
        body = svg_text[m_open.end():] if m_open else svg_text
        if body.endswith('</svg>'):
            body = body[:-6]

    block = ('\n' + '\n'.join(inject)) if inject else ''
    return head + body + block + '\n</svg>'


class AtpWebsiteSale(WebsiteSale):
    """Associa o dieline_config_id à order line após add-to-cart."""

    @http.route()
    def cart_update(self, product_id, add_qty=1, set_qty=0, **kwargs):
        result = super().cart_update(
            product_id=product_id, add_qty=add_qty, set_qty=set_qty, **kwargs)

        dieline_config_id = kwargs.get('dieline_config_id')
        if dieline_config_id:
            try:
                config = request.env['sale.order.dieline'].sudo().browse(
                    int(dieline_config_id))
                if config.exists() and not config.order_line_id:
                    order = request.website.sale_get_order()
                    if order:
                        line = order.order_line.filtered(
                            lambda l: l.product_id.id == int(product_id)
                        ).sorted('id', reverse=True)[:1]
                        if line:
                            config.order_line_id = line.id
            except (ValueError, TypeError):
                pass

        return result


# Validação simples de formato de email, sem caracteres de controlo/quebra
# de linha (usada antes de qualquer envio de mail.mail ou pesquisa SQL).
ATP_EMAIL_RE = re.compile(r'^[^\s]+@[^\s]+\.[^\s]+$')

# Versão mais restrita (sem '%'/'_') para pesquisas com '=ilike', onde esses
# caracteres seriam interpretados como wildcards SQL (ex: /seguir-encomenda).
ATP_EMAIL_SAFE_ILIKE_RE = re.compile(r'^[^\s@%_]+@[^\s@%_]+\.[^\s@%_]+$')


# ── Setores (conteúdo fixo — ver CLAUDE.md / plano Fase 6) ──────────────
ATP_SECTORS = [
    {
        'slug': 'e-commerce',
        'name': 'E-commerce',
        'image': '/alltoppack_website/static/src/img/home/sector-ecommerce.jpg',
        'tagline': 'Da primeira encomenda ao próximo unboxing.',
        'description': (
            'Embalagens pensadas para proteger durante o transporte e '
            'surpreender no momento do unboxing, fortalecendo a relação '
            'com o seu cliente final.'
        ),
    },
    {
        'slug': 'comercio-e-retalho',
        'name': 'Comércio e retalho',
        'image': '/alltoppack_website/static/src/img/home/sector-retalho.jpg',
        'tagline': 'Embalagens que levam a sua marca mais longe.',
        'description': (
            'Soluções de embalagem e apresentação para loja física e '
            'online, com identidade visual consistente em cada ponto de '
            'contacto com o cliente.'
        ),
    },
    {
        'slug': 'restauracao',
        'name': 'Restauração',
        'image': '/alltoppack_website/static/src/img/home/sector-restauracao.jpg',
        'tagline': 'Boas apresentações, dentro e fora de portas.',
        'description': (
            'Embalagens para consumo no local e para entrega, resistentes '
            'e práticas, sem comprometer a apresentação do seu produto.'
        ),
    },
    {
        'slug': 'industria',
        'name': 'Indústria',
        'tagline': 'Proteção robusta para o seu processo produtivo.',
        'description': (
            'Embalagens e materiais de proteção pensados para o volume e '
            'as exigências do dia a dia industrial.'
        ),
    },
    {
        'slug': 'escritorios',
        'name': 'Escritórios',
        'tagline': 'Organização e expedição para o seu espaço de trabalho.',
        'description': (
            'Caixas e consumíveis para arquivar, organizar e enviar tudo o '
            'que o seu escritório precisa.'
        ),
    },
    {
        'slug': 'mudancas-e-obras',
        'name': 'Mudanças e Obras',
        'tagline': 'Caixas reforçadas para cada etapa da mudança.',
        'description': (
            'Soluções resistentes para embalar, transportar e proteger '
            'bens em mudanças e obras.'
        ),
    },
    {
        'slug': 'arquivo-e-arrumacao',
        'name': 'Arquivo e Arrumação',
        'tagline': 'Espaço arrumado, documentos protegidos.',
        'description': (
            'Caixas de arquivo e soluções de arrumação para manter tudo '
            'acessível e em segurança.'
        ),
    },
    {
        'slug': 'saude',
        'name': 'Saúde',
        'tagline': 'Proteção e higiene em cada envio.',
        'description': (
            'Embalagens adequadas ao transporte e armazenamento de '
            'produtos do setor da saúde.'
        ),
    },
    {
        'slug': 'textil',
        'name': 'Têxtil',
        'tagline': 'Da confeção à entrega, sem perder a apresentação.',
        'description': (
            'Sacos, caixas e proteção pensados para peças têxteis, da loja '
            'ao cliente final.'
        ),
    },
    {
        'slug': 'expedicao-e-transportes',
        'name': 'Expedição e Transportes',
        'tagline': 'Cada envio, pronto para seguir viagem.',
        'description': (
            'Embalagens e fitas pensadas para expedição eficiente e '
            'transporte seguro.'
        ),
    },
    {
        'slug': 'eventos',
        'name': 'Eventos',
        'tagline': 'Do planeamento à logística, tudo bem embalado.',
        'description': (
            'Soluções práticas para transportar, organizar e apresentar '
            'material em eventos.'
        ),
    },
    {
        'slug': 'presentes-e-ofertas',
        'name': 'Presentes e Ofertas',
        'tagline': 'Embalagens com o toque certo para cada oferta.',
        'description': (
            'Caixas e sacos pensados para valorizar presentes e ofertas, '
            'com a apresentação que merecem.'
        ),
    },
    {
        'slug': 'pascoa',
        'name': 'Páscoa',
        'tagline': 'Embalagens especiais para a época da Páscoa.',
        'description': (
            'Soluções sazonais para presentear e embalar com espírito de '
            'Páscoa.'
        ),
    },
    {
        'slug': 'natal',
        'name': 'Natal',
        'tagline': 'Embalagens especiais para a época natalícia.',
        'description': (
            'Soluções sazonais para presentear e embalar com espírito '
            'natalício.'
        ),
    },
]


class SupportController(http.Controller):
    """Rotas de apoio, conta e páginas institucionais (Fase 6 do redesign)."""

    @http.route('/apoio', type='http', auth='public', website=True, methods=['GET', 'POST'])
    def support_page(self, **kwargs):
        sent = False
        error = None
        if http.request.httprequest.method == 'POST':
            name = (kwargs.get('name') or '').strip()[:140]
            email = (kwargs.get('email') or '').strip()[:140]
            message = (kwargs.get('message') or '').strip()[:5000]
            if not name or not email or not message:
                error = 'Preencha todos os campos.'
            elif not ATP_EMAIL_RE.match(email):
                error = 'Indique um email válido.'
            else:
                self._send_support_email(
                    subject='Apoio ao cliente — %s' % name,
                    name=name, email=email, message=message,
                )
                sent = True
        return request.render('alltoppack_website.support_page', {
            'sent': sent, 'error': error,
        })

    @http.route('/grandes-contas', type='http', auth='public', website=True, methods=['GET', 'POST'])
    def big_accounts_page(self, **kwargs):
        sent = False
        error = None
        if http.request.httprequest.method == 'POST':
            name = (kwargs.get('name') or '').strip()[:140]
            company = (kwargs.get('company') or '').strip()[:140]
            email = (kwargs.get('email') or '').strip()[:140]
            phone = (kwargs.get('phone') or '').strip()[:60]
            message = (kwargs.get('message') or '').strip()[:5000]
            if not name or not email or not message:
                error = 'Preencha todos os campos obrigatórios.'
            elif not ATP_EMAIL_RE.match(email):
                error = 'Indique um email válido.'
            else:
                self._send_support_email(
                    subject='Grandes contas — %s (%s)' % (name, company or 's/ empresa'),
                    name=name, email=email, message=message,
                    extra={'Empresa': company, 'Telefone': phone},
                )
                sent = True
        return request.render('alltoppack_website.big_accounts_page', {
            'sent': sent, 'error': error,
        })

    def _send_support_email(self, subject, name, email, message, extra=None):
        company = request.env.company
        to_email = company.email or request.env['ir.config_parameter'].sudo().get_param(
            'alltoppack_website.support_email', 'info@all2pack.pt')

        lines = [
            '<p><strong>Nome:</strong> %s</p>' % html_escape(name),
            '<p><strong>Email:</strong> %s</p>' % html_escape(email),
        ]
        for label, value in (extra or {}).items():
            if value:
                lines.append('<p><strong>%s:</strong> %s</p>' % (
                    html_escape(label), html_escape(value)))
        lines.append('<p><strong>Mensagem:</strong><br/>%s</p>' % html_escape(message).replace('\n', '<br/>'))

        request.env['mail.mail'].sudo().create({
            'subject': subject,
            'body_html': Markup(''.join(lines)),
            'email_from': company.email or request.env['mail.message']._get_default_from(),
            'email_to': to_email,
            'reply_to': email,
        }).send()

    @http.route('/seguir-encomenda', type='http', auth='public', website=True, methods=['GET', 'POST'])
    def track_order_page(self, **kwargs):
        order = None
        error = None
        order_ref = (kwargs.get('order_ref') or '').strip()[:60]
        order_email = (kwargs.get('email') or '').strip()[:140].lower()
        if http.request.httprequest.method == 'POST' and order_ref and order_email:
            if not ATP_EMAIL_SAFE_ILIKE_RE.match(order_email):
                error = 'Indique um email válido.'
            else:
                order = request.env['sale.order'].sudo().search([
                    ('name', '=', order_ref),
                    '|', ('partner_id.email', '=ilike', order_email),
                         ('partner_invoice_id.email', '=ilike', order_email),
                ], limit=1)
                if not order:
                    error = 'Não encontrámos nenhuma encomenda com estes dados.'
        return request.render('alltoppack_website.track_order_page', {
            'order': order, 'error': error,
            'order_ref': order_ref, 'order_email': order_email,
        })

    @http.route('/faq', type='http', auth='public', website=True)
    def faq_page(self, **kwargs):
        return request.render('alltoppack_website.faq_page', {})

    @http.route('/setores', type='http', auth='public', website=True)
    def sectors_index(self, **kwargs):
        return request.render('alltoppack_website.sectors_index', {
            'sectors': ATP_SECTORS,
        })

    @http.route('/setores/<string:slug>', type='http', auth='public', website=True)
    def sector_page(self, slug, **kwargs):
        sector = next((s for s in ATP_SECTORS if s['slug'] == slug), None)
        if not sector:
            return request.not_found()
        return request.render('alltoppack_website.sector_page', {
            'sector': sector,
        })

    @http.route('/embalagens-personalizadas', type='http', auth='public', website=True)
    def custom_packaging_page(self, **kwargs):
        products = request.env['product.template'].sudo().search([
            ('is_published', '=', True),
            ('box_dieline_svg', '!=', False),
        ], limit=8)
        return request.render('alltoppack_website.custom_packaging_page', {
            'products': products,
        })

    @http.route('/solucoes-ecologicas', type='http', auth='public', website=True)
    def eco_solutions_page(self, **kwargs):
        return request.render('alltoppack_website.eco_solutions_page', {})

    @http.route('/guia-medidas', type='http', auth='public', website=True)
    def size_guide_page(self, **kwargs):
        return request.render('alltoppack_website.size_guide_page', {})

    @http.route('/devolucoes', type='http', auth='public', website=True)
    def returns_page(self, **kwargs):
        return request.render('alltoppack_website.returns_page', {})

    @http.route('/privacy', type='http', auth='public', website=True)
    def privacy_page(self, **kwargs):
        return request.render('alltoppack_website.privacy_page', {})

    @http.route('/termos-e-condicoes', type='http', auth='public', website=True)
    def terms_page(self, **kwargs):
        return request.render('alltoppack_website.terms_page', {})

    @http.route('/campanhas', type='http', auth='public', website=True)
    def campaigns_page(self, **kwargs):
        return request.render('alltoppack_website.campaigns_page', {})

    @http.route('/sobre', type='http', auth='public', website=True)
    def about_page(self, **kwargs):
        return request.render('alltoppack_website.about_page', {})
