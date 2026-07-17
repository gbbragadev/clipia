# ClipIA brand kit — fonte HTML/CSS

Substitui o pipeline SVG+sharp (que caía em Segoe UI por falta das fontes no
fontconfig do Windows). Aqui cada asset é HTML com os tokens do DESIGN.md do
Clipia e as fontes Sora/Geist baixadas localmente em `fonts/`.

## Regenerar tudo

```sh
sh render.sh
```

Renderiza os 16 PNGs direto na raiz do projeto (mesmos nomes) via Chrome
headless, com transparência nos logos (`--default-background-color=00000000`).

## Editar

- Capas 9:16: `video-cover.html` — variantes no objeto `VARIANTS` (education,
  product, proof, editable, youtube-ia). Título/badge/subtítulo por variante.
- Fundos: `background.html?v=clean|grid`.
- Tokens e camadas compartilhadas (ambient, grain, grid, glass, badge, lockup):
  `kit.css`.
