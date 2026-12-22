# Cosmopak — reconciliação do stock de abertura

A pré-visualização administrativa lê a folha `STOCK` e o cabeçalho A5:E5 da
amostra anonimizada. A quantidade declarada de paletes e as posições de E
em diante são preservadas separadamente. A análise identifica lotes e caixas
em falta, quantidades ambíguas, posições repetidas e colisões com o catálogo
físico comum. A fórmula de total acima do cabeçalho fica fora da análise.
Fórmulas e erros nas linhas de stock são recusados.

A amostra estabelece o formato de entrada. Antes da confirmação da carga,
é preciso confirmar a referência que identifica cada palete, a fonte oficial
das caixas onde a folha as omite, as posições das sete paletes sob o código
Q2 e o lote em falta. Os códigos de chão ou de grupo exigem uma regra física
aprovada e um ensaio correspondente. A prévia é de leitura. O botão de
confirmação depende da reconciliação destes casos e da implementação do
registo de abertura com controlo de repetição e auditoria própria.

Na homologação, registar digest, saldo físico por artigo/lote, caixas por
palete, correspondência com etiquetas/posições e capacidade comum. A carga
de abertura deve conservar o histórico e o stock existente, com rollback
integral perante colisão e recuperação reconciliada em base separada.
