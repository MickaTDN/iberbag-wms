"""Archived A4 documents from confirmed accounting snapshots, never live stock."""
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
import reportlab
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle, KeepTogether


def document(title,subtitle,sections,closing=(), *, groups=(), shortages=(), column_widths=None):
    if 'WMSVera' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont('WMSVera',str(Path(reportlab.__file__).parent/'fonts'/'Vera.ttf')))
    style=ParagraphStyle('commercial',fontName='WMSVera',fontSize=8,leading=11,wordWrap='CJK')
    def p(value):return Paragraph(escape(str(value)),style)
    title_style = ParagraphStyle('commercial-title', parent=style, fontSize=15, leading=19)
    story=[p('DDN WMS — Distribuição David Neto'),Paragraph(escape(title), title_style),Spacer(1,3*mm)]+[p(s) for s in subtitle]+[Spacer(1,4*mm)]
    for heading,headers,rows,summary,highlight in sections:
        if heading:
            story.append(KeepTogether([p(heading),Spacer(1,2*mm)]))
        data=[[p(v) for v in headers]]+[[p(v) for v in row] for row in rows]
        if not rows:data.append([p('Sem paletes disponíveis / apenas pendentes')]+[p('') for _ in headers[1:]])
        widths=[29*mm,29*mm,25*mm,26*mm,45*mm,14*mm] if len(headers)==6 else [168*mm/len(headers)]*len(headers)
        if column_widths is not None:
            widths=[width*mm for width in column_widths]
        table=LongTable(data,colWidths=widths,repeatRows=1)
        rules = [('BACKGROUND',(0,0),(-1,0),colors.HexColor('#cccccc' if highlight else '#e2e8f0')),
                 ('GRID',(0,0),(-1,-1),0.3,colors.grey),('VALIGN',(0,0),(-1,-1),'TOP'),
                 ('TOPPADDING',(0,0),(-1,-1),4),('BOTTOMPADDING',(0,0),(-1,-1),4)]
        for first, last in groups:
            rules.append(('LINEABOVE', (0, first), (-1, first), .8, colors.black))
            if last - first < 12:
                rules.append(('NOSPLIT', (0, first), (-1, last)))
        for index in shortages:
            rules.append(('BACKGROUND', (0, index), (-1, index), colors.HexColor('#eeeeee')))
        table.setStyle(TableStyle(rules))
        story.extend([table,Spacer(1,2*mm)])
        story.extend(p(line) for line in ([summary] if isinstance(summary,str) else summary))
        story.append(Spacer(1,4*mm))
    story.extend(p(line) for line in closing)
    buffer=BytesIO()
    def footer(canvas,doc):
        canvas.setFont('WMSVera',8);canvas.drawRightString(195*mm,10*mm,f'DDN WMS · Página {doc.page}')
    SimpleDocTemplate(buffer,pagesize=A4,leftMargin=16*mm,rightMargin=16*mm,topMargin=16*mm,bottomMargin=18*mm,
        title=title,author='DDN WMS').build(story,onFirstPage=footer,onLaterPages=footer)
    return buffer.getvalue()


def render_preparation(order,info,lines,picks):
    from .stacked import WARNING

    by_line = {line.id: line for line in lines}
    totals = {line.id: 0 for line in lines}
    for pick in picks:
        totals[pick.line_id] += pick.quantidade
    asked = sum(line.quantidade for line in lines)
    prepared = sum(totals.values())
    subtitle = [order.ddn_label, order.reference, f'Cliente: {info.customer}']
    if getattr(order,'customer_reference',None) and order.customer_reference!='Saída' and not order.customer_reference.startswith('SAÍDA-'):
        subtitle.append(f'Encomenda: {order.customer_reference}')
    if info.loading_date:
        subtitle.append(f'Data de carregamento: {info.loading_date:%d/%m/%Y}')
    if info.carrier:
        subtitle.append(f'Transportadora: {info.carrier}')

    def location(pick):
        return f'{pick.local} · {WARNING}' if by_line[pick.line_id].stacked else pick.local

    rows, groups, shortages = [], [], []
    if info.channel == 'mercadona':
        title = 'IBERBAG — MERCADONA'
        headers = ('Destino', 'Artigo', 'N.º de paletes', 'Lote', 'Localização', 'Conf.')
        by_destination = sorted(lines, key=lambda l: (l.destination_order, l.destination, l.artigo, l.lote, l.id))
        from itertools import groupby
        for _, destination_lines in groupby(by_destination, key=lambda l: (l.destination_order, l.destination)):
            start = len(rows) + 1
            for line in destination_lines:
                dest = ('◆ ' if line.destination_highlight else '') + line.destination
                for pick in picks:
                    if pick.line_id == line.id:
                        rows.extend((dest, line.artigo, 1, line.lote, location(pick), '')
                                    for _ in range(pick.quantidade))
                missing = line.quantidade - totals[line.id]
                if missing:
                    shortages.append(len(rows) + 1)
                    rows.append((dest, line.artigo, missing, line.lote or 'A receber', 'S/ Stock — não recolher', ''))
            groups.append((start, len(rows)))
    else:
        title = 'IBERBAG — SAÍDA'
        headers = ('N.º palete', 'Artigo', 'Lote', 'Localização')
        for pick in sorted(picks, key=lambda p: (p.local.casefold(), p.id)):
            line = by_line[pick.line_id]
            for _ in range(pick.quantidade):
                rows.append((len(rows) + 1, line.artigo, line.lote, location(pick)))
        subtitle.extend(f"Pendente: {line.artigo} / {line.lote or 'A receber'} · {line.quantidade - totals[line.id]}"
                        for line in lines if line.quantidade != totals[line.id])
    summary = f'Total pedido: {asked} · Disponíveis: {prepared} · Em falta: {asked-prepared}'
    return document(title, subtitle, [('', headers, rows, summary, False)],
                    closing=('Assinatura do colaborador: ________________________________________',),
                    groups=groups, shortages=shortages)


def render_receipt(receipt,rows,*,revision=()):
    sections=[]
    column, unit = ("Unid. guia", "unidades documentais") if revision else ("Paletes", "paletes")
    for dest in dict.fromkeys(row['destination'] for row in rows):
        group=[row for row in rows if row['destination']==dest]
        data=[(r['artigo'],r['lote'],r['quantidade'],r['reference'],r['status']) for r in group]
        sections.append(('Destino: '+dest,('Artigo','Lote',column,'Encomenda','Instrução'),data,
            f'Total por destino: {sum(r["quantidade"] for r in group)} {unit}',dest!='Stock normal'))
    from .stacked import WARNING
    closing = ('Colaborador: ________________________________________',)
    if any(WARNING in row['status'] for row in rows):
        closing = (WARNING, *closing)
    return document(f'DDN WMS — Entrada / Arrumação #{receipt.id}',
        [getattr(receipt,'ddn_label','DDN WMS'),f'Carga: {receipt.code} · Data de entrada: {receipt.received_on:%d/%m/%Y}',
         f'Recebeu: {receipt.receiver} · Confirmada: {receipt.confirmed_at} UTC',
         'Separar mercadoria de clientes. A recolha física não desconta novamente o stock.',
         *revision,
         f'Total da carga: {sum(r["quantidade"] for r in rows)} {unit}'],sections,closing=closing)
