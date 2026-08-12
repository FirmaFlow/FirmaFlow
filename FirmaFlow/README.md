# FirmaFlow

Versão do seu projeto com **login obrigatório antes da automação**, API central no Render e código versionado no GitHub.

## Arquitetura

1. O usuário abre `FirmaFlow.exe`.
2. A tela de login envia usuário/senha por HTTPS para a API hospedada no Render.
3. A API consulta o banco PostgreSQL e devolve uma sessão temporária.
4. Somente depois da autenticação a tela principal da automação é aberta.
5. Antes de iniciar o processamento, a sessão é validada novamente.
6. Pelo painel `/admin`, você pode criar, ativar e bloquear usuários.

## 1. GitHub

Crie um repositório privado e envie a pasta inteira do projeto.

Arquivos principais:
- `main.py`: programa desktop + login.
- `server/app.py`: API de autenticação.
- `render.yaml`: configuração do Render.
- `firmaflow_config.json`: URL pública da API.
- `FirmaFlow.spec`: geração do EXE.
- `gerar_exe.bat`: build no Windows.

Não coloque senhas, `ADMIN_KEY`, `AUTH_SECRET` ou `.env` no GitHub.

## 2. Render

No Render, crie um Blueprint apontando para o repositório GitHub.
O `render.yaml` cria:
- `firmaflow-api`: Web Service FastAPI.
- `firmaflow-db`: PostgreSQL.
- `AUTH_SECRET`: segredo gerado automaticamente.
- `ADMIN_KEY`: chave administrativa gerada automaticamente.

Depois do deploy, copie a URL pública, por exemplo:

`https://firmaflow-api.onrender.com`

Edite `firmaflow_config.json`:

```json
{
  "api_url": "https://firmaflow-api.onrender.com",
  "allow_offline": false
}
```

## 3. Criar usuários

Abra no navegador:

`https://SEU-SERVICO.onrender.com/admin`

No painel Render > Environment, copie o valor de `ADMIN_KEY`.
Digite essa chave no painel administrativo e crie os usuários.

A senha não é gravada em texto puro. O servidor salva hash PBKDF2-SHA256 com salt.

## 4. Logo

Coloque a logo final em:

`assets/logo.png`

Ela aparece automaticamente na tela de login.

## 5. Gerar o EXE

No Windows, execute:

`gerar_exe.bat`

O executável será criado em:

`dist/FirmaFlow.exe`

## Observações de segurança

- O GitHub deve ser privado se o código contiver seletores, URLs ou lógica interna do cartório.
- O banco e as chaves ficam no Render, não no EXE.
- Um EXE Python pode ser analisado por terceiros; o login online controla o acesso, mas não transforma o cliente desktop em código irrecuperável.
- Para distribuição comercial mais forte, a próxima evolução é adicionar licença por dispositivo, expiração por usuário e registro de auditoria.





## Cadastro sem aprovação

Novos cadastros são criados com `active=true`.

Portanto:

1. usuário abre **Cadastrar**;
2. informa nome, usuário e senha;
3. a API salva no PostgreSQL/Supabase;
4. a conta fica ativa imediatamente;
5. o aplicativo volta para **Entrar**;
6. o usuário já pode acessar.

O painel `/admin` permanece útil para bloquear ou reativar usuários posteriormente.

## Arquitetura da Opção A

- **GitHub:** código-fonte.
- **Render:** API FastAPI stateless.
- **Supabase:** PostgreSQL persistente.
- **Computador do usuário:** OCR, Playwright, imagens e pastas locais.

Nenhum dado essencial deve depender do filesystem temporário do Render.


## Fluxo de abertura sem bloquear a tela de login

A tela **Entrar / Cadastrar abre imediatamente**.

Em paralelo, o aplicativo consulta `GET /health` no Render:

1. a primeira consulta ajuda a despertar o serviço gratuito caso esteja em repouso;
2. enquanto o Render inicia, a tela permanece totalmente visível e os campos podem ser preenchidos;
3. o status no topo mostra `Servidor: iniciando/verificando`;
4. se o usuário clicar em **Entrar** antes da API ficar pronta, o FirmaFlow guarda aquela tentativa;
5. assim que `/health` responder, o login é executado automaticamente;
6. o mesmo comportamento vale para **Cadastrar**;
7. quando o servidor estiver pronto, o indicador muda para `Servidor: online e pronto para uso`.

Assim o usuário não fica preso em uma tela intermediária apenas porque o Render está dormindo.
