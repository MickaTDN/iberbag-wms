# Candidata a produção DDN — escritório

Aplicar apenas após homologação física Windows 11 e autorização de entrada em
produção. O ensaio no Clevo mantém o seu pacote, cluster, serviços e certificados.
A GVA conserva a sua instalação, serviços e rede.

## Perfil e instalação SCM

1. Num Windows 11 cliente x64 separado, aprovar Python 3.12 x64, PostgreSQL 17
   nativo, WinSW e Caddy. Verificar o ZIP Windows 11, o commit e os hashes contra
   a proveniência obtida por canal independente. Só executar scripts da versão
   aprovada. Aplicar os requisitos de ficheiros, assinatura e ACL administrativas
   de [SCM e credenciais](SCM_E_CREDENCIAIS_WINDOWS.md) à raiz
   `C:\Program Files\DDN WMS Producao`. Preparar a venv com os wheels fixados
   offline. O assistente habitual continua destinado à homologação.
2. Preparar um cluster PostgreSQL 17 DDN dedicado em
   `C:\ProgramData\DDNWMS-Producao\postgres`, com portas livres e configuração
   PostgreSQL restrita a loopback. Preparar a base `ddn_wms_producao` com owner
   de manutenção e a conta `ddn_wms_prod_runtime` com password introduzida de
   forma segura. Usar `iberbag.server prepare` apenas para uma base nova. Aplicar
   os grants com `python -m iberbag.privileges --role ddn_wms_prod_runtime --apply`
   conforme a ajuda instalada. Parar o PostgreSQL antes do provisionamento.
   Criar o marcador protegido `DDN_CLUSTER.json` com `mode: production-office`,
   o nome da base, `port: 55434` e o identificador decimal real obtido do
   `pg_controldata`. O provisionador exige encerramento limpo do mesmo cluster.
3. Preparar `tls\server.crt`, `tls\server.key` e `DDN_HTTPS.json` com DNS
   próprio e certificados aceites pelos PCs. Usar o CDP da infraestrutura
   aprovada, acessível aos clientes, e verificar a cadeia e a revogação. A
   opção de CRL local do ensaio é recusada pelo perfil de produção. Aprovar à
   parte a regra de rede privada para a porta 8448. O provisionador conserva as
   regras de firewall e os repositórios de confiança.
4. Criar `DDN_PRODUCAO.json` protegido no diretório de código. Preencher o
   SHA-256 independente do manifesto da candidata:

   ```json
   {
     "mode": "production-office",
     "database": "ddn_wms_producao",
     "user": "ddn_wms_prod_runtime",
     "postgres": 55434,
     "http": 8101,
     "https": 8448,
     "manifest_sha256": "<SHA-256 do MANIFEST.json aprovado>"
   }
   ```

5. Abrir Windows PowerShell elevado pela via institucional:

   ```powershell
   $root = Join-Path $env:ProgramFiles 'DDN WMS Producao'
   & (Join-Path $root 'windows\provisionar_servicos.ps1') -Root $root -ProductionOffice
   & (Join-Path $root 'windows\gestao.ps1') -Action Status -Configuration (Join-Path $root 'DDN_SERVICES.json')
   ```

   Confirmar `INSTALAR DDN PRODUCAO` só na janela autorizada. Os três serviços
   `DDNWMS-Prod-*` usam contas virtuais distintas. PostgreSQL em 55434 e HTTP em
   8101 ficam em loopback. Conferir os mesmos saldos de dois PCs, o HTTPS em
   8448 com revogação ativa, reinício físico, ACL e DPAPI. Confirmar que os PCs
   remotos acedem apenas a HTTPS. Verificar novamente o estado da GVA.

## Cópia e recuperação isolada

Usar o módulo `iberbag.backup` com conta de manutenção e ferramentas 17
aprovadas, em sessão com destino e ambiente libpq conferidos. Usar
`backup --folder <pasta-privada-nova>` e a cifra autenticada. Guardar a frase
separadamente. Num **cluster de recuperação separado**, preparar a base vazia
`ddn_wms_recovery_test` e executar `restore-test --folder <pasta-privada>`.
O comprovativo deve ter o SHA-256 do arquivo e `status: reconciled`.
Verificar stock, reservas, posições, uploads, histórico e bytes dos PDFs.
Ensaiar com cópia fictícia nesta fase. Definir o procedimento de promoção da
cópia recuperada com a equipa responsável antes da aceitação, incluindo o
tratamento de movimentos posteriores ao backup e a revalidação da identidade
SCM. A aplicação de produção só aceita a sua base, conta e identificador de
cluster aprovados. O utilitário de restauro mantém a guarda de destino isolado.

## Evidências físicas pendentes

Registar instalação e recuperação com dois PCs, concorrência, impressão A4
Iberbag/Valmet/Cosmopak, recuperação e reinício SCM. Validar o perfil de
escritório, as secções administrativas e as tentativas de acesso aos contextos
adiados. Homologar a carga de abertura de cada módulo e o catálogo físico
partilhado antes de movimentar stock.

## Bloqueios registados na candidata

- O empacotamento Windows de ambos os canais está bloqueado por
  [GHSA-r5w3-c3gf-w53h](https://github.com/advisories/GHSA-r5w3-c3gf-w53h).
  O WinSW fixado inclui YamlDotNet 8.1.2. A versão oficial WinSW 2.15.0,
  consultada nesta avaliação, ainda fixa a mesma dependência. É preciso
  aprovar e ensaiar um host com a correção antes de gerar o ZIP.
- A auditoria Python assinala pypdf 6.21.4
  ([GHSA-vxwm-8m4v-3m2w](https://github.com/advisories/GHSA-vxwm-8m4v-3m2w)).
  A correção em revisão autónoma precisa de aprovação e regressões na
  candidata. Manter a validação de limites PDF de Alcobre.
- Para Cosmopak, conferir no armazém as posições individuais abreviadas como
  corredor e andar, os lotes por identificar, as caixas que exigem comprovativo
  e os valores reais da coluna Inc. nas entradas. O inventário de abertura
  conserva as paletes sem identificação suficiente fora da expedição automática.
- No circuito Iberbag por contentor, homologar a descarga de medida única ou
  mista, posições individuais, FIFO por medida e tipo, inventário e libertação
  da posição após expedição confirmada.
