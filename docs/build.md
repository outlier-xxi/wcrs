# Build

Use python from uv `.venv`. Don't use system python.

## Package management

This project uses [uv](https://docs.astral.sh/uv/) for package management.

```bash
uv sync                    # install runtime + dependencies
uv run python <script>     # run a script
uv run python -m pytest    # run the full test suite
uv add <package>           # add a runtime dependency
```
