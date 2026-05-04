# Bot Vendas Pro V5

Bot de vendas Discord com Pix QR Code, carrinho, cupons, produtos por modal, entrega configuravel, canais de pedido, tickets, cargos de equipe e loja que atualiza estoque.

## Como rodar

Crie o arquivo `.env`:

```env
DISCORD_TOKEN=seu_token_aqui
```

Instale e rode:

```bash
pip install -r requirements.txt
python main.py
```

Se `python` nao funcionar:

```bash
py -m pip install -r requirements.txt
py main.py
```

## Importante

No Discord Developer Portal, ative em Bot:

- Message Content Intent

Isso é usado para detectar comprovantes e inatividade de tickets.

## Comandos principais

- `/add-produto` abre modal para nome, descricao, preco, estoque e imagem `.png`.
- `/editar-produto id` abre modal para editar produto.
- `/ver-produtos` mostra IDs.
- `/remover-produto id` remove produto.
- `/config-entrega` configura entrega por produto.
- `/add-cupom codigo tipo valor duracao usos` cria cupom.
- `/remover-cupom codigo` remove cupom.
- `/ver-cupons` lista cupons.
- `/cadastarpix chave nome` cadastra Pix.
- `/categoriavendas categoria` define categoria dos canais `pedido-1`, `pedido-2`.
- `/categoriaticket categoria` define categoria dos canais `ticket-1`, `ticket-2`.
- `/cargovendas cargo` define cargo que ve canais de pedido.
- `/cargoticket cargo` define cargo que ve tickets.
- `/postar-loja` abre modal para titulo, descricao e banner.
- `/editar-ticket` configura o painel de ticket.
- `/ticket` posta o painel de ticket.
- `/aprovar-pix pedido_id` aprova e entrega.
- `/cancelar-pix pedido_id` cancela.
- `/pix-pendentes` lista pedidos pendentes.
- `/ver-pedido pedido_id` mostra detalhes do pedido.
- `/ativar-produto id` ativa produto.
- `/desativar-produto id` desativa produto.
- `/set-estoque-alerta quantidade` define alerta de estoque baixo.
- `/setlogs canal` define logs.
- `/painel` mostra resumo.

## Fluxo

Loja > Adicionar ao carrinho > Quantidade > Finalizar compra > Cupom/Confirmar/Cancelar > canal pedido > Gerar Pix > ADM aprova > entrega no privado > avaliacao > canal apaga em 30 segundos.

Tickets: `/ticket` posta painel > cliente escolhe motivo > cria `ticket-1` > se ficar 1 hora sem resposta, fecha com contagem de 30 segundos.
