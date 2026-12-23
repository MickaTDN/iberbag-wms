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
As sugestões precisam de revisão humana. Confirmar os valores de Inc. com
uma amostra anonimizada do documento de entrada normal antes da produção.

Em **Cosmopak → Stock inicial**, a administração revê os totais e problemas,
regista a evidência e confirma o mesmo ficheiro da pré-visualização. A
confirmação cria uma identidade interna por linha e ordinal e reserva a
posição física explicitamente comprovada no catálogo comum. Uma colisão
bloqueia o registo completo. O ficheiro fica arquivado com o SHA-256 e só
pode haver um registo de abertura por contexto. Repetir a mesma confirmação
devolve o registo existente.

Um código de dois caracteres representa corredor e andar. As sete paletes
sob Q2 mantêm essa indicação até a administração confirmar as sete posições
individuais no mesmo andar. Um lote em falta mantém-se visível no inventário
de abertura. A administração pode identificá-lo com evidência do documento
original ou da etiqueta. A palete fica disponível para PACKING apenas
depois de aprovar a posição, o lote e a quantidade comprovada de caixas.
O histórico mantém a origem de abertura separada das receções normais.

Na homologação, registar SHA-256, saldo físico por artigo/lote, caixas por
palete, correspondência com etiquetas/posições e capacidade comum. A carga
de abertura deve conservar o histórico e o stock existente, com rollback
integral perante colisão e recuperação reconciliada em base separada.
