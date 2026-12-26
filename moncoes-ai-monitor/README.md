# Monções AI Monitor

Monitor de CFTV do Condomínio Edifício Monções.

## Arquitetura
- VM Google Cloud conectada ao ER605 por WireGuard `wg0`
- DVR `.100`: `VideoMotion` em tempo real via `eventManager.cgi`
- DVR `.101`: consulta periódica via `mediaFileFind.cgi`
- FFmpeg: amostragem conforme a câmera e evidência em montagem 2x2
- Pré-filtro local SSD MobileNet/COCO usado como filtro barato antes da OpenAI
- Gatilho semântico principal: pessoa. Em áreas internas, cão/gato também podem acionar análise para preservar a regra operacional de animal solto; bicicletas e veículos sozinhos são apenas contexto
- Câmeras da rua: somente pessoa libera análise; carros, motos, caminhões, bicicletas e animais da via pública são ignorados como gatilho
- Acesso de veículos: a câmera frontal do portão é a única referência estrutural do portão de garagem; passagem de veículo na rua não basta, mas abertura/fechamento/estado diferente do portão pode liberar análise
- Entrada social: a câmera de entrada/caixas de correio também observa mudança estrutural do acesso social
- Hall/elevador: movimento da porta do elevador não é gatilho estrutural; a câmera do hall e a câmera interna do elevador dependem de presença relevante
- Câmeras internas da garagem não usam veículos isolados como gatilho, reduzindo chamadas duplicadas quando o mesmo portão aparece em mais de uma câmera
- Fail-open: se o pré-filtro local ou a referência estrutural falhar, o evento segue para a IA em vez de ser perdido
- OpenAI Responses API com cascata transparente de custo: GPT-6 Luna em triagem econômica; GPT-6 Luna em revisão de alta qualidade; GPT-5.6 Terra reservado para casos críticos, incertos ou sensíveis
- A triagem usa reasoning mínimo e processamento Standard; casos não triviais preservam revisão de alta qualidade e fallback automático
- Prompt caching é reutilizado pela família GPT-6 e o uso de tokens é registrado localmente para auditoria de custo
- SQLite local, evidências selecionadas e relatórios PDF
- systemd: restart automático, health checks, relatórios e retenção

## Segurança
- Instala inicialmente em `MONCOES_MODE=observe`
- Nenhuma advertência/multa é automática
- Não faz reconhecimento facial nem identificação de pessoas
- Credenciais ficam fora do GitHub, em `/etc/moncoes-ai/moncoes.env`
- Mudanças estruturais são habilitadas somente nos acessos relevantes; a porta do elevador é explicitamente excluída dessa lógica
- A otimização de custo não altera endpoints, banco do portal, notificações, PWA, relatórios ou experiência dos moradores
- Antes da produção, criar usuário dedicado nos DVRs e trocar a senha de admin usada nos testes

## Instalação na VM
```bash
git clone https://github.com/maxcoelhogit/maxbot.git
cd maxbot/moncoes-ai-monitor
sudo bash install.sh
```

## Operação
```bash
sudo moncoesctl status
sudo moncoesctl network
sudo moncoesctl health
sudo moncoesctl logs 200
sudo moncoesctl follow
sudo moncoesctl report-daily
sudo moncoesctl report-weekly
sudo moncoesctl observe
sudo moncoesctl production
```

Relatórios: `/opt/moncoes-ai/reports`

## Revisão sequencial e relatório diário com nova leitura do DVR

O monitor usa a regra de câmera `ENERGY_ROOM` para analisar eventos de movimento
em sequência no polling. Amostra até um quadro por segundo, em trechos de
até 23 s com sobreposição de um segundo. A triagem local percorre a sequência
inteira. Quando ela libera um trecho, o modelo de revisão recebe as imagens
agrupadas em painéis cronológicos. Isso pode aumentar o custo de API e o tempo de
processamento. Para voltar ao fluxo anterior, defina `MONCOES_SEQUENCE=0` no
ambiente do serviço e reinicie o monitor.

Na câmera 101/1, a vista geral é acompanhada de um detalhe do canto superior
esquerdo de cada quadro. A triagem local também verifica os detalhes se a vista
geral não passar. As duas vistas compartilham o mesmo ID. Um objeto parcialmente
encoberto ou em transporte sem origem visível exige revisão, sem presumir retirada.
Para ajustar o enquadramento após rotação, use `sequence_focus` na configuração
do canal com [esquerda, topo, direita, base] entre 0 e 1. O padrão de 101/1 é
`[0, 0, 0.25, 0.40]`. Use `null` para desabilitar os detalhes.

Na instalação existente, `sudo bash update.sh --code-only` atualiza o monitor,
o relatório e o controlador, sem reinstalar dependências nem substituir as
configurações das câmeras. Salva o código anterior em /var/backups, testa a
importação e reinicia o monitor. Erros de instalação e ativação acionam restauração.

Para reavaliar uma janela contínua de até cinco minutos no horário local da VM:

```bash
sudo moncoesctl report-daily --recheck DVR/CANAL AAAA-MM-DD HH:MM HH:MM
```

Use horários do mesmo dia, com fim exclusivo. O PDF diário identifica a reanálise
separadamente, preserva os totais originais e é enviado ao portal configurado.
O relatório normal e os timers continuam disponíveis. Nenhum evento é alterado
ou publicado pela reanálise. Há registro de uso da API em ai_usage.

O teste reaplica a rotina aos intervalos salvos e examina também lacunas e trechos
que o pré-filtro descartaria. Um achado apenas complementar não valida a detecção
automática. Horários são estimativas relativas ao início do playback. Confira
visualmente a porta, os quadros e o relógio do DVR. A amostragem não comprova
ausência de ação. O custo depende do número de quadros e do modelo configurado.

A reanálise consulta o índice do DVR e tenta todas as janelas originais, inclusive
as ausentes do índice. Uma recuperação pode começar até 20 segundos antes da
janela e terminar até 2 segundos depois para coincidir com o arquivo gravado.
O código descarta os quadros fora do intervalo solicitado antes da análise. Se a
consulta ao índice falhar, tenta janelas menores. Um 404 em lacuna do catálogo
evita duas repetições às cegas. São até duas recuperações por janela e doze por execução.
O sistema prioriza lacunas com arquivo indicado ou leitura parcial. Quando há
imagem dos dois lados, pode tentar uma segunda leitura com início e fim
deslocados em um segundo. A faixa colorida no PDF separa o tempo sem amostra
do tempo com arquivo indicado e falha de leitura. O índice pode ser incompleto. O monitor
aproveita a lista de arquivos da própria consulta de movimento. A trajetória de
saída não pode ser formada juntando reproduções diferentes.

Credenciais recusadas pelo DVR ou falta de FFmpeg suspendem novas leituras.
Erros HTTP 401, 403 ou 429 da IA suspendem novas chamadas na reanálise, com
captura local mantida. A coluna de quadros separa as amostras capturadas, as
enviadas com retorno da API e as incluídas em uma classificação válida. Cada
segundo entra no máximo uma vez por total. Um timeout sem resposta não permite
confirmar o recebimento. O relógio é estimado. Nos detalhes, * marca uma citação
e + um instante enviado com resposta. Uma classificação válida pode ser incerta.

Testes locais no diretório do monitor: `python -m unittest discover -s tests -v`.

## Porta, portão de veículos e consumo

Na câmera 101/1, a seleção local mantém as extremidades, os dois lados de
lacunas, os detalhes com movimento e amostras de trechos estáveis. O painel
geral inclui até quatro instantes quando há detalhe da porta. Os IDs indicam os
segundos originais. A IA só pode citar instantes presentes nos painéis. A saída
com objeto exige dois ou mais instantes diferentes e a porta visível entre os
IDs citados. Transporte com origem incerta permanece sinalizado para revisão.

No enquadramento padrão de 101/1, o processamento local compara contornos em
movimento na altura das mãos. Até três recortes ampliados compartilham os IDs
das imagens da porta. A quantidade de recortes não indica a quantidade de
objetos. Os painéis gerais permanecem disponíveis. O relatório agrupa citações
próximas para conferência e separa trechos com lacuna de imagem. Apenas um sinal
curto de movimento, acesso ou transporte pode contextualizar uma janela adjacente.
O tipo do objeto e sua origem precisam de evidência no trecho atual.

O processamento usa saída estruturada estrita. Valida a resposta depois de
registrar o consumo, distingue recusa, truncamento, JSON inválido e erros HTTP
e não reenvia uma resposta inválida a outro modelo. Em caso de falha, os quadros
amostrados ficam localmente em data/evidence, sujeitos à retenção existente
(EVIDENCE_RETENTION_DAYS, padrão de 30 dias). O relatório exibe o mosaico e os
detalhes disponíveis. Não há exportação de vídeo.

Abertura ou passagem observada inicia uma janela de
três minutos naquela câmera. Uma tarefa separada verifica intervalos ainda não
registrados depois que a consulta periódica de movimento avança. A correlação
temporal sozinha não confirma origem, identidade, quantidade ou autorização.
A reprodução tenta aproveitar quadros válidos antes de um timeout. Na reanálise,
a busca de arquivos inclui gravações regulares e tenta intervalos menores.
Um erro 404 não comprova que o vídeo não existe.

Nas câmeras com GARAGE_PEDESTRIAN, o monitor amostra até 12 imagens locais e
seleciona até seis por análise em um painel. Na frontal 100/3, uma segunda
verificação local de até quatro recortes busca pessoas pequenas quando a cena
geral foi descartada e há variação no vão grande. Só uma detecção de pessoa nessa
segunda verificação recupera o evento para análise. O vão estreito à esquerda na câmera
frontal é de pedestres. Somente uma travessia a pé pelo vão veicular visivelmente
aberto, com sentido e dois momentos diferentes, pode produzir um candidato a
aviso administrativo. Imagens ambíguas exigem revisão. O código não identifica
moradores. O relatório lista candidatos localizados por categoria e descrição em
todo o período, inclusive os que não entraram nos destaques. O comando diário com
--recheck verifica localmente a grade nos mosaicos frontais disponíveis e
seleciona até seis candidatos adicionais, até dois pelo DVR quando falta
evidência salva. A seleção favorece saídas, compara movimento na lateral e no vão
largo e evita amostras da mesma câmera separadas por menos de 15 s. Essa comparação
ordena a revisão. Em 100/3, três faixas acima do piso medem a continuidade das
barras. Na reanálise específica do portão, grade contínua em todas as amostras
dispensa a chamada de IA. O monitor mantém a avaliação de outros riscos.
Para sinalizar a travessia na frontal, o sentido da IA precisa de apoio das
detecções locais dos pés dos dois lados do limiar e de evidência de vão livre.
Oclusão, baixa luz, ausência do detector local ou imagem insuficiente podem
deixar a passagem inconclusiva. A geometria é exclusiva de 100/3 em 16:9.
Se houver reposicionamento, confira vision.py, crossings.py e front_gate.py.
As demais câmeras mantêm a regra de limiar visível e sentido da IA. A reanálise não publica ocorrências nem envia alertas retroativos.
O semanal habitual inclui a lista, sem refazer a análise de vídeo da semana.

### Ativação restrita à administração

`sudo moncoesctl gate-alerts on` habilita no monitor o envio de pedidos de push
ao portal para novas travessias, inclusive em modo observe, sem habilitar produção
geral. Requer uma inscrição de administrador no Monções Alertas. O portal deve
suportar a categoria pedestrian_garage_access no canal de revisão. Nenhum
comunicado coletivo é gerado pela regra. Use `gate-alerts status` para verificar
o seletor e `gate-alerts off` para desativar e cancelar os pedidos pendentes.
O seletor não comprova entrega. Os logs informam quantos destinos o portal aceitou.
O monitor limita duplicações por sentido em 15 segundos, ignora eventos anteriores
à ativação ou com mais de dez minutos e mantém pedidos sem resposta em fila por
até 15 minutos. O portal evita nova publicação para uma mesma chave. Um retorno
sem inscrições ativas gera aviso no log, sem reenviar o evento.

### Controle de consumo

A sala usa MONCOES_SEQUENCE_REASONING (padrão low), separado das demais revisões.
Os limites por resposta continuam em 1.800 tokens para a sala e 950 para o portão.
Para comparar versões, confira as chamadas e os tokens de entrada e saída de cada
etapa no mesmo intervalo. O subtotal de reanálise já faz parte do acumulado do dia.
A área dos painéis e a contagem de quadros não medem diretamente o custo.

O monitor processa eventos do DVR liberados pelo pré-filtro mesmo quando o
consumo supera a referência diária ou ainda não há histórico. Portão e sala
mantêm os limites por resposta e o registro de tokens. A política local não
elimina eventuais falhas de gravação, conexão, autenticação ou cota do provedor.

Na primeira utilização com histórico, a VM fixa por modelo a média dos dias
com uso operacional nos sete dias anteriores, excluindo reanálises. A reserva
de tokens restringe a revisão histórica e as buscas opcionais. Quando há
abertura observada, detecções do pré-filtro e falhas do detector mantêm a
prioridade operacional. Na ausência de abertura confirmada, a combinação de
pessoa, movimento junto à porta e detalhe de contorno permite acompanhar até
39 segundos seguintes em segundo plano. Essa busca é limitada a 2% por modelo
e categoria de tokens dentro da referência diária, sem renovação automática.
O movimento não é registrado como abertura. Um trecho extra salvo apenas para inspeção local não impede o
processamento posterior de um evento do DVR no mesmo horário.

O PDF e `sudo moncoesctl ai-usage` separam o uso do portão, sala, consultas
adicionais, reanálises e demais operações. A referência considera a entrada,
a parte sem cache e a saída. O custo pode variar com o tráfego, cache e tarifas.
O comando `sudo bash update.sh --code-only` reinicia apenas o monitor.
Consulte `sudo systemctl list-timers --all 'moncoes-recheck-*'` para verificar
as reanálises já agendadas.

### Reanálise com verificação prévia e uma tentativa programada

```bash
sudo moncoesctl recheck-once DVR/CANAL AAAA-MM-DD HH:MM HH:MM
```

O comando confere a margem para uma amostra de até seis leituras da sala e
seis do portão antes de acessar o DVR. Se houver margem, roda imediatamente.
Se faltar, o controlador cria um timer temporário do systemd para uma única
tentativa às 00h05 do dia seguinte, na hora da VM. O segundo teste de margem
pode impedir o relatório. O timer não sobrevive a uma reinicialização da VM.
A saída mostra o comando para consultar o log. A trava evita execuções
simultâneas desse comando. Enquanto o PDF da janela estiver salvo, repetir
`recheck-once` informa o caminho e não consulta o DVR nem publica de novo.
`report-daily --recheck` continua disponível para nova captura manual, inclusive
quando só há margem para inspeção local.

A reserva de cada chamada de reanálise considera também um sublimite diário de
10% por modelo e categoria de tokens, incluído na referência existente.
Chamadas anteriores de reanálise no mesmo dia contam. O saldo ainda pode variar
durante o teste. O consumo real do monitor reduz a margem das tarefas
opcionais. Se a margem acabar, essas tarefas preservam as imagens disponíveis
para inspeção local. A reanálise não troca de modelo para contornar limites.

O relatório separa segundos recuperados de segundos avaliados. A lista de
candidatos usa descrições e categorias, sem contar infrações. A seleção prioriza
possíveis saídas, a passagem pelo vão e a câmera frontal. Anexa os mosaicos
disponíveis inclusive quando a chamada é bloqueada. Uma vista da sala de
energia, isoladamente, não gera alarme crítico por duração de abertura do portão.

As reanálises manuais e programadas têm prioridade reduzida de CPU e disco
e uma trava comum entre si. A trava não é usada pelo monitor. Uma revisão
histórica idêntica pode reutilizar por 24 horas a resposta validada, com
chave por evento, modelo, esquema, imagens, contexto e instruções. A tabela
replay_cache do banco local mantém até 512 respostas, sem imagens ou prompts.
O PDF distingue respostas reutilizadas e novas chamadas. A política local e
a verificação da grade são reaplicadas. O monitor nunca consulta esse cache.
Para forçar chamadas novas nas reanálises, a variável MONCOES_REPLAY_CACHE=0
desativa o reuso na VM. Os limites de reanálise continuam valendo.
