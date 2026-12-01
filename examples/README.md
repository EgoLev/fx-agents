# Examples

Everything here is for people to read, run or copy; the app does not depend on it. (The command
tests check that these templates stay valid.)

## Tool templates (`commands/`)

Each JSON file describes one program the agent may run: `pdf`, `docx`, `xlsx` (with
`csv_to_xlsx.py`), `git-status`, `git-diff`, `git-checkpoint`, `test-python`, `test-framex`,
`pip-install`, `server`, `api-test`, and the analysis commands `run-analysis`, `run-notebook`,
`render-report`. Check the `program` path for your computer, then register and allow it:

```sh
bin/framex-agents command add examples/commands/pdf.json
bin/framex-agents ask "Make a PDF from notes.md." --workspace ~/files --allow-command pdf
```

For the browser, also add the command's name to `commands` in `~/.framex-agents/service.json`.
The descriptor format is in [docs/tools.md](../docs/tools.md#commands).
