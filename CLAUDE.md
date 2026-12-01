# Notes for contributors and coding agents

- The kit holds what is not about any one game. A rule that names a game's type, scene, shader, asset or assembly belongs in that game's port.
- When ports need different generic behaviour, add a parameter, hook or `VITAKIT_*` switch that keeps each behaviour reachable. Don't pick one and change the others' output.
- A port's identity comes from its `port.toml` (`vitakit.port`) and the shared tools from `vitakit.home`. Kit code never imports a port's modules.
- Kit C#, C and scripts use the `Kit`/`kit`/`KIT_` placeholders; `vitakit.assets.render` puts in each port's names.
- Run `uv run ruff check`, `uv run ruff format --check` and `uv run pytest` before a commit.
- Docs put one sentence per line, so a diff shows only the sentences that changed.
