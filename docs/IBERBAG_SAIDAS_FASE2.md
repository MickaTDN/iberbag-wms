# Saídas e pendentes Iberbag/Ovar

A revisão aditiva `ddn_0031` acrescenta decisões sobre saldos pendentes,
emissão de números, registo de recolhas, provas de divergência e eventos de
carregamento. Os documentos e registos anteriores mantêm os seus bytes e
referências. A revisão não altera o circuito de contentores ou dos restantes
clientes.

## Escritório e armazém

1. Abrir **Configurar numeração anual** a partir do detalhe de uma preparação
   Iberbag. Inicializar o ano de emissão com o primeiro número autorizado e
   motivo. A sequência é independente das entradas. A confirmação atribui
   YY/NNN no ano UTC de emissão e preserva a referência de encomenda no livro.
   O PDF mostra a referência emitida. Quando faltam a configuração ou números
   disponíveis, o rascunho permanece em revisão.
2. Criar uma preparação com data de carregamento e rever o plano FIFO.
   A confirmação exige o digest da revisão apresentada. Um plano vencido
   regressa à revisão. A confirmação arquiva o PDF uma única vez.
3. Em **Pendentes**, o escritório pode alterar a data ou cancelar o saldo
   ainda por atribuir. A decisão não modifica o que já foi atribuído. O motor
   de atribuição mantém a prioridade de datas e pede escolha nos conflitos.
4. Num rascunho Mercadona, carregar a revisão Excel para consultar diferenças
   antes de guardar no mesmo pedido. O WMS preserva o tipo de uma linha existente
   identificada inequivocamente. Pedidos confirmados ficam protegidos.
5. O operador ou o escritório confirma a recolha por grupo. A estante passa
   a livre só após a confirmação física do grupo. Uma divergência bloqueia
   o grupo afetado e deixa os restantes recolhíveis.
6. Se o escritório comprovar a presença integral do grupo original, pode
   reconciliar a divergência com os identificadores observados, prova física
   e posição atual. Se houve movimentos após a revisão, repetir a conferência.
   Em caso de falta material ou identidade diferente, conservar o bloqueio.
7. Confirmar o carregamento com o camião pronto a sair. Para reabrir, o
   escritório tem de confirmar a presença do camião, revalidar a mercadoria
   e registar o motivo. A prova de recolha segue no livro. A reabertura e
   a nova conclusão não voltam a movimentar stock.
8. Antes de qualquer recolha pode usar-se a compensação por inventário existente
   para uma preparação elegível sem pendentes. Exige material comprovado nas
   posições originais e versões físicas atuais. O PDF original fica arquivado.

## Limites deste incremento

Continuam pendentes as revisões de saídas confirmadas com alterações de
identidade ou quantidade, a substituição de lote, a expedição parcial com
decisão sobre faltas físicas e a revisão de Excel já confirmado. O circuito
conserva o bloqueio nos casos que exigem essas operações.
A ordem física do percurso Mercadona depende da configuração aprovada do
armazém. Mantêm-se a ordem de destinos configurada e o PDF A4 único.

## Estabilização da Fase 2A

A revisão aditiva `ddn_0032` mantém o compromisso comercial após a recolha,
a libertação da estante ou a reabertura do carregamento. Uma palete contada
no Chão ou noutra posição com a identidade de um grupo ainda comprometido
continua indisponível. A compensação previamente suportada exige contagem
atual e correspondência com todos os grupos originais. A proteção por
artigo, lote, carga e tipo conserva os restantes grupos operacionais.
Material sem prova comercial específica mantém o bloqueio.

Uma nova confirmação de preparação Iberbag exige os dados administrativos
do próprio rascunho, a pré-visualização e a emissão do número anual. O
autor pode completar um rascunho histórico no mesmo pedido. O histórico
desconhecido conserva a data por confirmar. A sequência trata YY-NNN e
YY/NNN como equivalentes quando são referências oficiais e conserva a grafia
original. Pendentes permite pesquisar a referência original e a emitida.

Uma ocorrência resolvida permanece no histórico. Uma nova ocorrência
usa o saldo de faltas ainda abertas. Material recolhido pode voltar a
ter divergência após reabertura, ficando bloqueado enquanto a prova
depender de um circuito comercial ainda pendente.

A recolha numa estante partilhada exige o evento de libertação correspondente
na mesma transação. A atualização e o restauro verificado recusam históricos
inconsistentes na revisão estabilizada. Conservar o backup anterior para
reconciliação quando a atualização detetar uma divergência.

A revisão aditiva `ddn_0033` inclui saídas confirmadas legadas e atribuições
de pendentes no controlo do compromisso por artigo, lote, carga e tipo.
A passagem de `ddn_0031` ou `ddn_0032` recusa ajustes positivos históricos
que coincidam com um compromisso sem compensação comprovada. A recusa
conserva os saldos e o histórico originais. A atualização exige reconciliação
explícita antes de nova tentativa.

Para o circuito comercial atual, cada libertação de estante exige uma
recolha correspondente na mesma transação PostgreSQL, mesmo com o
carregamento em aberto. O restauro na revisão `ddn_0033` verifica os
eventos nos dois sentidos. Os circuitos legados conservam os seus registos
originais e a proteção do compromisso comercial.

## Fase 2B

Novas atribuições Iberbag começam no Chão. Atribuições históricas sem
posição confirmada ficam por localizar até o escritório conferir a origem,
a identificação e a quantidade. As posições em estante exigem catálogo
partilhado reconciliado e capacidade física livre. Os conjuntos sobrepostos
ficam no Chão e contam em unidades indivisíveis.

O livro `ddn_0034` guarda cada arrumação, transferência e decisão. Em
Pendentes → Paletes de clientes, o operador pode registar movimentos físicos
e recolhas autorizadas. O escritório revê o saldo e as encomendas compatíveis
antes de reatribuir, cancelar com bloqueio ou disponibilizar após conferência.
Uma reatribuição conserva a posição e só uma disponibilização explícita cria
stock livre, na posição comprovada. A revisão considera os relógios físicos e
os saldos apresentados. Os registos originais e os PDFs continuam consultáveis.

A prova de uma ocorrência liga a identidade, o tipo, a contagem, a posição e
o documento à atribuição ou ao grupo descontado. Para material descontado, a
prova confirma a presença integral na posição original e conserva o
compromisso. Resoluções administrativas legadas ficam no histórico e
exigem prova específica antes de concluir uma saída ainda em aberto.
Material de origem ambígua, recolhido ou com carregamento
concluído permanece dependente de reconciliação do circuito aplicável.
O backup cifrado concilia as provas, os movimentos, o crédito e a ocupação.

### Revisão, saldos históricos e compensação

Nos esquemas `ddn_0034` e posteriores, a confirmação da recolha exige a
posição, encomenda, quantidade e digest apresentados na revisão. O endereço
histórico de confirmação aplica a mesma validação. Um reenvio com a mesma
chave, prova e dados conserva a recolha registada.

O backup e o restauro reconstituem por ordem temporal as atribuições,
reatribuições, cancelamentos, disponibilizações e decisões de saldo. Uma nova
data ou um cancelamento pode aplicar-se ao saldo reaberto após uma retirada
legítima de material.

A revisão aditiva `ddn_0035` permite a compensação física integral já
prevista quando o desconto corresponde à quantidade libertada e comprovada
no mesmo registo de stock. Continuam a aplicar-se a conferência da posição,
os relógios, a quantidade integral e os bloqueios sobre outros compromissos.
Ajustes genéricos continuam sujeitos ao bloqueio de reposição do material
comprometido. Movimentos que impeçam demonstrar a origem exata conservam
o bloqueio da compensação. Após a
atualização, reaplicar os privilégios runtime com a conta de manutenção,
incluindo a função de consulta da libertação comprovada.

## Fase 2C — Revisões de saídas confirmadas

Em Iberbag/Ovar, abrir **Revisão e conferência da saída** a partir da
preparação confirmada. A pré-visualização identifica os grupos afetados,
os acréscimos FIFO e a decisão sobre cada falta. Confirmar a revisão
apresentada. Uma alteração entretanto exige nova conferência.

- O operador comunica divergências e recolhe os restantes grupos. O
  escritório regista a verificação de presença ou a decisão sobre a falta.
- Para substituir, indicar o lote autorizado e a quantidade adicional na
  mesma linha do pedido. A seleção respeita o tipo e o FIFO do lote eleito.
- Na expedição parcial, escolher expressamente se cada falta é cancelada
  ou permanece em Pendentes. Nesse caso, indicar o lote original, o lote
  alternativo ou outro lote reconciliado do mesmo artigo, conforme decisão
  da Iberbag. A linha da encomenda mantém o seu lote histórico.
- No cancelamento, comprovar a presença na posição original dos grupos
  ainda por recolher. Para grupos recolhidos, comprovar a arrumação antes
  de os voltar a disponibilizar. Quando houver atribuições comerciais
  ativas, reconciliá-las primeiro em Pendentes.
- Concluir apenas com o material recolhido e com as ocorrências resolvidas.
  Só o escritório pode reabrir um carregamento concluído, com motivo e
  confirmação física de que o camião ainda não saiu.

A revisão conserva a referência oficial e arquiva cada PDF A4 numerado.
O PDF original permanece acessível no histórico. A revisão `ddn_0036`
acrescenta os livros de decisões e movimentos. O backup e o restauro
cifrado verificam a cadeia de revisões, os documentos, os pendentes e
os eventos das estantes partilhadas. Reaplicar explicitamente os
privilégios runtime após migrar, conforme o procedimento de manutenção.

### Provas físicas e prioridade dos pendentes revistos

A revisão `ddn_0037` mantém a estante bloqueada após uma decisão comercial
sobre a falta. O escritório usa **Confirmar estante vazia** na saída para
registar a observação específica da posição e do grupo. Material de
identidade errada ou incerta mantém a posição bloqueada. Na reabertura,
o escritório pode verificar a presença no Chão de um grupo já recolhido,
conservando o registo de recolha e a libertação anterior.

A receção aplica a data de carregamento a cada pendente, incluindo vários
pendentes da mesma linha. Em conflito, a escolha identifica encomenda,
linha e pendente. Após cada atribuição os saldos e prioridades seguintes
são recalculados. O restauro confere o lote efetivo do pendente à data
da reatribuição.

A atualização recusa históricos `ddn_0036` com estantes libertadas por
decisão comercial de falta sem a prova independente agora exigida. Esses
históricos precisam de reconciliação física com intervenção autorizada.
O backup e a recuperação na revisão original continuam disponíveis.
Após uma atualização válida, reaplicar explicitamente os privilégios
runtime com a conta de manutenção.
