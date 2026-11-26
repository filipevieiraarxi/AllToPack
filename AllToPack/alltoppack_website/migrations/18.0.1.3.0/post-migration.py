# -*- coding: utf-8 -*-
from odoo import api, SUPERUSER_ID


# As únicas categorias públicas que devem existir no catálogo AllToPack
# (ver data/product_data.xml) — tudo o resto é lixo de demo de outros módulos
# (website_sale: Desks, Furnitures, Services, Multimedia, etc.).
ATP_CATEGORY_XML_IDS = [
    'alltoppack_website.public_categ_boxes',
    'alltoppack_website.public_categ_bags',
    'alltoppack_website.public_categ_tapes',
    'alltoppack_website.public_categ_protection',
    'alltoppack_website.public_categ_paper',
    'alltoppack_website.public_categ_corners',
    'alltoppack_website.public_categ_machines',
    'alltoppack_website.public_categ_consumables',
    'alltoppack_website.public_categ_labels',
]


def migrate(cr, version):
    """Renomeia categorias já existentes para os nomes do redesign Figma e
    remove todas as categorias/produtos de demonstração que não pertencem
    ao catálogo real da AllToPack (data/product_data.xml está em
    noupdate="1": registos novos são criados num upgrade normal, mas os já
    existentes não são reescritos nem apagados automaticamente)."""
    env = api.Environment(cr, SUPERUSER_ID, {})

    # 1. Renomeia as categorias que já existiam com os nomes antigos.
    renames = {
        'alltoppack_website.public_categ_boxes': 'Caixas e Embalagens',
        'alltoppack_website.public_categ_bags': 'Envelopes e Sacos',
    }
    for xml_id, name in renames.items():
        categ = env.ref(xml_id, raise_if_not_found=False)
        if categ and categ.name != name:
            categ.name = name

    # 2. Identifica as categorias a manter.
    keep_ids = set()
    for xml_id in ATP_CATEGORY_XML_IDS:
        categ = env.ref(xml_id, raise_if_not_found=False)
        if categ:
            keep_ids.add(categ.id)

    Category = env['product.public.category']
    stray_categories = Category.search([('id', 'not in', list(keep_ids))])
    if not stray_categories:
        return

    # 3. Remove os produtos ligados exclusivamente a categorias estranhas
    #    (produtos de demo: mesas, sofás, serviços, etc.). Um produto que
    #    também esteja numa categoria do catálogo real é apenas desligado
    #    da categoria estranha, nunca apagado.
    Product = env['product.template'].with_context(active_test=False)
    stray_products = Product.search([('public_categ_ids', 'in', stray_categories.ids)])
    products_to_delete = stray_products.filtered(
        lambda p: not (set(p.public_categ_ids.ids) & keep_ids)
    )
    products_to_keep = stray_products - products_to_delete
    if products_to_keep:
        products_to_keep.write({'public_categ_ids': [(3, cid) for cid in stray_categories.ids]})
    if products_to_delete:
        try:
            with cr.savepoint():
                products_to_delete.unlink()
        except Exception:
            # Produto com movimentos ligados (encomenda, fatura, etc.):
            # não pode ser apagado, só desativado e esvaziado da categoria.
            products_to_delete.write({
                'active': False,
                'public_categ_ids': [(3, cid) for cid in stray_categories.ids],
            })

    try:
        with cr.savepoint():
            stray_categories.unlink()
    except Exception:
        # product.public.category não tem campo "active": se o unlink falhar
        # (ex: FK inesperada de outro módulo), não há fallback seguro além de
        # deixar a categoria por remover manualmente mais tarde.
        pass
