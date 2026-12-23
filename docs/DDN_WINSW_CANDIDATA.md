# WinSW para a candidata P0 — compilação própria, não aprovada para distribuição

Base DDN: 58518d615529b441bfcf1e764de59f40baee0e61 (PR #52). Não altera a
migração ddn_0027, SCM, contas, ACL, DPAPI, TLS, Caddy ou instalações.

## Fonte e reprodução
Em 23/12/2026 a última release estável oficial do WinSW era 2.15.0, ainda
com YamlDotNet 8.1.2. A CVE-2026-142212 / GHSA-r5w3-c3gf-w53h é corrigida
no YamlDotNet 18.1.2. Base upstream:
https://github.com/winsw/winsw/tree/944f999ca21ead4f0268f2934c6a704701565bba
(tag v2.15.0). O patch versionado só retargeta .NET Framework 4.8, fixa
YamlDotNet 18.1.2 e a versão antes flutuante do analisador StyleCop; explicita
a referência oficial .NET Framework 4.8 em todos os projetos. A receita
fixa win-x64 e PlatformTarget x64 para impedir divergência de locks pelo SO.
Conserva o código SCM, XML/YAML, log4net 3.6.0 e ILMerge 3.0.41.
Os quatro locks NuGet incluem versões exatas e SHA-512 do conteúdo de
cada dependência direta/transitiva, inclusive compilação e testes.

Em Windows x64 descartável atualizado, com .NET Framework 4.8 (ou 4.8.1),
Git, Python 3.12 e .NET SDK 10.0.405 oficial:

```powershell
python scripts/build_winsw_candidate.py --work C:\temp\ddn-winsw-work --output C:\temp\ddn-winsw-result
```

As duas pastas têm de ser novas. O script valida o commit exato, aplica o
patch, restaura os locks em modo fechado (auditoria NuGet ativa, sem
exceções), compila com opções determinísticas e corre os testes de
configuração YAML e XML. Regista o SHA-256 do executável ILMerge, patch,
locks, licenças e resultados em PROVENIENCIA.json. O resultado chama-se
`WinSW.DDN.SELF-BUILT.NET48.exe`: não é um executável oficial WinSW.
Uma segunda compilação independente no mesmo ambiente deve confirmar
se o ILMerge produz bytes idênticos; não assumir reprodutibilidade
bit a bit apenas pelas opções do compilador. Se não coincidir, bloquear
a adoção até identificar e resolver a diferença ou aprovar um procedimento
de compilação/assinatura controlado com hash independente.

## Licenças
WinSW e YamlDotNet (MIT), log4net (Apache-2.0) e o respetivo NOTICE são
incluídos com a receita e evidência da compilação. ILMerge, SDK, referências
.NET, analisadores e dependências NUnit são ferramentas de compilação/teste;
não são distribuídos no executável. As versões e hashes estão nos locks.

## Validação e limites
A execução dirigida 51329392485 (f66e86d) confirmou 74 testes YAML/XML,
11 testes PDF Windows e 20 verificações de perfil/ACL. A configuração
da fixture nativa falhou por importação local de os antes de criar
serviços. Corrigida apenas a importação; a repetição destina-se aos quatro
testes SCM não executados e à comparação dos binários independentes.

O workflow específico usa Windows Server 2025 descartável e testa o
binário produzido (não o WinSW antigo) com as três contas virtuais SCM dos
perfis Test/Prod, recuperação do processo WMS, DPAPI, ACL restritivas,
negação cruzada, adulteração, permissões excessivas e colisões.
Não é homologação física Windows 10/11. Nenhum pacote instalável é criado.
A integração pypdf 7.4.2 é seletiva do PR #45, incluindo limite de 4 MiB,
regressão Alcobre e verificações de geometria/texto Valmet.

**Bloqueio explícito:** o lock de distribuição, os hashes fixados no
provisionador e o auditor do WinSW distribuído mantêm-se inalterados.
A receita candidata não é uma alternativa automática à revisão de
segurança. O binário antigo continua bloqueado, e o novo só poderá ser
selecionado após a evidência de testes, revisão das dependências transitivas,
reprodução e aprovação do hash obtido independentemente. Na próxima
etapa, atualizar o lock, identificador e hash do provisionador, referências
do pacote e licenças, auditoria do binário realmente empacotado e a fixture
de CI normal. Não criar exceções. Pillow 13.0.0 continua vulnerável;
aguardar release estável oficialmente corrigida antes de validação
integral e empacotamento dos dois canais.
