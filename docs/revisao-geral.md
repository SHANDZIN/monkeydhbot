# Revisão geral — 19/10/2026

## Escopo

Leitura dos módulos Python e dos scripts de hospedagem, comparação dos fluxos equivalentes do SmudgeLord e verificação pelas regressões do projeto. Os jogos, GSMArena e `/pergunta` receberam revisão própria, pois não têm equivalentes diretos no bot de referência.

| Área | Resultado da revisão |
| --- | --- |
| Inicialização e processamento | Até 32 mensagens em processamento; cliques no mesmo tabuleiro continuam em sequência. Uma partida lenta deixa outras mensagens avançarem. |
| Lobby e ajuda | Mantidas as verificações de proprietário. Recusar uma segunda forca preserva o lobby para escolher outro jogo. |
| Forca, velha e damas | Nomes seguros para Markdown compartilhados; consulta ao placar fora do loop principal. Regras, modo versus, revanche e acesso dos jogadores cobertos pelas regressões existentes. |
| Memória e minado | Recordes gravados por uma única operação SQL, preservando o melhor resultado em gravações simultâneas; consultas e gravações fora do loop; mensagem recuperável quando o placar falha. |
| Figurinhas | Banco e montagem dos painéis fora do loop; até quatro preparações simultâneas; imagens acima de 40 milhões de pixels recusadas antes de decodificar os pixels. Mantidas a propriedade dos packs, criação serializada e preservação de stickers existentes por `file_id`. |
| YouTube e músicas | Buscas limitadas a quatro simultâneas, com um pedido por pessoa e até três alternativas de pesquisa; entrada limitada. Mantidos MP3 em alta qualidade, resolução escolhida, cache por formato e remoção do painel após aceitar o download. |
| Fotos e vídeos sociais | Legendas padrão seguem o tipo real: Foto, Fotos, Vídeo, Vídeos ou Álbum de fotos e vídeos. A extração dedicada e os álbuns mistos da correção anterior continuam preservados. |
| GSMArena | Cliques repetidos deixam uma única consulta em andamento; fechar durante o carregamento impede que a resposta recrie o painel. |
| Clima | Consultas limitadas, entrada limitada e banco fora do loop. Falhas ao consultar ou alterar a configuração têm resposta recuperável. Mantida a exigência de administrador para configurar o clima do grupo. |
| Rankings e horários | Contagem e leitura fora do loop, índice para consultas por dia e uso do nome mais recente. Agendamentos toleram até quatro minutos de atraso, usando o horário original para evitar repetição no mesmo processo. |
| Administração da VM | `/specs` coleta hardware em thread. `/speed` cancela os fluxos da tentativa que falhou antes de iniciar a alternativa e mede o tempo da alternativa separadamente. |
| Backups, restauração e atualização | Mantidos snapshots SQLite consistentes, validação de esquema, envio ao dono e exclusão mútua de restauração/atualização/reinício. Scripts e instalador da API local revisados. |
| Logs e IA | Mantidos relatórios privados com ocultação de credenciais, controle de repetição, limites de pesquisa, fontes filtradas por relevância e HTML seguro. A suíte cobre falhas de autenticação, cota, rede e formatação. |
| Acesso pelo privado | O link existente `start=stickers` abre diretamente o painel de packs no privado. |

Os nomes de jogadores já gravados também são sanitizados ao exibir placares. Os comandos atuais e a configuração do `.env` continuam compatíveis.

## Referências utilizadas

Implementação Python própria, adaptando os padrões adequados ao projeto:

- [Inicialização e despacho](https://github.com/ruizlenato/SmudgeLord/blob/main/cmd/smudgelord/main.go): concorrência limitada e separação do trabalho dos handlers.
- [Conversas](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/utils/conversation/conversation.go): isolamento das interações e limpeza do estado.
- [Figurinhas](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/modules/stickers/handlers.go): operações por proprietário, preservação de arquivos válidos e limites de conversão.
- [Menus](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/modules/menu/handlers.go): encaminhamento do `/start` para o recurso solicitado.
- [Banco e backup](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/database/database.go) e [cache](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/database/cache/cache.go): operações atômicas, snapshots e falhas de armazenamento com impacto limitado.
- [Requisições](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/utils/request.go) e [retentativas](https://github.com/ruizlenato/SmudgeLord/blob/main/internal/utils/retry.go): encerramento de recursos e controle de falhas temporárias.

## Validação e limites

A suíte completa passou com 320 testes em Python 3.14 no Linux local, incluindo regressões de acesso a packs, jogos, consultas, backup, API local, áudio e mídia social. As verificações estáticas do projeto também fazem parte da validação.

Esta etapa usa Telegram e serviços externos simulados para testar falhas e concorrência de forma reproduzível. Na correção anterior, os dois posts de foto e um reel dos logs também foram baixados e validados de verdade, sem enviar mensagens pelo Telegram. A VM de produção não foi acessada nesta revisão.

Posts privados, limites de plataforma e indisponibilidade dos provedores continuam dependendo dos serviços externos. Os agendamentos toleram pequenos atrasos; não recuperam notificações de períodos longos em que o processo esteve desligado. A revisão amplia a cobertura e corrige problemas concretos, sem significar ausência de qualquer bug futuro.

Para repetir as verificações:

```bash
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/ruff check --select E9,F63,F7,F82,F401,F841 .
.venv/bin/ruff check --select B --exclude tests .
git diff --check
```
