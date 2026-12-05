/* ================================================================
   AllToPack — personalizar.js
   Liga a UI da página /personalizar (steps 01-04) aos mesmos ids que
   dieline_engine.js / dieline_logo2d.js já tratam (iL/iW/iH, fileArtwork,
   acc-qty-input, atp-cart-form) — zero duplicação da lógica 3D/upload.
   ================================================================ */
(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {

        /* Zoom inicial desta página: usa o valor que o próprio
           dieline_engine.js já calculou no boot (caixa planificada, a caber
           na moldura) — não um valor fixo, que ficava errado consoante o
           tamanho real da caixa/dieline de cada produto. O clamp de ±3 ticks
           é calculado em torno desse valor assim que a vista 3D é mostrada
           pela primeira vez (ver showView). */
        var PZ_ZOOM_STEP = 1000; // tamanho de cada "tick" de zoom (botão ou scroll)
        var PZ_ZOOM_TICKS = 3;   // máximo de ticks acima/abaixo do default
        var PZ_ZOOM_DEFAULT = null;
        var PZ_ZOOM_MIN = null;
        var PZ_ZOOM_MAX = null;

        /* ── Toggle Fotografia / Vista 3D ────────────────────────── */
        var atpPzShowView = function () {}; // no-op fallback se a moldura não existir
        (function () {
            var frame    = document.querySelector('.atp-pz-frame');
            var btnPhoto = document.getElementById('pz-view-photo');
            var btn3d    = document.getElementById('pz-view-3d');
            var rotateBtn = document.getElementById('pz-rotate-btn');
            var animRow  = document.getElementById('pz-anim-row');
            if (!frame || !btnPhoto || !btn3d) return;

            var zoomedOutOnce = false;
            function showView(view) {
                frame.classList.toggle('atp-pz-frame--3d', view === '3d');
                btnPhoto.classList.toggle('active', view === 'photo');
                btn3d.classList.toggle('active', view === '3d');
                if (rotateBtn) rotateBtn.style.display = view === '3d' ? '' : 'none';
                if (animRow) animRow.style.display = view === '3d' ? '' : 'none';
                if (view === '3d') {
                    /* O viewer estava visibility:hidden — Three.js só sabe o
                       tamanho real da moldura depois de ficar visível. */
                    setTimeout(function () {
                        window.dispatchEvent(new Event('resize'));
                        if (!zoomedOutOnce && window.ATP_DIELINE && window.ATP_DIELINE.getZoom) {
                            zoomedOutOnce = true;
                            /* Captura o zoom já calculado pelo engine no boot
                               (caixa planificada a caber na moldura) como
                               default desta página, e define o range de
                               clamp (±3 ticks) à volta dele. */
                            PZ_ZOOM_DEFAULT = window.ATP_DIELINE.getZoom();
                            PZ_ZOOM_MIN = PZ_ZOOM_DEFAULT - PZ_ZOOM_STEP * PZ_ZOOM_TICKS;
                            PZ_ZOOM_MAX = PZ_ZOOM_DEFAULT + PZ_ZOOM_STEP * PZ_ZOOM_TICKS;
                        }
                    }, 0);
                }
            }
            atpPzShowView = showView;

            btnPhoto.addEventListener('click', function () {
                showView('photo');
                var btn3dEngine = document.getElementById('ctrl-3d');
                if (btn3dEngine) btn3dEngine.click();
            });
            btn3d.addEventListener('click', function () {
                showView('3d');
                /* Se vínhamos do editor de Design (vista interna 'logo2d'
                   do engine), "Vista 3D" tem de repor o modelo 3D, não só
                   mostrar a moldura — senão o canvas 2D Logo continuava
                   visível por baixo. */
                var btn3dEngine = document.getElementById('ctrl-3d');
                if (btn3dEngine) btn3dEngine.click();
            });

            if (rotateBtn) {
                rotateBtn.addEventListener('click', function () {
                    var btn = document.getElementById('ctrl-rotate');
                    if (btn) btn.click();
                });
            }
        })();

        /* ── Expansão do editor de Design (2D Logo) ──────────────────
           dieline_engine.js dispara 'atp:view-changed' sempre que
           setView() corre (views internas: '3d' | '2d' | 'logo2d').
           Quando fica 'logo2d', expandimos a coluna MEDIA para a
           largura total e escondemos os STEPS; ao voltar para '3d'
           (ou '2d'), repomos o layout de duas colunas. O botão
           "Design" (pz-view-design) fica visível enquanto o editor está
           activo OU sempre que já exista pelo menos um logo colocado
           (em qualquer face) — assim o utilizador consegue voltar a
           abrir o editor depois de já ter saído dele, sem reenviar o
           upload. ──────────────────────────────────────────────── */
        (function () {
            var body     = document.getElementById('atp-pz-body');
            var btnPhoto = document.getElementById('pz-view-photo');
            var btn3d    = document.getElementById('pz-view-3d');
            var btnDesign = document.getElementById('pz-view-design');
            if (!body) return;

            var inDesignMode = false;

            function hasAnyLogos() {
                return !!(window.ATP_LOGO2D && window.ATP_LOGO2D.hasAnyLogos && window.ATP_LOGO2D.hasAnyLogos());
            }

            function refreshDesignBtnVisibility() {
                if (!btnDesign) return;
                btnDesign.style.display = (inDesignMode || hasAnyLogos()) ? '' : 'none';
            }

            function setDesignMode(active) {
                inDesignMode = active;
                body.classList.toggle('atp-pz-body--design', active);
                if (btnDesign) btnDesign.classList.toggle('active', active);
                if (active) {
                    if (btnPhoto) btnPhoto.classList.remove('active');
                    if (btn3d) btn3d.classList.remove('active');
                }
                refreshDesignBtnVisibility();
                /* A moldura muda de tamanho com a transição CSS — o
                   Three.js precisa de recalcular o canvas várias vezes
                   enquanto a largura anima (não só no fim). */
                var steps = 8;
                for (var i = 1; i <= steps; i++) {
                    setTimeout(function () {
                        window.dispatchEvent(new Event('resize'));
                    }, i * 50);
                }
            }

            window.addEventListener('atp:view-changed', function (ev) {
                setDesignMode(ev.detail && ev.detail.view === 'logo2d');
            });

            /* Disparado por dieline_logo2d.js sempre que um logo é
               adicionado/removido (placePanelCenter, placeImage,
               removeSelected, removeLogoAt) — mantém o botão em sincronia
               mesmo que o utilizador remova o último logo depois de sair
               do editor. */
            window.addEventListener('atp:logos-changed', refreshDesignBtnVisibility);

            if (btnDesign) {
                btnDesign.addEventListener('click', function () {
                    atpPzShowView('3d');
                    if (btn3d) btn3d.classList.add('active');
                    var logoBtn = document.getElementById('ctrl-logo2d');
                    if (logoBtn) logoBtn.click();
                });
            }
        })();

        /* ── Limita o zoom (botões + scroll do rato) a PZ_ZOOM_TICKS à volta
           de PZ_ZOOM_DEFAULT — tanto os botões ctrl-zoom-in/out como o
           wheel no canvas são tratados nativamente pelo dieline_engine.js
           com ZOOM_MIN/MAX pensados para a moldura pequena do /dieline;
           aqui intercepta-se os três em fase de captura e aplica-se o
           próprio clamp via setZoom antes do handler nativo correr. ───── */
        (function () {
            var zoomInBtn  = document.getElementById('ctrl-zoom-in');
            var zoomOutBtn = document.getElementById('ctrl-zoom-out');
            var canvas     = document.getElementById('canvas3d');

            function applyDelta(delta) {
                if (!window.ATP_DIELINE || !window.ATP_DIELINE.setZoom) return;
                var r = window.ATP_DIELINE.getZoom() + delta;
                if (PZ_ZOOM_MIN != null && PZ_ZOOM_MAX != null) {
                    r = Math.max(PZ_ZOOM_MIN, Math.min(PZ_ZOOM_MAX, r));
                }
                window.ATP_DIELINE.setZoom(r);
            }
            function interceptClick(delta) {
                return function (ev) {
                    ev.stopImmediatePropagation();
                    ev.preventDefault();
                    applyDelta(delta);
                };
            }
            if (zoomInBtn)  zoomInBtn.addEventListener('click', interceptClick(-PZ_ZOOM_STEP), true);
            if (zoomOutBtn) zoomOutBtn.addEventListener('click', interceptClick(PZ_ZOOM_STEP), true);

            if (canvas) {
                canvas.addEventListener('wheel', function (ev) {
                    ev.stopImmediatePropagation();
                    ev.preventDefault();
                    /* Mesma proporção do wheel nativo (deltaY * 0.7), mas
                       escalada para o range curto desta página — um scroll
                       "normal" (~100px) deve mover pouco mais que 1 tick. */
                    applyDelta(ev.deltaY * (PZ_ZOOM_STEP / 150));
                }, { capture: true, passive: false });
            }
        })();

        /* Step 01 (medidas): o próprio dieline_engine.js já liga os campos
           #iL/#iW/#iH a window.ATP_DIELINE.rebuild() com validação de
           min/max (clampedInputValue) e debounce — não duplicar aqui, só
           garantir que a vista 3D fica visível para o utilizador ver o
           resultado em tempo real. */
        (function () {
            ['iL', 'iW', 'iH'].forEach(function (id) {
                var el = document.getElementById(id);
                if (el) el.addEventListener('input', function () { atpPzShowView('3d'); });
            });
        })();

        /* ── Step 02: material (cor) / lado (exterior vs interior+exterior)
           — side controla a vista 2D Logo (outer/inner), tal como os
           botões logo2d-side-back/front já existentes no viewer. ────── */
        (function () {
            var sideOuter = document.getElementById('pz-side-outer');
            var sideBoth  = document.getElementById('pz-side-both');
            function syncSide() {
                var backBtn  = document.getElementById('logo2d-side-back');
                var frontBtn = document.getElementById('logo2d-side-front');
                if (!backBtn || !frontBtn) return;
                /* "Exterior" = só a face outer (back); "Interior e exterior"
                   deixa o utilizador escolher ambas as faces na tab 2D Logo —
                   aqui limitamo-nos a garantir que a vista começa na outer. */
                backBtn.click();
            }
            if (sideOuter) sideOuter.addEventListener('change', syncSide);
            if (sideBoth) sideBoth.addEventListener('change', syncSide);
        })();

        /* ── Step 03: upload de design — o campo #fileArtwork já é tratado
           integralmente pelo script inline de /dieline... mas aqui não o
           temos. Replicamos o essencial: ler o ficheiro, guardar em
           window._atpArtworkDataUrl e colocar na vista Logo2D. ────── */
        (function () {
            var fileInput = document.getElementById('fileArtwork');
            var nameEl = document.getElementById('artworkName');
            if (!fileInput) return;

            fileInput.addEventListener('change', function () {
                var file = fileInput.files[0];
                if (!file) return;
                var reader = new FileReader();
                reader.onload = function (ev) {
                    var dataUrl = ev.target.result;
                    window._atpArtworkDataUrl = dataUrl;
                    if (nameEl) nameEl.textContent = file.name;
                    /* Mudar para a vista 3D (onde a tab 2D Logo vive) e
                       colocar o logo automaticamente no painel maior. */
                    atpPzShowView('3d');
                    var btn3d = document.getElementById('pz-view-3d');
                    if (btn3d) btn3d.classList.add('active');
                    var btnPhoto = document.getElementById('pz-view-photo');
                    if (btnPhoto) btnPhoto.classList.remove('active');
                    setTimeout(function () {
                        var logoBtn = document.getElementById('ctrl-logo2d');
                        if (logoBtn) logoBtn.click();
                    }, 50);
                    /* Guardar na galeria do cliente, tal como /dieline faz */
                    fetch('/dieline/logo/upload', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ jsonrpc: '2.0', method: 'call', params: {
                            name: file.name,
                            data_url: dataUrl,
                        } }),
                    }).catch(function () { /* silencioso: upload para galeria é best-effort */ });
                };
                reader.readAsDataURL(file);
            });
        })();

        /* ── Step 04: quantidade (pills) + preço total reativo ───── */
        (function () {
            var tiersWrap = document.getElementById('pz-qty-tiers');
            var qtyInput = document.getElementById('acc-qty-input');
            var cartQtyInput = document.getElementById('cart-qty-input');
            var totalEl = document.getElementById('atp-order-total');
            var unitEl = document.getElementById('atp-order-unit');
            var unitPrice = (window.ATP_CONFIG && window.ATP_CONFIG.productPrice) || 0;

            function updatePrice() {
                var qty = qtyInput ? (parseInt(qtyInput.value, 10) || 0) : 0;
                if (totalEl) {
                    totalEl.textContent = (unitPrice * qty).toLocaleString('pt-PT', {
                        style: 'currency', currency: 'EUR',
                    });
                }
                if (unitEl) {
                    unitEl.innerHTML = unitPrice.toLocaleString('pt-PT', { style: 'currency', currency: 'EUR' }) +
                        ' / unidade<br/>IVA e entrega no carrinho';
                }
                if (cartQtyInput && qtyInput) cartQtyInput.value = qtyInput.value;
            }

            if (tiersWrap) {
                tiersWrap.querySelectorAll('.atp-pz-pill--btn').forEach(function (btn) {
                    btn.addEventListener('click', function () {
                        tiersWrap.querySelectorAll('.atp-pz-pill--btn').forEach(function (b) {
                            b.classList.remove('atp-pz-pill--active');
                        });
                        btn.classList.add('atp-pz-pill--active');
                        if (qtyInput) qtyInput.value = btn.dataset.qty;
                        updatePrice();
                    });
                });
            }
            updatePrice();

            /* A gravação do dieline_config_id antes do "Add to cart" já é
               feita pelo próprio dieline_engine.js (intercepta o submit de
               #atp-cart-form, chama /dieline/order/save e preenche
               #cart-dieline-config-id) — não duplicar aqui. */
        })();

    });
})();
