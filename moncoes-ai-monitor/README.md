# Monções AI Monitor

Monitor de CFTV do Condomínio Edifício Monções.

## Arquitetura
- VM Google Cloud conectada ao ER605 por WireGuard `wg0`
- DVR `.100`: `VideoMotion` em tempo real via `eventManager.cgi`
- DVR `.101`: consulta periódica via `mediaFileFind.cgi`
- FFmpeg: 4 frames por evento e montagem 2x2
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
separadas em detalhe alto. Isso pode aumentar o custo de API e o tempo de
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

Lacunas de reprodução não interrompem a janela inteira. O teste tenta primeiro
os intervalos planejados. Em caso de falha de mídia, pode consultar as duas
metades separadamente. Em caso de leitura parcial, tenta até duas lacunas do
intervalo. Não combina trajetórias de tentativas distintas. Falhas de credenciais,
limite de API ou ausência do FFmpeg interrompem o teste e os intervalos seguintes
são marcados como não consultados. O diagnóstico não inclui URLs de reprodução.
Os detalhes do PDF indicam a hora estimada. O asterisco marca os quadros citados.

Testes locais no diretório do monitor: `python -m unittest discover -s tests -v`.
