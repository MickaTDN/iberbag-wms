# Cosmopak — reconciliação do stock de abertura

A pré-visualização administrativa lê a folha `STOCK` e o cabeçalho A5:E5 da
amostra anonimizada. A quantidade declarada de paletes e as posições de E
em diante são preservadas separadamente. A análise identifica lotes e caixas
em falta, quantidades ambíguas, posições repetidas e colisões com o catálogo
físico comum. A fórmula de total acima do cabeçalho fica fora da análise.
Fórmulas e erros nas linhas de stock são recusados.

A quantidade de caixas em branco identifica uma palete completa com caixas
por confirmar. Uma quantidade preenchida identifica a palete incompleta no
stock inicial. Nas receções normais a classificação vem da coluna Inc. e
as caixas reais são gravadas no livro da receção. A prévia usa esse livro
para sugerir quantidades do mesmo artigo e tipo, com lote e origem preservados.
As sugestões precisam de revisão humana.

Cada palete da prévia tem a sua linha e ordinal. Um código de dois caracteres
representa corredor e andar. Para as sete paletes sob Q2, a prévia mantém Q2
e deixa as posições individuais por confirmar. Um lote em falta continua
por reconciliar até confronto com o documento de entrada ou com a etiqueta.
Na carga definitiva terá de continuar no inventário físico com expedição
automática bloqueada até identificação.

O passo de confirmação definitiva está pendente. Os movimentos atuais de
PACKING e as guardas SQL de stock exigem identidade e origem de receção.
A carga de abertura precisa de origem histórica própria e ocupação física
reconciliada, incluindo paletes sem lote e sem caixas comprovadas. A
pré-visualização mantém os saldos e o catálogo intactos.

Na homologação, registar digest, saldo físico por artigo/lote, caixas por
palete, correspondência com etiquetas/posições e capacidade comum. A carga
de abertura deve conservar o histórico e o stock existente, com rollback
integral perante colisão e recuperação reconciliada em base separada.
