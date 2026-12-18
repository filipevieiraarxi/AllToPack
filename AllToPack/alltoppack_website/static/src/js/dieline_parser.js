/* ================================================================
   AllToPack — dieline_parser.js   (v9 — DCEL + TemplateMapper por tipo FEFCO)

   Pipeline:
     SVG (Format B) + Type
      ↓ parseColoredLines   — extrai segmentos por cor de <line>/<path>
      ↓ buildGraph          — snap adaptativo de vértices + T-junctions
      ↓ buildHalfEdges      — construção DCEL
      ↓ findFaces           — extracção de faces planas
      ↓ filterFaces         — remove face exterior + slivers + fantasmas
      ↓ assignKeys          — panel_0…panel_N ordenado por área
      ↓ buildFoldTree       — BFS via twins DCEL, isFoldEdge de linhas azuis
      ↓ TemplateMapper      — enriquece nodes com foldSign + animGroup por tipo FEFCO
      ↓ reorderPanelKeys    — renumera panel_N em BFS order (panel_0 = root)

   Formato SVG:
     <g id="root_group">
       rgb(255,0,0) = cut (exterior/contorno)
       rgb(0,0,255) = fold (vincos)
       rgb(0,128,0) = dimensões (IGNORAR)
     </g>

   Output:
   {
     meta, unit, rootKey, type,
     nodes: [{
       key, id, parentKey|null, angle,
       points: [{x,y}, ...],
       edge: {x1,y1,x2,y2}|null,
       isFoldEdge: bool,
       foldSign: -1|1,
       animGroup: number,
     }]
   }
   ================================================================ */
(function (root) {
    'use strict';

    /* ── constantes ── */
    var ARC_STEPS = 8;
    var SLIVER_RATIO = 0.0008;

    /* ── utilitários ── */
    function hypot(dx, dy) { return Math.sqrt(dx * dx + dy * dy); }

    function polySignedArea(pts) {
        var a = 0;
        for (var i = 0; i < pts.length; i++) {
            var p = pts[i], q = pts[(i + 1) % pts.length];
            a += p.x * q.y - q.x * p.y;
        }
        return a / 2;
    }

    function polyArea(pts) { return Math.abs(polySignedArea(pts)); }

    function bbox(pts) {
        var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        for (var i = 0; i < pts.length; i++) {
            if (pts[i].x < x0) x0 = pts[i].x;
            if (pts[i].y < y0) y0 = pts[i].y;
            if (pts[i].x > x1) x1 = pts[i].x;
            if (pts[i].y > y1) y1 = pts[i].y;
        }
        return { x0: x0, y0: y0, x1: x1, y1: y1, w: x1 - x0, h: y1 - y0 };
    }

    function polyCentroid(pts) {
        var sx = 0, sy = 0;
        for (var i = 0; i < pts.length; i++) { sx += pts[i].x; sy += pts[i].y; }
        return { x: sx / pts.length, y: sy / pts.length };
    }

    /* ── 1. parseColoredLines ──────────────────────────────────── */
    function parseColoredLines(doc) {
        var red = [], blue = [];
        var root_group = doc.getElementById('root_group');
        if (!root_group) throw new Error('SVG sem #root_group');

        var children = root_group.children;
        for (var i = 0; i < children.length; i++) {
            var el = children[i];
            var style = el.getAttribute('style') || '';
            var isRed  = style.indexOf('rgb(255,0,0)') >= 0;
            var isBlue = style.indexOf('rgb(0,0,255)') >= 0;
            if (!isRed && !isBlue) continue;

            var tag = el.tagName.toLowerCase();
            var segs = [];

            if (tag === 'line') {
                var x1 = parseFloat(el.getAttribute('x1') || 0);
                var y1 = parseFloat(el.getAttribute('y1') || 0);
                var x2 = parseFloat(el.getAttribute('x2') || 0);
                var y2 = parseFloat(el.getAttribute('y2') || 0);
                if (hypot(x2 - x1, y2 - y1) > 1e-4) segs.push({ x1: x1, y1: y1, x2: x2, y2: y2 });
            } else if (tag === 'path') {
                segs = pathToSegments(el.getAttribute('d') || '');
            }

            for (var s = 0; s < segs.length; s++) {
                (isBlue ? blue : red).push(segs[s]);
            }
        }
        return { red: red, blue: blue };
    }

    function pathToSegments(d) {
        var segs = [];
        var tokens = d.match(/[MmAaLlHhVvZzCcSsQqTt]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?/g);
        if (!tokens) return segs;

        var i = 0, cx = 0, cy = 0, startX = 0, startY = 0;
        function nextNum() { return parseFloat(tokens[i++]); }

        while (i < tokens.length) {
            var cmd = tokens[i++];
            if (cmd === 'M' || cmd === 'm') {
                var abs = cmd === 'M';
                var nx = abs ? nextNum() : cx + nextNum();
                var ny = abs ? nextNum() : cy + nextNum();
                cx = nx; cy = ny; startX = cx; startY = cy;
                while (i < tokens.length && !isNaN(parseFloat(tokens[i]))) {
                    var lx = abs ? nextNum() : cx + nextNum();
                    var ly = abs ? nextNum() : cy + nextNum();
                    if (hypot(lx - cx, ly - cy) > 1e-4) segs.push({ x1: cx, y1: cy, x2: lx, y2: ly });
                    cx = lx; cy = ly;
                }
            } else if (cmd === 'L' || cmd === 'l') {
                var abs2 = cmd === 'L';
                while (i < tokens.length && !isNaN(parseFloat(tokens[i]))) {
                    var lx2 = abs2 ? nextNum() : cx + nextNum();
                    var ly2 = abs2 ? nextNum() : cy + nextNum();
                    if (hypot(lx2 - cx, ly2 - cy) > 1e-4) segs.push({ x1: cx, y1: cy, x2: lx2, y2: ly2 });
                    cx = lx2; cy = ly2;
                }
            } else if (cmd === 'H' || cmd === 'h') {
                while (i < tokens.length && !isNaN(parseFloat(tokens[i]))) {
                    var hx = cmd === 'H' ? nextNum() : cx + nextNum();
                    if (Math.abs(hx - cx) > 1e-4) segs.push({ x1: cx, y1: cy, x2: hx, y2: cy });
                    cx = hx;
                }
            } else if (cmd === 'V' || cmd === 'v') {
                while (i < tokens.length && !isNaN(parseFloat(tokens[i]))) {
                    var vy = cmd === 'V' ? nextNum() : cy + nextNum();
                    if (Math.abs(vy - cy) > 1e-4) segs.push({ x1: cx, y1: cy, x2: cx, y2: vy });
                    cy = vy;
                }
            } else if (cmd === 'A' || cmd === 'a') {
                while (i < tokens.length && !isNaN(parseFloat(tokens[i]))) {
                    var rx = nextNum(), ry = nextNum();
                    var xRot = nextNum(), lgArc = nextNum(), sweep = nextNum();
                    var ex = cmd === 'A' ? nextNum() : cx + nextNum();
                    var ey = cmd === 'A' ? nextNum() : cy + nextNum();
                    var arcSegs = arcToSegments(cx, cy, rx, ry, xRot, lgArc, sweep, ex, ey);
                    for (var k = 0; k < arcSegs.length; k++) segs.push(arcSegs[k]);
                    cx = ex; cy = ey;
                }
            } else if (cmd === 'Z' || cmd === 'z') {
                if (hypot(startX - cx, startY - cy) > 1e-4)
                    segs.push({ x1: cx, y1: cy, x2: startX, y2: startY });
                cx = startX; cy = startY;
            } else {
                var skipPairs = { c: 3, s: 2, q: 2, t: 1 }[cmd.toLowerCase()];
                if (skipPairs) {
                    var abs3 = cmd === cmd.toUpperCase();
                    var lastX = cx, lastY = cy;
                    for (var p = 0; p < skipPairs && i < tokens.length && !isNaN(parseFloat(tokens[i])); p++) {
                        lastX = abs3 ? nextNum() : cx + nextNum();
                        lastY = abs3 ? nextNum() : cy + nextNum();
                    }
                    if (hypot(lastX - cx, lastY - cy) > 1e-4)
                        segs.push({ x1: cx, y1: cy, x2: lastX, y2: lastY });
                    cx = lastX; cy = lastY;
                }
            }
        }
        return segs;
    }

    function arcToSegments(x1, y1, rx, ry, xRot, lgArc, sweep, x2, y2) {
        var segs = [];
        if (hypot(x2 - x1, y2 - y1) < 1e-4) return segs;
        if (rx < 1e-4 || ry < 1e-4) { segs.push({ x1: x1, y1: y1, x2: x2, y2: y2 }); return segs; }
        var phi = xRot * Math.PI / 180;
        var cosPhi = Math.cos(phi), sinPhi = Math.sin(phi);
        var mx = (x1 - x2) / 2, my = (y1 - y2) / 2;
        var x1p =  cosPhi * mx + sinPhi * my;
        var y1p = -sinPhi * mx + cosPhi * my;
        var x1p2 = x1p * x1p, y1p2 = y1p * y1p;
        var rx2 = rx * rx, ry2 = ry * ry;
        var lambda = x1p2 / rx2 + y1p2 / ry2;
        if (lambda > 1) { lambda = Math.sqrt(lambda); rx *= lambda; ry *= lambda; rx2 = rx * rx; ry2 = ry * ry; }
        var num = Math.max(0, rx2 * ry2 - rx2 * y1p2 - ry2 * x1p2);
        var den = rx2 * y1p2 + ry2 * x1p2;
        var sq = (lgArc === sweep ? -1 : 1) * Math.sqrt(num / (den || 1));
        var cxp =  sq * rx * y1p / ry;
        var cyp = -sq * ry * x1p / rx;
        var cx0 = cosPhi * cxp - sinPhi * cyp + (x1 + x2) / 2;
        var cy0 = sinPhi * cxp + cosPhi * cyp + (y1 + y2) / 2;
        function angle(ux, uy, vx, vy) {
            var d = Math.sqrt((ux*ux+uy*uy)*(vx*vx+vy*vy));
            if (d < 1e-10) return 0;
            var c = Math.max(-1, Math.min(1, (ux*vx+uy*vy)/d));
            return (ux*vy-uy*vx < 0 ? -1 : 1) * Math.acos(c);
        }
        var theta1 = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry);
        var dTheta = angle((x1p-cxp)/rx, (y1p-cyp)/ry, (-x1p-cxp)/rx, (-y1p-cyp)/ry);
        if (!sweep && dTheta > 0) dTheta -= 2 * Math.PI;
        if ( sweep && dTheta < 0) dTheta += 2 * Math.PI;
        var steps = Math.max(2, ARC_STEPS);
        var px = x1, py = y1;
        for (var s = 1; s <= steps; s++) {
            var t = theta1 + dTheta * s / steps;
            var nx2 = (s === steps) ? x2 : cosPhi * rx * Math.cos(t) - sinPhi * ry * Math.sin(t) + cx0;
            var ny2 = (s === steps) ? y2 : sinPhi * rx * Math.cos(t) + cosPhi * ry * Math.sin(t) + cy0;
            if (hypot(nx2 - px, ny2 - py) > 1e-4) segs.push({ x1: px, y1: py, x2: nx2, y2: ny2 });
            px = nx2; py = ny2;
        }
        return segs;
    }

    /* Fecha pequenos gaps no contorno de CORTE (vermelho): liga pares de
       extremos "soltos" (que não tocam nenhum outro segmento dentro de
       TOUCH_TOL) que fiquem a uma distância pequena (<= GAP_TOL) um do
       outro, criando um novo segmento vermelho entre eles. Só usada para
       FEFCO_0426 (ver build()) — chamada condicional ao tipo, nunca afecta
       os restantes tipos FEFCO. Mutação in-place de coloredSegs.red. */
    function _closeOpenRedGaps(coloredSegs) {
        var TOUCH_TOL = 1.5;   /* já considerado "ligado" a outro segmento */
        var GAP_TOL = 45;      /* distância máxima para fechar um gap (cobre o
           chanfro de canto da língua de fecho, confirmado ~40 unidades) */
        var all = coloredSegs.red.concat(coloredSegs.blue);
        var endpoints = [];
        coloredSegs.red.forEach(function (s) {
            endpoints.push({ x: s.x1, y: s.y1, seg: s, which: 1 });
            endpoints.push({ x: s.x2, y: s.y2, seg: s, which: 2 });
        });
        function touchesOther(pt) {
            for (var i = 0; i < all.length; i++) {
                var s = all[i];
                if (s === pt.seg) continue;
                if (hypot(pt.x - s.x1, pt.y - s.y1) <= TOUCH_TOL) return true;
                if (hypot(pt.x - s.x2, pt.y - s.y2) <= TOUCH_TOL) return true;
            }
            return false;
        }
        var loose = endpoints.filter(function (pt) { return !touchesOther(pt); });
        var used = {};
        for (var a = 0; a < loose.length; a++) {
            if (used[a]) continue;
            var best = -1, bestD = GAP_TOL;
            for (var b = a + 1; b < loose.length; b++) {
                if (used[b]) continue;
                var d = hypot(loose[a].x - loose[b].x, loose[a].y - loose[b].y);
                if (d > 1e-3 && d < bestD) { bestD = d; best = b; }
            }
            if (best >= 0) {
                used[a] = used[best] = true;
                coloredSegs.red.push({ x1: loose[a].x, y1: loose[a].y, x2: loose[best].x, y2: loose[best].y });
            }
        }
    }

    /* ── 2. buildGraph ─────────────────────────────────────────── */
    function buildGraph(coloredSegs, type) {
        var allSegs = [];
        coloredSegs.red.forEach(function (s) { allSegs.push({ seg: s, isFold: false }); });
        coloredSegs.blue.forEach(function (s) { allSegs.push({ seg: s, isFold: true }); });

        var allPts = [];
        allSegs.forEach(function (e) { allPts.push(e.seg.x1, e.seg.y1, e.seg.x2, e.seg.y2); });
        var xs = allPts.filter(function (_, i) { return i % 2 === 0; });
        var ys = allPts.filter(function (_, i) { return i % 2 === 1; });
        var spanX = Math.max.apply(null, xs) - Math.min.apply(null, xs);
        var spanY = Math.max.apply(null, ys) - Math.min.apply(null, ys);
        var SNAP = Math.min(6, Math.max(0.5, Math.min(spanX, spanY) * 0.002));

        var verts = [];
        function snapVert(x, y) {
            for (var i = 0; i < verts.length; i++) {
                if (hypot(verts[i].x - x, verts[i].y - y) <= SNAP) return i;
            }
            verts.push({ x: x, y: y });
            return verts.length - 1;
        }

        var edges = [];
        allSegs.forEach(function (e) {
            var a = snapVert(e.seg.x1, e.seg.y1);
            var b = snapVert(e.seg.x2, e.seg.y2);
            if (a !== b) edges.push({ a: a, b: b, isFold: e.isFold });
        });

        /* FEFCO_0422: a diagonal da lingueta de canto tem comprimento FIXO
           (~19px na escala de referência, não depende de H/L/W) — mas
           FOLD_CORNER_SNAP cresce com spanX/spanY do desenho inteiro (via
           SNAP), que aumenta quando H cresce (mais zonas de parede/lingueta
           maiores). A partir de H≈146 no produto de referência, essa
           diagonal fixa fica ligeiramente ABAIXO do limiar crescente e é
           colapsada por engano, apagando um vértice real e partindo a
           forma de panel_7/8 (confirmado por simulação: 6 pontos → 4,
           normal da face invertida, posição 3D da lingueta interior
           completamente errada). Isolado a este tipo: um tecto mais baixo
           e fixo evita a colisão sem alterar o comportamento dos outros
           tipos (201/215/216/etc., que não têm esta geometria). */
        var FOLD_CORNER_SNAP = (type === 'FEFCO_0422')
            ? Math.min(12, SNAP * 5)
            : Math.min(20, SNAP * 5);
        (function collapseShortCuts() {
            var foldEndpts = {};
            edges.forEach(function (e) {
                if (e.isFold) { foldEndpts[e.a] = true; foldEndpts[e.b] = true; }
            });
            var parent = [];
            for (var i = 0; i < verts.length; i++) parent[i] = i;
            function find(v) { while (parent[v] !== v) { parent[v] = parent[parent[v]]; v = parent[v]; } return v; }
            var merged = false;
            edges.forEach(function (e) {
                if (e.isFold) return;
                var len = hypot(verts[e.a].x - verts[e.b].x, verts[e.a].y - verts[e.b].y);
                if (len > FOLD_CORNER_SNAP) return;
                var ra = find(e.a), rb = find(e.b);
                if (ra === rb || !foldEndpts[e.a] || !foldEndpts[e.b]) return;
                function foldErr(v, cand) {
                    var err = 0;
                    edges.forEach(function(x) {
                        if (!x.isFold || (x.a !== v && x.b !== v)) return;
                        var other = (x.a === v) ? x.b : x.a;
                        var dx1 = verts[v].x - verts[other].x, dy1 = verts[v].y - verts[other].y;
                        var dx2 = verts[cand].x - verts[other].x, dy2 = verts[cand].y - verts[other].y;
                        err += Math.abs(dx1 * dy2 - dy1 * dx2) / (hypot(dx1, dy1) || 1);
                    });
                    return err;
                }
                var keep = (foldErr(e.b, e.a) <= foldErr(e.a, e.b)) ? ra : rb;
                var drop = (keep === ra) ? rb : ra;
                parent[drop] = keep;
                merged = true;
            });
            if (!merged) return;
            edges = edges.map(function (e) {
                return { a: find(e.a), b: find(e.b), isFold: e.isFold };
            }).filter(function (e) { return e.a !== e.b; });
        })();

        edges = resolveT(edges, verts, SNAP);

        /* Duplicados exatos entre o mesmo par de vértices acontecem quando um
           pequeno traço de corte (vermelho) é desenhado sobreposto a um vinco
           (azul) na mesma linha — ex.: uma marca de posição ou um entalhe
           decorativo redesenhado por cima do próprio vinco (confirmado no
           FEFCO_0426: um segmento vermelho curto sobrepunha o vinco longo
           entre a parede e a língua de fecho, fazendo o filtro reter o corte
           por mero acaso de ordem e perder a dobra real entre os dois
           painéis). Ordenar fold primeiro garante que, havendo duplicado
           exato, o vinco prevalece sempre sobre o corte sobreposto.
           Isolado ao FEFCO_0426: noutros tipos (confirmado no FEFCO_0330,
           que depende de corte real para separar os 2 componentes do SVG
           "B2BA" duplicado) um duplicado exato vinco/corte deve manter o
           corte a vencer — a ordenação original. */
        if ((type || '') === 'FEFCO_0426') {
            edges.sort(function (a, b) { return (b.isFold ? 1 : 0) - (a.isFold ? 1 : 0); });
        }

        var seen = {};
        edges = edges.filter(function (e) {
            var key = Math.min(e.a, e.b) + '_' + Math.max(e.a, e.b);
            if (seen[key]) return false;
            seen[key] = true;
            return true;
        });

        return { verts: verts, edges: edges, SNAP: SNAP };
    }

    function resolveT(edges, verts, SNAP) {
        var changed = true, maxIter = 10;
        while (changed && maxIter-- > 0) {
            changed = false;
            var newEdges = [];
            for (var i = 0; i < edges.length; i++) {
                var e = edges[i];
                var va = verts[e.a], vb = verts[e.b];
                var dx = vb.x - va.x, dy = vb.y - va.y;
                var len = hypot(dx, dy);
                if (len < 1e-6) { newEdges.push(e); continue; }
                var splits = [];
                for (var j = 0; j < verts.length; j++) {
                    if (j === e.a || j === e.b) continue;
                    var vj = verts[j];
                    var t = ((vj.x - va.x) * dx + (vj.y - va.y) * dy) / (len * len);
                    if (t <= 0 || t >= 1) continue;
                    var px = va.x + t * dx, py = va.y + t * dy;
                    if (hypot(vj.x - px, vj.y - py) <= SNAP) splits.push({ t: t, idx: j });
                }
                if (!splits.length) { newEdges.push(e); continue; }
                splits.sort(function (a, b) { return a.t - b.t; });
                changed = true;
                var prev = e.a;
                for (var s = 0; s < splits.length; s++) {
                    newEdges.push({ a: prev, b: splits[s].idx, isFold: e.isFold });
                    prev = splits[s].idx;
                }
                newEdges.push({ a: prev, b: e.b, isFold: e.isFold });
            }
            edges = newEdges;
        }
        return edges;
    }

    /* ── 3. buildHalfEdges ─────────────────────────────────────── */
    function buildHalfEdges(graph) {
        var verts = graph.verts, edges = graph.edges;
        var halfEdges = [];
        var adjV = [];
        for (var i = 0; i < verts.length; i++) adjV.push([]);

        edges.forEach(function (e) {
            var h1 = halfEdges.length, h2 = h1 + 1;
            halfEdges.push({ vert: e.b, twin: h2, next: -1, face: -1, isFold: e.isFold });
            halfEdges.push({ vert: e.a, twin: h1, next: -1, face: -1, isFold: e.isFold });
            adjV[e.a].push(h1);
            adjV[e.b].push(h2);
        });

        for (var h = 0; h < halfEdges.length; h++) {
            var v = halfEdges[h].vert;
            var twin = halfEdges[h].twin;
            var uVert = halfEdges[twin].vert;
            var arrAng = Math.atan2(verts[v].y - verts[uVert].y, verts[v].x - verts[uVert].x);
            var candidates = adjV[v];
            var best = -1, bestDelta = Infinity;
            for (var k = 0; k < candidates.length; k++) {
                var cIdx = candidates[k];
                if (cIdx === twin) continue;
                var w = halfEdges[cIdx].vert;
                var depAng = Math.atan2(verts[w].y - verts[v].y, verts[w].x - verts[v].x);
                var delta = depAng - (arrAng + Math.PI);
                delta = ((delta % (2 * Math.PI)) + 2 * Math.PI) % (2 * Math.PI);
                if (delta < bestDelta) { bestDelta = delta; best = cIdx; }
            }
            halfEdges[h].next = (best >= 0) ? best : twin;
        }

        return halfEdges;
    }

    /* ── 4. findFaces ──────────────────────────────────────────── */
    function findFaces(halfEdges, verts) {
        var faces = [];
        var visited = new Array(halfEdges.length).fill(false);

        for (var start = 0; start < halfEdges.length; start++) {
            if (visited[start]) continue;
            var pts = [], foldFlags = [];
            var h = start, count = 0;
            while (!visited[h] && count < halfEdges.length) {
                visited[h] = true;
                pts.push(verts[halfEdges[h].vert]);
                foldFlags.push(halfEdges[h].isFold);
                halfEdges[h].face = faces.length;
                h = halfEdges[h].next;
                count++;
            }
            if (pts.length >= 3) {
                faces.push({ points: pts, halfEdgeStart: start, hasFold: foldFlags.some(function(f){return f;}) });
            }
        }
        return faces;
    }

    /* ── 5. filterFaces ────────────────────────────────────────── */
    function filterFaces(faces, globalBB) {
        var totalArea = globalBB.w * globalBB.h;
        var sliverThresh = totalArea * SLIVER_RATIO;
        var sorted = faces.slice().sort(function (a, b) { return polyArea(b.points) - polyArea(a.points); });
        var outerFace = sorted[0];

        /* Maior face com hasFold = maior painel real.
           Faces sem hasFold maiores que este valor são outer faces de grupos
           isolados (ex: B2BA com múltiplos dielines) e devem ser removidas. */
        var maxFoldArea = 0;
        faces.forEach(function(f) {
            if (f.hasFold) maxFoldArea = Math.max(maxFoldArea, polyArea(f.points));
        });

        return faces.filter(function (f) {
            if (f === outerFace) return false;
            if (!f.hasFold && polyArea(f.points) > maxFoldArea) return false;
            if (polyArea(f.points) < sliverThresh) return false;
            var bb = bbox(f.points);
            if (bb.w > globalBB.w * 0.9 && bb.h > globalBB.h * 0.9) return false;
            return true;
        });
    }

    /* ── 6. assignKeys ─────────────────────────────────────────── */
    function assignKeys(faces) {
        var sorted = faces.slice().sort(function (a, b) { return polyArea(b.points) - polyArea(a.points); });
        sorted.forEach(function (f, i) { f.key = 'panel_' + i; });
        return sorted;
    }

    /* ── 7. buildFoldTree ──────────────────────────────────────── */
    function buildFoldTree(panels, halfEdges, verts) {
        var faceToPanel = {};
        panels.forEach(function (p) { faceToPanel[halfEdges[p.halfEdgeStart].face] = p; });

        var adj = {};
        panels.forEach(function (p) { adj[p.key] = []; });

        for (var h = 0; h < halfEdges.length; h++) {
            var he = halfEdges[h];
            if (he.face < 0) continue;
            var pA = faceToPanel[he.face];
            if (!pA) continue;
            var twin = halfEdges[he.twin];
            if (twin.face < 0) continue;
            var pB = faceToPanel[twin.face];
            if (!pB || pB === pA) continue;

            var va = verts[twin.vert];
            var vb = verts[he.vert];
            var isFold = he.isFold;

            var existingLink = null;
            for (var li = 0; li < adj[pA.key].length; li++) {
                if (adj[pA.key][li].otherKey === pB.key) { existingLink = adj[pA.key][li]; break; }
            }
            if (existingLink) {
                if (isFold && existingLink.isFold) {
                    var ex = existingLink.edge;
                    var edx = ex.x2 - ex.x1, edy = ex.y2 - ex.y1;
                    var elen = Math.sqrt(edx*edx + edy*edy) || 1;
                    var d1 = Math.abs((va.x-ex.x1)*edy - (va.y-ex.y1)*edx) / elen;
                    var d2 = Math.abs((vb.x-ex.x1)*edy - (vb.y-ex.y1)*edx) / elen;
                    if (d1 <= 4 && d2 <= 4) {
                        var pts4 = [{x:ex.x1,y:ex.y1},{x:ex.x2,y:ex.y2},{x:va.x,y:va.y},{x:vb.x,y:vb.y}];
                        var tMin = Infinity, tMax = -Infinity, tMinPt, tMaxPt;
                        pts4.forEach(function(pt) {
                            var t = ((pt.x-ex.x1)*edx + (pt.y-ex.y1)*edy) / (elen*elen);
                            if (t < tMin) { tMin = t; tMinPt = pt; }
                            if (t > tMax) { tMax = t; tMaxPt = pt; }
                        });
                        existingLink.edge = { x1: tMinPt.x, y1: tMinPt.y, x2: tMaxPt.x, y2: tMaxPt.y };
                        for (var lj = 0; lj < adj[pB.key].length; lj++) {
                            if (adj[pB.key][lj].otherKey === pA.key) {
                                adj[pB.key][lj].edge = { x1: tMaxPt.x, y1: tMaxPt.y, x2: tMinPt.x, y2: tMinPt.y };
                                break;
                            }
                        }
                    }
                }
                continue;
            }

            var edge = { x1: va.x, y1: va.y, x2: vb.x, y2: vb.y };
            adj[pA.key].push({ otherKey: pB.key, edge: edge, isFold: isFold });
            adj[pB.key].push({ otherKey: pA.key, edge: { x1: vb.x, y1: vb.y, x2: va.x, y2: va.y }, isFold: isFold });
        }

        var root = panels[0];
        var nodes = [];
        var seen = {};
        var foldQueue = [{ key: root.key, edge: null }];
        var cutQueue = [];
        seen[root.key] = true;

        nodes.push({
            key: root.key, id: root.key, parentKey: null, angle: 90,
            points: root.points, edge: null, isFoldEdge: false
        });

        function processEntry(entry) {
            var links = adj[entry.key] || [];
            for (var i = 0; i < links.length; i++) {
                var link = links[i];
                if (seen[link.otherKey]) continue;
                seen[link.otherKey] = true;
                var childPanel = panels.filter(function (p) { return p.key === link.otherKey; })[0];
                nodes.push({
                    key: childPanel.key, id: childPanel.key,
                    parentKey: entry.key, angle: 90,
                    points: childPanel.points, edge: link.edge,
                    isFoldEdge: link.isFold
                });
                var item = { key: link.otherKey, edge: link.edge };
                if (link.isFold) foldQueue.push(item); else cutQueue.push(item);
            }
        }

        while (foldQueue.length || cutQueue.length) {
            processEntry(foldQueue.length ? foldQueue.shift() : cutQueue.shift());
        }

        function segAxisKey(e) {
            var dx = e.x2 - e.x1, dy = e.y2 - e.y1, ELIN = 0.5;
            if (Math.abs(dx) < ELIN) return 'V:' + Math.round((e.x1 + e.x2) / 2 * 10);
            if (Math.abs(dy) < ELIN) return 'H:' + Math.round((e.y1 + e.y2) / 2 * 10);
            var slope = dy / dx;
            return 'A:' + slope.toFixed(4) + ':' + (e.y1 - slope * e.x1).toFixed(2);
        }

        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });

        panels.forEach(function (p) {
            if (seen[p.key]) return;
            var links = adj[p.key] || [], attached = false;
            for (var li = 0; li < links.length && !attached; li++) {
                var link = links[li];
                if (!seen[link.otherKey]) continue;
                var sibNode = nodeByKey[link.otherKey];
                if (!sibNode || sibNode.parentKey === null || !sibNode.edge) continue;
                if (segAxisKey(link.edge) === segAxisKey(sibNode.edge)) {
                    seen[p.key] = true;
                    attached = true;
                    nodeByKey[p.key] = {
                        key: p.key, id: p.key, parentKey: sibNode.parentKey, angle: 90,
                        points: p.points, edge: link.edge, isFoldEdge: true
                    };
                    nodes.push(nodeByKey[p.key]);
                }
            }
            if (!attached) {
                nodeByKey[p.key] = {
                    key: p.key, id: p.key, parentKey: root.key, angle: 90,
                    points: p.points, edge: null, isFoldEdge: false
                };
                nodes.push(nodeByKey[p.key]);
            }
        });

        nodes._adj = adj;
        return nodes;
    }

    /* ══════════════════════════════════════════════════════════════
       TEMPLATE MAPPERS — foldSign + animGroup por tipo FEFCO
       Cada mapper recebe nodes com keys panel_0…panel_N (ordem área)
       e pode modificar parentKey, edge, foldSign, animGroup.
    ══════════════════════════════════════════════════════════════ */

    function defaultFoldSign(node, parentNode) {
        if (!node.edge || !parentNode) return -1;
        var dx = node.edge.x2 - node.edge.x1, dy = node.edge.y2 - node.edge.y1;
        var len = hypot(dx, dy) || 1;
        var nx = -dy / len, ny = dx / len;
        var nodeCen = polyCentroid(node.points);
        var parCen  = polyCentroid(parentNode.points);
        var nodeDir = (nodeCen.x - node.edge.x1) * nx + (nodeCen.y - node.edge.y1) * ny;
        var parDir  = (parCen.x  - node.edge.x1) * nx + (parCen.y  - node.edge.y1) * ny;
        return (nodeDir * parDir < 0) ? -1 : 1;
    }

    /* ── TemplateMapper GENÉRICO ────────────────────────────────── */
    function templateGeneric(nodes) {
        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });

        nodes.forEach(function (n) {
            n._depth = (n.parentKey == null) ? 0 : ((nodeByKey[n.parentKey] || {})._depth || 0) + 1;
        });

        var rootArea = nodes[0] ? polyArea(nodes[0].points) : 1;

        nodes.forEach(function (n) {
            if (n.parentKey == null) { n.foldSign = -1; n.animGroup = 0; return; }
            var parentNode = nodeByKey[n.parentKey] || null;
            n.foldSign = defaultFoldSign(n, parentNode);
            var e = n.edge;
            var dx = e ? (e.x2 - e.x1) : 0, dy = e ? (e.y2 - e.y1) : 0;
            var len = Math.sqrt(dx*dx+dy*dy) || 1;
            var uY = dy / len;
            var areaRatio = polyArea(n.points) / (rootArea || 1);
            var isLid      = (!n.isFoldEdge) && (areaRatio > 0.30);
            var isVertAxis = Math.abs(uY) > 0.7;
            var isTopBot   = (n._depth >= 2) && !isLid && (areaRatio < 0.55);
            if (isLid)            n.animGroup = 100;
            else if (isTopBot)    n.animGroup = 50;
            else if (n._depth === 1 && n.isFoldEdge && isVertAxis) n.animGroup = 1;
            else                  n.animGroup = 0;
        });
    }

    /* ── Utilitário genérico: troca o root da árvore de dobras para
       newRootKey, invertendo APENAS a cadeia de ancestrais entre o root
       actual e newRootKey (nunca uma BFS completa por nodes._adj — essa
       abordagem foi tentada e rejeitada: nodes._adj inclui adjacência
       física total (corte+vinco), e uma BFS a partir do novo root "rouba"
       ramos legítimos ao longo do caminho mais curto, em vez de só inverter
       a cadeia real da árvore de dobras). Usado por templateFEFCO_0422
       para pôr a parede de topo como p0 (pedido do cliente: vista
       planificada t=0 deve mostrar essa parede de frente). */
    function _rerootTreeTo(nodes, newRootKey) {
        var adj = nodes._adj || {};
        var nodeByKey = {};
        nodes.forEach(function(n) { nodeByKey[n.key] = n; });
        var newRoot = nodeByKey[newRootKey];
        if (!newRoot) return;

        var oldRoot = nodes.filter(function(n) { return n.parentKey == null; })[0];
        if (!oldRoot) return;
        var chain = [];
        var cur = newRoot;
        while (cur) {
            chain.push(cur);
            if (cur.parentKey == null) break;
            cur = nodeByKey[cur.parentKey];
        }
        if (!chain.length || chain[chain.length - 1].key !== oldRoot.key) return;

        function edgeBetween(aKey, bKey) {
            var links = adj[aKey] || [];
            for (var i = 0; i < links.length; i++) {
                if (links[i].otherKey === bKey) return links[i].edge;
            }
            return null;
        }
        for (var i = 0; i < chain.length - 1; i++) {
            var node = chain[i + 1];
            var newParentNode = chain[i];
            node._rerooted = true;
            node.parentKey = newParentNode.key;
            node.edge = edgeBetween(node.key, newParentNode.key) || node.edge;
        }
        newRoot._rerooted = true;
        newRoot.parentKey = null;
        newRoot.edge = null;
    }

    /* ── Utilitário RSC: escolhe como root a parede do tubo (grau máximo
       de adjacência), nunca o painel de maior área.
       buildFoldTree() usa panels[0] (= maior área por assignKeys) como
       root provisório — correcto para a maioria dos tipos, mas falha no
       tubo RSC quando H fica pequeno (confirmado 2026-12-16, FEFCO_0216):
       a área da parede do tubo (largura_parede × H) encolhe com H, mas a
       área das abas de fecho (largura_parede × profundidade_aba, que
       depende de L/W, NUNCA de H) fica fixa — a partir de H≈150-160mm a
       aba de topo passa a ter área maior que a própria parede e vira
       root, pondo a "base" da caixa no plano H×L em vez de L×W (sintoma:
       "a caixa muda de orientação"). A parede do tubo é sempre
       identificável pelo grau de adjacência (liga às 2 paredes vizinhas
       + aba de topo + aba de fundo = grau ≥3/4), que não depende da área
       — nunca muda com H. Mesmo critério usado em templateFEFCO_0201. */
    function _rscReroot(nodes) {
        var adj = nodes._adj || {};
        var maxDeg = 0;
        nodes.forEach(function(n) { var d=(adj[n.key]||[]).length; if(d>maxDeg) maxDeg=d; });
        var walls = nodes.filter(function(n) { return (adj[n.key]||[]).length === maxDeg; });

        var gMinX=Infinity, gMaxX=-Infinity, gMinY=Infinity, gMaxY=-Infinity;
        nodes.forEach(function(n) { var b=bbox(n.points); if(b.x0<gMinX)gMinX=b.x0; if(b.x1>gMaxX)gMaxX=b.x1; if(b.y0<gMinY)gMinY=b.y0; if(b.y1>gMaxY)gMaxY=b.y1; });
        var gcx = (gMinX+gMaxX)/2, gcy = (gMinY+gMaxY)/2;

        var newRoot = walls.slice().sort(function(a,b) {
            var ca=polyCentroid(a.points), cb=polyCentroid(b.points);
            var da=(ca.x-gcx)*(ca.x-gcx)+(ca.y-gcy)*(ca.y-gcy);
            var db=(cb.x-gcx)*(cb.x-gcx)+(cb.y-gcy)*(cb.y-gcy);
            return da-db;
        })[0];
        if (!newRoot) return;

        var rootChildren = (adj[newRoot.key] || []).map(function(link) {
            return nodes.filter(function(n){ return n.key===link.otherKey; })[0];
        }).filter(Boolean);
        if (rootChildren.length) {
            var bestChild = rootChildren.slice().sort(function(a, b) {
                var ca = polyCentroid(a.points), cb = polyCentroid(b.points);
                var da = Math.abs(ca.y - gcy), db = Math.abs(cb.y - gcy);
                if (Math.abs(da - db) > 10) return da - db;
                return ca.y - cb.y;
            })[0];
            if (bestChild) newRoot = bestChild;
        }

        var newParent = {}, newEdge = {};
        newParent[newRoot.key] = null;
        newEdge[newRoot.key]   = null;
        var queue = [newRoot.key], seen = {};
        seen[newRoot.key] = true;
        while (queue.length) {
            var cur = queue.shift();
            (adj[cur] || []).forEach(function(link) {
                if (seen[link.otherKey]) return;
                seen[link.otherKey] = true;
                newParent[link.otherKey] = cur;
                newEdge[link.otherKey]   = link.edge;
                queue.push(link.otherKey);
            });
        }
        nodes.forEach(function(n) {
            if (newParent[n.key] === undefined) { newParent[n.key] = newRoot.key; newEdge[n.key] = null; }
            n.parentKey = newParent[n.key];
            n.edge = newEdge[n.key] !== undefined ? newEdge[n.key] : n.edge;
        });
    }

    /* ── Utilitário RSC: calcula band Y do tubo e classifica animGroups ──
       ag=0 paredes (centróide no band). Abas (fora do band): primeiro o
       par de lados menores (W), depois o par de lados maiores (L, que
       fecha por cima e cobre o par W) — tanto no fundo como no topo, para
       as 4 abas de cada lado não fecharem todas ao mesmo tempo e colidirem
       (mesmo critério do FEFCO_0201, ver templateFEFCO_0201).
       topFirst=true  → topo-W=1, topo-L=2, fundo-W=3, fundo-L=4
       topFirst=false → fundo-W=1, fundo-L=2, topo-W=3, topo-L=4

       skipReroot=true pula o _rscReroot (ver essa função) — usado só por
       templateFEFCO_0215 (2026-12-16): esse template faz p0.parentKey=
       'panel_2' logo a seguir assumindo a raiz ORIGINAL de buildFoldTree
       (panels[0] por área, antes de qualquer reroot), por causa do
       painel articulado (panel_0 = aba/trava, não parede) — rerootar aqui
       mudava parentKey/edge de todos os nós antes dessa lógica correr por
       cima, partindo o encaixe do painel articulado (confirmado: o 0216,
       sem painel articulado, não tem este problema). */
    function _rscAnimGroups(nodes, topFirst, skipReroot) {
        if (!skipReroot) _rscReroot(nodes);
        var adj = nodes._adj || {};

        /* band Y do tubo = as 2 fronteiras (topo/fundo da zona de parede)
           com maior comprimento total de fold horizontal, agrupadas por
           proximidade Y (tolerância 15px) — NÃO simplesmente o menor/maior
           Y de qualquer fold horizontal.
           Bug que isto corrige (confirmado 2026-12-16, FEFCO_0215): o
           painel articulado (lid) tem o seu próprio fold horizontal (onde
           dobra sobre a parede-mãe) a um Y bem fora da banda real do tubo,
           mas mais curto (cobre só a largura do lid, não a largura toda
           do tubo) — usar min/max cego apanhava esse fold do lid como
           "fronteira do tubo", inflando tubeYmin/tubeYmax a cobrir quase
           toda a altura do desenho e colapsando a classificação isWall/
           isTop/isBot a partir de H≈162mm (mesma ordem de grandeza da
           janela de H onde o bug se manifestava). O 0216 nunca teve este
           problema por não ter painel articulado (todos os folds
           horizontais já cobrem a largura toda do tubo). */
        var hFoldSegs = [];
        nodes.forEach(function(n) {
            if (!n.edge) return;
            var dx = n.edge.x2 - n.edge.x1, dy = n.edge.y2 - n.edge.y1;
            var len = hypot(dx, dy) || 1;
            if (Math.abs(dx / len) > 0.7) hFoldSegs.push({ y: (n.edge.y1 + n.edge.y2) / 2, len: len });
        });
        var yClusters = [];
        hFoldSegs.slice().sort(function(a,b){ return a.y - b.y; }).forEach(function(seg) {
            var last = yClusters[yClusters.length - 1];
            if (last && Math.abs(last.y - seg.y) < 15) {
                last.y = (last.y * last.n + seg.y) / (last.n + 1);
                last.n += 1;
                last.total += seg.len;
            } else {
                yClusters.push({ y: seg.y, n: 1, total: seg.len });
            }
        });
        var topClusters = yClusters.slice().sort(function(a,b){ return b.total - a.total; }).slice(0, 2);
        var tubeYmin, tubeYmax;
        if (topClusters.length === 2) {
            tubeYmin = Math.min(topClusters[0].y, topClusters[1].y);
            tubeYmax = Math.max(topClusters[0].y, topClusters[1].y);
        } else if (hFoldSegs.length) {
            var allYs = hFoldSegs.map(function(s){ return s.y; }).sort(function(a,b){ return a-b; });
            tubeYmin = allYs[0]; tubeYmax = allYs[allYs.length - 1];
        } else {
            tubeYmin = 0; tubeYmax = 1e9;
        }
        var tubeYmid = (tubeYmin + tubeYmax) / 2;

        /* Classificação provisória 0/top/bot por posição Y — precisa de
           estar feita antes de medir a largura da parede-pai de cada aba
           (walls = tudo o que ficou com ag=0 nesta primeira passagem). */
        var isTop = {}, isBot = {}, isWall = {};
        nodes.forEach(function(n) {
            var cen = polyCentroid(n.points);
            if (n.parentKey == null || (cen.y >= tubeYmin && cen.y <= tubeYmax)) {
                isWall[n.key] = true;
            } else if (cen.y < tubeYmid) {
                isTop[n.key] = true;
            } else {
                isBot[n.key] = true;
            }
        });

        /* Largura (ao longo do tubo) de cada parede → mediana separa L de W.
           isWall também apanha a margem/aba de cola do tubo (centróide cai
           dentro da banda Y tal como as 4 paredes reais, mas é bem mais
           estreita — ex. 32mm vs 303/403mm) — sem a filtrar, essa largura
           pequena puxa a média dos extremos (min+max)/2 para cima e todas
           as paredes W reais deixam de ficar "abaixo da mediana", ficando
           erradamente classificadas como "major" (confirmado: ag nunca
           saía 1/3, só 2/4, no FEFCO_0216 real). Descartar paredes com
           largura muito menor que a maior encontrada (< 40% dela) antes de
           calcular a mediana — a margem de cola nunca é > 40% da maior
           parede real num tubo RSC-like. */
        var wallWidthByKeyRaw = {};
        nodes.forEach(function(n) {
            if (isWall[n.key]) wallWidthByKeyRaw[n.key] = bbox(n.points).w;
        });
        var rawWidths = Object.keys(wallWidthByKeyRaw).map(function(k) { return wallWidthByKeyRaw[k]; });
        var maxWallWidth = rawWidths.length ? Math.max.apply(null, rawWidths) : 0;
        var wallWidthByKey = {};
        Object.keys(wallWidthByKeyRaw).forEach(function(k) {
            if (wallWidthByKeyRaw[k] >= maxWallWidth * 0.4) wallWidthByKey[k] = wallWidthByKeyRaw[k];
        });
        var wallWidths = Object.keys(wallWidthByKey).map(function(k) { return wallWidthByKey[k]; }).sort(function(a,b){ return a-b; });
        var widthMid = wallWidths.length ? (wallWidths[0] + wallWidths[wallWidths.length-1]) / 2 : 0;
        var isSquareTube = wallWidths.length > 0 &&
            (wallWidths[wallWidths.length - 1] - wallWidths[0]) < 1e-3;

        /* Largura efectiva de uma aba = largura da parede do tubo com quem
           partilha uma aresta em _adj (a parede de onde a aba "nasce"). */
        function wallWidthOfFlap(n) {
            var links = adj[n.key] || [];
            for (var i = 0; i < links.length; i++) {
                var wk = links[i].otherKey;
                if (wallWidthByKey[wk] !== undefined) return wallWidthByKey[wk];
            }
            return bbox(n.points).w; /* fallback: a própria largura da aba */
        }

        var agTopW = topFirst ? 1 : 3, agTopL = topFirst ? 2 : 4;
        var agBotW = topFirst ? 3 : 1, agBotL = topFirst ? 4 : 2;

        nodes.forEach(function(n) {
            n.foldSign = -1;
            if (isWall[n.key]) { n.animGroup = 0; return; }
            var isMinor = !isSquareTube && wallWidthOfFlap(n) <= widthMid;
            if (isTop[n.key])      n.animGroup = isMinor ? agTopW : agTopL;
            else if (isBot[n.key]) n.animGroup = isMinor ? agBotW : agBotL;
            else                   n.animGroup = 0;
        });
    }

    /* ── TemplateMapper FEFCO_0201 ─────────────────────────────── */
    function templateFEFCO_0201(nodes) {
        var adj = nodes._adj || {};

        /* Raiz = parede do tubo (grau máximo) mais próxima do centro do SVG */
        var maxDeg = 0;
        nodes.forEach(function(n) { var d=(adj[n.key]||[]).length; if(d>maxDeg) maxDeg=d; });
        var walls = nodes.filter(function(n) { return (adj[n.key]||[]).length === maxDeg; });

        /* Centro global do dieline */
        var gMinX=Infinity, gMaxX=-Infinity, gMinY=Infinity, gMaxY=-Infinity;
        nodes.forEach(function(n) { var b=bbox(n.points); if(b.x0<gMinX)gMinX=b.x0; if(b.x1>gMaxX)gMaxX=b.x1; if(b.y0<gMinY)gMinY=b.y0; if(b.y1>gMaxY)gMaxY=b.y1; });
        var gcx = (gMinX+gMaxX)/2, gcy = (gMinY+gMaxY)/2;

        /* Parede mais próxima do centro */
        var newRoot = walls.slice().sort(function(a,b) {
            var ca=polyCentroid(a.points), cb=polyCentroid(b.points);
            var da=(ca.x-gcx)*(ca.x-gcx)+(ca.y-gcy)*(ca.y-gcy);
            var db=(cb.x-gcx)*(cb.x-gcx)+(cb.y-gcy)*(cb.y-gcy);
            return da-db;
        })[0];

        if (newRoot) {
            /* Filho da parede central mais próximo do centro Y do dieline → panel_0 */
            var rootChildren = (adj[newRoot.key] || []).map(function(link) {
                return nodes.filter(function(n){ return n.key===link.otherKey; })[0];
            }).filter(Boolean);
            if (rootChildren.length) {
                var bestChild = rootChildren.slice().sort(function(a, b) {
                    var ca = polyCentroid(a.points), cb = polyCentroid(b.points);
                    var da = Math.abs(ca.y - gcy), db = Math.abs(cb.y - gcy);
                    if (Math.abs(da - db) > 10) return da - db; /* mais próximo do centro Y */
                    return ca.y - cb.y; /* desempate: cy menor (mais acima) */
                })[0];
                if (bestChild) newRoot = bestChild;
            }

            /* Refazer BFS a partir da raiz correcta */
            var newParent = {}, newEdge = {};
            newParent[newRoot.key] = null;
            newEdge[newRoot.key]   = null;
            var queue = [newRoot.key], seen = {};
            seen[newRoot.key] = true;
            while (queue.length) {
                var cur = queue.shift();
                (adj[cur] || []).forEach(function(link) {
                    if (seen[link.otherKey]) return;
                    seen[link.otherKey] = true;
                    newParent[link.otherKey] = cur;
                    newEdge[link.otherKey]   = link.edge;
                    queue.push(link.otherKey);
                });
            }
            nodes.forEach(function(n) {
                if (newParent[n.key] === undefined) { newParent[n.key] = newRoot.key; newEdge[n.key] = null; }
                n.parentKey = newParent[n.key];
                n.edge = newEdge[n.key] !== undefined ? newEdge[n.key] : n.edge;
            });
        }

        /* ag=0 raiz + paredes do tubo.
           Abas (flaps): primeiro o par de lados menores (W), depois o par de
           lados maiores (L, que fecha por cima e cobre o par W) — tanto no
           fundo como na tampa. Isso evita que os 4 flaps de um lado fechem
           todos ao mesmo tempo e colidam entre si.
           ag=1 fundo-W, ag=2 fundo-L, ag=3 topo-W, ag=4 topo-L */
        var tubeWalls = nodes.filter(function(n) { return (adj[n.key]||[]).length >= 3; });
        var tubeYmin = Infinity, tubeYmax = -Infinity;
        tubeWalls.forEach(function(n) {
            var b = bbox(n.points);
            if (b.y0 < tubeYmin) tubeYmin = b.y0;
            if (b.y1 > tubeYmax) tubeYmax = b.y1;
        });
        var tubeYmid = (tubeYmin + tubeYmax) / 2;

        /* Largura (ao longo do tubo) de cada parede → mediana separa L de W */
        var wallWidths = tubeWalls.map(function(n) { return bbox(n.points).w; }).sort(function(a,b){ return a-b; });
        var widthMid = wallWidths.length ? (wallWidths[0] + wallWidths[wallWidths.length-1]) / 2 : 0;
        var wallWidthByKey = {};
        tubeWalls.forEach(function(n) { wallWidthByKey[n.key] = bbox(n.points).w; });

        /* Largura efetiva de uma aba = largura da parede-pai (tubo) de onde nasce */
        function wallWidthOf(n) {
            var cur = n, guard = 0;
            while (cur && wallWidthByKey[cur.key] === undefined && guard++ < nodes.length) {
                var pk = cur.parentKey;
                cur = pk == null ? null : nodes.filter(function(m){ return m.key===pk; })[0];
            }
            return cur ? wallWidthByKey[cur.key] : bbox(n.points).w;
        }

        /* Caixa quadrada (L===W): não há par "menor" distinto — mantém as 4
           abas de cada face no mesmo grupo (fecho simultâneo, como antes). */
        var isSquareTube = wallWidths.length > 0 &&
            (wallWidths[wallWidths.length - 1] - wallWidths[0]) < 1e-3;

        nodes.forEach(function(n) {
            n.foldSign = -1;
            if (n.parentKey == null)               n.animGroup = 0;
            else if ((adj[n.key]||[]).length >= 3) n.animGroup = 0;
            else {
                var isBottom = polyCentroid(n.points).y > tubeYmid;
                var isMinor  = !isSquareTube && wallWidthOf(n) <= widthMid; /* lado W (menor) */
                if (isBottom)      n.animGroup = isMinor ? 1 : 2; /* fundo: W depois L */
                else               n.animGroup = isMinor ? 3 : 4; /* topo: W depois L */
            }
        });
    }

    /* ── TemplateMapper FEFCO_0703 ─────────────────────────────── */
    function templateFEFCO_0703(nodes) {
        var adj = nodes._adj || {};
        var nodeByKey = {};
        nodes.forEach(function(n) { nodeByKey[n.key] = n; });

        /* Aba de cola = painel de menor área com grau 1 (pendurada numa única parede) */
        var deg1 = nodes.filter(function(n) { return (adj[n.key]||[]).length === 1; });
        var glueFlap = deg1.slice().sort(function(a,b) { return polyArea(a.points) - polyArea(b.points); })[0];
        if (!glueFlap) { templateGeneric(nodes); return; }

        /* Ponta da cadeia = parede onde a cola está presa */
        var glueLink = (adj[glueFlap.key]||[])[0];
        var tubeEnd = glueLink ? nodeByKey[glueLink.otherKey] : null;
        if (!tubeEnd) { templateGeneric(nodes); return; }

        function isVerticalEdge(e) {
            if (!e) return false;
            return Math.abs(e.x2 - e.x1) < Math.abs(e.y2 - e.y1);
        }

        /* Percorrer a cadeia do tubo a partir da ponta (tubeEnd), seguindo
           sempre o vizinho de grau>=2 ligado por aresta vertical, para listar
           as 4 paredes por ordem física na faixa. */
        var tubeChain = [tubeEnd.key];
        (function walkChain(curKey, fromKey) {
            var links = (adj[curKey] || []).filter(function(l) {
                return l.otherKey !== fromKey && l.otherKey !== glueFlap.key &&
                       (adj[l.otherKey]||[]).length >= 2 && isVerticalEdge(l.edge);
            });
            if (!links.length) return;
            tubeChain.push(links[0].otherKey);
            walkChain(links[0].otherKey, curKey);
        }(tubeEnd.key, glueFlap.key));

        var newRoot = nodeByKey[tubeChain[tubeChain.length - 1]];
        if (!newRoot) { templateGeneric(nodes); return; }

        /* Refazer BFS a partir da parede central: entre vizinhos, prioriza a
           próxima parede do tubo (ligação vertical, vizinho de grau >= 2)
           sobre abas/cola → a cadeia de 4 paredes entra antes na numeração. */
        var newParent = {}, newEdge = {};
        newParent[newRoot.key] = null;
        newEdge[newRoot.key]   = null;
        var queue = [newRoot.key], seen = {};
        seen[newRoot.key] = true;
        while (queue.length) {
            var cur = queue.shift();
            var links = (adj[cur] || []).slice().sort(function(a, b) {
                if (a.otherKey === glueFlap.key) return 1;
                if (b.otherKey === glueFlap.key) return -1;
                var aTube = isVerticalEdge(a.edge) && (adj[a.otherKey]||[]).length >= 2;
                var bTube = isVerticalEdge(b.edge) && (adj[b.otherKey]||[]).length >= 2;
                if (aTube !== bTube) return aTube ? -1 : 1;
                var na = nodeByKey[a.otherKey], nb = nodeByKey[b.otherKey];
                return polyArea(nb.points) - polyArea(na.points);
            });
            links.forEach(function(link) {
                if (seen[link.otherKey]) return;
                seen[link.otherKey] = true;
                newParent[link.otherKey] = cur;
                newEdge[link.otherKey]   = link.edge;
                queue.push(link.otherKey);
            });
        }
        nodes.forEach(function(n) {
            if (newParent[n.key] === undefined) { newParent[n.key] = newRoot.key; newEdge[n.key] = null; }
            n.parentKey = newParent[n.key];
            n.edge = newEdge[n.key] !== undefined ? newEdge[n.key] : n.edge;
        });

        /* Cadeia do tubo = tubeChain já calculada a partir da ponta (tubeEnd),
           reaproveitada aqui (newRoot é um dos seus elementos, o do meio). */
        var tubeKeys = {};
        tubeChain.forEach(function(k) { tubeKeys[k] = true; });

        /* Endireitar os vincos da cadeia do tubo: no SVG real, os vincos entre
           paredes consecutivas não são perfeitamente verticais (variam ~0.2–0.8°
           entre si, imprecisão normal de corte/digitalização) — isto, ao
           contrário do que a intuição sugere, não é o que causa a parede do
           meio a ficar "deitada" (isso acontece sempre, mesmo com vincos
           perfeitos, é como o motor compõe duas dobras em torno de eixos
           quase paralelos). Mas essa pequena imprecisão angular DESALINHA a
           parede seguinte (3 dobras), que devia voltar a ficar exatamente
           vertical e sobreposta à 1ª parede — sem esta correção ela volta
           vertical mas deslocada; com os vincos forçados a verticais puros
           (Δx=0 exato), o desalinhamento residual cai de ~850mm para ~10mm. */
        nodes.forEach(function(n) {
            if (!tubeKeys[n.key] || !n.edge || n.parentKey === null) return;
            var e = n.edge;
            var dx = e.x2 - e.x1, dy = e.y2 - e.y1;
            var length = Math.sqrt(dx*dx + dy*dy);
            n.edge = { x1: e.x1, y1: e.y1, x2: e.x1, y2: e.y1 + length * (dy >= 0 ? 1 : -1) };
        });

        /* Extensão alta (ex: parede frontal elevada tipo display) = filha de
           uma parede do tubo que não é aba simples (grau próprio >= 2, ou
           seja tem as suas próprias abas laterais); se houver mais que um
           candidato, escolhe o de maior área.
           Exclui candidatos cujo centroide fica ABAIXO da linha de dobra do
           pai (mesmo critério usado mais abaixo para animGroup fundo/topo) —
           uma extensão real sobe a partir da parede (fica acima), ao
           contrário de uma aba de FUNDO com lingueta de fecho comprida, que
           por ter a sua própria pontinha recortada (filha, grau 2) seria
           mal detectada como extensão sem este filtro (confirmado no
           FEFCO_0703: a lingueta de fecho tem um filho e ficava classificada
           como extensão, perdendo o seu lugar na sequência de fecho). */
        var extensionCandidates = nodes.filter(function(n) {
            if (!(!tubeKeys[n.key] && tubeKeys[n.parentKey] && n.key !== glueFlap.key &&
                  (adj[n.key]||[]).length >= 2)) return false;
            var parent = nodeByKey[n.parentKey];
            if (!parent) return true;
            var cen = polyCentroid(n.points), parCen = polyCentroid(parent.points);
            return cen.y <= parCen.y; /* só conta se sobe (acima do pai) */
        });
        var extensionNode = extensionCandidates.slice().sort(function(a,b) { return polyArea(b.points) - polyArea(a.points); })[0];
        var extensionKey = extensionNode ? extensionNode.key : null;

        /* Abas laterais da extensão: filhas de paredes do tubo cujo bbox X
           sobrepõe o da extensão (dobram para fechar as laterais dela). */
        var extensionFlapKeys = {};
        if (extensionKey) {
            var eb = bbox(nodeByKey[extensionKey].points);
            nodes.forEach(function(n) {
                if (tubeKeys[n.key] || n.key === glueFlap.key || n.key === extensionKey) return;
                if (!tubeKeys[n.parentKey]) return;
                var b = bbox(n.points);
                if (b.x1 > eb.x0 + 4 && b.x0 < eb.x1 - 4) extensionFlapKeys[n.key] = true;
            });
        }

        /* animGroup provisório: 0 = tubo + cola (base estática), 1 = abas de
           fundo + extensão alta, 3 = abas de topo + abas laterais da
           extensão. Repartido em fases sequenciais mais abaixo (uma aba de
           cada vez, pequenas antes de grandes) — estes valores só marcam
           fundo vs. topo para esse passo seguinte.
           foldSign: a cadeia do tubo usa -1 fixo (consistente por
           construção, direção de edge sempre da mesma orientação). As
           restantes peças (abas, cola) têm edges com direção herdada de
           buildFoldTree, que pode inverter-se — por isso usam
           defaultFoldSign, calculado a partir da geometria real. */
        nodes.forEach(function(n) {
            if (tubeKeys[n.key]) { n.foldSign = -1; n.animGroup = 0; return; }
            n.foldSign = defaultFoldSign(n, nodeByKey[n.parentKey]);
            if (n.key === glueFlap.key) { n.animGroup = 0; return; }
            if (n.key === extensionKey) { n.animGroup = 1; return; }
            if (extensionFlapKeys[n.key]) { n.animGroup = 3; return; }
            var parent = nodeByKey[n.parentKey];
            var cen = polyCentroid(n.points), parCen = parent ? polyCentroid(parent.points) : cen;
            n.animGroup = (cen.y > parCen.y) ? 1 : 3; /* abaixo da parede → fundo (1); acima → topo (3) */
        });

        /* Fecho sequencial, uma aba de cada vez (pedido 2026-12-17): tanto no
           fundo como no topo, as 4 abas (filhas directas de uma parede do
           tubo) fecham uma a seguir à outra, por ordem de área crescente —
           as duas abas pequenas (paredes B) primeiro, depois as duas grandes
           (paredes L). Cada aba ocupa a sua própria fase (animGroup
           individual); calcFoldWindows() já reparte o tempo em fatias iguais
           consecutivas sem sobreposição, então basta numerar por ordem.
           A lingueta de fecho do fundo (ver abaixo) é sempre a última fase
           do fundo, por fechar sobre/dentro das outras abas. */
        function sequenceFlaps(animGroupValue, startRank) {
            var flaps = nodes.filter(function(n) {
                return n.animGroup === animGroupValue && tubeKeys[n.parentKey] && n.key !== extensionKey;
            });
            flaps.sort(function(a, b) { return polyArea(a.points) - polyArea(b.points); });
            flaps.forEach(function(n, i) { n.animGroup = startRank + i; });
            return startRank + flaps.length;
        }

        /* Lingueta de fecho (standard FEFCO 0703): entre as abas de fundo uma
           delas tem uma lingueta bem mais comprida que dobra na diagonal e se
           enfia por baixo/dentro da fenda cortada na aba vizinha — essa é o
           tuque final que tranca o fundo. Identificada aqui (antes de
           sequenciar) pela "profundidade" (distância máxima ao longo da
           normal da aresta-pai) claramente maior que as restantes abas de
           fundo — mede quase o dobro da aba com o entalhe/fenda que a
           recebe. Marcada à parte para ficar sempre na última fase do fundo,
           independentemente da sua área (que não reflecte bem o seu papel). */
        var bottomFlaps = nodes.filter(function(n) {
            return n.animGroup === 1 && tubeKeys[n.parentKey] && n.key !== extensionKey;
        });
        var lingueta = null;
        if (bottomFlaps.length > 1) {
            function flapDepth(n) {
                var parent = nodeByKey[n.parentKey];
                var e = (parent && n.edge) ? n.edge : null;
                if (!e) return 0;
                var dx = e.x2 - e.x1, dy = e.y2 - e.y1, len = hypot(dx, dy) || 1;
                var nx = -dy / len, ny = dx / len;
                var maxd = 0;
                n.points.forEach(function(p) {
                    maxd = Math.max(maxd, Math.abs((p.x - e.x1) * nx + (p.y - e.y1) * ny));
                });
                return maxd;
            }
            var ranked = bottomFlaps.slice().sort(function(a, b) { return flapDepth(b) - flapDepth(a); });
            var longest = ranked[0], second = ranked[1];
            /* só distinguir se houver uma diferença clara (>30%) — senão as
               abas são todas parecidas (ex.: tipo sem lingueta) e não se mexe. */
            if (longest && second && flapDepth(longest) > flapDepth(second) * 1.3) {
                lingueta = longest;
                longest.animGroup = -1; /* marca temporária: excluída do sequenceFlaps do fundo */
            }
        }

        var nextRank = sequenceFlaps(1, 1);       /* fundo: fases 1..N (sem a lingueta) */
        if (lingueta) { lingueta.animGroup = nextRank; nextRank += 1; } /* lingueta: última fase do fundo */
        sequenceFlaps(3, nextRank);                /* topo: fases seguintes */

        /* Pontas triangulares recortadas nos cantos das abas (netos do tubo,
           não filhos diretos): ficam fora do sequenceFlaps acima, que só
           renumera filhos directos de uma parede do tubo, e mantinham o
           animGroup provisório (1 ou 3) atribuído antes do sequenciamento —
           colidindo com panel_3 (fase 1) e nunca dobrando (confirmado:
           panel_10/14/15 presos em animGroup=1 em vez de seguirem a fase já
           atribuída à aba-mãe). Propagar o animGroup final do pai directo. */
        nodes.forEach(function(n) {
            if (tubeKeys[n.key] || n.key === glueFlap.key || n.key === extensionKey) return;
            var parent = nodeByKey[n.parentKey];
            if (parent && !tubeKeys[parent.key]) n.animGroup = parent.animGroup;
        });

        /* build() renumera panel_N em BFS por ordem do array `nodes` (área
           decrescente), ignorando a ordem de descoberta deste mapper. Para
           que a cadeia do tubo (newRoot→…) saia numerada panel_0..3 antes das
           abas, reordenamos o array: tubo em ordem de distância da raiz
           (tubeChain, reindexado a partir de newRoot), depois o resto por
           área (como já era). */
        var rootIdxInChain = tubeChain.indexOf(newRoot.key);
        var tubeOrder = tubeChain.slice(rootIdxInChain).concat(tubeChain.slice(0, rootIdxInChain).reverse());
        var tubeRank = {};
        tubeOrder.forEach(function(k, i) { tubeRank[k] = i; });
        nodes.sort(function(a, b) {
            var ra = tubeRank[a.key], rb = tubeRank[b.key];
            if (ra !== undefined && rb !== undefined) return ra - rb;
            if (ra !== undefined) return -1;
            if (rb !== undefined) return 1;
            return polyArea(b.points) - polyArea(a.points);
        });
    }

    /* ── TemplateMapper FEFCO_0200 ─────────────────────────────── */
    function templateFEFCO_0200(nodes) {
        _rscAnimGroups(nodes, true);
    }

    /* ── TemplateMapper FEFCO_0216 ─────────────────────────────── */
    function templateFEFCO_0216(nodes) {
        _rscAnimGroups(nodes, false); /* fundo=ag1, topo=ag2 — animGroups por posição Y */
    }


    /* ── TemplateMapper FEFCO_0215 ─────────────────────────────── */
    function templateFEFCO_0215(nodes) {
        _rscAnimGroups(nodes, false, true); /* mesma ordem que 0216; skipReroot=true — ver docstring de _rscAnimGroups */

        var nodeByKey = {};
        nodes.forEach(function(n) { nodeByKey[n.key] = n; });
        var p0 = nodeByKey['panel_0'];
        if (!p0) return;

        function sharedEdgeOf(ptsA, ptsB) {
            var EPS = 4, bestLen = 0, bestEdge = null;
            for (var i = 0; i < ptsA.length; i++) {
                var a1 = ptsA[i], a2 = ptsA[(i+1)%ptsA.length];
                var dx = a2.x-a1.x, dy = a2.y-a1.y, segLen = hypot(dx,dy)||1;
                for (var j = 0; j < ptsB.length; j++) {
                    var b1 = ptsB[j], b2 = ptsB[(j+1)%ptsB.length];
                    if (Math.abs((b1.x-a1.x)*dy-(b1.y-a1.y)*dx)/segLen > 4) continue;
                    if (Math.abs((b2.x-a1.x)*dy-(b2.y-a1.y)*dx)/segLen > 4) continue;
                    var t1 = ((b1.x-a1.x)*dx+(b1.y-a1.y)*dy)/(segLen*segLen);
                    var t2 = ((b2.x-a1.x)*dx+(b2.y-a1.y)*dy)/(segLen*segLen);
                    var ov = (Math.min(Math.max(t1,t2),1)-Math.max(Math.min(t1,t2),0))*segLen;
                    if (ov > EPS && ov > bestLen) { bestLen = ov; bestEdge = {x1:a1.x,y1:a1.y,x2:a2.x,y2:a2.y}; }
                }
            }
            return bestEdge;
        }

        /* Parede-pai do lid = o nó com a MAIOR aresta partilhada com p0
           (nunca por posição no ranking de área, ver docstring abaixo) —
           normalmente a própria parede do tubo onde o lid dobra.
           Bug que isto corrige (confirmado 2026-12-16, FEFCO_0215): a
           versão anterior fixava 'panel_2' como a parede-pai, assumindo
           uma ordem de área estável (lid > parede-L > parede-W > abas).
           Mas a área da parede do tubo encolhe com H (largura×H), enquanto
           a área das abas de fundo (tuck-lock, profundidade fixa ~191mm,
           depende só de W) fica fixa — a partir de H≈180-190mm a aba de
           fundo da parede L ultrapassa a própria parede L em área, e
           'panel_2' passa a apontar para uma aba em vez da parede,
           colapsando a geometria (sintoma: "a caixa colapsa para um único
           painel" a partir de H≈162-180mm). Este bug é pré-existente,
           só nunca tinha sido testado com H tão baixo. */
        var p2 = null, bestLen = 0, bestEdgeOverall = null;
        nodes.forEach(function(n) {
            if (n === p0) return;
            var e = sharedEdgeOf(p0.points, n.points);
            if (!e) return;
            var dx = e.x2-e.x1, dy = e.y2-e.y1, len = hypot(dx,dy);
            if (len > bestLen) { bestLen = len; p2 = n; bestEdgeOverall = e; }
        });
        if (!p2) return;
        var sharedEdge = bestEdgeOverall;

        if (sharedEdge) {
            var edgeDx = sharedEdge.x2 - sharedEdge.x1, edgeDy = sharedEdge.y2 - sharedEdge.y1;
            var isVert = Math.abs(edgeDy) > Math.abs(edgeDx);
            if (isVert ? (edgeDy < 0) : (edgeDx < 0))
                sharedEdge = { x1: sharedEdge.x2, y1: sharedEdge.y2, x2: sharedEdge.x1, y2: sharedEdge.y1 };
        }

        p2.parentKey = null; p2.edge = null;
        p0.parentKey = p2.key; p0.edge = sharedEdge;
        /* animGroup 5: fecha depois dos 4 grupos de _rscAnimGroups (1-4,
           ver acima) — é a aba/painel de fecho final (lid), tem de cobrir
           todas as outras abas já fechadas. */
        p0.angle = 90; p0.foldSign = 1; p0.animGroup = 5;
        p0._dvInverted = true;
    }

    /* ── TemplateMapper FEFCO_0427 ─────────────────────────────── */
    function templateFEFCO_0427(nodes) {
        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });

        var animMap = {
            'panel_0': 0, 'panel_2': 0, 'panel_4': 0,
            'panel_13': 0, 'panel_14': 0, 'panel_11': 0, 'panel_12': 0,
            'panel_5': 1, 'panel_6': 1, 'panel_17': 1, 'panel_18': 1, 'panel_7': 1, 'panel_8': 1,
            'panel_9': 2, 'panel_10': 2, 'panel_15': 2, 'panel_16': 2, 'panel_1': 3, 'panel_3': 3,
        };
        nodes.forEach(function (n) { n.animGroup = animMap[n.key] !== undefined ? animMap[n.key] : 0; n.foldSign = -1; });

        function sharedEdge427(nA, nB) {
            var ptsA = nA.points, ptsB = nB.points, EPS = 6, bestLen = 0, bestEdge = null;
            for (var i = 0; i < ptsA.length; i++) {
                var a1=ptsA[i], a2=ptsA[(i+1)%ptsA.length], dx=a2.x-a1.x, dy=a2.y-a1.y, segLen=hypot(dx,dy)||1;
                for (var j = 0; j < ptsB.length; j++) {
                    var b1=ptsB[j], b2=ptsB[(j+1)%ptsB.length];
                    if (Math.abs((b1.x-a1.x)*dy-(b1.y-a1.y)*dx)/segLen>EPS) continue;
                    if (Math.abs((b2.x-a1.x)*dy-(b2.y-a1.y)*dx)/segLen>EPS) continue;
                    var t1=((b1.x-a1.x)*dx+(b1.y-a1.y)*dy)/(segLen*segLen);
                    var t2=((b2.x-a1.x)*dx+(b2.y-a1.y)*dy)/(segLen*segLen);
                    var ov=(Math.min(Math.max(t1,t2),1)-Math.max(Math.min(t1,t2),0))*segLen;
                    if (ov>EPS && ov>bestLen) { bestLen=ov; bestEdge={x1:a1.x,y1:a1.y,x2:a2.x,y2:a2.y}; }
                }
            }
            return bestEdge;
        }

        var p5=nodeByKey['panel_5'], p6=nodeByKey['panel_6'];
        if (p5) { var b5=bbox(p5.points); p5.edge={x1:b5.x1,y1:b5.y0,x2:b5.x1,y2:b5.y1}; }
        if (p6) { var b6=bbox(p6.points); p6.edge={x1:b6.x0,y1:b6.y1,x2:b6.x0,y2:b6.y0}; }
        var p2=nodeByKey['panel_2'];
        if (p2) { var b2=bbox(p2.points); p2.edge={x1:b2.x0,y1:b2.y1,x2:b2.x1,y2:b2.y1}; p2.foldSign=1; }
        var p4=nodeByKey['panel_4'], p13=nodeByKey['panel_13'], p14=nodeByKey['panel_14'];
        if (p13&&p4) { p13.parentKey='panel_4'; p13.edge=sharedEdge427(p13,p4)||p13.edge; p13.foldSign=1; }
        if (p14&&p4) { p14.parentKey='panel_4'; p14.edge=sharedEdge427(p14,p4)||p14.edge; p14.foldSign=1; }
        var p1=nodeByKey['panel_1'], p3=nodeByKey['panel_3'];
        if (p1) { var b1=bbox(p1.points); p1.edge={x1:b1.x1,y1:b1.y1,x2:b1.x0,y2:b1.y1}; p1.foldSign=-1; }
        if (p3) { var b3=bbox(p3.points); p3.edge={x1:b3.x1,y1:b3.y1,x2:b3.x0,y2:b3.y1}; p3.foldSign=defaultFoldSign(p3,nodeByKey[p3.parentKey]); }
    }

    /* ── TemplateMapper FEFCO_04XX ─────────────────────────────── */
    function templateFEFCO_04XX(nodes) { templateGeneric(nodes); }

    /* ── Mapper genérico por conectividade de FOLD ─────────────────
       Para caixas onde o DCEL escolhe um root errado (ex.: a tampa em vez do
       tubo). Escolhe o root pela MAIOR conectividade de fold edges, refaz a
       árvore por BFS priorizando folds (1º passe folds, 2º passe cuts), e
       deriva foldSign (geometria) + animGroup (profundidade). */
    function _foldTreeByConnectivity(nodes) {
        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });
        var adj = nodes._adj || {};

        function foldDegree(k) {
            return (adj[k] || []).filter(function (l) { return l.isFold; }).length;
        }
        var root = nodes[0];
        nodes.forEach(function (n) {
            var d = foldDegree(n.key), dr = foldDegree(root.key);
            if (d > dr || (d === dr && polyArea(n.points) > polyArea(root.points))) root = n;
        });

        var seen = {}, foldQ = [root.key], cutQ = [];
        seen[root.key] = true;
        root.parentKey = null; root.edge = null;

        function processQueue(q, foldOnly) {
            while (q.length) {
                var cur = q.shift();
                (adj[cur] || []).forEach(function (lk) {
                    if (seen[lk.otherKey]) return;
                    if (foldOnly && !lk.isFold) { cutQ.push({ from: cur, lk: lk }); return; }
                    seen[lk.otherKey] = true;
                    var child = nodeByKey[lk.otherKey];
                    if (child) { child.parentKey = cur; child.edge = lk.edge; child.isFoldEdge = lk.isFold; }
                    if (lk.isFold) foldQ.push(lk.otherKey); else cutQ.push(lk.otherKey);
                });
            }
        }
        processQueue(foldQ, true);
        var cutKeys = [];
        cutQ.forEach(function (item) {
            if (typeof item === 'string') { cutKeys.push(item); return; }
            if (!seen[item.lk.otherKey]) {
                seen[item.lk.otherKey] = true;
                var child = nodeByKey[item.lk.otherKey];
                if (child) { child.parentKey = item.from; child.edge = item.lk.edge; child.isFoldEdge = false; }
                cutKeys.push(item.lk.otherKey);
            }
        });
        processQueue(cutKeys, false);
        nodes.forEach(function (n) { if (!seen[n.key]) { n.parentKey = root.key; n.edge = null; } });

        /* Esticar o edge de vinco para a aresta REAL mais longa do próprio
           polígono do filho, quando o segmento devolvido pelo BFS é só um
           fragmento curto da fronteira (ex.: fundos crash-lock onde a linha
           de dobra do SVG é cortada em vários troços pelos entalhes das
           abas vizinhas — buildFoldTree só funde troços que pertencem à
           MESMA ligação par-a-par, não troços que ficam entre o mesmo par
           de painéis mas intercalados com ligações a outros vizinhos).
           Troca o edge pelo lado do polígono do filho mais longo que seja
           colinear (mesma direção, ±3°) e mais próximo do fragmento
           original — preserva a direção/posição física real, só usa mais
           do que o fragmento mínimo que o BFS encontrou primeiro.
           Confirmado no FEFCO_0426: fundo crash-lock tinha o fold do canto
           (142mm, ~3.4° de inclinação) em vez da fronteira dominante
           horizontal (~850mm), desalinhando ligeiramente a dobra ("pico"
           subtil ao fechar). */
        nodes.forEach(function (n) {
            if (!n.isFoldEdge || !n.edge || !n.points || n.points.length < 2) return;
            var e = n.edge;
            var edx = e.x2 - e.x1, edy = e.y2 - e.y1;
            var elen = hypot(edx, edy);
            if (elen < 1) return;
            var eux = edx / elen, euy = edy / elen;
            var best = null, bestLen = elen;
            for (var i = 0; i < n.points.length; i++) {
                var a = n.points[i], b = n.points[(i + 1) % n.points.length];
                var dx = b.x - a.x, dy = b.y - a.y;
                var len = hypot(dx, dy);
                if (len <= bestLen) continue;
                var ux = dx / len, uy = dy / len;
                /* colinear ao edge original: mesma direção (±3°, cos>0.998),
                   sentido pode estar invertido */
                var cosAng = Math.abs(ux * eux + uy * euy);
                if (cosAng < 0.998) continue;
                /* e perto da mesma reta (não só mesma direção) — distância
                   perpendicular do ponto médio do edge original à reta a→b */
                var mx = (e.x1 + e.x2) / 2, my = (e.y1 + e.y2) / 2;
                var d = Math.abs((mx - a.x) * dy - (my - a.y) * dx) / len;
                if (d > 5) continue;
                best = { x1: a.x, y1: a.y, x2: b.x, y2: b.y };
                bestLen = len;
            }
            if (best) n.edge = best;
        });

        var depth = {}, dq = [root.key];
        depth[root.key] = 0;
        while (dq.length) {
            var cur = dq.shift();
            nodes.forEach(function (n) {
                if (n.parentKey === cur && depth[n.key] === undefined) {
                    depth[n.key] = depth[cur] + 1; dq.push(n.key);
                }
            });
        }

        nodes.forEach(function (n) {
            if (n.parentKey == null) { n.foldSign = -1; n.animGroup = 0; return; }
            n.foldSign = defaultFoldSign(n, nodeByKey[n.parentKey] || null);
            n.animGroup = depth[n.key] !== undefined ? depth[n.key] : 1;
        });
    }

    /* ── TemplateMapper FEFCO_0426 ─────────────────────────────────
       Caixa com fundo automático (crash-lock) + tampa com aba de fecho.
       panel_5/panel_6 (pré-árvore) são as FENDAS cortadas na base onde as
       linguetas do fundo (panel_4) encaixam — não são painéis físicos a
       desenhar/dobrar, são buracos: todas as suas ligações são por corte
       (nenhuma por vinco). Removidos de `nodes` antes da árvore de dobras
       ser construída, para não aparecerem como meshes soltos no 3D.

       panel_12/panel_13 (pré-árvore) são tiras MUITO estreitas (confirmado
       no SVG: ~394×17, razão ~23:1) presas ao fundo por vinco de um lado e
       corte curto nas pontas — é o relevo de uma lingueta de dobra dupla
       (tipo Z) que o DCEL só liga ao pai por UMA aresta de vinco (a outra
       linha paralela fica como fronteira interna do próprio painel pai, não
       como ligação distinta), não um painel rígido que a engine 3D consiga
       dobrar com sentido físico. Identificadas pela proporção de aspeto da
       bbox (lado maior ≥10× o menor) — nenhum painel real da caixa chega
       perto dessa proporção. Removidas (tal como as fendas) antes da árvore
       de dobras, para não aparecerem como meshes soltos no 3D. */
    function _removeFEFCO_0426Holes(nodes) {
        var adj = nodes._adj || {};
        function isHole(n) {
            var links = adj[n.key] || [];
            return links.length > 0 && links.every(function (l) { return !l.isFold; });
        }
        function isDoubleFoldSliver(n) {
            var b = bbox(n.points);
            var w = b.x1 - b.x0, h = b.y1 - b.y0;
            if (w < 1 || h < 1) return false;
            var ratio = Math.max(w, h) / Math.min(w, h);
            return ratio >= 10;
        }
        var toRemove = nodes.filter(function (n) { return isHole(n) || isDoubleFoldSliver(n); });
        toRemove.forEach(function (h) {
            var idx = nodes.indexOf(h);
            if (idx >= 0) nodes.splice(idx, 1);
        });
    }

    /* Corta um polígono por uma polilinha de corte (sequência de pontos,
       y variável ao longo de x — não uma única recta) usando Sutherland-
       Hodgman generalizado: para cada aresta do polígono, decide de que
       lado da polilinha cada ponto cai (acima/abaixo do y interpolado da
       polilinha nesse x) e corta nas transições. A polilinha deve cobrir
       todo o intervalo de x do polígono (estende-se horizontalmente a
       partir do seu primeiro/último ponto, se for preciso). */
    function _splitPolyByCutline(pts, cutline) {
        var cl = cutline.slice().sort(function (a, b) { return a.x - b.x; });
        function cutYAt(x) {
            if (x <= cl[0].x) return cl[0].y;
            if (x >= cl[cl.length - 1].x) return cl[cl.length - 1].y;
            for (var i = 0; i < cl.length - 1; i++) {
                var a = cl[i], b = cl[i + 1];
                if (x >= a.x && x <= b.x) {
                    var t = (b.x - a.x) > 1e-9 ? (x - a.x) / (b.x - a.x) : 0;
                    return a.y + t * (b.y - a.y);
                }
            }
            return cl[cl.length - 1].y;
        }
        var top = [], bottom = [];
        for (var i = 0; i < pts.length; i++) {
            var a = pts[i], b = pts[(i + 1) % pts.length];
            var aCut = cutYAt(a.x), bCut = cutYAt(b.x);
            var aIn = a.y <= aCut, bIn = b.y <= bCut;
            if (aIn) top.push(a); else bottom.push(a);
            if (aIn !== bIn) {
                /* intersecção aproximada: amostra o segmento a→b e procura o
                   ponto onde cruza a polilinha (suficiente para polilinhas
                   quase horizontais como esta, sem precisar de solver exacto) */
                var steps = 40, prevSide = aIn, ix = a.x, iy = a.y;
                for (var s = 1; s <= steps; s++) {
                    var t = s / steps;
                    var px = a.x + t * (b.x - a.x), py = a.y + t * (b.y - a.y);
                    var side = py <= cutYAt(px);
                    if (side !== prevSide) { ix = px; iy = cutYAt(px); break; }
                }
                top.push({ x: ix, y: iy });
                bottom.push({ x: ix, y: iy });
            }
        }
        return { top: top, bottom: bottom };
    }

    /* Divide panel_4 (fundo crash-lock) em duas metades que dobram uma sobre
       a outra. A dobra NÃO é uma única recta: segue as DUAS guias de vinco
       reais das antigas linguetas finas (já removidas por
       _removeFEFCO_0426Holes), cada uma na sua própria altura y — ficam no
       prolongamento exacto de cada guia, mesmo que as duas não estejam
       perfeitamente niveladas entre si — ligadas por um segmento recto no
       pequeno troço central sem vinco no SVG (pedido 2026-12-17, 2ª
       iteração: "ao invés de uma linha são duas no seguimento das linhas já
       existentes"). bottomB (metade de baixo) passa a filha de bottomA pela
       própria linha de corte, preservando angle=90 (sem isso o engine 3D
       colapsa a transformação — confirmado em tentativa anterior). */
    function _splitFEFCO_0426Bottom(nodes) {
        var adj = nodes._adj || {};
        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });

        /* fundo = filho directo do root com maior área (confirmado: panel_4) */
        var root = nodes.filter(function (n) { return n.parentKey == null; })[0];
        if (!root) return;
        var children = nodes.filter(function (n) { return n.parentKey === root.key; });
        if (!children.length) return;
        var bottom = children.slice().sort(function (a, b) { return polyArea(b.points) - polyArea(a.points); })[0];
        if (!bottom) return;

        /* linhas de vinco remanescentes no fundo, próximas da horizontal,
           fora do eixo da aresta-pai (evita confundir com o fold para o root) */
        var b = bbox(bottom.points);
        var candidates = (adj[bottom.key] || []).filter(function (lk) {
            if (!lk.isFold || lk.otherKey === root.key) return false;
            var e = lk.edge;
            return Math.abs(e.y2 - e.y1) < Math.abs(e.x2 - e.x1); /* ~horizontal */
        });
        if (candidates.length < 2) return;
        /* ordenar por x (esquerda/direita) e construir a polilinha de corte:
           guia esquerda → segmento central (liga as duas pontas interiores)
           → guia direita, cada guia na SUA PRÓPRIA altura y. */
        var guides = candidates.map(function (lk) { return lk.edge; })
            .sort(function (e1, e2) {
                return Math.min(e1.x1, e1.x2) - Math.min(e2.x1, e2.x2);
            });
        var left = guides[0], right = guides[guides.length - 1];
        var leftPts  = [{ x: left.x1,  y: left.y1  }, { x: left.x2,  y: left.y2  }].sort(function (a, c) { return a.x - c.x; });
        var rightPts = [{ x: right.x1, y: right.y1 }, { x: right.x2, y: right.y2 }].sort(function (a, c) { return a.x - c.x; });
        var cutline = [leftPts[0], leftPts[1], rightPts[0], rightPts[1]];
        if (cutline[0].y <= b.y0 + 2 || cutline[cutline.length - 1].y >= b.y1 - 2) return;

        var halves = _splitPolyByCutline(bottom.points, cutline);
        if (halves.top.length < 3 || halves.bottom.length < 3) return;

        var cutYAvg = (leftPts[1].y + rightPts[0].y) / 2;
        var topHalf = {
            key: bottom.key, id: bottom.key,
            parentKey: bottom.parentKey, edge: bottom.edge, isFoldEdge: bottom.isFoldEdge,
            points: halves.top, angle: 90, foldSign: bottom.foldSign
        };
        var bottomHalf = {
            key: '__0426_bottomB', id: '__0426_bottomB',
            parentKey: topHalf.key, edge: { x1: b.x0, y1: cutYAvg, x2: b.x1, y2: cutYAvg }, isFoldEdge: true,
            points: halves.bottom, angle: 90, foldSign: -1
        };

        /* filhos reais do fundo (abas/pontas) ficam com a metade a que
           pertencem por posição do seu ponto de ligação (edge) */
        nodes.forEach(function (n) {
            if (n.parentKey !== bottom.key) return;
            var e = n.edge;
            var ey = e ? (e.y1 + e.y2) / 2 : 0;
            if (ey > cutYAvg) n.parentKey = bottomHalf.key;
        });

        var idx = nodes.indexOf(bottom);
        nodes.splice(idx, 1, topHalf, bottomHalf);
    }

    function templateFEFCO_0426(nodes) {
        _removeFEFCO_0426Holes(nodes);
        _foldTreeByConnectivity(nodes);
        /* _splitFEFCO_0426Bottom(nodes); — desactivado 2026-12-17: o SVG
           actual não tem uma única guia de vinco recta de ponta a ponta
           (são 2 guias a alturas ligeiramente diferentes + troço central
           sem vinco); uma fronteira de corte em ziguezague rasga visualmente
           o mesh no 3D porque o motor só dobra em torno de um eixo recto
           (ver buildChild em dieline_engine.js). À espera de um SVG novo do
           cliente com essa linha de vinco toda azul e contínua antes de
           reactivar o split. */
    }

    /* ── TemplateMapper FEFCO_0473 ─────────────────────────────────
       Caixa com fita biadesiva (montagem rápida). Tem uma aba de canto que
       dobra na diagonal — daí a topologia de fold ser pouco intuitiva.

       Bug confirmado no mapper genérico por conectividade: a fronteira
       entre a parede principal e duas das paredes seguintes (as que ficam
       geometricamente "por baixo" dela no SVG planificado) é feita por
       linha de CORTE, não vinco — por isso _foldTreeByConnectivity liga-as
       directamente à parede principal (fallback de corte, sem dobra real),
       em vez de as ligar pela sua verdadeira aresta de vinco LATERAL (que
       as liga entre si, não à parede principal). Corrigido abaixo por
       reatribuição pós-processamento, usando nodes._adj (todas as arestas
       reais) para encontrar essa ligação por vinco ignorada pelo BFS. */
    function templateFEFCO_0473(nodes) {
        _foldTreeByConnectivity(nodes);
        _fixFEFCO_0473_sideFolds(nodes);
    }

    /* Para cada par de nós actualmente ligados ao mesmo pai por uma aresta
       de CORTE curta, procura em _adj se existe entre eles uma aresta de
       VINCO mais longa que o algoritmo genérico ignorou (porque ambos já
       estavam "vistos" quando essa aresta foi processada) — e, se existir,
       reatribui um dos dois como filho do outro por essa aresta real. */
    function _fixFEFCO_0473_sideFolds(nodes) {
        var adj = nodes._adj || {};
        var nodeByKey = {};
        nodes.forEach(function(n) { nodeByKey[n.key] = n; });

        function bbox(points) {
            var x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
            points.forEach(function(p) {
                if (p.x<x0) x0=p.x; if (p.x>x1) x1=p.x;
                if (p.y<y0) y0=p.y; if (p.y>y1) y1=p.y;
            });
            return { x0:x0, y0:y0, x1:x1, y1:y1 };
        }

        /* Confirmado por inspecção visual (não um algoritmo genérico): dois
           pares específicos desta caixa têm vinco real entre si que
           _foldTreeByConnectivity ignora (liga cada um deles ao pai errado
           por uma aresta de corte mais curta encontrada primeiro no BFS).
           Identificam-se por geometria (bbox), não por key — a key muda
           consoante a ordem de processamento do DCEL, a posição não. */
        var pairs = [
            /* painel ~(1016,1002)-(1875,1580) vs painel ~(721,1002)-(1016,1580):
               fronteira vertical em x≈1016 — vinco real, ignorado. */
            { a: {x:1445, y:1290}, b: {x:868, y:1290} },
            /* painel ~(1875,1002)-(2169,1580) vs painel ~(2169,1002)-(2413,1580):
               fronteira vertical em x≈2169 — vinco real, ignorado. */
            { a: {x:2022, y:1290}, b: {x:2291, y:1290} },
            /* painel ~(426,1002)-(721,1580) vs painel ~(721,1002)-(1016,1580):
               fronteira vertical em x≈721 — vinco real, ignorado (o primeiro
               estava ligado por corte ao painel acima, y≈1002). */
            { a: {x:573, y:1290}, b: {x:868, y:1290} },
            /* painel à direita ~(1875,1002)-(2169,1580) vs painel grande
               ~(1016,1002)-(1875,1580): vinco directo (aresta vertical
               longa em x≈1875, y 1030-1580). Forçar o da direita como
               filho do grande (childIsA=false) — o grande é quem liga à
               base (ver par seguinte), não o contrário. */
            { a: {x:1445, y:1290}, b: {x:2022, y:1290}, childIsA: false },
            /* triângulo ~(1478,1002)-(1875,1200) [já filho da base por
               vinco genuíno] vs painel grande ~(1016,1002)-(1875,1580):
               partilham DOIS segmentos de fronteira consecutivos (um "V")
               — (1478,1002)-(1705,1200) é CORTE, mas (1705,1200)-(1875,1030)
               é VINCO real. O merge genérico de _adj só guarda o 1º
               segmento encontrado (corte) e descarta o 2º — por isso este
               vinco nunca aparece em nodes._adj. Usar a aresta explícita
               (confirmada no SVG original, id170) em vez de procurar em
               _adj. Forçar o grande como filho do triângulo — assim o
               grupo inteiro (grande + direita) liga à base via o
               triângulo, que é a única ligação de vinco real existente. */
            {
                a: {x:1676, y:1116}, b: {x:1445, y:1290}, childIsA: false,
                explicitEdge: { x1: 1704.59, y1: 1200.44, x2: 1874.67, y2: 1030.37 },
            },
            /* painel ~(1903,86)-(2235,1002) vs aba pequena ~(2220,86)-(2413,1002):
               fronteira em "zigzag" (tranqueta de fecho) — os 2 segmentos
               longos externos (x≈2220) são VINCO real; os 3 curtos do
               dente central são corte. _adj só guarda o 1º encontrado
               (corte). Aresta explícita confirmada no SVG original. */
            {
                a: {x:2069, y:544}, b: {x:2316, y:544}, childIsA: false,
                explicitEdge: { x1: 2220.49, y1: 657.61, x2: 2220.49, y2: 1002.02 },
                invertFoldSign: true,
            },
            /* painel ~(426,86)-(999,1002) vs aba pequena ~(350,431)-(435,658):
               padrão em espelho — o segmento CURTO central do dente
               (x≈434.7, y 439-649) é VINCO real; os longos externos
               (x≈426) são corte. Aresta explícita confirmada no SVG
               original (id177). */
            {
                a: {x:712, y:544}, b: {x:392, y:544}, childIsA: false,
                explicitEdge: { x1: 434.66, y1: 439.34, x2: 434.66, y2: 649.11 },
            },
        ];

        function findByApproxCenter(pt) {
            var best = null, bestD = Infinity;
            nodes.forEach(function(n) {
                var bb = bbox(n.points);
                var cx = (bb.x0+bb.x1)/2, cy = (bb.y0+bb.y1)/2;
                var d = Math.hypot(cx-pt.x, cy-pt.y);
                if (d < bestD) { bestD = d; best = n; }
            });
            return bestD < 80 ? best : null;
        }

        pairs.forEach(function(pair) {
            var a = findByApproxCenter(pair.a);
            var b = findByApproxCenter(pair.b);
            if (!a || !b) return;
            /* encontrar a aresta de vinco real entre a e b em _adj */
            var link = pair.explicitEdge
                ? { edge: pair.explicitEdge, isFold: true }
                : (adj[a.key] || []).filter(function(lk) { return lk.otherKey === b.key && lk.isFold; })[0];
            if (!link) return;
            var child, parent;
            if (pair.childIsA !== undefined) {
                /* par com papel explícito (não inferido por profundidade) */
                child = pair.childIsA ? a : b;
                parent = child === a ? b : a;
            } else {
                /* religar o que estiver mais fundo na árvore (para não
                   inverter a hierarquia do lado já correcto) ao outro. */
                var aDepthFromRoot = 0, cur = a;
                while (cur && cur.parentKey) { aDepthFromRoot++; cur = nodeByKey[cur.parentKey]; }
                var bDepthFromRoot = 0; cur = b;
                while (cur && cur.parentKey) { bDepthFromRoot++; cur = nodeByKey[cur.parentKey]; }
                child = aDepthFromRoot >= bDepthFromRoot ? a : b;
                parent = child === a ? b : a;
            }
            var childLink = pair.explicitEdge
                ? link
                : (adj[child.key] || []).filter(function(lk) { return lk.otherKey === parent.key && lk.isFold; })[0];
            if (!childLink) return;
            child.parentKey = parent.key;
            child.edge = childLink.edge;
            child.isFoldEdge = true;
            if (pair.invertFoldSign) child._invertFoldSign = true;
        });

        /* Recalcular profundidade (animGroup) e foldSign depois da religação,
           tal como _foldTreeByConnectivity faz no fim. */
        var root = nodes.filter(function(n) { return n.parentKey == null; })[0];
        if (!root) return;
        var depth = {}, dq = [root.key];
        depth[root.key] = 0;
        while (dq.length) {
            var cur2 = dq.shift();
            nodes.forEach(function(n) {
                if (n.parentKey === cur2 && depth[n.key] === undefined) {
                    depth[n.key] = depth[cur2] + 1; dq.push(n.key);
                }
            });
        }
        nodes.forEach(function(n) {
            if (n.parentKey == null) { n.foldSign = -1; n.animGroup = 0; return; }
            n.foldSign = defaultFoldSign(n, nodeByKey[n.parentKey] || null);
            if (n._invertFoldSign) n.foldSign *= -1;
            n.animGroup = depth[n.key] !== undefined ? depth[n.key] : 1;
        });

        /* Grupo "tampa de fecho automático" confirmado: APENAS o triângulo
           ~(1478,1002)-(1875,1200) + o painel grande ~(1016,1002)-(1875,1580)
           (seu filho directo) levantam juntos, isolados, ANTES do resto da
           caixa. Os descendentes do grande (painel direito e os seus
           próprios filhos) NÃO entram neste grupo — dobram depois, na
           sequência normal. O triângulo (charneira real com a base) fecha
           a 180° para o conjunto ficar deitado sobre a base; mantém a cor
           de parede normal (não de tampa) apesar do ângulo de 180°. */
        (function() {
            var byKeyNow = {};
            nodes.forEach(function(n) { byKeyNow[n.key] = n; });
            var hinge = findByApproxCenter({x:1676, y:1116});
            if (!hinge) return;
            hinge = byKeyNow[hinge.key];
            var child = nodes.filter(function(n) { return n.parentKey === hinge.key; })[0];
            var groupKeys = { };
            groupKeys[hinge.key] = true;
            if (child) groupKeys[child.key] = true;
            /* isolar animGroup: grupo abre primeiro (0); resto sobe +1 */
            nodes.forEach(function(n) {
                if (groupKeys[n.key] || n.parentKey == null) return;
                n.animGroup = (n.animGroup || 0) + 1;
            });
            Object.keys(groupKeys).forEach(function(k) { byKeyNow[k].animGroup = 0; });
            hinge.angle = 180;
            hinge._lidColor = false;
            if (child) {
                child.angle = 180;
                child._lidColor = false;
                /* todos os descendentes do grande (filhos directos e
                   netos) tiveram o foldSign calculado pela geometria 2D
                   assumindo o pai na orientação normal (de pé) — mas o
                   grande ficou deitado (angle=180), por isso dobram todos
                   para o lado errado. Inverter o foldSign de toda a
                   subárvore abaixo do grande. */
                var descKeys = {}; descKeys[child.key] = true;
                var ch = true;
                while (ch) {
                    ch = false;
                    nodes.forEach(function(n) {
                        if (!descKeys[n.key] && n.parentKey && descKeys[n.parentKey]) {
                            descKeys[n.key] = true; ch = true;
                        }
                    });
                }
                nodes.forEach(function(n) {
                    if (n.key !== child.key && descKeys[n.key]) n.foldSign *= -1;
                });
            }
        })();

        /* Ordem de fecho pedida: {painel direito, painel esquerdo do
           grande, e os seus filhos/netos} (identificados por bbox) fecham
           ANTES de {as duas paredes laterais da base e as suas abas}.
           Trocar os animGroup relativos entre os dois blocos, mantendo a
           ordem interna de cada um. */
        (function() {
            var byKeyNow = {};
            nodes.forEach(function(n) { byKeyNow[n.key] = n; });
            function at(pt) {
                var best = null, bestD = Infinity;
                nodes.forEach(function(n) {
                    var bb = bbox(n.points);
                    var cx = (bb.x0+bb.x1)/2, cy = (bb.y0+bb.y1)/2;
                    var d = Math.hypot(cx-pt.x, cy-pt.y);
                    if (d < bestD) { bestD = d; best = n; }
                });
                return bestD < 80 ? byKeyNow[best.key] : null;
            }
            /* bloco A: as duas paredes laterais da base + toda a sua
               subárvore (abas) — fecham DEPOIS. Semeado só pelas duas
               paredes (panel_1≈2069,544 e panel_2≈1162,544); a expansão
               de subárvore abaixo apanha as suas abas automaticamente,
               evitando errar as coordenadas das abas (que mudam de key). */
            var blockASeeds = [
                at({x:2069, y:544}),  /* parede direita da base */
                at({x:1162, y:544}),  /* parede esquerda da base */
            ].filter(Boolean);
            var blockAKeys = {};
            blockASeeds.forEach(function(n) { blockAKeys[n.key] = true; });
            var chA = true;
            while (chA) {
                chA = false;
                nodes.forEach(function(n) {
                    if (!blockAKeys[n.key] && n.parentKey && blockAKeys[n.parentKey]) {
                        blockAKeys[n.key] = true; chA = true;
                    }
                });
            }
            var blockA = blockASeeds;
            /* bloco B: painel direito/esquerdo do grande + filhos (fecham ANTES) */
            var blockB = [
                at({x:2022, y:1290}), /* painel direito do grande */
                at({x:868, y:1290}),  /* painel esquerdo do grande */
            ].filter(Boolean);
            /* expandir bloco B para incluir os seus filhos (netos do grande) */
            var blockBKeys = {};
            blockB.forEach(function(n) { blockBKeys[n.key] = true; });
            var ch2 = true;
            while (ch2) {
                ch2 = false;
                nodes.forEach(function(n) {
                    if (!blockBKeys[n.key] && n.parentKey && blockBKeys[n.parentKey]) {
                        blockBKeys[n.key] = true; ch2 = true;
                    }
                });
            }
            var blockAKeyList = Object.keys(blockAKeys);
            if (!blockAKeyList.length || !Object.keys(blockBKeys).length) return;
            /* menor animGroup actual de cada bloco, para preservar a ordem
               interna relativa (apenas desloca o bloco inteiro). */
            var minA = Math.min.apply(null, blockAKeyList.map(function(k){return byKeyNow[k].animGroup;}));
            var minB = Math.min.apply(null, Object.keys(blockBKeys).map(function(k){return byKeyNow[k].animGroup;}));
            if (minB < minA) {
                /* já está na ordem pedida (B antes de A) */
                return;
            }
            /* trocar: B passa a começar onde A começava, A passa a seguir
               depois do fim de B (preservando as suas ordens internas). */
            var shiftBtoA = minA - minB;
            var maxBafterShift = Math.max.apply(null, Object.keys(blockBKeys).map(function(k){return byKeyNow[k].animGroup + shiftBtoA;}));
            var shiftAafterB = (maxBafterShift + 1) - minA;
            nodes.forEach(function(n) {
                if (blockBKeys[n.key]) { n.animGroup += shiftBtoA; return; }
                if (blockAKeys[n.key]) { n.animGroup += shiftAafterB; return; }
            });
        })();

        /* panel_7 (aba, filho de panel_5) deve dobrar ANTES de panel_5.
           Trocar os seus animGroup. */
        (function() {
            var byKeyNow = {};
            nodes.forEach(function(n) { byKeyNow[n.key] = n; });
            function at(pt) {
                var best = null, bestD = Infinity;
                nodes.forEach(function(n) {
                    var bb = bbox(n.points);
                    var cx = (bb.x0+bb.x1)/2, cy = (bb.y0+bb.y1)/2;
                    var d = Math.hypot(cx-pt.x, cy-pt.y);
                    if (d < bestD) { bestD = d; best = n; }
                });
                return bestD < 80 ? byKeyNow[best.key] : null;
            }
            var p5 = at({x:712, y:544});
            var p7 = at({x:392, y:544});
            if (!p5 || !p7) return;
            var tmp = p5.animGroup;
            p5.animGroup = p7.animGroup;
            p7.animGroup = tmp;
        })();
    }

    /* ── TemplateMapper FEFCO_0422 ─────────────────────────────── */
    function templateFEFCO_0422(nodes) {
        var nodeByKey = {};
        nodes.forEach(function (n) { nodeByKey[n.key] = n; });
        nodes.forEach(function (n) {
            n._depth = (n.parentKey==null) ? 0 : ((nodeByKey[n.parentKey]||{})._depth||0)+1;
        });
        var rootArea = nodes[0] ? polyArea(nodes[0].points) : 1;
        var hasChildren = {};
        nodes.forEach(function(n) { if (n.parentKey!=null) hasChildren[n.parentKey]=true; });
        var kept = nodes.filter(function(n) {
            if (n.parentKey==null) return true;
            return polyArea(n.points)/(rootArea||1) >= 0.03 || hasChildren[n.key];
        });
        nodes.length=0; kept.forEach(function(n){nodes.push(n);}); nodeByKey={};
        nodes.forEach(function(n){nodeByKey[n.key]=n;});

        function fullSharedEdge(nA, nB) {
            var ptsA=nA.points, ptsB=nB.points, EPS=4, bestLen=0, bestEdge=null;
            for (var i=0;i<ptsA.length;i++) {
                var a1=ptsA[i],a2=ptsA[(i+1)%ptsA.length],dx=a2.x-a1.x,dy=a2.y-a1.y,segLen=hypot(dx,dy)||1,ux=dx/segLen,uy=dy/segLen;
                var hasCol=false;
                for(var j=0;j<ptsB.length;j++){if(Math.abs((ptsB[j].x-a1.x)*dy-(ptsB[j].y-a1.y)*dx)/segLen<EPS){hasCol=true;break;}}
                if(!hasCol)continue;
                var tsA=ptsA.map(function(p){return(p.x-a1.x)*ux+(p.y-a1.y)*uy;});
                var tsB=ptsB.map(function(p){var d=Math.abs((p.x-a1.x)*dy-(p.y-a1.y)*dx)/segLen;return d<EPS?(p.x-a1.x)*ux+(p.y-a1.y)*uy:null;}).filter(function(t){return t!==null;});
                if(!tsB.length)continue;
                var minA=Math.min.apply(null,tsA),maxA=Math.max.apply(null,tsA),minB=Math.min.apply(null,tsB),maxB=Math.max.apply(null,tsB);
                var oMin=Math.max(minA,minB),oMax=Math.min(maxA,maxB);
                if(oMax-oMin<=EPS)continue;
                if(oMax-oMin>bestLen){
                    bestLen=oMax-oMin;
                    var p1={x:a1.x+ux*oMin,y:a1.y+uy*oMin},p2={x:a1.x+ux*oMax,y:a1.y+uy*oMax};
                    var nx=-uy,ny=ux,cen=polyCentroid(nA.points),side=(cen.x-p1.x)*nx+(cen.y-p1.y)*ny;
                    bestEdge=side>=0?{x1:p1.x,y1:p1.y,x2:p2.x,y2:p2.y}:{x1:p2.x,y1:p2.y,x2:p1.x,y2:p1.y};
                }
            }
            return bestEdge;
        }

        nodes.forEach(function(n){if(n.parentKey==null)return;var pn=nodeByKey[n.parentKey];if(!pn)return;var b=fullSharedEdge(n,pn);if(b)n.edge=b;});
        /* O nó que faz de "parede de fundo" (para onde as linguetas de
           panel_3/panel_4 saltam) não tem label estável — assignKeys()
           ordena por área e as 2 paredes compridas (topo/fundo) têm área
           quase idêntica, por isso pequenas diferenças de arredondamento
           ao escalar podem trocar qual delas fica 'panel_1' vs 'panel_2'
           (confirmado: deixava de bater com a tolerância de 10px e a troca
           de pai deixava de acontecer no resize). Em vez de assumir
           'panel_1', procura-se entre os filhos horizontais de panel_0 o
           que tem a aresta mais próxima, em Y, da aresta das linguetas
           candidatas — é geometricamente estável a qualquer escala.
           Esta aproximação está ela própria caminhando para a lingueta,
           em vez de a lingueta caminhar para uma referência fixa. */
        var lidCandidateYs=[];
        nodes.forEach(function(n){
            if(n.parentKey!=='panel_3'&&n.parentKey!=='panel_4')return;
            var e=n.edge; if(!e)return;
            if(Math.abs(e.x2-e.x1)<=Math.abs(e.y2-e.y1))return;
            lidCandidateYs.push((e.y1+e.y2)/2);
        });
        var wallNodes=nodes.filter(function(n){
            if(n.parentKey!=='panel_0')return false;
            var e=n.edge; if(!e)return false;
            return Math.abs(e.x2-e.x1)>Math.abs(e.y2-e.y1);
        });
        var p1node=null, bestWallDist=Infinity;
        wallNodes.forEach(function(n){
            var wy=(n.edge.y1+n.edge.y2)/2;
            lidCandidateYs.forEach(function(ly){
                var d=Math.abs(wy-ly);
                if(d<bestWallDist){bestWallDist=d;p1node=n;}
            });
        });
        if(p1node&&p1node.edge&&bestWallDist<=10){
            var lidBotY=(p1node.edge.y1+p1node.edge.y2)/2;
            nodes.forEach(function(n){
                if(n.parentKey!=='panel_3'&&n.parentKey!=='panel_4')return;
                var e=n.edge; if(!e)return;
                if(Math.abs((e.y1+e.y2)/2-lidBotY)>10)return;
                if(Math.abs(e.x2-e.x1)<=Math.abs(e.y2-e.y1))return;
                n.parentKey=p1node.key; n.edge=fullSharedEdge(n,p1node)||e;
            });
        }
        nodes.forEach(function(n){n.foldSign=-1;});
        var animMap={'panel_0':0,'panel_1':0,'panel_2':0,'panel_7':0,'panel_9':0,'panel_8':0,'panel_10':0,'panel_3':1,'panel_4':1,'panel_11':1,'panel_12':1,'panel_5':1,'panel_6':1};
        nodes.forEach(function(n){n.animGroup=animMap[n.key]!==undefined?animMap[n.key]:0;});

        /* ── Troca de root (pedido do cliente): o novo p0 passa a ser a
           parede comprida de TOPO (actual panel_1 na maioria dos casos,
           mas identificada por GEOMETRIA — largura ≥70% da largura do
           root — porque o rótulo panel_N atribuído por assignKeys() não é
           estável entre execuções quando duas paredes têm área idêntica,
           como acontece aqui entre a parede de topo e a de fundo).
           Mantém a dobragem actual inalterada (não mexe em foldSign/
           animMap acima, só troca qual nó é o root da árvore). As abas de
           canto da nova parede-root (filhas directas dela no desenho)
           ficam, na árvore resultante, filhas directas do root fixo — sem
           correcção adicional aqui, a sua POSIÇÃO 3D após dobra fica
           incorrecta (confirmado por simulação; ver memória "FEFCO_0422
           fold signature"), só a orientação bate certo. Ainda por
           resolver — próximo passo desta alteração, não â fazer agora. */
        var rootNode0422 = nodes.filter(function(n){return n.parentKey==null;})[0];
        var rootBB = rootNode0422 ? bbox(rootNode0422.points) : null;
        var longWalls = (rootNode0422 && rootBB) ? nodes.filter(function(n){
            if (n.parentKey !== rootNode0422.key) return false;
            var b = bbox(n.points);
            return (b.x1 - b.x0) >= 0.7 * (rootBB.x1 - rootBB.x0);
        }) : [];
        var topWall = longWalls.slice().sort(function(a,b){
            return polyCentroid(a.points).y - polyCentroid(b.points).y;
        })[0];
        if (topWall) {
            var baseKeyBeforeReroot = topWall.parentKey;
            _rerootTreeTo(nodes, topWall.key);
            var nodeByKeyFinal = {};
            nodes.forEach(function(n){nodeByKeyFinal[n.key]=n;});
            nodes.forEach(function(n){
                if (!n._rerooted) return;
                n.foldSign = -1;
            });
            /* A base (filha directa do novo root) tem de dobrar na direcção
               oposta à do resto dos nós re-enraizados, senão fecha "para
               trás" em vez de para a frente (confirmado visualmente). */
            var baseNode0422 = nodeByKeyFinal[baseKeyBeforeReroot];
            if (baseNode0422) baseNode0422.foldSign = 1;
        }
    }

    /* ── TemplateMapper FEFCO_0425 ─────────────────────────────── */
    function templateFEFCO_0425(nodes) {
        var nodeByKey = {};
        nodes.forEach(function(n){nodeByKey[n.key]=n;});

        function fullSharedEdge0425(nA,nB){
            var ptsA=nA.points,ptsB=nB.points,EPS=4,bestLen=0,bestEdge=null;
            for(var i=0;i<ptsA.length;i++){
                var a1=ptsA[i],a2=ptsA[(i+1)%ptsA.length],dx=a2.x-a1.x,dy=a2.y-a1.y,segLen=hypot(dx,dy)||1,ux=dx/segLen,uy=dy/segLen;
                var hasCol=false;
                for(var j=0;j<ptsB.length;j++){if(Math.abs((ptsB[j].x-a1.x)*dy-(ptsB[j].y-a1.y)*dx)/segLen<EPS){hasCol=true;break;}}
                if(!hasCol)continue;
                var tsA=ptsA.map(function(p){return(p.x-a1.x)*ux+(p.y-a1.y)*uy;});
                var tsB=ptsB.map(function(p){var d=Math.abs((p.x-a1.x)*dy-(p.y-a1.y)*dx)/segLen;return d<EPS?(p.x-a1.x)*ux+(p.y-a1.y)*uy:null;}).filter(function(t){return t!==null;});
                if(!tsB.length)continue;
                var minA=Math.min.apply(null,tsA),maxA=Math.max.apply(null,tsA),minB=Math.min.apply(null,tsB),maxB=Math.max.apply(null,tsB);
                var oMin=Math.max(minA,minB),oMax=Math.min(maxA,maxB);
                if(oMax-oMin<=EPS)continue;
                if(oMax-oMin>bestLen){
                    bestLen=oMax-oMin;
                    var p1={x:a1.x+ux*oMin,y:a1.y+uy*oMin},p2={x:a1.x+ux*oMax,y:a1.y+uy*oMax};
                    var nx=-uy,ny=ux,cen=polyCentroid(nA.points),side=(cen.x-p1.x)*nx+(cen.y-p1.y)*ny;
                    bestEdge=side>=0?{x1:p1.x,y1:p1.y,x2:p2.x,y2:p2.y}:{x1:p2.x,y1:p2.y,x2:p1.x,y2:p1.y};
                }
            }
            return bestEdge;
        }

        var n6=nodeByKey['panel_6'];
        if(n6){var b6={xMin:Infinity,xMax:-Infinity,yMax:-Infinity};n6.points.forEach(function(p){if(p.x<b6.xMin)b6.xMin=p.x;if(p.x>b6.xMax)b6.xMax=p.x;if(p.y>b6.yMax)b6.yMax=p.y;});n6.points=[{x:b6.xMin,y:440},{x:b6.xMax,y:440},{x:b6.xMax,y:b6.yMax},{x:b6.xMin,y:b6.yMax}];n6.edge={x1:b6.xMax,y1:b6.yMax,x2:b6.xMin,y2:b6.yMax};}
        var n5=nodeByKey['panel_5'];
        if(n5){var b5={xMin:Infinity,xMax:-Infinity,yMin:Infinity};n5.points.forEach(function(p){if(p.x<b5.xMin)b5.xMin=p.x;if(p.x>b5.xMax)b5.xMax=p.x;if(p.y<b5.yMin)b5.yMin=p.y;});n5.points=[{x:b5.xMin,y:b5.yMin},{x:b5.xMax,y:b5.yMin},{x:b5.xMax,y:2187},{x:b5.xMin,y:2187}];n5.edge={x1:b5.xMin,y1:b5.yMin,x2:b5.xMax,y2:b5.yMin};}
        var p1node=nodeByKey['panel_1'];
        ['panel_12','panel_11'].forEach(function(key){var n=nodeByKey[key];if(!n||!p1node)return;n.parentKey='panel_1';var b=fullSharedEdge0425(n,p1node);if(b)n.edge=b;});
        ['panel_19','panel_20'].forEach(function(key){
            var n=nodeByKey[key];if(!n||n.points.length<3)return;
            var xMin=Infinity,xMax=-Infinity,yMin=Infinity,yMax=-Infinity;
            n.points.forEach(function(p){if(p.x<xMin)xMin=p.x;if(p.x>xMax)xMax=p.x;if(p.y<yMin)yMin=p.y;if(p.y>yMax)yMax=p.y;});
            n.points=[{x:xMin,y:yMin},{x:xMax,y:yMin},{x:xMax,y:yMax},{x:xMin,y:yMax}];
            var pn=nodeByKey[n.parentKey];
            if(pn){var pCen=polyCentroid(pn.points),edgeY=Math.abs(pCen.y-yMin)<Math.abs(pCen.y-yMax)?yMin:yMax;n.edge={x1:xMin,y1:edgeY,x2:xMax,y2:edgeY};}
        });
        templateGeneric(nodes);
        nodes.forEach(function(n){n.foldSign=-1;});
        var animMap={'panel_0':0,'panel_1':0,'panel_2':0,'panel_9':0,'panel_10':0,'panel_12':0,'panel_11':0,'panel_5':1,'panel_6':1,'panel_19':1,'panel_20':1,'panel_7':1,'panel_8':1,'panel_13':1,'panel_14':1,'panel_15':1,'panel_16':1,'panel_17':2,'panel_18':2,'panel_3':2,'panel_4':2};
        nodes.forEach(function(n){n.animGroup=animMap[n.key]!==undefined?animMap[n.key]:0;});
        ['panel_13','panel_14','panel_15','panel_16'].forEach(function(key){var n=nodeByKey[key];if(n)n.foldSign=1;});
        var p20n=nodeByKey['panel_20'];if(p20n)p20n.foldSign=1;
    }

    /* ── TemplateMapper FEFCO_0330 ─────────────────────────────── */
    function templateFEFCO_0330(nodes) {
        /* O SVG "B2BA" contém 4 grupos: cada peça (base e lid) aparece duas vezes
           — uma vista em cima e outra em baixo, separadas pelo midY do SVG.
           Dividimos por midX (esquerda=lid, direita=base) e por midY (cima/baixo),
           e usamos apenas os painéis do quadrante superior (y < midY) de cada lado,
           pois são o conjunto geometricamente conectado por vincos. */
        var nodeByKey = {};
        nodes.forEach(function(n) { nodeByKey[n.key] = n; });

        /* midX divide esquerda (lid) de direita (base) */
        var sumX = 0;
        nodes.forEach(function(n) { sumX += polyCentroid(n.points).x; });
        var midX = sumX / nodes.length;

        var adj = nodes._adj || {};

        /* Para cada lado (X), encontrar todos os componentes conexos via adj.
           O SVG B2BA tem 2 cópias de cada peça — ficam em 2 componentes distintos.
           Usamos apenas o componente do maior painel (maior área) de cada lado. */
        function connectedComponent(startKey, allowedKeys) {
            var comp = {}, queue = [startKey];
            comp[startKey] = true;
            while (queue.length) {
                var cur = queue.shift();
                (adj[cur] || []).forEach(function(lk) {
                    if (allowedKeys[lk.otherKey] && !comp[lk.otherKey]) {
                        comp[lk.otherKey] = true;
                        queue.push(lk.otherKey);
                    }
                });
            }
            return comp;
        }

        function pickLargestComponent(sideNodes) {
            var byKey = {};
            sideNodes.forEach(function(n) { byKey[n.key] = true; });
            var remaining = sideNodes.slice(), result = [];
            while (remaining.length) {
                /* componente a partir do maior restante */
                var start = remaining[0];
                remaining.forEach(function(n) { if (polyArea(n.points) > polyArea(start.points)) start = n; });
                var comp = connectedComponent(start.key, byKey);
                var compNodes = remaining.filter(function(n) { return comp[n.key]; });
                if (compNodes.length > result.length) result = compNodes;
                remaining = remaining.filter(function(n) { return !comp[n.key]; });
            }
            return result;
        }

        var leftSide  = nodes.filter(function(n) { return polyCentroid(n.points).x <= midX; });
        var rightSide = nodes.filter(function(n) { return polyCentroid(n.points).x >  midX; });

        var leftNodes  = pickLargestComponent(leftSide);
        var rightNodes = pickLargestComponent(rightSide);

        /* Raiz de cada grupo = painel de maior área */
        function largestPanel(list) {
            var best = list[0];
            list.forEach(function(n) { if (polyArea(n.points) > polyArea(best.points)) best = n; });
            return best;
        }
        var leftRoot  = largestPanel(leftNodes);
        var rightRoot = largestPanel(rightNodes);

        /* LID = peça MAIOR (root de maior área); BASE = peça menor.
           A distinção é por TAMANHO, não pela posição esquerda/direita. */
        var lidNodes, baseNodes, lidRoot, baseRoot;
        if (polyArea(leftRoot.points) >= polyArea(rightRoot.points)) {
            lidNodes = leftNodes;  lidRoot = leftRoot;
            baseNodes = rightNodes; baseRoot = rightRoot;
        } else {
            lidNodes = rightNodes; lidRoot = rightRoot;
            baseNodes = leftNodes;  baseRoot = leftRoot;
        }

        /* Reconectar cada grupo à sua própria raiz via BFS prioritizando fold edges.
           Dois passes: 1º só fold edges, 2º cut edges para os não visitados.
           Isto garante que abas ligadas por fold a um lado (ex: panel_9) ficam
           como filhas desse lado e não do root — mesmo que o root as toque por cut. */
        function rewireGroup(groupNodes, root) {
            var byKey = {};
            groupNodes.forEach(function(n) { byKey[n.key] = true; });
            var seen = {}, foldQ = [root.key], cutQ = [];
            seen[root.key] = true;
            root.parentKey = null;

            function processQueue(q, foldOnly) {
                while (q.length) {
                    var cur = q.shift();
                    (adj[cur] || []).forEach(function(lk) {
                        if (!byKey[lk.otherKey] || seen[lk.otherKey]) return;
                        if (foldOnly && !lk.isFold) { cutQ.push({from: cur, lk: lk}); return; }
                        seen[lk.otherKey] = true;
                        var child = nodeByKey[lk.otherKey];
                        if (child) { child.parentKey = cur; child.edge = lk.edge; child.isFoldEdge = lk.isFold; }
                        if (lk.isFold) foldQ.push(lk.otherKey); else cutQ.push(lk.otherKey);
                    });
                }
            }

            /* 1º passe: só fold edges */
            processQueue(foldQ, true);
            /* 2º passe: cut edges pendentes (só os não visitados) */
            var cutKeys = [];
            cutQ.forEach(function(item) {
                if (typeof item === 'string') { cutKeys.push(item); return; }
                if (!seen[item.lk.otherKey]) {
                    seen[item.lk.otherKey] = true;
                    var child = nodeByKey[item.lk.otherKey];
                    if (child) { child.parentKey = item.from; child.edge = item.lk.edge; child.isFoldEdge = false; }
                    cutKeys.push(item.lk.otherKey);
                }
            });
            processQueue(cutKeys, false);

            groupNodes.forEach(function(n) {
                if (!seen[n.key]) { n.parentKey = root.key; n.edge = null; }
            });
        }

        rewireGroup(baseNodes, baseRoot);
        rewireGroup(lidNodes,  lidRoot);

        /* Para cada grupo: filhos directos do root ligados por cut que têm
           vizinhos fold dentro do grupo → esses vizinhos devem ser filhos
           deste nó (lado), não do root. Corrigir parentKey + edge. */
        [baseNodes, lidNodes].forEach(function(groupNodes) {
            var root = groupNodes.filter(function(n) { return n.parentKey === null; })[0];
            if (!root) return;
            var byKey = {};
            groupNodes.forEach(function(n) { byKey[n.key] = true; });

            /* Lados com cut ao root mas com filhos fold */
            groupNodes.forEach(function(side) {
                if (side.parentKey !== root.key || side.isFoldEdge) return;
                /* filhos fold deste lado que estão actualmente sob root */
                (adj[side.key] || []).forEach(function(lk) {
                    if (!lk.isFold || !byKey[lk.otherKey]) return;
                    var child = nodeByKey[lk.otherKey];
                    if (!child || child.parentKey !== root.key) return;
                    /* re-parentar para o lado */
                    child.parentKey = side.key;
                    child.edge = lk.edge;
                    child.isFoldEdge = true;
                });
            });

            /* Corrigir edge do lado → root usando bbox (distância mínima de lado) */
            groupNodes.forEach(function(n) {
                if (n.parentKey !== root.key) return;
                var rb = bbox(root.points);
                var nb = bbox(n.points);
                var dR = Math.abs(nb.x0 - rb.x1), dL = Math.abs(nb.x1 - rb.x0);
                var dB = Math.abs(nb.y0 - rb.y1), dT = Math.abs(nb.y1 - rb.y0);
                var dMin = Math.min(dR, dL, dB, dT);
                if (dMin > 20) return;
                if (dMin === dR) n.edge = {x1: rb.x1, y1: rb.y1, x2: rb.x1, y2: rb.y0};
                else if (dMin === dL) n.edge = {x1: rb.x0, y1: rb.y0, x2: rb.x0, y2: rb.y1};
                else if (dMin === dB) n.edge = {x1: rb.x0, y1: rb.y1, x2: rb.x1, y2: rb.y1};
                else                 n.edge = {x1: rb.x1, y1: rb.y0, x2: rb.x0, y2: rb.y0};
            });
        });

        baseRoot.parentKey = null;
        lidRoot.parentKey  = null;
        lidRoot._lidRoot   = true;
        lidNodes.forEach(function(n) { n._isLid = true; });

        /* Remover os painéis da cópia duplicada (outro componente de cada lado) */
        var activeKeys = {};
        baseNodes.forEach(function(n) { activeKeys[n.key] = true; });
        lidNodes.forEach(function(n)  { activeKeys[n.key] = true; });
        for (var i = nodes.length - 1; i >= 0; i--) {
            if (!activeKeys[nodes[i].key]) nodes.splice(i, 1);
        }

        /* foldSign para todos */
        nodes.forEach(function(n) { n.foldSign = -1; });

        /* animGroups: base e lid usam os mesmos números para animarem em paralelo.
           ag 0 — fundos (roots, estáticos)
           ag 1 — lados de ambas as peças
           ag 2 — abas de ambas as peças */
        function assignAnimGroupsForGroup(groupNodes, root) {
            var depth = {}, queue2 = [root.key];
            depth[root.key] = 0;
            while (queue2.length) {
                var cur2 = queue2.shift();
                groupNodes.forEach(function(n) {
                    if (n.parentKey === cur2 && depth[n.key] === undefined) {
                        depth[n.key] = depth[cur2] + 1;
                        queue2.push(n.key);
                    }
                });
            }
            var hasChildren = {};
            groupNodes.forEach(function(n) { if (n.parentKey) hasChildren[n.parentKey] = true; });
            groupNodes.forEach(function(n) {
                var d = depth[n.key] !== undefined ? depth[n.key] : 1;
                if (d === 0) n.animGroup = 0;
                else if (d === 2 && !hasChildren[n.key]) n.animGroup = 1;           /* abas folha — fecham primeiro */
                else if (d === 1 && hasChildren[n.key]) n.animGroup = 2;           /* lados com filhos — fecham depois */
                else n.animGroup = 3;                                                /* resto — último */
            });
        }

        assignAnimGroupsForGroup(baseNodes, baseRoot);
        assignAnimGroupsForGroup(lidNodes,  lidRoot);
    }

    /* ── dispatcher ─────────────────────────────────────────────── */
    var TEMPLATE_MAPPERS = {
        'FEFCO_0200': templateFEFCO_0200,
        'FEFCO_0201': templateFEFCO_0201,
        'FEFCO_0215': templateFEFCO_0215,
        'FEFCO_0216': templateFEFCO_0216,
        'FEFCO_0330': templateFEFCO_0330,
        'FEFCO_0422': templateFEFCO_0422,
        'FEFCO_0425': templateFEFCO_0425,
        'FEFCO_0426': templateFEFCO_0426,
        'FEFCO_0427': templateFEFCO_0427,
        'FEFCO_0473': templateFEFCO_0473,
        'FEFCO_0703': templateFEFCO_0703,
        'FEFCO_04XX': templateFEFCO_04XX,
        'GENERIC':    templateGeneric,
    };

    function applyTemplateMapper(nodes, type) {
        var mapper = TEMPLATE_MAPPERS[type] || templateGeneric;
        mapper(nodes);
        nodes.forEach(function (n) {
            if (n.foldSign  === undefined) n.foldSign  = -1;
            if (n.animGroup === undefined) n.animGroup = 0;
        });
    }

    /* ── entrada pública ────────────────────────────────────────── */
    function build(text, type) {
        var doc = new DOMParser().parseFromString(text, 'image/svg+xml');
        if (doc.querySelector('parsererror')) throw new Error('SVG inválido');

        var meta = {};
        var metaEl = doc.querySelector('metadata');
        if (metaEl) { try { meta = JSON.parse(metaEl.textContent.trim()); } catch (e) { meta = {}; } }

        var coloredSegs;
        try { coloredSegs = parseColoredLines(doc); }
        catch (e) { throw new Error('Formato SVG não suportado: ' + e.message); }

        if (coloredSegs.red.length + coloredSegs.blue.length === 0)
            throw new Error('SVG sem segmentos coloridos (red/blue)');

        /* FEFCO_0426: o SVG de origem tem a língua/tampa de fecho (tuck-in)
           com o contorno de corte INCOMPLETO no topo — faltam pequenos
           segmentos entre o fim do lado vertical e o início do bico
           diagonal (e até à linha do topo), por isso essa face nunca fecha
           e o DCEL não a extrai como painel. Só este tipo tem o problema
           (confirmado só aqui); fechar os gaps ANTES do buildGraph, sem
           tocar em mais nenhum tipo. */
        if ((type || '') === 'FEFCO_0426') _closeOpenRedGaps(coloredSegs);

        var graph    = buildGraph(coloredSegs, type);
        var gb       = bbox(graph.verts);
        var hEdges   = buildHalfEdges(graph);
        var rawFaces = findFaces(hEdges, graph.verts);
        var good     = filterFaces(rawFaces, gb);
        if (!good.length) throw new Error('Nenhum painel extraído pelo DCEL');

        var panels = assignKeys(good);
        var nodes  = buildFoldTree(panels, hEdges, graph.verts);

        var boxType = type || (meta && meta.box_type) || 'GENERIC';
        applyTemplateMapper(nodes, boxType);

        /* unidade px/mm */
        var unit = 1;
        if (meta.length && nodes.length) {
            var bb = bbox(nodes[0].points);
            var pxBig = Math.max(bb.w, bb.h);
            var mmBig = Math.max(meta.length, meta.width || meta.length);
            if (pxBig > 0 && mmBig > 0) unit = pxBig / mmBig;
        }

        /* root = nó com parentKey==null após TemplateMapper.
           Para caixas de 2 peças (_lidRoot), preferir a base (sem _lidRoot). */
        var roots = nodes.filter(function(n) { return n.parentKey == null; });
        var trueRoot = roots.filter(function(n) { return !n._lidRoot; })[0] || roots[0] || nodes[0];

        /* Renumerar panel_N em BFS order — panel_0 = root */
        (function reorder() {
            var oldToNew = {}, counter = 0, queue = [trueRoot.key], vis = {};
            vis[trueRoot.key] = true;
            while (queue.length) {
                var cur = queue.shift();
                oldToNew[cur] = 'panel_' + (counter++);
                nodes.forEach(function(n) {
                    if (n.parentKey === cur && !vis[n.key]) { vis[n.key] = true; queue.push(n.key); }
                });
            }
            nodes.forEach(function(n) { if (!oldToNew[n.key]) oldToNew[n.key] = 'panel_' + (counter++); });
            /* Capturar a nova key do trueRoot ANTES de reescrever n.key em todos
               os nós — senão o root é "reencontrado" pela ordem do array (que é
               arbitrária) em vez de pela identidade escolhida acima, o que pode
               devolver a peça errada em caixas de 2 raízes (lid+base). */
            var trueRootNewKey = oldToNew[trueRoot.key];
            nodes.forEach(function(n) {
                n.key = oldToNew[n.key];
                if (n.parentKey !== null) n.parentKey = oldToNew[n.parentKey] || n.parentKey;
            });
            trueRoot = nodes.filter(function(n) { return n.key === trueRootNewKey; })[0] || nodes[0];
        }());

        return { meta: meta, unit: unit, rootKey: trueRoot.key, type: boxType, nodes: nodes };
    }

    function parse(url, type) {
        return fetch(url)
            .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); })
            .then(function (text) { return build(text, type); });
    }

    root.DielineParser = { parse: parse, build: build, _bbox: bbox };

}(window));
