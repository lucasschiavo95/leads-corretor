# Leads do corretor

Quando um portal de imóveis manda um contato por e-mail, o corretor recebe na hora um aviso no Telegram com a
resposta pronta. Um toque abre o WhatsApp da pessoa com o texto escrito. O corretor confere e envia.

- Se ninguém tocar em **Já respondi** em 15 minutos, chega um lembrete.
- Toda sexta às 17h chega um resumo com o tempo de resposta, quem ficou sem retorno e a planilha.
- O comando `/resumo` manda o mesmo a qualquer hora, com os últimos 7 dias.

Nada é enviado ao cliente sozinho.

## Ver funcionando

Precisa do Python 3.10 ou mais novo. A demonstração usa dados fictícios e não precisa de conta nenhuma.

```bash
git clone https://github.com/lucasschiavo95/leads-corretor
```

```bash
cd leads-corretor
```

```bash
python -m pip install -r requirements.txt
```

```bash
python atendente.py demo
```

**Teste com um e-mail real do seu portal antes de usar.** Cada portal escreve de um jeito. Baixe o e-mail (no Gmail:
três pontos, "Fazer o download da mensagem") e rode:

```bash
python atendente.py demo contato.eml
```

## Configurar

1. Copie `.env.exemplo` para `.env`.
2. **E-mail:** no Gmail, ative a verificação em duas etapas e crie uma
   [senha de app](https://myaccount.google.com/apppasswords). Ela vai em `EMAIL_SENHA`.
3. **Remetentes:** abra um contato antigo e veja o que vem depois do @ no remetente. Coloque em `REMETENTES`. O programa
   só abre e-mails desses endereços.
4. **Telegram:** converse com o @BotFather, mande `/newbot` e copie o código para `TELEGRAM_TOKEN`. Depois mande um oi
   para o robô criado. O teste abaixo mostra o número que vai em `TELEGRAM_CHAT`.
5. **Imóveis (opcional):** copie `imoveis.exemplo.csv` para `imoveis.csv` e coloque os seus. Com a IA ligada, a resposta
   usa esses dados quando o código do imóvel aparece no e-mail.

```bash
python atendente.py testar
```

```bash
python atendente.py rodar
```

O programa precisa ficar ligado, em um computador ou servidor. Na primeira vez, ele começa pelos e-mails que chegarem
dali em diante. Rode uma cópia só: duas ao mesmo tempo brigam pelo Telegram.

## Ligar a IA

Sem a IA, os dados vêm dos rótulos do e-mail ("Nome:", "Telefone:") e a resposta é um texto padrão. Com ela, a leitura
aguenta formatos diferentes e a resposta trata da pergunta da pessoa. É paga por uso.

Coloque `IA=sim` no `.env` e entre na sua conta:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Em um servidor, preencha `ANTHROPIC_API_KEY` no `.env`.

O programa troca a resposta da IA pela padrão se ela tiver um link ou um número que não está no e-mail nem na ficha do
imóvel. Isso não pega todo erro: a pessoa que envia precisa ler. Se a IA falhar, o aviso sai do mesmo jeito.

## Dados pessoais

Os contatos ficam no arquivo `contatos.db`, neste computador, e são apagados depois de 180 dias (`GUARDAR_DIAS`). Os
avisos passam pelo Telegram. Com a IA ligada, o texto do e-mail vai para a Anthropic, e o modelo padrão exige que ela
guarde os dados por 30 dias. Combine isso com o corretor, que responde pelos dados dos clientes (LGPD).

## Testes

```bash
python -m unittest
```

## Licença

[MIT](LICENSE)
