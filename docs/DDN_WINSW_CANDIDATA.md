# DDN WinSW selecionado — compilação própria verificável

Base WinSW v2.15.0 commit `944f999ca21ead4f0268f2934c6a704701565bba`.
O host não é um executável oficial WinSW. Conserva a arquitetura e lógica SCM,
contas virtuais, ACL, DPAPI, TLS, recuperação e os módulos DDN. YamlDotNet 18.1.2,
log4net 3.6.0; .NET Framework 4.8 / Windows x64, SDK de build 10.0.405.

## Reprodução e origem

O lock `windows/components.lock.json` fixa os dois hashes Windows aprovados,
as cinco assemblies antes da fusão, config de entrada, a receita e quatro locks
NuGet e a ferramenta `dotnet-ilrepack 2.0.49` (origem, assinatura NuGet, SHA-256/
SHA-512 do pacote e SHA-256 de todos os ficheiros internos). A receita original
retém a referência ILMerge apenas como parte inerte do grafo de compilação já
validado; o target Merge é desativado antes do build e ILMerge nunca é executado.
O gate de advisories inclui essa dependência, as dependências reais selecionadas
e os componentes incorporados da ferramenta.

Em Windows x64 descartável com SDK 10.0.405, Python 3.12 e .NET Framework 4.8:

```powershell
python scripts/build_winsw_candidate.py --work C:\temp\ddn-build --output C:\temp\ddn-host --evidence C:\temp\ddn-proof
```

As três pastas devem ser novas. Duas compilações independentes, caminhos
mapeados, ordem explícita, símbolos portáteis comparados mas não entregues à
fusão (/ndebug). O tool NuGet é verificado antes de executar, sem privilégios,
sem token CI e sem opções permissivas/alteração artificial de timestamps/GUIDs.
Se uma entrada, o config ou algum EXE divergir do outro build **ou do hash
Windows aprovado**, bloquear; sem nova fixação automática. Não presumir
igualdade entre sistemas operativos de compilação.

O resultado Windows aprovado na experiência isolada 51359193528:
- EXE: `3e61664e8351883df59f4d1ffa36885dc3a09bee37f5038f4c3cb8562b896627`.
- Config: `44c1c7db40a19c6dfe9fd9e7b13f33921e1aa4d62f48b4eae5a0b1df6eee8d90`.
- Evidência original ZIP: `6aff5de911fb778cac3dc94a5f2ee6c0dce671450802d5cbe67cffe44b28e886`.

Inspeção oficial PE/.NET (`System.Reflection.Metadata`) do **EXE Windows**, sem
carregamento/execução, verifica target net48, conjunto de referências diretas,
e que os avisos `System.ServiceModel.Internals` e `SMDiagnostics` vêm das
referências internas da assembly de referência `System.Runtime.Serialization`
fornecida no pack .NET Framework 4.8, não de referências diretas do EXE.
Também confirma arquitetura PE x64 e hashes do output. As evidências ficam
separadas dos binários.

## Distribuição e proteção

O downloader só seleciona o EXE/config produzidos pelas duas compilações e
validados contra o lock; não existe recurso ao WinSW oficial vulnerável.
`build_windows_ensemble.py` exige ambos os hashes e a proveniência do commit
corrente antes de incluir no futuro pacote. O manifesto inclui o EXE, config,
proveniência, licenças e `BUNDLED.json`. O provisionador e a gestão verificam
a origem, os três pares com nome de serviço e as ACL protegidas com acesso
de leitura/execução às identidades SCM. Cada config fica adjacente ao EXE.
Registos antigos sem a nova prova falham fechados; não há migração automática,
alteração da GVA, ou adoção de instalações existentes.

Licenças runtime MIT (WinSW/YamlDotNet), Apache-2.0 (log4net/NOTICE), e
licenças build-only Apache-2.0 (ILRepack/Fasterflect/SourceLink), MIT
(Cecil/BamlParser); detalhes e hashes da experiência estão em
`windows/winsw-candidate/ILREPACK-PROVENANCE.json`. As ferramentas de build
não são distribuídas com a aplicação. O PR permanece Draft: auditoria Pillow,
CI integrada, empacotamento dos dois canais e homologação física continuam
condições obrigatórias e não são executados nesta integração dirigida.
