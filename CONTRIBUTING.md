# Contributing to Thresherr 🌾

Thank you for considering a contribution to Thresherr.

## Ways to contribute

- **Report bugs** — open an issue with steps to reproduce, expected behavior, actual behavior and relevant logs.
- **Suggest enhancements** — open an issue describing the use case and the desired behavior.
- **Submit pull requests** — fork the repository, create a focused branch and open a pull request.

## Pull request workflow

1. Fork the repository.
2. Create a branch:
   ```bash
   git checkout -b feature/short-description
   ```
3. Make focused changes and update documentation when behavior or configuration changes.
4. Run the worker protocol tests:
   ```bash
   docker compose exec app env THRESHERR_DB_PATH=/tmp/thresherr_test_protocol.db \
     python3 tests/test_worker_protocol.py
   ```
5. Commit with a clear message and push your branch.
6. Open a pull request describing what changed and why.

## Guidelines

- Keep changes small and scoped to the issue or feature.
- Preserve database compatibility through additive migrations.
- Do not commit secrets, personal API keys, `.env` files or local `docker-compose.override.yml` files.
- Update `README.md` and `docs/` when adding configuration options or user-facing behavior.
- Be constructive and respectful in issues and reviews.

## Reporting security issues

Please report security-sensitive issues privately to the repository maintainer rather than opening a public issue.
