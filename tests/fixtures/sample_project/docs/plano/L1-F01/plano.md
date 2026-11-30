# Plano L1-F01

## Escopo
- buscar livros por título e autor, veja as [convenções](../convencoes.md)
- validar o ISBN no cadastro

## Contrato
- `search(query: string): Book[]`

## Critérios de aceite
- A1: a busca ignora maiúsculas e acentos
- A2: ISBN inválido é rejeitado
