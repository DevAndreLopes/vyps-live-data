# Poller externo VYPS — Bling → live.json (sem depender do Muse)

Versão autônoma do backend que alimenta o painel/app de vendas da VYPS.
Ela fala direto com a **API REST v3 do Bling** (OAuth2, somente leitura),
sem MCP, sem Muse e sem cartão de aprovação. Gera o `live.json` no
**mesmo formato** que o painel, o app e o APK já consomem — mesmos
campos, mesmo cálculo de `digest`, fuso `America/Sao_Paulo`, sem nenhum
dado pessoal de cliente (só número do pedido, total, situação, loja e
itens).

A autorização inicial foi desenhada para ser feita **só pelo celular**,
sem computador: uma página estática no próprio repositório
(`autorizar.html`, servida pelo GitHub Pages) recebe o código de
autorização do Bling e dispara o workflow que troca o código pelo
acesso definitivo.

Arquivos do pacote:

| Arquivo | O que é |
|---|---|
| `poller.py` | O poller (Python 3, só biblioteca padrão). Uma rodada e sai, ou `--loop`. |
| `autorizar.html` | Página de autorização pelo celular (GitHub Pages). Sem dependências, sem rastreadores. |
| `trocar_codigo.py` | Troca o `code` por tokens dentro do workflow de autorização. |
| `.github/workflows/autorizar-bling.yml` | Workflow manual “Autorizar Bling (uma vez)”: troca o code, grava o segredo, valida com uma rodada e commita o `live.json`. |
| `.github/workflows/publicar-live.yml` | Agendamento no GitHub Actions (a cada 15 min) + commit do `live.json`. |
| `autorizar.py` | Alternativa com computador: autorização local, grava o `state.json`. |
| `vyps-poller.service` | Unit systemd para servidor próprio (modo `--loop`). |
| `teste_simulado.py` | Teste local do poller com API do Bling simulada (nenhuma credencial real). |
| `teste_autorizacao_celular.py` | Teste local do fluxo pelo celular (troca de code, workflows, página). |

## As duas formas de hospedar

### 1) GitHub Actions (grátis, recomendado para começar)

O workflow roda `poller.py` a cada 15 minutos e commita o `live.json`
no próprio repositório. O app/painel continuam lendo a URL raw do
GitHub, como hoje.

- **Cadência real:** 15 min nominais, mas o agendamento do GitHub
  Actions **pode atrasar** (fila compartilhada; em horários de pico o
  atraso pode passar de vários minutos) e não existe a checagem leve de
  1 minuto. Venda nova aparece no app em até ~15 min, não em ~1 min.
- **Repositório público ou privado?** Para o app ler a URL raw sem
  login — e para a página `autorizar.html` funcionar no GitHub Pages
  gratuito — o repositório precisa ser público. Aí qualquer pessoa com
  o link vê números de pedido, totais e itens (sem dados de cliente).
  É o mesmo nível de exposição do `live.json` atual.
- Minutos de Actions: em repositório público é grátis; em privado,
  consome a cota mensal (96 rodadas/dia × ~1 min).

### 2) Servidor próprio / VPS (checagem de 1 minuto)

`poller.py --loop` faz o poll completo a cada 15 min **e** uma checagem
leve dos pedidos de hoje a cada minuto; se algo mudou, dispara um poll
completo na hora. Venda nova aparece em ~1 minuto, igual ao backend
atual. A unit `vyps-poller.service` sobe isso no systemd.

Nesse modo o `live.json` fica num arquivo do servidor
(`/var/lib/vyps-poller/live.json`). Para o app consumir, exponha esse
arquivo por HTTPS (nginx/Caddy servindo só ele, com
`Access-Control-Allow-Origin: *` se o painel web for buscar de outro
domínio) ou sincronize o arquivo para onde o app já lê. O poller em si
não serve HTTP — de propósito, para não abrir porta desnecessária.

## Passo a passo pelo celular (GitHub Actions)

**Ordem segura: arquivos primeiro, segredos depois, autorização por
último.** Assim o agendamento de 15 min não fica falhando à toa nem
rotaciona token antes da hora. (Se o `publicar-live` rodar antes da
autorização, ele falha no poller **sem tocar em token nenhum** — é
esperado e inofensivo.)

> **O relógio é o ponto crítico deste fluxo.** Segundo a documentação
> oficial do Bling, o código de autorização (`code`) expira em
> **30 segundos** e é de uso único. Por isso a página tem um botão
> **“Enviar direto para o GitHub”**: ele dispara o workflow com um
> toque, sem copiar/colar. Mesmo assim, a partida do runner do GitHub
> consome parte desses 30 segundos — se a rodada falhar dizendo que o
> código expirou, é só autorizar de novo e enviar sem demora. Não é
> erro seu nem quebra nada.

### Passo 1 — Criar o aplicativo no Bling

1. Entre no Bling com a conta da VYPS e vá em **Central de Extensões >
   Área do Integrador > Criar aplicativo** (portal do desenvolvedor:
   developer.bling.com.br).
2. Nome sugerido: `VYPS Painel de Vendas`. Categoria/descrição livres.
3. **Link de redirecionamento (redirect URI):**
   `https://devandrelopes.github.io/vyps-live-data/autorizar.html`
   — exatamente assim, é a página deste pacote no GitHub Pages.
4. **Escopos: somente leitura** de pedidos de venda, produtos e
   estoque. Não marque nada de escrita. (Se mudar escopo depois, o
   Bling revoga as autorizações e é preciso autorizar de novo.)
5. Salve e, na aba de informações do app, copie o **client_id** e o
   **client_secret** (o secret aparece clicando no olho). Guarde o
   secret num cofre de senhas — nunca em chat, e-mail ou arquivo
   commitado.

### Passo 2 — Arquivos no repositório e GitHub Pages ligado

1. Copie para a **raiz** do repositório `vyps-live-data`:
   `poller.py`, `autorizar.py`, `trocar_codigo.py`, `autorizar.html`
   e a pasta `.github/workflows/` com `publicar-live.yml` e
   `autorizar-bling.yml`. (Nunca commite `state.json` — ele contém
   token vigente.)
2. Ative o Pages: no repositório, **Settings > Pages > Build and
   deployment > Source: Deploy from a branch**, branch **main**,
   pasta **/ (root)**, e salve. Em um ou dois minutos a página fica
   em `https://devandrelopes.github.io/vyps-live-data/autorizar.html`
   — abra no celular para conferir que carrega.

### Passo 3 — Criar o token fino do GitHub (GH_PAT)

1. No GitHub: **Settings > Developer settings > Personal access
   tokens > Fine-grained tokens > Generate new token**.
2. Limite ao **único repositório** `vyps-live-data`
   (Repository access: Only select repositories).
3. Permissões de repositório:
   - **Secrets: Read and write** — para o workflow gravar o
     `refresh_token` rotacionado de volta no segredo;
   - **Actions: Read and write** — para o botão “Enviar direto” da
     página disparar o workflow de autorização;
   - Metadata: Read vem junto, automaticamente.
4. Validade: escolha um prazo longo (ex.: 1 ano) e anote para
   renovar antes de vencer — se o PAT vencer, a publicação para até
   você gerar outro e atualizar o segredo `GH_PAT`.
5. Copie o token gerado e guarde no cofre de senhas. Ele só aparece
   uma vez.

### Passo 4 — Cadastrar os segredos (3, por enquanto)

No repositório, **Settings > Secrets and variables > Actions > New
repository secret**, crie:

| Segredo | Valor |
|---|---|
| `BLING_CLIENT_ID` | client_id do app no Bling (passo 1) |
| `BLING_CLIENT_SECRET` | client_secret do app no Bling (passo 1) |
| `GH_PAT` | o token fino do passo 3 |

O `BLING_REFRESH_TOKEN` **não** é cadastrado à mão: ele nasce no
próximo passo, gravado pelo próprio workflow.

### Passo 5 — Autorizar (o momento dos 30 segundos)

1. No celular, abra
   `https://devandrelopes.github.io/vyps-live-data/autorizar.html`.
2. Cole o **Client ID** e o **token do GitHub (GH_PAT)** nos campos.
   O token fica só naquela aba e é enviado apenas para a API do
   GitHub, para disparar o workflow.
3. Toque em **Autorizar no Bling**, entre na conta da VYPS e
   autorize o aplicativo.
4. Você volta para a página já com o código na tela e a contagem
   regressiva. Toque **imediatamente** em
   **Enviar direto para o GitHub**.
5. Abra **Actions** no repositório e acompanhe a rodada
   **“Autorizar Bling (uma vez)”** ficar verde. Ela troca o código,
   grava o segredo `BLING_REFRESH_TOKEN`, roda o poller uma vez para
   validar e commita o `live.json`.
6. Se a rodada falhar dizendo que o código expirou: volte à página,
   autorize de novo e envie sem demora. Pode repetir quantas vezes
   precisar — cada autorização gera um código novo.

Daí em diante o `publicar-live` roda sozinho a cada 15 minutos e o
app/painel leem o arquivo novo. Você não precisa mais abrir a página
de autorização — só se um dia a publicação parar por acesso vencido
(ver “Como recuperar” abaixo).

**Aviso honesto sobre o código:** o repositório é público, então o
`code` enviado ao workflow fica visível no histórico da rodada (é um
input do workflow). Isso é aceitável porque ele é de uso único, vale
~30 segundos e morre na troca — quando alguém o vir, ele já não serve
para nada. Os segredos de verdade (`client_secret`, `refresh_token`,
`GH_PAT`) nunca aparecem no histórico nem nos logs: o workflow
mascara o code logo no primeiro passo e nenhum token é impresso.

## Alternativa com computador (autorizar.py)

Se um dia você tiver um computador à mão, dá para autorizar localmente
em vez de usar a página. Nesse caso o redirect URI cadastrado no app
do Bling precisa ser `http://localhost:8787/callback` (não o do
Pages) — ou seja, é um cadastro de aplicativo diferente do fluxo pelo
celular; não misture os dois na mesma autorização.

```bash
export BLING_CLIENT_ID="cole-o-client-id"
export BLING_CLIENT_SECRET="cole-o-client-secret"
python3 autorizar.py
```

Ele mostra (e tenta abrir) a URL de autorização do Bling. Entre com a
conta da VYPS, autorize, e o navegador volta para
`http://localhost:8787/callback`. O script troca o código pelos tokens
e grava o **`state.json`** (permissão 0600) com o `refresh_token`
inicial. Nenhum token aparece na tela. Para usar no GitHub Actions,
copie o `refresh_token` do `state.json` e cadastre manualmente como
segredo `BLING_REFRESH_TOKEN` (além dos três do passo 4); para
servidor próprio, veja a seção seguinte.

Teste rápido local (opcional):

```bash
python3 poller.py   # gera live.json ao lado; confira os números
```

## Servidor próprio / VPS

```bash
sudo useradd --system --home /opt/vyps-poller --shell /usr/sbin/nologin vyps-poller
sudo mkdir -p /opt/vyps-poller /var/lib/vyps-poller
sudo cp poller.py autorizar.py /opt/vyps-poller/
sudo chown -R vyps-poller:vyps-poller /opt/vyps-poller /var/lib/vyps-poller
```

Crie `/etc/vyps-poller.env` (permissão 600) com:

```ini
BLING_CLIENT_ID=cole-o-client-id
BLING_CLIENT_SECRET=cole-o-client-secret
BLING_REFRESH_TOKEN=cole-o-refresh-token-da-autorizacao
```

Instale e suba o serviço:

```bash
sudo install -m 600 vyps-poller.env /etc/vyps-poller.env  # ajuste o caminho
sudo cp vyps-poller.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vyps-poller
journalctl -u vyps-poller -f   # acompanhar os polls
```

Na primeira subida, o poller usa o `BLING_REFRESH_TOKEN` do ambiente,
renova e grava o token vigente em `/var/lib/vyps-poller/state.json`.
Daí em diante o estado manda; o valor no `.env` fica velho e é
ignorado (pode apagar a linha depois da primeira rodada OK).

## Limites honestos e pontos frágeis

- **O code de 30 segundos é a parte mais frágil do fluxo pelo
  celular.** Entre autorizar no Bling e o workflow trocar o código,
  contam o seu toque no botão de enviar e a partida do runner do
  GitHub. O envio direto da página elimina o copiar/colar, mas uma
  partida lenta do runner ainda pode estourar o prazo. A recuperação
  é simples e sem custo: autorizar de novo. Se falhar duas ou três
  vezes seguidas, tente num horário menos movimentado.
- **Rotação do refresh_token é o ponto crítico da operação.** O Bling
  invalida o `refresh_token` anterior a cada renovação (o
  access_token dura ~6h; o refresh, ~30 dias). O poller grava o token
  novo no estado **antes** de qualquer outra chamada, mas:
  - **Uma instância só por autorização.** Se o Actions e um servidor
    (ou duas rodadas) usarem o mesmo `refresh_token`, um rotaciona e o
    outro morre com `invalid_grant`. Para rodar em dois lugares, crie
    dois aplicativos/autorizações separados no Bling. Os dois
    workflows compartilham o mesmo grupo de `concurrency`, então
    autorização e publicação nunca rodam ao mesmo tempo.
  - **No GitHub Actions**, o runner é efêmero: toda rodada renova o
    token e o workflow grava o novo no segredo `BLING_REFRESH_TOKEN`
    usando o `GH_PAT`. Se essa gravação falhar (PAT vencido, sem
    permissão, API do GitHub fora), a rodada seguinte recebe
    `invalid_grant` e para de publicar até você reautorizar. O
    workflow tenta gravar o segredo mesmo quando o poll falha, e o
    `concurrency` impede rodadas simultâneas, mas não há como eliminar
    esse risco por completo nesse modelo.
  - **Se ficar ~30 dias sem rodar**, o refresh_token vence e também é
    preciso reautorizar.
- **Como recuperar de `invalid_grant`:** pelo celular, repita o
  passo 5 (abrir a página, autorizar, enviar direto) — o workflow
  grava o novo `BLING_REFRESH_TOKEN` por cima do velho. Dica: se uma
  rodada do `publicar-live` estiver em andamento, espere ela terminar
  antes de autorizar, para o código não ficar esperando na fila do
  `concurrency` e expirar. No servidor, rode `autorizar.py` de novo e
  substitua o `/var/lib/vyps-poller/state.json` pelo novo (ou apague
  o estado e ponha o novo token no `.env` para uma subida).
- **Cadência:** Actions = ~15 min com atrasos possíveis, sem checagem
  de 1 min. Servidor próprio = poll de 15 min + checagem de 1 min.
  O Bling não tem push/webhook; "ao vivo" aqui é sempre polling.
- **Limites da API do Bling:** 3 req/s (o poller espaça as chamadas) e
  120.000 req/dia. O poll completo usa algumas dezenas de chamadas; a
  checagem de 1 min soma ~1.440/dia. Folga grande.
- **Falha não apaga dado bom:** se a rede ou a API falhar, o poller
  mantém o último `live.json`, loga o erro e, no modo de rodada única,
  sai com código diferente de zero (a rodada do Actions fica vermelha
  e nenhum commit ruim é feito).
- **Segredos:** `client_secret`, `refresh_token` e `GH_PAT` só em
  segredo do GitHub / arquivo 600 no servidor / cofre de senhas.
  Nunca no repositório, nunca em chat. O `state.json` contém token
  vigente: trate como senha. Na página de autorização, o `GH_PAT`
  colado fica só na aba do celular (sessionStorage) e vai apenas
  para `api.github.com`; ele é apagado da aba após o envio com
  sucesso.
- **Escopos de leitura:** o poller só faz GET. Mesmo que um token
  vaze, ele não altera pedidos nem estoque — mas lê vendas, então
  proteja igual.

## Variáveis de ambiente reconhecidas

| Variável | Uso |
|---|---|
| `BLING_CLIENT_ID` / `BLING_CLIENT_SECRET` | Credenciais do app no Bling (obrigatórias). |
| `BLING_REFRESH_TOKEN` | Token inicial; só usado enquanto o estado não tem um. |
| `BLING_AUTH_CODE` | Code de autorização (só no `trocar_codigo.py`, via workflow). |
| `STATE_PATH` | Caminho do `state.json` (padrão: ao lado do script). |
| `LIVE_JSON_PATH` | Caminho do `live.json` gerado (padrão: ao lado do script). |
| `BLING_REDIRECT_URI` | Redirect URI (padrão: página do Pages no `trocar_codigo.py`; `http://localhost:8787/callback` no `autorizar.py`). Precisa ser idêntico ao cadastrado no app do Bling. |
| `BLING_API_BASE_URL` / `BLING_TOKEN_URL` / `BLING_AUTHORIZE_URL` | Sobrescrevem endpoints — existem para o teste simulado; não use em produção. |

## Testes locais (sem tocar no Bling de verdade)

```bash
python3 teste_simulado.py
python3 teste_autorizacao_celular.py
```

O primeiro sobe uma API do Bling falsa em `127.0.0.1` (token com
rotação, pedidos, produtos, saldos), roda o poller três vezes e o
`autorizar.py` uma vez, e confere: formato do `live.json`, digest,
refresh_token novo persistido, reuso do estado sem renovação extra,
renovação usando o token do estado, e preservação do último
`live.json` bom quando a API falha.

O segundo confere o fluxo pelo celular: troca de code válida sem
imprimir token nem code, mascaramento no Actions, rodada de
validação do poller rotacionando a partir do estado da troca, erro
claro com code inválido, YAML dos dois workflows e a lógica pura da
página `autorizar.html` (via node).
