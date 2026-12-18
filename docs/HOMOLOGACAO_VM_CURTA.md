# PR #41 — roteiro curto Windows 11 / VirtualBox

**Estado: ensaio físico pendente. Não produção; Draft.** Usar só dados fictícios.
Os testes SCM do runner Windows não são este ensaio nem instalação completa PG/TLS.

## A. Fornecer PostgreSQL sem mirrors nem binários GVA

1. Técnico descarrega o ZIP Windows x64 de PostgreSQL 17 do canal oficial EDB indicado
   em `SCM_E_CREDENCIAIS_WINDOWS.md`, por um navegador autorizado se o download automático
   devolver 403. Obter SHA-256 por canal independente do ficheiro local e registar a
   versão exata/URL. Sem prova de origem/hash, parar; não calcular hash local e apresentá-lo
   como prova independente, não copiar a instalação GVA, não renomear conteúdo contraditório.
2. No pacote, duplo clique em INSTALAR_DDN_ENSAIO.bat → opção **7** e preencher
   ZIP/URL/versão/hash aprovados; destino vazio faz só prévia. Alternativa técnica: executar
   com Python 3.12 o importador **windows/import_postgres.py** com
   `--archive <ZIP oficial> --origin <URL oficial HTTPS> --version <17.patch real>
   --sha256 <hash independente>`. Sem `--output`, só analisa e apresenta totais.
3. Repetir com `--output <pasta NOVA de staging>`. Escrever a confirmação completa
   apresentada. Fonte preservada; todos os ficheiros são verificados, ZIP/path/PE x64
   validados e extração reconciliada. Não executa binários nem instala serviços.
   A confirmação é uma **atestação técnica de proveniência**, não assinatura do fornecedor.
4. Resultado: `components/postgres` e `DDN_POSTGRES_APPROVED.json`, com hashes integrais,
   origem, versão, digest original e aprovação UTC. Copiar para a implantação DDN
   protegida e aplicar ACL administrativas antes do provisionador. Tentativa incompleta
   é preservada; não sobrescrever nem apagar dados para repetir. Binários importados
   nunca são acrescentados a Git/PR/artefactos públicos.

## B. Cluster — sequência assistida mínima, com pontos de paragem

Usar o procedimento existente `DDN_PROVISIONAMENTO_ASSISTIDO.md`, secção 2, sem inventar
senhas/comandos de fornecedor. Checklist obrigatória antes de GESTAO_DDN → 7:

- Nova pasta `ProgramData\DDNWMS-Ensaio\postgres`, vazia antes de initdb; novos roles
  setup/owner/runtime, sem reutilizar credenciais ou servidor GVA. Ferramentas sempre
  pelo caminho DDN aprovado; limpar `PG*` só na sessão, nunca nas variáveis globais.
- initdb pede senha bootstrap através de ficheiro temporário privado. Loopback 127.0.0.1,
  porta **55433**, SCRAM; base **ddn_wms_ensaio_test**. Se porta ocupada, parar/escolher
  alternativa aprovada, nunca reconfigurar GVA 55432/8765/8443.
- Preparar esquema pela opção 8; administrador fictício pela 9; grants runtime pela
  ferramenta existente. Rever `validate_runtime` e head **ddn_0025**. Não executar
  migrações sobre base existente sem backup/restauro reconciliado.
- Parar cluster DDN, conferir ausência de postmaster.pid e registar system_identifier
  real por pg_controldata em DDN_CLUSTER.json. Aplicar owner/ACL administrativas.
- Certificado/chave DDN próprios, DNS e confiança aprovados; DDN_HTTPS.json correto.
  Certificados GVA/mTLS/gateway permanecem intocados. A chave nunca vai para clientes.

**Limitação explícita:** criação de cluster/roles e certificados ainda exige técnico;
este PR não adiciona um initdb/SQL automático sobre recursos existentes. A lista acima
reduz a execução a pontos verificáveis, sem eliminar controlos de segurança.

## C. Retomar a VM do pacote 236c528f

1. Identificar a instância DDN pelo inventário do ensaio (pasta, portas, contas,
   serviços, ACL e `system_identifier`). Parar apenas a aplicação e o HTTPS DDN
   se já estiverem ativos. Preservar a distribuição PostgreSQL aprovada, WinSW,
   Caddy, Program Files, ProgramData, a configuração local, certificados, credenciais
   e o ambiente anterior. Usar snapshot consistente e backup privado cifrado com
   restauro reconciliado noutra base DDN vazia antes de qualquer escrita em base
   existente. Se a preparação falhou antes de haver esquema compatível com a
   ferramenta de backup, pedir à equipa técnica cópia PostgreSQL e ensaio de
   restauro adequados a esse estado antes de avançar. A GVA fica fora do procedimento.
2. Verificar o SHA-256, `COMMIT.txt` e a execução de Actions do ZIP corrigido.
   Extrair numa pasta DDN nova e protegida contra escrita por terceiros. Em
   `INSTALAR_DDN_ENSAIO.bat → 2` verificar manifesto e inventário. A porta PG
   ocupada deve corresponder ao cluster DDN já identificado. Para preparar só
   as dependências offline no novo caminho, usar a opção **4** (cria uma venv
   nova no destino final), pois a opção **1** recusa portas em uso. Rever e
   transportar apenas a configuração DDN local necessária, caso use portas
   próprias. Não mover venvs nem copiar por cima do pacote antigo ou dos serviços.
3. Na opção **8 do bootstrap**, indicar a pasta DDN existente que contém
   `DDN_POSTGRES_APPROVED.json` e `components/postgres`. Manter os binários e a
   aprovação anterior se os hashes e versões corresponderem. Esta opção só
   verifica a distribuição, o runtime e a execução de `--version`; não liga
   à base, não inicia serviços e não executa `initdb`. Se já passou com o runtime
   instalado, prosseguir sem reinstalar. Se faltar o runtime ou ocorrer
   `0xC0000135`, seguir o [download oficial Microsoft x64](https://aka.ms/vc14/vc_redist.x64.exe).
   Confirmar `INSTALAR VC X64` e UAC apenas numa janela de manutenção aprovada:
   o runtime é partilhado pelo Windows. O assistente exige Authenticode válido,
   editor Microsoft e identidade do produto x64. Códigos 3010/1641 obrigam a
   parar e reiniciar com autorização antes de voltar a verificar. Outras falhas
   exigem diagnóstico; não copiar DLL avulsa nem alterar binários, AV ou políticas.
4. Com a aplicação DDN parada e o PostgreSQL DDN acessível em loopback, ligar com
   o `psql.exe` aprovado a `ddn_wms_ensaio_test`, conta `ddn_wms_owner` e porta DDN
   confirmada (por omissão 55433). Usar argumentos explícitos `-X -W -h 127.0.0.1
   -p 55433 -U ddn_wms_owner -d ddn_wms_ensaio_test` ajustando a porta e mantendo
   a política TLS DDN aprovada. Usar terminal de manutenção com as variáveis
   libpq previamente verificadas, sem credenciais, rotas ou serviços herdados.
   A palavra-passe é pedida pelo cliente. Confirmar o destino antes de continuar:

   ```sql
   BEGIN READ ONLY;
   SELECT current_database(), current_user, inet_server_addr(), inet_server_port();
   SELECT current_schema(), to_regclass('alembic_version'), to_regclass('app_config');
   SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY 1;
   ROLLBACK;
   ```

   Quando existirem as tabelas correspondentes, consultar ainda em transação
   de leitura `SELECT version_num FROM alembic_version;` e
   `SELECT value FROM app_config WHERE key = 'warehouse_layout_seeded_vba' AND context_id = 1;`.
   Registar todas as heads, sem publicar credenciais ou dados.
5. Se o rollback deixou o esquema DDN sem tabelas, confirmar novamente a
   instância e só então usar a opção **3 do bootstrap → 8 do menu WMS** com
   `DDN ISOLADO` e `VAZIA`. Confirmar `ddn_0025`, marcador do catálogo `1`
   e os cinco contextos, incluindo NKT/Escapães. Se já estiver em `ddn_0025`
   com catálogo inicializado, avançar para as verificações de contas e health
   sem repetir a preparação. Se o catálogo estiver em falta, parar para rever
   o estado dos dados e autorizar separadamente a inicialização. Numa revisão
   anterior reconhecida, seguir a prévia (**10**) e o procedimento de atualização
   (**11**) com servidor WMS parado, backup/restauro comprovados e confirmação
   explícita. Em estado sem versão com tabelas, versões inesperadas ou progresso
   parcial incoerente, parar para diagnóstico. Não usar `stamp`, SQL manual para
   corrigir a versão, remoção de schema, nova criação de roles ou `initdb`.
6. Confirmar grants e `validate_runtime`. Criar administrador fictício pela
   opção **9** só se ainda não existir. Se o SCM já estiver provisionado ou
   estiver em estado parcial, manter serviços, contas, ACL, diário e segredos.
   Continuar com atualização técnica revista separadamente antes de mudar
   caminhos ou substituir código protegido. A gestão recusa adotar ou
   reinstalar silenciosamente recursos existentes.

## D. VM limpa, depois VM com GVA

| Passo | Execução | Esperado / prova |
|---|---|---|
| 1 | Snapshot pré-ensaio, anotar commit/ZIP/hash, SO, hora e contas fictícias | Snapshot identificável e nenhuma instalação empresarial modificada |
| 2 | Na VM GVA, inventário privado antes: serviços/contas/paths/digests, portas, configuração e referências de backup; confirmar GVA funcional | Não publicar linhas de comando/segredos; prova inicial |
| 3 | Extrair ZIP, instalar dependências; importar distribuição oficial e preparar B | Hashes reconciliados; nenhuma cópia GVA; conflitos bloqueiam |
| 4 | Implantação protegida em Program Files; GESTAO_DDN → 7 com UAC explícito | Três serviços DDN, SIDs distintos, DPAPI, Auto; sem LocalSystem; diário preservado em falha |
| 5 | Estado/health, login fictício, HTTPS confiável :8447 e app interna loopback :8100 | Certificado válido; PG :55433 local; portas GVA inalteradas; sem exceção TLS |
| 6 | Repetir instalação, parar/iniciar/reiniciar DDN e executar ambas as apps | UNCHANGED quando completo; nenhuma senha/serviço duplicado; GVA permanece funcional |
| 7 | Reiniciar Windows, sem terminal ou senha interativa | Serviços DDN automáticos, health e login; GVA igualmente operacional. Registar tempos/estados reais |
| 8 | Cópia cifrada, restauro numa base DDN separada vazia e reconciliação | Livros/saldos/IDs/PDFs iguais, GVA não alterada |
| 9 | Falha controlada só DDN; rever diário e recuperar com técnico/snapshot | Sem limpeza destrutiva ou adoção de serviços; qualquer parcial fica visível e exige prova |
| 10 | Comparar inventário GVA antes/depois, impressão A4 e dois clientes/Android | Sem diferenças GVA não autorizadas; rubricar APROVADO/FALHOU/NÃO TESTADO por cenário |

DPAPI LocalMachine sobrevive ao reboot da mesma instalação Windows, mas não é portátil
para outra máquina. Backup PostgreSQL não inclui essa chave de máquina. Noutra VM/Windows,
reprovisionar a credencial por entrada segura com manutenção aprovada; não exportar chaves
LSA nem guardar password em claro. Snapshot consistente e backup/restauro verificado são
complementares. Nunca recuperar automaticamente sobre a origem ou sobre GVA.

Perante alerta AV, política que bloqueie scripts, hash/certificado divergente ou recurso
GVA afetado: parar, guardar prova privada e pedir revisão técnica; sem bypass/exclusões.

## Piloto sintético nativo no Clevo com Windows 10 Home 22H2

Estado pendente de ensaio físico. Aplicar o mesmo roteiro ao Clevo P170SM com i7-4710MQ,
8 GB de RAM e SSD com cerca de 95 GB livres. Usar só o ZIP Windows10_Sintetico, build
19045 x64, EditionID Core, Python 3.12 x64 e dados fictícios. Windows 11 conserva o ZIP
habitual. Usar o workflow Windows rehearsal package do PR revisto, etapa Report package
provenance, para obter os SHA-256 do ZIP e do MANIFEST.json por canal independente.
Confirmar o commit de compilação e comparar o hash do ZIP **antes** de extrair ou executar.
No assistente e no provisionamento, fornecer o hash aprovado do manifesto quando pedido.
A aprovação é técnica e manual. Um hash calculado a partir da cópia recebida ou lido do
PROVENIENCIA.json de origem por confirmar não autentica o manifesto.

Registar RAM, paginação e espaço livre antes, em repouso, durante uso simultâneo com
GVA e no pico de atualização, backup e restauro. Confirmar 55433 e 8100 em loopback,
8447 acessível apenas na rede privada autorizada e GVA funcional em 55432/8765/8443
antes e depois de instalar, reiniciar, atualizar e remover. Confirmar a recusa do ZIP
Windows 11 no Clevo e a recusa de digest em falta ou manifesto alterado no sintético.

Executar também o restauro reconciliado numa base DDN vazia e a prova DPAPI com SIDs
distintos, incluindo reprovisionamento da credencial numa recuperação noutra máquina.
Em Android real na Wi-Fi de ensaio, validar certificado confiado, instalação, login,
funcionamento offline, sincronização sem duplicação e atualização com fila preservada.
Para remoção manual, inventariar e parar só os serviços DDN, verificar o backup e
restauro, retirar só serviços, regra 8447 e atalhos DDN confirmados e preservar dados
e backups. Voltar a comprovar a disponibilidade da GVA. Registar resultados antes de
declarar homologação.

### Atualizar o ensaio Iberbag para a revisão ddn_0025

Parar apenas WMS e HTTPS DDN. Guardar o ZIP e ambiente anteriores, os registos dos
serviços, a configuração local, o material TLS e as referências de credenciais.
Criar backup DDN cifrado e testar o restauro numa base de ensaio vazia. Na cópia
restaurada, executar primeiro a pré-visualização e depois a aplicação explícita
da atualização pelo assistente. Confirmar a revisão ddn_0025, verificar rascunhos,
pendentes, saldos e PDFs arquivados, e comprovar uma saída parcial fictícia.
Só depois repetir com a base de ensaio do Clevo. Preservar a GVA e as suas portas.
Em caso de falha, manter os serviços DDN parados e recuperar a partir do backup
verificado com o ambiente anterior.

Após migrar o esquema, fazer a conferência física do catálogo de Ovar com Iberbag
e Cosmopak. Em Definições → Catálogo físico de Ovar, registar a evidência e migrar
o catálogo. O lote corre numa única transação. Perante stock sem catálogo,
capacidade incompatível ou movimentos por reconciliar, resolver a ocorrência pelo
circuito administrativo e repetir. Guardar a base e o ambiente antigos. Confirmar
que ambos os contextos veem a mesma ocupação e que uma nova posição tem capacidade
comum de uma palete. Validar também a receção de conjuntos sobrepostos e o inventário
online num telemóvel com HTTPS confiável.

Em instalações já na revisão ddn_0024, usar a mesma atualização verificada para
ddn_0025 com a conta de manutenção. Manter as permissões restritas do runtime.
Retomar a receção em rascunho e confirmar com a conta normal de operação. No ensaio
de três paletes, conferir duas atribuídas ao pendente, uma por arrumar e o PDF da
entrada. Confirmar que os documentos já arquivados permanecem iguais.

## Transição no Clevo do processo manual para SCM

Destino deste ensaio: Windows 10 22H2, PostgreSQL 17 em `127.0.0.1:55433`, base
`ddn_wms_restore_pr43_test`, conta `ddn_wms_runtime` e owner dedicado já existentes.
O WMS usa `127.0.0.1:8100` e o Caddy serve HTTPS em 8447. Executar só com dados
sintéticos e com os meios de recuperação e a janela de paragem aprovados.

1. Registar o estado dos seis serviços GVA, portas, caminhos e contas antes da
   operação. Preservar a configuração da GVA. Confirmar que os três nomes
   `DDNWMS-Test-Postgres`, `DDNWMS-Test-WMS` e `DDNWMS-Test-HTTPS` estão livres.
   Guardar cópia privada do estado manual, do cluster DDN e do material TLS DDN.
2. Verificar ZIP, COMMIT e SHA-256 do manifesto pelo log do workflow. Preparar uma
   pasta protegida nova em `C:\Program Files\DDN WMS Ensaio` com os componentes
   oficiais PostgreSQL 17 aprovados e o Python 3.12. Preparar o ambiente pela opção 1
   do assistente enquanto as portas DDN estão livres. Se necessário, parar
   temporariamente o PostgreSQL manual pelo `pg_ctl` DDN com o caminho exato do
   cluster. Voltar a arrancar apenas o PostgreSQL manual em loopback para atualizar
   e aprovar a base. Preservar o ambiente manual anterior.
3. Com WMS e Caddy manuais parados, verificar que o PostgreSQL manual abre a base
   certa. Usar a conta **owner já existente**, após backup cifrado e restauro
   reconciliado. Num PowerShell dedicado à manutenção, com a sessão livre de
   configurações `PG*` e `WMS_*` herdadas, executar a pré-visualização no Python
   aprovado do pacote (ajustar o caminho se a opção 4 criou outra venv):

   ```powershell
   Set-Location 'C:\Program Files\DDN WMS Ensaio'
   $python = '.\.ddn-venv\Scripts\python.exe'
   $env:WMS_DB_HOST = '127.0.0.1'
   $env:WMS_DB_PORT = '55433'
   $env:WMS_DB_NAME = 'ddn_wms_restore_pr43_test'
   $env:WMS_DB_USER = 'ddn_wms_owner'
   & $python -m iberbag.server upgrade-preview
   ```

   Usar o nome exato do owner existente. Confirmar `from=ddn_0024` e
   `to=ddn_0025`; depois executar `& $python -m iberbag.server upgrade-apply
   --backup-folder 'C:\CAMINHO-PRIVADO-DO-BACKUP-VERIFICADO'` na mesma sessão.
   Se já estiver em `ddn_0025`, basta a pré-visualização. Conferir revisão,
   histórico e PDFs e validar os privilégios do runtime existente. Fechar essa
   sessão antes de executar o provisionador.
4. Preservar o cluster em `C:\ProgramData\DDNWMS-Ensaio\postgres`. O procedimento
   exige este caminho e a distribuição aprovada do instalador, com hash igual ao
   binário do processo PostgreSQL manual. Registar o identificador decimal real de
   `pg_controldata -D C:\ProgramData\DDNWMS-Ensaio\postgres`, sem copiar um ID de
   outro cluster. Em `DDN_CLUSTER.json` protegido no cluster, usar `mode`
   `homologacao`, `database` `ddn_wms_restore_pr43_test`, `port` `55433` e esse
   `system_identifier` como texto. Manter `DDN_ENSAIO.json` e `DDN_LOCAL.json` com
   a base padrão do assistente. A seleção SCM do restauro provém da aprovação.
5. Obter o SHA-256 independente do backup cifrado sintético e o seu relatório
   `restore-*.json` reconciliado. A aprovação verifica a cifra e compara **todo**
   o inventário atual da base com o manifesto autenticado. Se houve movimentos
   após o restauro, fazer novo backup cifrado da base de ensaio e ensaiar o
   restauro numa **base de verificação separada** antes de usar esse backup.
   Guardar a evidência à parte na ACL privada do responsável. Na sessão da
   conta Windows conhecida que iniciou o PostgreSQL, obter o seu SID com
   `whoami /user`. Conferir esse SID com o proprietário do PID registado em
   `postgres\postmaster.pid`; o provisionador repete essa verificação via CIM
   e confirma o binário, a porta e o cluster. Em `DDNWMS-Ensaio` e
   `postgres`, manter herança desativada e proprietário Administradores ou
   SYSTEM. A entrada temporária de escrita é só para aquele SID, até
   `Modify`. Em `DDNWMS-Ensaio` essa entrada aplica-se apenas à própria
   pasta. Em `postgres` pode aplicar-se aos ficheiros e subpastas, com
   exceção de `DDN_CLUSTER.json`, que mantém a ACL administrativa protegida.
   Nenhuma outra identidade pode escrever no cluster. Preservar a ACL do
   PostgreSQL enquanto estiver em execução. Ainda com só o PostgreSQL manual
   a correr, num Windows PowerShell elevado pela via normal, executar:

   ```powershell
   & 'C:\Program Files\DDN WMS Ensaio\windows\provisionar_servicos.ps1' `
     -ApproveRestoredDatabase ddn_wms_restore_pr43_test `
     -BackupDirectory 'C:\CAMINHO-PRIVADO-DO-BACKUP-VERIFICADO' `
     -ManualPostgresSid '<SID obtido na sessão do PostgreSQL manual>'
   ```

   Substituir o caminho pelo da evidência. Aceitar o manifesto do pacote obtido
   pelo canal independente e responder aos pedidos de proveniência, cifra e
   credencial owner. A operação é de leitura na base, preserva as ACL de dados
   e cria `DDN_RESTORE_APPROVED.json` protegido só após reconciliação e nova
   validação do processo manual. A prova vincula o cluster, a base e o OID.
   O instalador sela esta prova por DPAPI para o SID WMS e revalida o destino
   efetivo e os privilégios em cada arranque. Se a aprovação falhar, preservar
   a evidência e rever estado e origem antes de repetir.
6. Preparar `C:\ProgramData\DDNWMS-Ensaio\tls` com ACL administrativa protegida.
   Reutilizar `server.crt` e `server.key` de servidor DDN. Para CRL, adicionar só
   o certificado **público** emissor `issuer.crt` em PEM e `public-crl\ddn.crl` em
   DER. Essa subpasta deve conter apenas a CRL. Guardar a chave privada da CA
   fora das pastas DDN dos serviços. Em `DDN_HTTPS.json` protegido pôr o DNS do
   certificado como `hostname` e, em `crl_path`, o caminho exato do CDP
   `http://127.0.0.1:8480` já inscrito no certificado (por exemplo,
   `/pki/ddn.crl`). Manter a confiança e a política TLS normais. Este CDP é local
   ao Clevo e não fornece validação de revogação a clientes remotos.
7. Parar o servidor HTTP manual da CRL, se separado, pelo seu processo DDN
   identificado. Parar o PostgreSQL pelo `pg_ctl` DDN no cluster exato,
   usando a conta Windows manual. Com as ACL ainda intactas, confirmar
   encerramento limpo:

   ```powershell
   $root = 'C:\Program Files\DDN WMS Ensaio'
   $data = 'C:\ProgramData\DDNWMS-Ensaio'
   $pgdata = Join-Path $data 'postgres'
   $bin = Join-Path $root 'components\postgres\bin'
   & (Join-Path $bin 'pg_ctl.exe') stop -D $pgdata -m fast -w
   if ($LASTEXITCODE -ne 0 -or (Test-Path -LiteralPath (Join-Path $pgdata 'postmaster.pid'))) {
       throw 'PostgreSQL DDN ainda não confirmado como parado.'
   }
   $env:LC_MESSAGES = 'C'
   $env:LANG = 'C'
   $control = & (Join-Path $bin 'pg_controldata.exe') -D $pgdata
   if ($LASTEXITCODE -ne 0 -or -not ($control -match '^Database cluster state:\s*shut down\s*$')) {
       throw 'Encerramento limpo por confirmar.'
   }
   ```

   Só depois, num Windows PowerShell elevado, repetir as definições de
   `$root`, `$data` e `$pgdata` acima. Confirmar o identificador do cluster
   no `pg_controldata` face ao marcador e à prova e executar o bloco abaixo.
   As ACL administrativas definitivas abrangem as duas pastas e o conteúdo
   do cluster. O bloco não percorre TLS nem qualquer pasta da GVA.

   ```powershell
   $ErrorActionPreference = 'Stop'
   $listeners = Get-NetTCPConnection -State Listen
   if ((Test-Path -LiteralPath (Join-Path $pgdata 'postmaster.pid')) -or
       ($listeners | Where-Object LocalPort -in @(55433, 8100, 8447, 8480))) {
       throw 'Um processo DDN ainda pode estar ativo. Confirmar identidades antes de continuar.'
   }
   $paths = @(Get-Item -LiteralPath $data, $pgdata -Force)
   if ($paths | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }) {
       throw 'Caminho DDN inesperado.'
   }
   $paths += @(Get-ChildItem -LiteralPath $pgdata -Recurse -Force)
   if ($paths | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }) {
       throw 'Reparse point no cluster DDN.'
   }
   . (Join-Path $root 'windows\segredo_servico.ps1')
   foreach ($path in $paths) {
       Set-DDNPrivateAcl $path.FullName 'S-1-5-32-544' 'FullControl'
   }
   ```

   Executar `GESTAO_DDN.bat → 7` com UAC visível. O provisionador volta a
   verificar as ACL, a ausência de PID e listener e o encerramento limpo
   do mesmo cluster antes de criar serviços. Confirmar o destino de ensaio e introduzir
   só a senha runtime existente quando pedida. O instalador reutiliza os dados
   e credenciais PostgreSQL, cria três serviços DDN e separa os logs/temporários
   SCM dos manuais. Não executar `initdb`, recriar roles ou eliminar ficheiros
   do cluster. Nenhuma regra de firewall ou trust store é alterada por esta opção.
8. Validar o estado SCM, `/health` HTTP e HTTPS, o bind loopback de 55433, 8100 e
   8480 e a CRL em caminho único servida pelo processo Caddy de 8447. Confirmar a
   validação HTTPS com revogação no Clevo e que a CRL não responde por endereço
   LAN. Confirmar arranque e paragem na ordem de dependências, autenticação,
   reconciliação do stock/PDF, reinício físico, repetição da instalação sem
   mudanças e os seis serviços GVA no mesmo estado. Dar a operação por concluída
   só após estas provas.
9. Em falha parcial, guardar `DDN_INSTALLATION.json`, logs DDN, hashes e estados.
   O instalador tenta pôr Manual/parados só os serviços criados e com identidade
   comprovada, na ordem HTTPS → WMS → PostgreSQL. Rever antes de voltar a arrancar
   os processos manuais, que só podem usar as portas com os serviços DDN parados.
   Não retirar provas, remover serviços nem voltar a tentar a instalação sem
   reconciliação técnica. Para renovar a CRL de uma instalação operacional,
   seguir o procedimento abaixo.

## Renovação da CRL no Clevo com SCM

Renovar a CRL atual antes de **18/12/2026 às 15:33:48 UTC**. Usar
o `windows\renovar_crl.ps1` do ZIP sintético atualizado e verificado por
SHA-256 e manifesto de origem independente. Extrair o ZIP para uma pasta
privada de manutenção. Manter a instalação operacional e executar o script
a partir do ZIP extraído, numa sessão Windows PowerShell elevada. A renovação
usa a identidade SCM existente e a publicação dinâmica do ficheiro pelo Caddy.

1. Na estação privada da CA, usar a mesma CA e o registo original de revogações.
   Conferir os mesmos números de série, datas e motivos da CRL anterior.
   Esta renovação exige que as revogações sejam iguais também após rollback. Usar uma
   CRL completa, direta e assinada com a CA existente. A data de emissão e a
   data de próxima atualização avançam. Quando já existe número de CRL, este
   também avança. A chave cifrada fica nessa estação, e a senha só é introduzida
   no pedido interativo da ferramenta. Se a CA usa OpenSSL com a configuração
   e índice originais, executar nesse ambiente:

   ```powershell
   & openssl ca -config $CaConfig -gencrl -out $CrlPem
   if ($LASTEXITCODE -ne 0) { throw 'Falha ao emitir a CRL.' }
   & openssl crl -in $CrlPem -outform DER -out $CrlDer
   if ($LASTEXITCODE -ne 0) { throw 'Falha ao exportar DER.' }
   & openssl crl -inform DER -in $CrlDer -noout -verify -CAfile $CaPublica
   if ($LASTEXITCODE -ne 0) { throw 'Falha na assinatura da CRL.' }
   & openssl crl -inform DER -in $CrlDer -noout -issuer -lastupdate -nextupdate -crlnumber
   Get-FileHash -LiteralPath $CrlDer -Algorithm SHA256
   ```

   Definir as quatro variáveis com os caminhos privados correspondentes,
   usando o certificado público original como `$CaPublica`. Se a CA foi
   gerida por outra ferramenta, usar a emissão de CRL completa dessa
   ferramenta com o seu registo original. Se esse registo estiver em falta,
   reconciliar as revogações antes de emitir. Conservar a evidência da emissão
   na estação da CA. Levar ao Clevo só a CRL DER pública e confirmar o SHA-256
   por via independente da transferência do ficheiro.

2. No Clevo, executar em Windows PowerShell elevado. Usar uma pasta privada
   para o ZIP extraído e outra para a candidata DER. Confirmar o estado dos
   três serviços e registar o estado da GVA antes do ensaio.

   ```powershell
   $rotacao = 'C:\CAMINHO-PRIVADO\PACOTE-VERIFICADO\windows\renovar_crl.ps1'
   $candidata = 'C:\CAMINHO-PRIVADO\ddn-nova.crl'
   $sha = '<SHA-256 registado na estacao da CA>'
   & $rotacao -Action Check
   if ($LASTEXITCODE -ne 0) { throw 'Estado inicial por verificar.' }
   & $rotacao -Action Apply -Candidate $candidata -Sha256 $sha
   if ($LASTEXITCODE -ne 0) { throw 'Renovacao falhou. Rever o estado de recuperacao DDN.' }
   & $rotacao -Action Check
   if ($LASTEXITCODE -ne 0) { throw 'Validacao apos renovacao falhou.' }
   & $rotacao -Action Apply -Candidate $candidata -Sha256 $sha
   if ($LASTEXITCODE -ne 0) { throw 'Repeticao falhou.' }
   ```

   Esperar `DDN_CRL_RENEWED`, `DDN_CRL_OK` e `DDN_CRL_UNCHANGED` por
   esta ordem. O script valida a assinatura, CDP, validade, revogações
   existentes e hashes SCM. O teste de saúde confirma a CRL descarregada no
   CDP em loopback e o HTTPS com verificação de revogação ativa no Windows.
   Conferir que o SHA-256 da CRL publicada coincide com a candidata e com
   a entrada de `DDN_SERVICES.json`, e que as ACL, contas, dependências e
   estados SCM coincidem com os valores anteriores. Confirmar que a porta
   8480 continua limitada a `127.0.0.1` e que a GVA mantém o estado observado.
   A CRL é local ao Clevo e a cache do Windows pode conservar a CRL anterior
   até à sua expiração.

3. Ensaiar a reversão **enquanto a CRL anterior estiver em vigor** e voltar a
   publicar a nova na mesma janela. O diário protegido
   `DDN_CRL_ROTATION.json` guarda os pares desta rotação. Em caso de
   falha na saúde após publicação, o script tenta repor o par anterior
   em vigor. Após uma interrupção ou reinício, `Resume` conclui a
   publicação do par novo e `Rollback` repõe o anterior. Ambos recusam
   ficheiros que divergirem dos estados registados. Preservar o diário e
   os ficheiros se a recuperação falhar. Se a CRL anterior já expirou,
   concluir com `Resume` depois de corrigir a causa. A substituição de cada
   ficheiro é atómica. O diário permite reconciliar ambos em caso de
   interrupção entre substituições.

   ```powershell
   & $rotacao -Action Rollback
   if ($LASTEXITCODE -ne 0) { throw 'Rollback por verificar.' }
   & $rotacao -Action Check
   if ($LASTEXITCODE -ne 0) { throw 'Par anterior por verificar.' }
   & $rotacao -Action Resume
   if ($LASTEXITCODE -ne 0) { throw 'Nova publicacao por verificar.' }
   & $rotacao -Action Check
   if ($LASTEXITCODE -ne 0) { throw 'Estado final por verificar.' }
   ```

   Registar a nova data de expiração UTC. Se a CRL já tiver expirado antes
   do início, registar a falha esperada de `Check`. `Apply` pode renovar
   a CRL expirada se os hashes, as identidades SCM e a candidata passarem
   as verificações. A reversão para a CRL expirada fica indisponível.

### Evidência de homologação física no Clevo

- Renovação aprovada no Clevo com Windows 10 22H2 e DDN em SCM. Foram
  observados `DDN_CRL_RENEWED`, `DDN_CRL_OK` e `DDN_CRL_UNCHANGED`, com
  HTTPS saudável e o mesmo estado dos serviços DDN e GVA.
- CRL n.º 2, emitida pela mesma CA, com zero revogações e válida até
  25/12/2026 às 15:39 UTC. O rollback físico ficou por ensaiar porque a CRL
  anterior já tinha expirado.
- Durante o ensaio, a ACL de `DDN_CLUSTER.json` foi corrigida no Clevo de
  `Modify` para `Read` para o SID do serviço PostgreSQL. O conteúdo e o
  SHA-256 foram preservados. O provisionamento aplica esta ACL protegida
  ao marcador e mantém `Modify` nos ficheiros de trabalho do PostgreSQL.
