# stash-plugins

Community plugins repository for Stash (`plugins/tgDrive/`), published via `build_site.sh` to GitHub Pages.

- Run `mise run gate` before every push (`hk.pkl` enforces this on `pre-push`).
- Keep this single root `AGENTS.md`; never add `CLAUDE.md`, `GEMINI.md`, `.cursorrules`, `.windsurfrules`, or `.clinerules`.
- Standards baseline: `thedavidweng/home` (`docs/standards.md`).
- All Stash access goes strictly through the GraphQL API; never read or mutate Stash's SQLite DB or config files directly.
- Run plugin unit and offline E2E tests via `cd plugins/tgDrive && python3 -m unittest discover -s tests -v`.
- Skills (reference only; install project-level via `npx skills add <pkg> -a codex`): `mattpocock/skills` (engineering/review), `emilkowalski/skills` (design/UI/motion), `thedavidweng/skills` (maintenance).
